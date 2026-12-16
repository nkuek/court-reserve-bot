"""The HTTP API's link to the bot. Validates requests on the HTTP thread and runs bot work on the bot's loop."""

import asyncio
import concurrent.futures
import json
import logging
import os
import sys
import threading
import time
from datetime import date as date_cls, datetime, timedelta
from pathlib import Path

from constants import MAX_DAYS_AHEAD, VALID_DURATIONS, now_eastern
from utils import prompt_store, task_registry
from utils.api.errors import STATUS, ApiError
from utils.roster_loop import QUIET_END, QUIET_START

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent.parent
HOP_TIMEOUT_S = 10
AVAILABILITY_HOP_TIMEOUT_S = 100
CHECK_SLOTS_TIMEOUT_S = 90
AVAILABILITY_CACHE_S = 60
OPENPLAY_DAYS_AHEAD = 7


def short_court(full_name: str) -> str:
    return full_name.replace("Pickleball Court ", "").replace(" (Bubble B)", "").replace("#", "").strip()


def to_24h(time_12h: str) -> str:
    """check_slots.py prints times as "9:00 PM". The contract wants "21:00"."""
    return datetime.strptime(time_12h.strip().upper().replace(" ", ""), "%I:%M%p").strftime("%H:%M")


def script_date(day: date_cls, today: date_cls) -> str:
    """The scripts' --date takes today or +Nd, which stays right across New Year where MM/DD does not."""
    days = (day - today).days
    return "today" if days == 0 else f"+{days}d"


def quiet_error(now: datetime | None = None) -> ApiError | None:
    """The 409 for calls that log in to CourtReserve while scheduled bookings race, or None outside the window."""
    now = now or now_eastern()
    if not QUIET_START <= (now.hour, now.minute) < QUIET_END:
        return None
    end = now.replace(hour=QUIET_END[0], minute=QUIET_END[1], second=0, microsecond=0)
    return ApiError(
        "quiet_window",
        f"The bot doesn't log in to CourtReserve while scheduled bookings run. Try again after {end:%-I:%M %p}.",
        end.isoformat(),
    )


def masked(cmd: list[str]) -> str:
    out = list(cmd)
    for i, part in enumerate(out[:-1]):
        if part == "--password":
            out[i + 1] = "***"
    return " ".join(out)


def _parse_date(value) -> date_cls:
    # fromisoformat alone also takes "20261220" and week dates, which the contract does not.
    if isinstance(value, str) and len(value) == 10:
        try:
            return date_cls.fromisoformat(value)
        except ValueError:
            pass
    raise ApiError("bad_request", "date must be a date in YYYY-MM-DD form.")


def _date_in_window(value, max_ahead: int) -> tuple[date_cls, date_cls]:
    day = _parse_date(value)
    today = now_eastern().date()
    if not today <= day <= today + timedelta(days=max_ahead):
        raise ApiError("bad_request", f"date must be from {today} through {today + timedelta(days=max_ahead)}.")
    return day, today


async def check_slots(cmd: list[str]) -> dict:
    """Run check_slots.py and return its JSON block. Raises ApiError on a timeout or a failed run."""
    env = os.environ.copy()
    env["HEADLESS"] = "true"
    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=ROOT, env=env,
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(), timeout=CHECK_SLOTS_TIMEOUT_S)
    except asyncio.TimeoutError:
        log.error(f"API availability: check_slots.py ran past {CHECK_SLOTS_TIMEOUT_S}s, killing it")
        raise ApiError("timeout", f"Checking CourtReserve took longer than {CHECK_SLOTS_TIMEOUT_S} seconds.")
    finally:
        # A timeout, or a hop the HTTP thread gave up on, leaves the login running unless it is killed here.
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    text = out.decode(errors="replace")
    start, end = text.find("===JSON_START==="), text.find("===JSON_END===")
    if process.returncode != 0 or start == -1 or end == -1:
        tail = " | ".join([ln for ln in text.splitlines() if ln.strip()][-5:])
        log.error(f"API availability: check_slots.py exited {process.returncode}; last lines: {tail}")
        raise ApiError("upstream", "Couldn't read court availability from CourtReserve.")
    try:
        return json.loads(text[start + len("===JSON_START==="):end])
    except ValueError:
        log.error("API availability: check_slots.py printed JSON the bot could not parse")
        raise ApiError("upstream", "Couldn't read court availability from CourtReserve.")


