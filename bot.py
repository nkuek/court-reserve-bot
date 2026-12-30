#!/usr/bin/env python3
"""
The court booking bot: a background program with no chat client.

It runs the scheduled bookings, the HTTP API that Clawd Office calls, and the WhatsApp and roster loops.

Usage:
    python bot.py
"""

import asyncio
import aiohttp
import json
import logging
import os
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

from constants import LOCAL_TZ, MAX_DAYS_AHEAD, as_eastern, now_eastern
from utils import task_registry
from utils.alerts import is_known, send_alert
from utils.api import start_from_env as start_api_from_env
from utils.api import schedules as sched_map
from utils.api.backend import BotBackend, masked
from utils.api.schedules import ScheduleOps
from utils.api.server import admin_ids_from_env, resolve_discord_id
from utils.booker_prompt import ask_booker
from utils.discord import send_discord_notification
from utils.loops import every
from utils.poll_dispatcher import start_poll_dispatcher
from utils.user_store import (
    get_user_credentials,
    save_schedule,
    get_user_schedules,
    get_all_schedules,
    update_schedule_last_run,
    delete_schedule,
    set_schedule_enabled,
    set_schedule_skip_next,
    clear_schedule_skip,
    admin_delete_schedule,
)

# Load .env from the same directory as this script
load_dotenv(Path(__file__).parent / ".env")

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    handlers=[logging.StreamHandler(sys.stdout)]
)
log = logging.getLogger(__name__)

# The API acts as the only id here unless COURTBOT_API_DISCORD_ID names one. The ids are the keys of the
# users and schedules tables.
ADMIN_USER_IDS: set[int] = admin_ids_from_env(os.environ)


async def upload_log_to_paste(log_content: str) -> str | None:
    """Upload log content to a paste service and return the URL.

    Tries GitHub Gist first (permanent, accessible for debugging),
    then falls back to paste.rs/dpaste. Returns None silently if
    all services fail.
    """
    if not log_content or not log_content.strip():
        return None

    services = [
        ("GitHub Gist", _upload_github_gist),
        ("https://paste.rs/", _upload_paste_rs),
        ("https://dpaste.org/api/", _upload_dpaste),
    ]

    for name, upload_fn in services:
        try:
            url = await upload_fn(log_content)
            if url:
                log.info(f"Log uploaded to {name}: {url}")
                return url
        except Exception as e:
            log.debug(f"Paste upload to {name} failed: {e}")

    log.debug("No paste services available, so the log was not uploaded")
    return None


async def _get_github_token() -> str | None:
    """Get GitHub token from environment or gh CLI."""
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        return token
    # Fall back to gh CLI auth token
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh", "auth", "token",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        if proc.returncode == 0 and stdout:
            return stdout.decode().strip()
    except Exception:
        pass
    return None


# Persistent gist ID — all booking logs accumulate as files in this single gist.
# Checked in order: env var > local file > create new on first run.
_LOG_GIST_ID_FILE = Path(__file__).parent / "data" / "log_gist_id.txt"


def _load_log_gist_id() -> str | None:
    """Load gist ID from env var or local file."""
    gist_id = os.environ.get("BOOKING_LOG_GIST_ID")
    if gist_id:
        return gist_id
    try:
        return _LOG_GIST_ID_FILE.read_text().strip()
    except FileNotFoundError:
        return None


def _save_log_gist_id(gist_id: str):
    """Persist gist ID to local file for survival across restarts."""
    _LOG_GIST_ID_FILE.parent.mkdir(parents=True, exist_ok=True)
    _LOG_GIST_ID_FILE.write_text(gist_id)


_log_gist_id: str | None = _load_log_gist_id()
_log_gist_lock = asyncio.Lock()


