"""The HTTP API's link to the bot. Validates requests on the HTTP thread and runs bot work on the bot's loop."""

import asyncio
import concurrent.futures
import inspect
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
from utils.api import schedules as sched_map
from utils.api.errors import STATUS, ApiError
from utils.roster_loop import QUIET_END, QUIET_START

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent.parent
HOP_TIMEOUT_S = 10
# A prompt action waits on the sign-up app, whose calls time out at 20s, and a hand-off makes two of them.
# A shorter hop answers 504 while the change still lands in the app.
PROMPT_HOP_TIMEOUT_S = 45
AVAILABILITY_HOP_TIMEOUT_S = 100
CHECK_SLOTS_TIMEOUT_S = 90
AVAILABILITY_CACHE_S = 60
# open_play.py refuses a date past MAX_DAYS_AHEAD.
OPENPLAY_DAYS_AHEAD = MAX_DAYS_AHEAD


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


async def _call(fn, *args, **kwargs):
    """Run a bot function on the bot's loop, awaiting it when it is a coroutine."""
    out = fn(*args, **kwargs)
    return await out if inspect.isawaitable(out) else out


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
        schedules: sched_map.ScheduleOps | None = None,
    ):
        self.loop, self.discord_id = loop, discord_id
        self.get_credentials = get_credentials
        self.build_book_command = build_book_command
        self.build_openplay_command = build_openplay_command
        self.start_task = start_task
        self.courts = courts
        self.sort_key = sort_key
        self.validate_time = validate_time
        self.sched = schedules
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

    def _time(self, body: dict) -> str:
        hhmm = body.get("time")
        if not isinstance(hhmm, str) or not self.validate_time(hhmm):
            raise ApiError("bad_request", "time must be a string in HH:MM form, such as 21:00.")
        return hhmm

    @staticmethod
    def _duration(body: dict) -> float:
        duration = body.get("duration")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or float(duration) not in VALID_DURATIONS:
            raise ApiError("bad_request", f"duration must be one of {', '.join(f'{d:g}' for d in VALID_DURATIONS)}.")
        return float(duration)

    def _court_names(self, body: dict) -> list[str]:
        """The body's courts as short names, in its order. Absent means any court."""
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
        return names

    @staticmethod
    def _flag(body: dict, field: str, default: bool) -> bool:
        value = body.get(field, default)
        if not isinstance(value, bool):
            raise ApiError("bad_request", f"{field} must be true or false.")
        return value

    # POST /book and POST /openplay

    def book(self, body: dict) -> dict:
        day, today = _date_in_window(body.get("date"), MAX_DAYS_AHEAD)
        hhmm = self._time(body)
        duration = self._duration(body)
        names = self._court_names(body)
        flags = {field: self._flag(body, field, default) for field, default in (("private", False), ("wait", True))}
        self._refuse_in_quiet_window()
        email, password = self._credentials()
        court_arg = ",".join(names) if names else "any"
        cmd, court_display = self.build_book_command(
            email, password, hhmm, duration, script_date(day, today), court_arg,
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
            return self._hop(coro, PROMPT_HOP_TIMEOUT_S)
        except prompt_store.PromptError as e:
            code = e.code if e.code in STATUS else "internal"
            if code == "internal":
                log.error(f"API: prompt_store raised an unknown code {e.code!r}: {e.message}")
            raise ApiError(code, e.message, e.retry_at)

    # GET /schedules, POST /schedules, POST /schedules/{id}/{action}, and DELETE /schedules/{id}

    def _to_api(self, row: dict) -> dict:
        return sched_map.to_api(row, now_eastern(), self.sched.is_running(row["id"]), self.courts, self.sched.openplay_books)

    def _own_row(self, schedule_id: str) -> tuple[int, dict]:
        """The API user's stored row for the id. 404 for an unknown id and for another user's schedule alike."""
        sid = int(schedule_id) if schedule_id.isascii() and schedule_id.isdigit() else None
        row = next((r for r in self.sched.list_rows(self.discord_id) if r["id"] == sid), None)
        if row is None:
            raise ApiError("not_found", f"No schedule {schedule_id}.")
        return sid, row

    def schedules(self, query: dict) -> list[dict]:
        return [self._to_api(row) for row in self.sched.list_rows(self.discord_id)]

    def create_schedule(self, body: dict) -> dict:
        kind = body.get("kind")
        if kind == "book":
            fields = self._weekly_book(body)
        elif kind == "once":
            fields = self._once(body)
        elif kind == "openplay":
            fields = self._weekly_openplay(body)
        else:
            raise ApiError("bad_request", "kind must be book, once, or openplay.")
        sched = self._hop(_call(self.sched.create, discord_id=self.discord_id, **fields))
        log.info(f"API created {kind} schedule #{sched['id']}: runs day {fields['day_of_week']} at {fields['hour']:02d}:{fields['minute']:02d}, run_at={fields.get('run_at')}, params={fields.get('params')}")
        return self._to_api(self._own_row(str(sched["id"]))[1])

    def _play_clock(self, hhmm: str) -> tuple[int, int, str]:
        hour, minute = (int(p) for p in hhmm.split(":"))
        try:
            run_hour, run_minute = sched_map.run_clock(hour, minute)
        except ValueError:
            raise ApiError("bad_request", f"time must be 00:{sched_map.RUN_LEAD.seconds // 60:02d} or later, because the run starts {sched_map.RUN_LEAD.seconds // 60} minutes before it.")
        return run_hour, run_minute, f"{hour:02d}:{minute:02d}"

    def _book_params(self, body: dict, booking_time: str) -> dict:
        return {
            "booking_time": booking_time,
            "duration": self._duration(body),
            "court": sched_map.court_param(self._court_names(body), self.courts),
            "private": self._flag(body, "private", False),
        }

    def _weekly_book(self, body: dict) -> dict:
        day = body.get("day")
        if day not in sched_map.WEEKDAYS:
            raise ApiError("bad_request", "day must be a lowercase weekday, such as monday.")
        run_hour, run_minute, booking_time = self._play_clock(self._time(body))
        return {
            "task_type": "book",
            "day_of_week": sched_map.book_run_day(sched_map.WEEKDAYS.index(day)),
            "hour": run_hour,
            "minute": run_minute,
            "params": self._book_params(body, booking_time),
        }

    def _once(self, body: dict) -> dict:
        play_date = _parse_date(body.get("date"))
        _, _, booking_time = self._play_clock(self._time(body))
        params = self._book_params(body, booking_time)
        run_at = sched_map.once_run_at(play_date, *(int(p) for p in booking_time.split(":")))
        now = now_eastern().replace(tzinfo=None)
        if run_at <= now:
            raise ApiError("bad_request", f"That booking would run at {run_at:%Y-%m-%d %H:%M}, which has passed. Use POST /book for a date inside the booking window.")
        return {
            "task_type": "book",
            "day_of_week": run_at.weekday(),
            "hour": run_at.hour,
            "minute": run_at.minute,
            "params": params,
            "run_at": run_at.isoformat(),
            "one_time": True,
        }

    def _weekly_openplay(self, body: dict) -> dict:
        run_days = {play: run for run, play in self.sched.openplay_books.items()}
        day = body.get("day")
        if day not in sched_map.WEEKDAYS or sched_map.WEEKDAYS.index(day) not in run_days:
            raise ApiError("bad_request", f"day must be one of {', '.join(sched_map.WEEKDAYS[d] for d in sorted(run_days))}.")
        hour, minute = (int(p) for p in self._time(body).split(":"))
        return {"task_type": "openplay", "day_of_week": run_days[sched_map.WEEKDAYS.index(day)], "hour": hour, "minute": minute}

    def schedule_action(self, schedule_id: str, action: str, body: dict) -> dict:
        sid, row = self._own_row(schedule_id)
        if action == "cancel" and row.get("one_time"):
            # A one-time run has no next week to skip to, so cancel ends it.
            result = self._hop(_call(self.sched.remove, self.discord_id, sid))
            log.info(f"API cancel of one-time schedule #{sid}: {'deleted' if result else 'already gone'}")
            if result is None:
                raise ApiError("not_found", f"No schedule {schedule_id}.")
            return {"ok": True}
        op = {"pause": self.sched.pause, "resume": self.sched.resume, "skip": self.sched.skip, "cancel": self.sched.cancel}[action]
        result = self._hop(_call(op, self.discord_id, sid))
        if result is None:
            log.warning(f"API {action} of schedule #{sid}: the schedule was gone by the time the bot acted")
            raise ApiError("not_found", f"No schedule {schedule_id}.")
        log.info(f"API {action} of schedule #{sid} done")
        return self._to_api(result)

    def delete_schedule(self, schedule_id: str) -> dict:
        sid, _ = self._own_row(schedule_id)
        if self._hop(_call(self.sched.remove, self.discord_id, sid)) is None:
            log.warning(f"API delete of schedule #{sid}: the schedule was gone by the time the bot acted")
            raise ApiError("not_found", f"No schedule {schedule_id}.")
        log.info(f"API deleted schedule #{sid}")
        return {"ok": True}