class BotBackend:
    """Serves each route. Bot objects come in as arguments, because bot.py runs as __main__."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        discord_id: int,
        *,
        get_credentials,
        build_book_command,
        build_openplay_command,
        start_task,
        courts: list[tuple[str, str]],
        sort_key,
        validate_time,
    ):
        self.loop, self.discord_id = loop, discord_id
        self.get_credentials = get_credentials
        self.build_book_command = build_book_command
        self.build_openplay_command = build_openplay_command
        self.start_task = start_task
        self.courts = courts
        self.sort_key = sort_key
        self.validate_time = validate_time
        self._cache: dict[str, tuple[float, dict]] = {}
        self._inflight: dict[str, concurrent.futures.Future] = {}
        self._cache_lock = threading.Lock()

    def _hop(self, coro, timeout: float = HOP_TIMEOUT_S):
        """Run a coroutine on the bot's loop and wait for it here, on the HTTP thread."""
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            log.error(f"API: the bot's loop did not answer within {timeout:.0f}s")
            raise ApiError("timeout", "The bot took too long to answer.")

    def _credentials(self) -> tuple[str, str]:
        creds = self.get_credentials(self.discord_id)
        if not creds:
            log.warning(f"API: no CourtReserve login saved for Discord user {self.discord_id}")
            raise ApiError("unavailable", "The bot has no CourtReserve login saved for the API user. Use /register in Discord.")
        return creds

    @staticmethod
    def _refuse_in_quiet_window():
        err = quiet_error()
        if err:
            raise err

    # GET /availability

    def availability(self, query: dict) -> dict:
        if "date" not in query:
            raise ApiError("bad_request", "date is required, in YYYY-MM-DD form.")
        day, today = _date_in_window(query["date"], MAX_DAYS_AHEAD)
        key = day.isoformat()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < AVAILABILITY_CACHE_S:
                return hit[1]
            self._refuse_in_quiet_window()
            future = self._inflight.get(key)
            owner = future is None
            if owner:
                future = self._inflight[key] = concurrent.futures.Future()
        if not owner:
            try:
                return future.result(AVAILABILITY_HOP_TIMEOUT_S)
            except concurrent.futures.TimeoutError:
                raise ApiError("timeout", "The bot took too long to answer.")
        try:
            email, password = self._credentials()
            cmd = [sys.executable, str(ROOT / "check_slots.py"), "--date", script_date(day, today),
                   "--email", email, "--password", password, "--format", "json"]
            log.info(f"API availability: {masked(cmd)}")
            raw = self._hop(check_slots(cmd), AVAILABILITY_HOP_TIMEOUT_S)
            result = {"date": key, "slots": self._slots(raw.get("slots") or {})}
        except BaseException as e:
            with self._cache_lock:
                self._inflight.pop(key, None)
            future.set_exception(e)
            raise
        with self._cache_lock:
            self._cache[key] = (time.monotonic(), result)
            self._inflight.pop(key, None)
        future.set_result(result)
        return result

    def _slots(self, by_court: dict[str, list[str]]) -> list[dict]:
        by_time: dict[str, list[str]] = {}
        for court in sorted(by_court, key=self.sort_key):
            for t in by_court[court]:
                try:
                    hhmm = to_24h(t)
                except ValueError:
                    log.warning(f"API availability: skipped a slot time the bot can't read: {t!r}")
                    continue
                by_time.setdefault(hhmm, []).append(short_court(court))
        return [{"time": t, "courts": by_time[t]} for t in sorted(by_time)]

    # POST /book and POST /openplay

    def book(self, body: dict) -> dict:
        day, today = _date_in_window(body.get("date"), MAX_DAYS_AHEAD)
        hhmm = body.get("time")
        if not isinstance(hhmm, str) or not self.validate_time(hhmm):
            raise ApiError("bad_request", "time must be a string in HH:MM form, such as 21:00.")
        duration = body.get("duration")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or float(duration) not in VALID_DURATIONS:
            raise ApiError("bad_request", f"duration must be one of {', '.join(f'{d:g}' for d in VALID_DURATIONS)}.")
        courts = body.get("courts")
        if courts is None:
            courts = []
        if not isinstance(courts, list):
            raise ApiError("bad_request", "courts must be a list of court names such as [\"5C\"].")
        known = {short_court(full).upper(): short_court(full) for _, full in self.courts}
        names = []
        for c in courts:
            name = known.get(c.strip().lstrip("#").upper()) if isinstance(c, str) else None
            if name is None:
                raise ApiError("bad_request", f"courts holds {c!r}, which is not a court. Use one of {', '.join(known.values())}.")
            names.append(name)
        flags = {}
        for field, default in (("private", False), ("wait", True)):
            value = body.get(field, default)
            if not isinstance(value, bool):
                raise ApiError("bad_request", f"{field} must be true or false.")
            flags[field] = value
        self._refuse_in_quiet_window()
        email, password = self._credentials()
        court_arg = ",".join(names) if names else "any"
        cmd, court_display = self.build_book_command(
            email, password, hhmm, float(duration), script_date(day, today), court_arg,
            private=flags["private"], no_wait=not flags["wait"],
        )
        summary = f"Court Booking: {day.isoformat()} @ {hhmm} (Court: {court_display})"
        return {"task_id": self._hop(self.start_task(cmd, "Court Booking", summary, self.discord_id))}

    def openplay(self, body: dict) -> dict:
        if body.get("date") is None:
            date_arg, label = "latest", "latest"
        else:
            day, today = _date_in_window(body["date"], OPENPLAY_DAYS_AHEAD)
            if day.weekday() not in (1, 3):
                raise ApiError("bad_request", "date must be a Tuesday or a Thursday.")
            date_arg, label = script_date(day, today), day.isoformat()
        self._refuse_in_quiet_window()
        email, password = self._credentials()
        cmd = self.build_openplay_command(email, password, date_arg)
        return {"task_id": self._hop(self.start_task(cmd, "Open Play Registration", f"Open Play: {label}", self.discord_id))}

    # GET /tasks and POST /tasks/{id}/cancel

    def tasks(self, query: dict) -> list[dict]:
        return task_registry.list_tasks()

    def cancel_task(self, task_id: str, body: dict) -> dict:
        if task_registry.get(task_id) is None:
            raise ApiError("not_found", f"No task {task_id}.")
        if not task_registry.is_running(task_id):
            raise ApiError("bad_request", f"Task {task_id} has already finished.")
        task = self._hop(task_registry.cancel(task_id))
        if task is None:
            raise ApiError("bad_request", f"Task {task_id} has already finished.")
        return task

    # GET /prompts and POST /prompts/{id}

    def prompts(self, query: dict) -> list[dict]:
        include = query.get("all", "") not in ("", "0", "false")
        return self._prompt_call(prompt_store.list_prompts(include))

    def prompt_action(self, prompt_id: str, body: dict) -> dict:
        action, player = body.get("action"), body.get("player")
        if not isinstance(action, str):
            raise ApiError("bad_request", f"action is required: one of {', '.join(prompt_store.ACTIONS)}.")
        if player is not None and not isinstance(player, str):
            raise ApiError("bad_request", "player must be a string.")
        return self._prompt_call(prompt_store.apply_action(prompt_id, action, player))

    def _prompt_call(self, coro):
        try:
            return self._hop(coro)
        except prompt_store.PromptError as e:
            code = e.code if e.code in STATUS else "internal"
            if code == "internal":
                log.error(f"API: prompt_store raised an unknown code {e.code!r}: {e.message}")
            raise ApiError(code, e.message, e.retry_at)