async def _upload_github_gist(log_content: str) -> str | None:
    """Append a log file to the persistent GitHub Gist.

    All logs accumulate in a single gist as separate files, named by
    timestamp + random suffix to avoid collisions. The gist is created
    on first run and the ID is persisted to data/log_gist_id.txt.
    Serialized with an asyncio.Lock to prevent duplicate gist creation.
    """
    global _log_gist_id
    token = await _get_github_token()
    if not token:
        return None

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = os.urandom(3).hex()
    filename = f"log_{timestamp}_{suffix}.txt"
    gh_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "CourtBookingBot/1.0",
    }

    async with _log_gist_lock:
        async with aiohttp.ClientSession() as session:
            if _log_gist_id:
                # Append a new file to the existing gist
                async with session.patch(
                    f"https://api.github.com/gists/{_log_gist_id}",
                    json={"files": {filename: {"content": log_content}}},
                    headers=gh_headers,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data.get("html_url")
                    # If the gist was deleted, fall through to create a new one
                    if resp.status != 404:
                        body = await resp.text()
                        log.warning(f"Gist PATCH failed (status={resp.status}): {body[:200]}")
                        return None
                    _log_gist_id = None

            # Create a new gist (first run or previous gist was deleted)
            async with session.post(
                "https://api.github.com/gists",
                json={
                    "description": "Court booking bot logs",
                    "public": False,
                    "files": {filename: {"content": log_content}},
                },
                headers=gh_headers,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 201:
                    data = await resp.json()
                    _log_gist_id = data["id"]
                    _save_log_gist_id(_log_gist_id)
                    log.info(f"Created new log gist: {data['html_url']} (saved to {_LOG_GIST_ID_FILE})")
                    return data.get("html_url")
                body = await resp.text()
                log.warning(f"Gist POST failed (status={resp.status}): {body[:200]}")
        return None


async def _upload_paste_rs(log_content: str) -> str | None:
    """Upload to paste.rs (raw text body)."""
    async with aiohttp.ClientSession() as session:
        async with session.post(
            "https://paste.rs/",
            data=log_content.encode("utf-8"),
            headers={"Content-Type": "text/plain", "User-Agent": "CourtBookingBot/1.0"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            result = (await resp.text()).strip()
            if resp.status in (200, 201) and result.startswith("http"):
                return result
    return None


async def _upload_dpaste(log_content: str) -> str | None:
    """Upload to dpaste.org (form data)."""
    async with aiohttp.ClientSession() as session:
        async with session.post(
            "https://dpaste.org/api/",
            data={"content": log_content, "syntax": "text", "expiry_days": 7},
            headers={"User-Agent": "CourtBookingBot/1.0"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            result = (await resp.text()).strip()
            if resp.status in (200, 201):
                if result.startswith("http"):
                    return result
                elif result.startswith("/"):
                    return f"https://dpaste.org{result}"
    return None


def _parse_result_json(output: str) -> dict | None:
    """Extract structured result JSON from script output."""
    marker_start = "===RESULT_JSON==="
    marker_end = "===END_RESULT_JSON==="
    start = output.find(marker_start)
    end = output.find(marker_end)
    if start == -1 or end == -1:
        return None
    try:
        return json.loads(output[start + len(marker_start):end])
    except (json.JSONDecodeError, ValueError):
        return None


def _is_too_early(reason: str) -> bool:
    return "is only allowed to reserve up to" in reason.lower()


def _friendly_failure_reason(reason: str) -> str:
    """Convert raw server error text into a user-friendly message."""
    r = reason.lower()
    if "no available courts" in r or "not available for selected time" in r:
        return "Someone else booked the court before the bot could"
    if "restricted to 1 prime time" in r:
        return "Booking succeeded on another court (Prime Time limit reached)"
    if "read timed out" in r or "timed out" in r:
        return "Server was too slow to respond — may have gone through, check manually"
    if _is_too_early(reason):
        return "Request fired too early — server rejected it (booking window not open yet)"
    if "already has a reservation" in r:
        return "You already have a reservation at this time"
    return reason[:120]


def _flag_value(cmd: list[str], flag: str) -> str | None:
    try:
        return cmd[cmd.index(flag) + 1]
    except (ValueError, IndexError):
        return None


def _asked_for(cmd: list[str]) -> tuple[str | None, str | None]:
    """The time and the duration a run asked for, in words. The result JSON carries the court and date only."""
    at, duration = _flag_value(cmd, "--time"), _flag_value(cmd, "--duration")
    hours = float(duration) if duration else 0
    return _format_12h(at) if at else None, f"{hours:g} hour{'' if hours == 1 else 's'}" if duration else None


def send_result_alert(
    task_id: str, task_name: str, summary: str, cmd: list[str], ok: bool, output: str, replaces: str | None = None,
    note: str | None = None,
) -> None:
    """Queue one alert for a finished run: the booker prompt, or booking_ok when none went out, or booking_failed.

    note is a sentence that opens the body of a booking_failed alert."""
    try:
        result = _parse_result_json(output)
        at, length = _asked_for(cmd)
        if ok and ask_booker(result, at.replace(":00", "") if at else None, length, replaces):
            return
        if ok and result and result.get("success"):
            court = str(result.get("court_short", "?")).lstrip("#")
            title = f"Booked court {court}"
            body = f"Court {court}"
            if result.get("date"):
                body += f" on {datetime.strptime(result['date'], '%Y-%m-%d'):%a %m/%d}"
            body += f"{f' at {at}' if at else ''}{f' for {length}' if length else ''}."
        elif ok:
            title, body = f"{task_name} succeeded", f"{summary}."
        elif result:
            title = f"{task_name} failed"
            lines = []
            if result.get("courts_tried"):
                lines.append(f"Courts tried: {', '.join(c.lstrip('#') for c in result['courts_tried'])}.")
            if result.get("timed_out"):
                lines.append(f"{result['timed_out']} request(s) timed out. The booking may have gone through, so check CourtReserve.")
            raw = result.get("failure_reasons", [])
            # The script sends some requests before the window opens on purpose, so their refusal is not the cause
            # when a later request got another answer.
            raw = [r for r in raw if not _is_too_early(r)] or raw
            reasons = list(dict.fromkeys(_friendly_failure_reason(r) for r in raw))
            lines.extend(f"- {r}" for r in reasons[:3])
            body = "\n".join(lines) or f"{summary}."
        else:
            title = f"{task_name} failed"
            body = "\n".join([ln.strip() for ln in output.splitlines() if ln.strip()][-3:]) or "The run printed no output."
        if note and not ok:
            body = f"{note}\n{body}"
        send_alert("booking_ok" if ok else "booking_failed", title, body, alert_id=f"task-{task_id}", replaces=replaces)
    except Exception as e:
        log.error(f"Could not build the result alert for task {task_id}: {e}")


def _finish_task(
    task_id: str,
    task_name: str,
    cmd: list[str],
    returncode: int | None,
    output: str,
    cancelled: bool = False,
    replaces: str | None = None,
    note: str | None = None,
) -> str | None:
    """Record a run's end and send its one result alert. A run already recorded sends none."""
    task = task_registry.get(task_id)
    status = task_registry.finish(task_id, returncode, cancelled)
    if status in ("done", "failed"):
        send_result_alert(task_id, task_name, task["summary"], cmd, status == "done", output, replaces, note)
    elif status == "cancelled" and (_parse_result_json(output) or {}).get("success"):
        # The script booked the court before the cancel reached it, so Nick holds a court and has to hear of it.
        log.warning(f"Task {task_id} was cancelled after it booked a court, so its booking alert goes out")
        send_result_alert(task_id, task_name, task["summary"], cmd, True, output, replaces)
    return status


# Available courts with short names for UI (matching court_booking.py)
COURTS = [
    ("5A", "Pickleball Court 5A (Bubble B)"),
    ("5B", "Pickleball Court 5B (Bubble B)"),
    ("5C", "Pickleball Court 5C (Bubble B)"),
    ("5D", "Pickleball Court 5D (Bubble B)"),
    ("6A", "Pickleball Court 6A (Bubble B)"),
    ("6B", "Pickleball Court 6B (Bubble B)"),
    ("6C", "Pickleball Court 6C (Bubble B)"),
    ("6D", "Pickleball Court 6D (Bubble B)"),
    ("7A", "Pickleball Court #7A (Bubble B)"),
    ("7B", "Pickleball Court #7B (Bubble B)"),
    ("8A", "Pickleball Court #8A (Bubble B)"),
    ("8B", "Pickleball Court #8B (Bubble B)"),
]

# Court sort order for display
COURT_SORT_ORDER = {full: idx for idx, (_, full) in enumerate(COURTS)}


def sort_courts(court_name: str) -> int:
    """Return sort key for a court name (5A first, 8B last)."""
    return COURT_SORT_ORDER.get(court_name, 999)


def _format_12h(time_str: str) -> str:
    """Convert 24h time to 12h format for display."""
    try:
        hour, minute = map(int, time_str.split(":"))
        period = "AM" if hour < 12 else "PM"
        display_hour = hour % 12 or 12
        return f"{display_hour}:{minute:02d} {period}"
    except:
        return time_str


def get_python_path() -> str:
    """Get the path to the Python interpreter."""
    # Use the same Python that's running this script
    return sys.executable


def get_script_dir() -> Path:
    """Get the directory containing the scripts."""
    return Path(__file__).parent


def build_book_command(
    email: str,
    password: str,
    time: str,
    duration: float,
    date: str,
    court: str = "any",
    wait_until: str | None = None,
    private: bool = False,
    no_wait: bool = False,
) -> tuple[list[str], str]:
    """The court_booking.py command that scheduled runs and the HTTP API run, and its court label."""
    cmd = [
        get_python_path(),
        str(get_script_dir() / "court_booking.py"),
        "--time", time,
        "--duration", str(duration),
        "--date", date,
        "--direct",
        "--email", email,
        "--password", password,
    ]

    # Add court preference
    if court and court.lower() != "any":
        if "," in court:
            # A comma-separated priority list, such as 5C,6A,6B.
            cmd.extend(["--courts", court])
        else:
            # A single court, given as a full name or a short name.
            court_full = court
            for short, full in COURTS:
                if court.upper() == short.upper():
                    court_full = full
                    break
            cmd.extend(["--court", court_full])

    # With neither flag, court_booking.py waits until 2 minutes before the booking window opens.
    if wait_until:
        cmd.extend(["--wait-until", wait_until])
    if no_wait:
        cmd.append("--no-wait")
    if private:
        cmd.append("--private")

    # Format court for display
    if court.lower() == "any":
        court_display = "Any (auto-select)"
    elif "," in court:
        court_display = court.upper()
    else:
        court_display = court.replace("Pickleball Court ", "").replace(" (Bubble B)", "")
    return cmd, court_display


# ============== Background Scheduler ==============

DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# Track scheduled asyncio tasks to avoid duplicates
_scheduled_tasks: dict[int, asyncio.Task] = {}

# Track currently running scheduled processes: schedule_id -> (process, task_name)
_running_scheduled: dict[int, tuple[asyncio.subprocess.Process, str]] = {}

# Schedules whose timer has woken and is inside run_scheduled_task. The timer calls it right after reading
# skip_next, and it adds the id before its first await, so cancel can tell a starting run from one not yet due.
# check_schedules also leaves these timers running.
_runs_in_progress: set[int] = set()


# Runs in progress whose schedule was paused, cancelled, or removed, so a failure sets no 9 PM try.
_no_fallback: set[int] = set()

# How long a cancelled run waits for the rest of its script's output.
OUTPUT_GRACE_S = 3

# Schedule operations. The HTTP API calls these on the bot's loop. Each returns the stored schedule, or None
# when the id is not the user's.

def _user_schedule(discord_id: int, schedule_id: int) -> dict | None:
    return next((s for s in get_user_schedules(discord_id) if s["id"] == schedule_id), None)


def create_schedule(
    discord_id: int,
    task_type: str,
    day_of_week: int,
    hour: int,
    minute: int,
    params: dict | None = None,
    run_at: str | None = None,
    one_time: bool = False,
) -> dict:
    """Save a schedule and start its timer now, rather than at the next 5-minute check."""
    schedule_id = save_schedule(
        discord_id=discord_id,
        task_type=task_type,
        day_of_week=day_of_week,
        hour=hour,
        minute=minute,
        params=params,
        run_at=run_at,
        one_time=one_time,
    )
    sched = {
        "id": schedule_id,
        "discord_id": discord_id,
        "task_type": task_type,
        "day_of_week": day_of_week,
        "hour": hour,
        "minute": minute,
        "last_run": None,
        "params": params,
        "run_at": run_at,
        "one_time": one_time,
    }
    if schedule_id not in _scheduled_tasks:
        _scheduled_tasks[schedule_id] = asyncio.create_task(schedule_next_run(sched))
    return sched


async def _drop_fallback(discord_id: int, schedule_id: int) -> None:
    """Stop the 9 PM try that a failed run of this schedule set, or would set when the run in progress fails."""
    if schedule_id in _runs_in_progress:
        _no_fallback.add(schedule_id)
    for s in get_user_schedules(discord_id):
        if (s["params"] or {}).get("fallback_for") == schedule_id:
            log.info(f"Schedule #{schedule_id}: dropping its 9 PM try, schedule #{s['id']}")
            await remove_schedule(discord_id, s["id"])


async def pause_schedule(discord_id: int, schedule_id: int) -> dict | None:
    if not set_schedule_enabled(discord_id, schedule_id, False):
        return None
    await _drop_fallback(discord_id, schedule_id)
    log.info(f"User {discord_id} paused schedule #{schedule_id}")
    return _user_schedule(discord_id, schedule_id)


def resume_schedule(discord_id: int, schedule_id: int) -> dict | None:
    if not set_schedule_enabled(discord_id, schedule_id, True):
        return None
    log.info(f"User {discord_id} resumed schedule #{schedule_id}")
    return _user_schedule(discord_id, schedule_id)


def skip_schedule(discord_id: int, schedule_id: int) -> dict | None:
    if not set_schedule_skip_next(discord_id, schedule_id, True):
        return None
    log.info(f"User {discord_id} set skip_next for schedule #{schedule_id}")
    return _user_schedule(discord_id, schedule_id)


def _run_ended(schedule_id: int) -> bool:
    """The run's script has exited, and run_scheduled_script is still sending its result alert."""
    entry = _running_scheduled.get(schedule_id)
    return entry is not None and entry[0].returncode is not None


async def _stop_scheduled_run(schedule_id: int) -> bool:
    """Stop the schedule's run in flight, if any, and say whether there was one. Callers rule out an ended run,
    because terminate raises ProcessLookupError on a process that has exited."""
    if schedule_id not in _running_scheduled:
        return False
    process, _ = _running_scheduled[schedule_id]
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        log.warning(f"Schedule #{schedule_id}: the run ignored terminate for 5s, killing it")
        process.kill()
        await process.wait()
    # run_scheduled_script drops the entry itself when its process ends, which can land during the wait.
    _running_scheduled.pop(schedule_id, None)
    log.info(f"Cancelled running process for schedule #{schedule_id}")
    return True


def _cancel_pending_timer(schedule_id: int) -> None:
    pending = _scheduled_tasks.pop(schedule_id, None)
    if pending:
        pending.cancel()


async def cancel_schedule(discord_id: int, schedule_id: int) -> dict | None:
    """Skip this week's run: stop it if it is starting or in flight, leave it if it ended or ran today, and otherwise skip the next one."""
    sched = _user_schedule(discord_id, schedule_id)
    if not sched:
        return None
    await _drop_fallback(discord_id, schedule_id)
    today_str = now_eastern().strftime("%Y-%m-%d")
    if _run_ended(schedule_id):
        # This week's run is over. Its timer sends the result, then records the run and waits for next week.
        log.info(f"User {discord_id} cancelled schedule #{schedule_id} after its run ended: nothing to stop")
        return sched
    stopped = await _stop_scheduled_run(schedule_id)
    # A woken timer has read skip_next and may be starting the run before it shows in _running_scheduled.
    # Cancelling the timer is what stops that run.
    starting = schedule_id in _runs_in_progress
    # A paused schedule has no run this week, and a skip_next set now would skip the first run after resume.
    if not stopped and not starting and sched["enabled"] and sched["last_run"] != today_str:
        # The pending timer reads skip_next when it wakes, the same as skip_schedule.
        set_schedule_skip_next(discord_id, schedule_id, True)
        log.info(f"User {discord_id} cancelled schedule #{schedule_id}: its next run is skipped")
        return _user_schedule(discord_id, schedule_id)

    _cancel_pending_timer(schedule_id)
    update_schedule_last_run(schedule_id, today_str)
    # Restart from the stored row, so a one-time schedule keeps its run_at and the timer deletes it.
    sched_data = dict(sched, discord_id=discord_id, last_run=today_str)
    _scheduled_tasks[schedule_id] = asyncio.create_task(schedule_next_run(sched_data))
    log.info(f"User {discord_id} cancelled schedule #{schedule_id}: today's run is {'stopped' if stopped else 'done'}, the next is next week")
    return _user_schedule(discord_id, schedule_id)


async def remove_schedule(discord_id: int, schedule_id: int) -> dict | None:
    """Stop a run in flight, stop the timer, and delete the schedule."""
    sched = _user_schedule(discord_id, schedule_id)
    if not sched:
        return None
    await _drop_fallback(discord_id, schedule_id)
    if _run_ended(schedule_id):
        # Leave the timer to send the ended run's result. It finds the row gone and stops there.
        log.info(f"Schedule #{schedule_id}: its run ended, so its result goes out after the removal")
    else:
        await _stop_scheduled_run(schedule_id)
        _cancel_pending_timer(schedule_id)
    if not delete_schedule(discord_id, schedule_id):
        return None
    log.info(f"User {discord_id} removed schedule #{schedule_id}")
    return sched


async def schedule_next_run(sched: dict):
    """Schedule a task to run at its exact scheduled time."""
    schedule_id = sched["id"]
    is_one_time = sched.get("one_time") or False
    run_at = sched.get("run_at")

    # Calculate seconds until next run (timezone-aware to handle DST correctly)
    now = now_eastern()
    today_str = now.strftime("%Y-%m-%d")

    if is_one_time and run_at:
        try:
            next_run = datetime.fromisoformat(run_at)
            if next_run.tzinfo is None:
                next_run = next_run.replace(tzinfo=LOCAL_TZ)
        except Exception:
            log.error(f"Schedule #{schedule_id}: Invalid run_at format '{run_at}', deleting schedule")
            admin_delete_schedule(schedule_id)
            return
        wait_seconds = (next_run - now).total_seconds()
        if wait_seconds < 0:
            log.info(f"Schedule #{schedule_id} (one-time) is in the past, deleting")
            admin_delete_schedule(schedule_id)
            if (sched.get("params") or {}).get("fallback_for"):
                # An alert promised this try. It does not run late, because a try that a restart cut off may have booked.
                send_alert(
                    "booking_failed",
                    "The 9 PM try has no result",
                    "The try did not start at 8:55 PM, or a restart cut it off. Check CourtReserve for a court.",
                    alert_id=f"missed-fallback-{schedule_id}",
                )
            return
        day_name = next_run.strftime("%A")
        target_hour = next_run.hour
        target_minute = next_run.minute
    else:
        target_day = sched["day_of_week"]
        target_hour = sched["hour"]
        target_minute = sched["minute"]

        # Build target datetime for this week (tz-aware for correct DST handling)
        target_time_today = now.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)

        # Calculate days until target day
        days_ahead = target_day - now.weekday()

        if days_ahead < 0:
            # Target day already passed this week
            days_ahead += 7
        elif days_ahead == 0:
            # Same day - check if time already passed OR already ran today
            if now >= target_time_today or sched.get("last_run") == today_str:
                days_ahead = 7  # Schedule for next week
        # else: days_ahead > 0, target day is later this week (keep as-is)

        next_run = target_time_today + timedelta(days=days_ahead)
        wait_seconds = (next_run - now).total_seconds()

        # Safety: ensure we're not waiting negative time
        if wait_seconds < 0:
            days_ahead += 7
            next_run += timedelta(days=7)
            wait_seconds = (next_run - now).total_seconds()

        day_name = DAY_NAMES[target_day]

    # The run's outcome alert names this same id, to take the reminder's place on the phone.
    reminder_id = f"reminder-{schedule_id}-{next_run:%Y%m%d}"
    log.info(f"Schedule #{schedule_id}: Next run at {next_run.strftime('%Y-%m-%d %H:%M:%S')} ({wait_seconds:.0f}s from now)")

    # Send reminder 1 hour before (if more than 1 hour away)
    reminder_seconds = wait_seconds - 3600  # 1 hour = 3600 seconds
    if reminder_seconds > 60:  # Only if more than 1 minute until reminder
        await asyncio.sleep(reminder_seconds)

        # Pause, skip, and removal leave this timer asleep, so read the row again before reminding.
        current = next((s for s in get_all_schedules() if s["id"] == schedule_id), None)
        if not current or current.get("skip_next"):
            log.info(f"Schedule #{schedule_id}: no reminder, since the run is paused, skipped, or removed")
        else:
            reminder_body = f"It runs {day_name} at {_format_12h(f'{target_hour}:{target_minute:02d}')}."
            if sched["task_type"] == "book":
                reminder_body += f" It books a court for {_format_12h((sched.get('params') or {}).get('booking_time', '?'))}."
            send_alert(
                "info",
                f"Scheduled {sched['task_type']} #{schedule_id} runs in 1 hour",
                reminder_body,
                alert_id=reminder_id,
            )

        # Wait the remaining hour
        await asyncio.sleep(3600)
    else:
        # Less than 1 hour away, just wait
        await asyncio.sleep(wait_seconds)

    # Double-check we haven't already run today (in case of restart)
    today_str = now_eastern().strftime("%Y-%m-%d")
    schedules = get_all_schedules()
    current_sched = next((s for s in schedules if s["id"] == schedule_id), None)

    if not current_sched:
        log.info(f"Schedule #{schedule_id} was deleted, skipping")
        return

    if current_sched["last_run"] == today_str:
        log.info(f"Schedule #{schedule_id} already ran today, skipping")
    elif current_sched.get("skip_next"):
        log.info(f"Schedule #{schedule_id} marked to skip, skipping this run")
        clear_schedule_skip(schedule_id)
        send_alert(
            "info",
            f"Skipped scheduled task #{schedule_id}",
            "This run was skipped as requested. "
            + ("This was a one-time schedule, and the bot deletes it now." if current_sched.get("one_time") else "The schedule resumes next week."),
            alert_id=f"skip-{schedule_id}-{today_str}",
        )
        update_schedule_last_run(schedule_id, today_str)
        if current_sched.get("one_time"):
            admin_delete_schedule(schedule_id)
            if schedule_id in _scheduled_tasks:
                del _scheduled_tasks[schedule_id]
            return
    else:
        log.info(f"⏰ Running scheduled task #{schedule_id} (precise trigger)")
        try:
            # A restart can fall between the reminder and the run, so ask the outbox, not this timer's memory.
            replaces = reminder_id if is_known(reminder_id) else None
            log.info(f"Schedule #{schedule_id}: its outcome alert replaces {replaces or 'nothing, since no reminder went out'}")
            await run_scheduled_task(current_sched, replaces)
            update_schedule_last_run(schedule_id, today_str)
            log.info(f"Schedule #{schedule_id} completed successfully")
        except Exception as e:
            log.error(f"Schedule #{schedule_id} failed: {e}")

    # Remove from tracking
    if schedule_id in _scheduled_tasks:
        del _scheduled_tasks[schedule_id]

    # One-time schedules: delete after run/skip
    if current_sched and current_sched.get("one_time"):
        log.info(f"Schedule #{schedule_id} is one-time; deleting after completion/skip")
        admin_delete_schedule(schedule_id)
        return

    # Reschedule (reload to get updated last_run)
    schedules = get_all_schedules()
    updated_sched = next((s for s in schedules if s["id"] == schedule_id), None)
    if updated_sched:
        task = asyncio.create_task(schedule_next_run(updated_sched))
        _scheduled_tasks[schedule_id] = task


@every(minutes=5)
async def check_schedules():
    """Start a timer for each schedule that has none, and stop the timers of removed ones."""
    schedules = get_all_schedules()
    current_ids = {s["id"] for s in schedules}

    for sched_id, timer in list(_scheduled_tasks.items()):
        # A run in progress finishes even when its row is paused or deleted: cancel and delete stop a live run
        # themselves, and the timer finds no row once the run ends, so it stops without rescheduling.
        if sched_id in _runs_in_progress:
            if sched_id not in current_ids:
                log.info(f"Schedule #{sched_id} is paused or removed during its run, so the run finishes first")
            continue
        if sched_id not in current_ids:
            log.info(f"Schedule #{sched_id} removed, cancelling task")
            timer.cancel()
            del _scheduled_tasks[sched_id]
        elif timer.done():
            # A timer that raised never set its next run, so without a new one the schedule would stop for good.
            error = None if timer.cancelled() else timer.exception()
            log.error(f"Schedule #{sched_id}: its timer ended early, starting a new one", exc_info=error)
            del _scheduled_tasks[sched_id]

    # Add tasks for new schedules
    for sched in schedules:
        if sched["id"] not in _scheduled_tasks:
            task = asyncio.create_task(schedule_next_run(sched))
            _scheduled_tasks[sched["id"]] = task


async def run_scheduled_task(sched: dict, replaces: str | None = None):
    """Run a scheduled task. replaces is the id of the reminder this run sent, if it sent one."""
    _runs_in_progress.add(sched["id"])
    try:
        await _run_scheduled_task(sched, replaces)
    finally:
        _runs_in_progress.discard(sched["id"])
        _no_fallback.discard(sched["id"])


def read_login(discord_id: int) -> tuple[str, str] | None:
    """The saved CourtReserve login, or None when none is saved or ENCRYPTION_KEY does not open it."""
    try:
        return get_user_credentials(discord_id)
    except Exception as e:
        # The exception type alone, because a decrypt error can carry the value it failed on.
        log.error(f"Could not read the saved CourtReserve login: {type(e).__name__}. Run saved_login.py check on the bot Mac.")
        return None


async def notify_bot_failure(title: str, message: str, alert_id: str, replaces: str | None = None) -> None:
    """Tell Nick about a failure that no court_booking.py run reports: the webhook, then the board."""
    await asyncio.to_thread(send_discord_notification, message, title=title, success=False)
    send_alert("booking_failed", title, message, alert_id=alert_id, replaces=replaces)


# The courts close at 11 PM, which caps a 9 PM booking at two hours.
FALLBACK_FROM, FALLBACK_TIME, FALLBACK_MAX_HOURS = "20:00", "21:00", 2.0


def _plan_fallback(sched: dict, task_id: str, returncode: int | None, output: str) -> str | None:
    """Save a 9 PM try when a failed 8 PM run surely booked nothing. Returns a sentence for the failure alert.

    The try is a stored one-time schedule, so it survives a restart and the Courts panel lists it."""
    params = sched.get("params") or {}
    # court_booking.py exits with 1 on every failed booking. Other codes mean a cancel or a bad command.
    if returncode != 1 or params.get("booking_time") != FALLBACK_FROM:
        return None
    if sched["id"] in _no_fallback or (task_registry.get(task_id) or {}).get("status") == "cancelled":
        return None
    result = _parse_result_json(output)
    if result is None:
        may_hold_court = "===REQUESTS_START===" in output
    elif result.get("success"):
        return None
    else:
        may_hold_court = bool(result.get("timed_out") or result.get("unclear"))
    if may_hold_court:
        log.warning(f"Schedule #{sched['id']}: no 9 PM try, because this run may have booked a court")
        return "There is no 9 PM try, because this run may have booked a court. Check CourtReserve."
    reasons = " ".join((result or {}).get("failure_reasons", [])).lower()
    if "already has a reservation" in reasons or "restricted to 1 prime time" in reasons:
        log.info(f"Schedule #{sched['id']}: no 9 PM try, because CourtReserve says the member has a reservation")
        return None

    now = now_eastern()
    run_at = sched_map.once_run_at(now.date() + timedelta(days=MAX_DAYS_AHEAD), 21, 0)
    if as_eastern(run_at) <= now:
        log.warning(f"Schedule #{sched['id']}: no 9 PM try, because the run ended after {run_at:%H:%M}")
        return None
    for other in get_user_schedules(sched["discord_id"]):
        if (other["params"] or {}).get("booking_time") != FALLBACK_TIME or other["skip_next"]:
            continue
        due = sched_map.next_run(other, now)
        if due and due.date() == now.date():
            log.info(f"Schedule #{sched['id']}: no 9 PM try, because schedule #{other['id']} books 9 PM tonight")
            return "Another schedule already tries for 9 PM tonight."

    hours = min(float(params.get("duration", FALLBACK_MAX_HOURS)), FALLBACK_MAX_HOURS)
    fallback = create_schedule(
        sched["discord_id"],
        "book",
        run_at.weekday(),
        run_at.hour,
        run_at.minute,
        params={**params, "booking_time": FALLBACK_TIME, "duration": hours, "fallback_for": sched["id"]},
        run_at=run_at.isoformat(),
        one_time=True,
    )
    log.info(f"Schedule #{sched['id']}: saved a 9 PM try as schedule #{fallback['id']}, which runs at {run_at}")
    return f"The bot tries again at 9 PM tonight, for {hours:g} hour{'' if hours == 1 else 's'} from 9 PM."


async def _run_scheduled_task(sched: dict, replaces: str | None):
    schedule_id = sched["id"]
    params = sched.get("params") or {}

    credentials = read_login(sched["discord_id"])
    if not credentials:
        log.warning(f"Schedule #{schedule_id}: no readable CourtReserve login, so it did not run")
        await notify_bot_failure(
            f"Schedule #{schedule_id} did not run",
            "The bot could not read the saved CourtReserve login. Run saved_login.py check on the bot Mac.",
            f"no-login-{schedule_id}-{now_eastern():%Y%m%d}",
            replaces,
        )
        return

    email, password = credentials
    if sched["task_type"] == "book":
        # The latest open date, at once: the scheduler already waited for the run time.
        # A stored "5C,6A" runs with --courts, and one court with --court.
        cmd, _ = build_book_command(
            email,
            password,
            params.get("booking_time", "21:00"),
            params.get("duration", 2.0),
            "latest",
            params.get("court", "any"),
            # Schedules saved before the private option have no "private" key.
            private=bool(params.get("private")),
            no_wait=True,
        )
        task_name = "Court Booking (9 PM try)" if params.get("fallback_for") else "Court Booking (Scheduled)"
        await run_scheduled_script(cmd, task_name, schedule_id, replaces, sched)


async def _output_so_far(process, collecting: asyncio.Task | None) -> str:
    """What a stopped script printed before it ended, or nothing when it still runs or its output cannot be read."""
    if collecting is None or process.returncode is None:
        return ""
    try:
        # A browser the script started can hold the pipe open after the script ends, so this wait has a limit.
        out, _ = await asyncio.wait_for(collecting, timeout=OUTPUT_GRACE_S)
        return out.decode(errors="replace") if out else ""
    except Exception as e:
        log.warning(f"Could not read the output of a stopped script: {e!r}")
        return ""


async def run_scheduled_script(
    cmd: list[str], task_name: str, schedule_id: int, replaces: str | None = None, sched: dict | None = None
):
    """Run a schedule's script to its end, then record the result, alert the booker, and upload the log.

    With sched, a failed 8 PM booking also sets a 9 PM try."""
    task_id = f"sched-{schedule_id}-{now_eastern():%Y%m%d-%H%M}"
    process = collecting = None
    try:
        env = os.environ.copy()
        env["HEADLESS"] = "true"
        env["ENABLE_TRACING"] = "true"

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=get_script_dir(),
            env=env,
        )

        # Track this running process so it can be cancelled
        _running_scheduled[schedule_id] = (process, task_name)
        task_registry.register(task_id, "book", task_name, process, schedule_id=schedule_id)

        # Shielded, because a cancel of this task would throw away a booking result the script already printed.
        collecting = asyncio.create_task(process.communicate())
        out, _ = await asyncio.shield(collecting)
        output = out.decode(errors="replace") if out else ""
        note = None
        if sched:
            try:
                note = _plan_fallback(sched, task_id, process.returncode, output)
            except Exception as e:
                # The result alert still has to go out.
                log.error(f"Schedule #{schedule_id}: could not set a 9 PM try: {e}")
        _finish_task(task_id, task_name, cmd, process.returncode, output, replaces=replaces, note=note)
        # The upload logs its link, which is where to find a past run's full output.
        await upload_log_to_paste(output)

    except asyncio.CancelledError:
        # A schedule cancel or delete stops the process, then cancels this task while it waits.
        # Record the end here, or GET /tasks lists the run as running until the bot restarts.
        output = await _output_so_far(process, collecting)
        _finish_task(task_id, task_name, cmd, None, output, cancelled=True, replaces=replaces)
        raise
    except Exception as e:
        log.error(f"Error running scheduled script: {e}")
        status = _finish_task(task_id, task_name, cmd, None, f"Bot error: {e}", replaces=replaces)
        if status == "failed":
            await asyncio.to_thread(send_discord_notification, f"Bot error: {e}", title=f"{task_name} failed", success=False)
        elif task_registry.get(task_id) is None:
            # The script never started, so it has no task to send a result alert for.
            await notify_bot_failure(f"{task_name} failed", f"Bot error: {e}", f"error-{task_id}", replaces)
    finally:
        # Remove from running scheduled tasks tracking
        _running_scheduled.pop(schedule_id, None)


# Strong references, so a running API task's collector is not garbage collected.
_api_runs: set[asyncio.Task] = set()


async def start_api_task(cmd: list[str], task_name: str, summary: str) -> str:
    """Start a booking run for the HTTP API and return its task id without waiting for it."""
    env = os.environ.copy()
    env["HEADLESS"] = "true"
    env["ENABLE_TRACING"] = "true"
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=get_script_dir(),
        env=env,
    )
    task_id = str(uuid.uuid4())[:8]
    task_registry.register(task_id, "book", summary, process)
    log.info(f"[API] {task_name} task {task_id} started: {masked(cmd)}")
    run = asyncio.create_task(_collect_api_task(task_id, process, cmd, task_name))
    _api_runs.add(run)
    run.add_done_callback(_api_runs.discard)
    return task_id


async def _collect_api_task(task_id: str, process, cmd: list[str], task_name: str) -> None:
    try:
        out, _ = await process.communicate()
        output = out.decode(errors="replace") if out else ""
        status = _finish_task(task_id, task_name, cmd, process.returncode, output)
        log.info(f"[API] {task_name} task {task_id} ended {status} with exit code {process.returncode}")
    except Exception as e:
        log.error(f"[API] {task_name} task {task_id} failed in the bot: {e}")
        _finish_task(task_id, task_name, cmd, None, f"Bot error: {e}")


def make_api_backend(loop: asyncio.AbstractEventLoop, discord_id: int) -> BotBackend:
    """The HTTP API's backend, wired to this module's live objects."""
    return BotBackend(
        loop,
        discord_id,
        get_credentials=read_login,
        build_book_command=build_book_command,
        start_task=start_api_task,
        courts=COURTS,
        sort_key=sort_courts,
        validate_time=_validate_time,
        schedules=ScheduleOps(
            list_rows=get_user_schedules,
            create=create_schedule,
            pause=pause_schedule,
            resume=resume_schedule,
            skip=skip_schedule,
            cancel=cancel_schedule,
            remove=remove_schedule,
            # A membership test, so the HTTP thread never iterates the dict while the loop changes it.
            is_running=lambda schedule_id: schedule_id in _running_scheduled,
        ),
    )


def _validate_time(time_str: str) -> bool:
    """Validate time string format."""
    try:
        parts = time_str.split(":")
        if len(parts) != 2:
            return False
        hour, minute = int(parts[0]), int(parts[1])
        return 0 <= hour <= 23 and 0 <= minute <= 59
    except ValueError:
        return False


async def check_saved_logins() -> None:
    """Warn at startup when a login that bookings need cannot be read, rather than at the next booking."""
    needed = {s["discord_id"] for s in get_all_schedules()}
    api_user, _ = resolve_discord_id(dict(os.environ), ADMIN_USER_IDS)
    if api_user is not None:
        needed.add(api_user)
    unreadable = [uid for uid in needed if not read_login(uid)]
    if not unreadable:
        log.info(f"All {len(needed)} CourtReserve login(s) that bookings use can be read")
        return
    await notify_bot_failure(
        "Bookings will fail",
        f"The bot cannot read {len(unreadable)} of the {len(needed)} saved CourtReserve login(s) that bookings use. "
        "Run saved_login.py check on the bot Mac.",
        f"unreadable-login-{now_eastern():%Y%m%d}",
    )


# Kept here, so the server is not garbage collected while the bot runs.
_api_server = None


async def start_bot() -> None:
    """Start the scheduler, the group and roster loops, and the HTTP API on the running loop."""
    global _api_server
    check_schedules.start()
    log.info("Background scheduler started")
    start_poll_dispatcher()

    loop = asyncio.get_running_loop()
    try:
        _api_server = await asyncio.to_thread(
            start_api_from_env, dict(os.environ), ADMIN_USER_IDS, lambda uid: make_api_backend(loop, uid),
        )
    except Exception as e:
        # Scheduled bookings do not need the API.
        log.error(f"HTTP API not started: {e}")
    try:
        await check_saved_logins()
    except Exception as e:
        log.error(f"Could not check the saved logins: {e}")


async def run_bot() -> None:
    await start_bot()
    # The loops and the API do the work from here. This keeps their event loop open.
    await asyncio.Event().wait()


def main():
    """Main entry point."""
    log.info("Starting the court bot...")
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        log.info("Stopped")


if __name__ == "__main__":
    main()
