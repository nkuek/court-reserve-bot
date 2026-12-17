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
import urllib.error
from datetime import date as date_cls, datetime, timedelta
from pathlib import Path

from constants import MAX_DAYS_AHEAD, VALID_DURATIONS, now_eastern
from utils import prompt_store, signup_app, task_registry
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
COURTS_CACHE_S = 60
# A Courts-route cancel or hand-off logs in to CourtReserve, which takes about a minute. Past this the route answers
# 504 while the job runs on to its cancel_note alert.
COURT_JOB_HOP_TIMEOUT_S = 240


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


def _app_error(e: urllib.error.HTTPError) -> str:
    """The sign-up app's error text from a refused request, or the bare status."""
    try:
        return json.loads(e.read().decode()).get("error") or f"HTTP {e.code}"
    except Exception:
        return f"HTTP {e.code}"


class BotBackend:
    """Serves each route. Bot objects come in as arguments, because bot.py runs as __main__."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        discord_id: int,
        *,
        get_credentials,
        build_book_command,
        start_task,
        courts: list[tuple[str, str]],
        sort_key,
        validate_time,
        schedules: sched_map.ScheduleOps | None = None,
    ):
        self.loop, self.discord_id = loop, discord_id
        self.get_credentials = get_credentials
        self.build_book_command = build_book_command
        self.start_task = start_task
        self.courts = courts
        self.sort_key = sort_key
        self.validate_time = validate_time
        self.sched = schedules
        self._cache: dict[str, tuple[float, dict]] = {}
        self._inflight: dict[str, concurrent.futures.Future] = {}
        self._cache_lock = threading.Lock()
        self._courts_cache: dict[str, tuple[float, dict]] = {}

    def _hop(self, coro, timeout: float = HOP_TIMEOUT_S, late: str = "The bot took too long to answer."):
        """Run a coroutine on the bot's loop and wait for it here, on the HTTP thread. late is the 504's message."""
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            log.error(f"API: the bot's loop did not answer within {timeout:.0f}s")
            raise ApiError("timeout", late)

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

    # POST /book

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

    def _prompt_call(self, coro, timeout: float = PROMPT_HOP_TIMEOUT_S, late: str = "The bot took too long to answer."):
        try:
            return self._hop(coro, timeout, late)
        except prompt_store.PromptError as e:
            code = e.code if e.code in STATUS else "internal"
            if code == "internal":
                log.error(f"API: prompt_store raised an unknown code {e.code!r}: {e.message}")
            raise ApiError(code, e.message, e.retry_at)

    # GET /courts, GET /courts/players, POST /courts/cancel, and POST /courts/handoff

    # Not courts(), which self.courts, the bot's court list, would hide.
    def booked_courts(self, query: dict) -> dict:
        if not signup_app.is_configured():
            return {"courts": [], "configured": False}
        bounds = {k: _parse_date(query[k]).isoformat() for k in ("from", "to") if query.get(k)}
        key = f"{bounds.get('from', '')}..{bounds.get('to', '')}"
        with self._cache_lock:
            hit = self._courts_cache.get(key)
            if hit and time.monotonic() - hit[0] < COURTS_CACHE_S:
                return hit[1]
        try:
            rows = signup_app.booked_courts(bounds.get("from", ""), bounds.get("to", ""))
        except urllib.error.HTTPError as e:
            detail = _app_error(e)
            log.warning(f"API courts: the sign-up app answered {e.code} for {key}: {detail}")
            raise ApiError("bad_request" if e.code == 400 else "upstream", f"The sign-up app refused the range: {detail}")
        except Exception as e:
            log.warning(f"API courts: could not read booked courts for {key}: {e}")
            raise ApiError("upstream", f"Couldn't read booked courts from the sign-up app: {e}")
        # mine: the court sits on the bot's CourtReserve account, by roster_loop's rule. The board offers Cancel and
        # Hand off only on those rows.
        booker = os.environ.get("SIGNUP_BOOKER_NAME", "").lower()
        rows = [{**r, "mine": (r.get("bookedBy") or "").lower() == booker} for r in rows]
        result = {"courts": rows}
        with self._cache_lock:
            now = time.monotonic()
            # Drop expired ranges, so a client that walks the calendar does not grow the cache for good.
            self._courts_cache = {k: v for k, v in self._courts_cache.items() if now - v[0] < COURTS_CACHE_S}
            self._courts_cache[key] = (now, result)
        log.info(f"API courts: {len(rows)} booked court(s) for {key}, {sum(r['mine'] for r in rows)} mine")
        return result

    def court_players(self, query: dict) -> dict:
        """GET /courts/players: who the board's Hand off can give the court to."""
        day, _ = _date_in_window(query.get("date"), MAX_DAYS_AHEAD)
        court = self._court(query)
        if not signup_app.is_configured():
            return {"players": [], "configured": False}
        key = f"{day} {court}"
        try:
            rows = signup_app.players(day.isoformat(), court)
        except urllib.error.HTTPError as e:
            detail = _app_error(e)
            log.warning(f"API court players: the sign-up app answered {e.code} for {key}: {detail}")
            raise ApiError("bad_request" if e.code == 400 else "upstream", f"The sign-up app refused the players of {key}: {detail}")
        except Exception as e:
            log.warning(f"API court players: could not read players for {key}: {e}")
            raise ApiError("upstream", f"Couldn't read the players from the sign-up app: {e}")
        # The booker already holds the court, so they are no one to hand it to: the same rule as mine in GET /courts.
        booker = os.environ.get("SIGNUP_BOOKER_NAME", "").lower()
        # The app marks each row waitlisted itself, roster first and waitlist last.
        players = [
            {"name": r["name"], "crName": r.get("crName") or r["name"], "waitlisted": bool(r.get("waitlisted"))}
            for r in rows
            if (r.get("name") or "").lower() != booker
        ]
        log.info(f"API court players: {len(players)} for {key} ({len(rows) - len(players)} booker row(s) dropped), {sum(p['waitlisted'] for p in players)} waitlisted")
        return {"players": players}

    def _court(self, body: dict) -> str:
        court = body.get("court")
        known = {short_court(full).upper(): short_court(full) for _, full in self.courts}
        name = known.get(court.strip().lstrip("#").upper()) if isinstance(court, str) else None
        if name is None:
            raise ApiError("bad_request", f"court must be one of {', '.join(known.values())}.")
        return name

    def _court_job(self, body: dict, action: str, name: str | None = None) -> dict:
        day, _ = _date_in_window(body.get("date"), MAX_DAYS_AHEAD)
        court = self._court(body)
        what = "cancel" if action == "cancel" else "hand-off"
        try:
            return self._prompt_call(
                prompt_store.run_for_courts(day.isoformat(), court, action, name),
                COURT_JOB_HOP_TIMEOUT_S,
                f"The {what} of court {court} is still running in CourtReserve. Its alert says how it ended.",
            )
        finally:
            # A finished or still-running job changes the booked list, so the next GET /courts reads it fresh.
            with self._cache_lock:
                self._courts_cache.clear()

    def cancel_court(self, body: dict) -> dict:
        result = self._court_job(body, "cancel")
        return {"ok": result["ok"], "status": result.get("status"), "message": result["message"]}

    def handoff_court(self, body: dict) -> dict:
        to = body.get("to")
        if not isinstance(to, str) or not to.strip():
            raise ApiError("bad_request", "to must be the player's name in CourtReserve.")
        result = self._court_job(body, "handoff", to.strip())
        status = result.get("status")
        # The reservation leaves the account only on a transfer that says so, or when it was never there.
        still_mine = bool(result.get("still_mine")) if status == "transferred" else status not in ("already_out", "not_found")
        return {"ok": result["ok"], "status": status, "stillMine": still_mine, "message": result["message"]}

    def leave_court(self, body: dict) -> dict:
        """POST /courts/leave: takes the booker off the court's session in the sign-up app. CourtReserve is untouched.

        No quiet-window check, as with GET /courts: this call never logs in to CourtReserve.
        """
        day, _ = _date_in_window(body.get("date"), MAX_DAYS_AHEAD)
        court = self._court(body)
        if not signup_app.is_configured():
            log.warning("API court leave: the sign-up app is not configured")
            raise ApiError("unavailable", "The bot has no sign-up app configured, so there is no session to leave.")
        key, when_text = f"{day} {court}", prompt_store.when(day.isoformat())
        try:
            signup_app.set_booker_playing(day.isoformat(), False, court)
        except urllib.error.HTTPError as e:
            detail = _app_error(e)
            log.warning(f"API court leave: the sign-up app answered {e.code} for {key}: {detail}")
            if e.code == 404:
                # Never "No route for ...": the board reads that as a bot too old to have the route.
                raise ApiError("not_found", f"The sign-up app has no session for {court} on {when_text}: {detail}")
            raise ApiError("upstream", f"The sign-up app refused to take you off {court} on {when_text}: {detail}")
        except Exception as e:
            log.warning(f"API court leave: could not reach the sign-up app for {key}: {e}")
            raise ApiError("upstream", f"Couldn't reach the sign-up app: {(str(e).strip().splitlines() or [type(e).__name__])[0][:200]}")
        finally:
            # The session's player count changes, so the next GET /courts reads it fresh.
            with self._cache_lock:
                self._courts_cache.clear()
        log.info(f"API court leave: took the booker off {key}")
        return {"ok": True, "message": f"Took you off {court} on {when_text} in the sign-up app."}

    # GET /schedules, POST /schedules, POST /schedules/{id}/{action}, and DELETE /schedules/{id}

    def _to_api(self, row: dict) -> dict:
        return sched_map.to_api(row, now_eastern(), self.sched.is_running(row["id"]), self.courts)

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
        else:
            raise ApiError("bad_request", "kind must be book or once.")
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
