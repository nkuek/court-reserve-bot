"""Schedules in the API's play terms, mapped to and from the stored rows, which are in run terms.

A stored row says when the bot starts a run: day_of_week (0 is Monday), hour, and minute. The API says when
the game is played. A book run books the date MAX_DAYS_AHEAD days after the run date, and starts
RUN_LEAD before the slot. An open play run registers for the play day its OPENPLAY_BOOKS entry names.
"""

from dataclasses import dataclass
from datetime import date as date_cls, datetime, time as time_cls, timedelta
from typing import Awaitable, Callable

from constants import MAX_DAYS_AHEAD, as_eastern

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
RUN_LEAD = timedelta(minutes=5)


@dataclass
class ScheduleOps:
    """The bot's schedule operations, passed in because bot.py runs as __main__.

    create, pause, resume, and skip are plain functions, and cancel and remove are coroutines. These run on
    the bot's loop. Each but create returns the schedule, or None when the id is not the given user's.
    list_rows and is_running only read, so they run on the HTTP thread.
    """

    list_rows: Callable[[int], list[dict]]
    create: Callable[..., dict]
    pause: Callable[[int, int], dict | None]
    resume: Callable[[int, int], dict | None]
    skip: Callable[[int, int], dict | None]
    cancel: Callable[[int, int], Awaitable[dict | None]]
    remove: Callable[[int, int], Awaitable[dict | None]]
    is_running: Callable[[int], bool]
    # Open play run weekday -> the weekday it registers for.
    openplay_books: dict[int, int]


def run_clock(hour: int, minute: int) -> tuple[int, int]:
    """The run's hour and minute for a slot at hour:minute. ValueError when the run would fall on the day before."""
    start = hour * 60 + minute - RUN_LEAD.seconds // 60
    if start < 0:
        raise ValueError(f"a slot before 00:{RUN_LEAD.seconds // 60:02d} would run on the day before")
    return start // 60, start % 60


def book_run_day(play_day: int) -> int:
    return (play_day - MAX_DAYS_AHEAD) % 7


def book_play_day(run_day: int) -> int:
    return (run_day + MAX_DAYS_AHEAD) % 7


def once_run_at(play_date: date_cls, hour: int, minute: int) -> datetime:
    """The naive Eastern run moment of a one-time booking, stored as /schedule once stores run_at."""
    run_hour, run_minute = run_clock(hour, minute)
    return datetime.combine(play_date - timedelta(days=MAX_DAYS_AHEAD), time_cls(run_hour, run_minute))


def courts_from_param(court: str | None, courts: list[tuple[str, str]]) -> list[str]:
    """Short names from a stored court param: "any", one full name, or text a user typed, such as "5C,6A"."""
    if not court or court.strip().lower() == "any":
        return []
    lookup = {}
    for short, full in courts:
        lookup[short.upper()] = short
        lookup[full.upper()] = short
    # Discord's /schedule book stores the court as typed, and people type "#7A" as the club writes it.
    pieces = [p.strip() for p in court.split(",")]
    return [lookup.get(p.lstrip("#").strip().upper(), p) for p in pieces if p]


def court_param(names: list[str], courts: list[tuple[str, str]]) -> str:
    """The stored court param for a list of short names: "any", one court's full name, or a comma list."""
    if not names:
        return "any"
    if len(names) == 1:
        return dict(courts)[names[0]]
    return ",".join(names)


def next_run(row: dict, now: datetime) -> datetime | None:
    """When the schedule's timer fires next, by the rule schedule_next_run applies. None while paused."""
    if not row.get("enabled", True):
        return None
    if row.get("one_time"):
        # Both writers store run_at as naive Eastern wall-clock time.
        return as_eastern(datetime.fromisoformat(row["run_at"]))
    target = now.replace(hour=row["hour"], minute=row["minute"], second=0, microsecond=0)
    days_ahead = row["day_of_week"] - now.weekday()
    if days_ahead < 0:
        days_ahead += 7
    elif days_ahead == 0 and (now >= target or row.get("last_run") == now.strftime("%Y-%m-%d")):
        days_ahead = 7
    return target + timedelta(days=days_ahead)


def _hhmm(text: str) -> str:
    # /schedule book accepts "9:00", which the contract writes "09:00".
    hour, minute = text.split(":")
    return f"{int(hour):02d}:{int(minute):02d}"


def to_api(row: dict, now: datetime, running: bool, courts: list[tuple[str, str]], openplay_books: dict[int, int]) -> dict:
    """The contract's schedule shape for a stored row."""
    nxt = next_run(row, now)
    out = {
        "id": row["id"],
        "paused": not row.get("enabled", True),
        "next_run": nxt.isoformat() if nxt else None,
        "run_day": WEEKDAYS[row["day_of_week"]],
        "run_time": f"{row['hour']:02d}:{row['minute']:02d}",
        "skip_next": bool(row.get("skip_next")),
        "running": running,
    }
    if row.get("task_type") == "openplay":
        # /schedule openplay offers only the table's run days.
        play = openplay_books[row["day_of_week"]]
        books_for = (nxt.date() + timedelta(days=(play - nxt.weekday()) % 7)).isoformat() if nxt else None
        out.update(kind="openplay", day=WEEKDAYS[play], time=out["run_time"], books_for=books_for)
        return out
    params = row.get("params") or {}
    out.update(
        time=_hhmm(params.get("booking_time", "21:00")),
        duration=float(params.get("duration", 2.0)),
        courts=courts_from_param(params.get("court", "any"), courts),
        # Schedules saved before the private option have no "private" key.
        private=bool(params.get("private")),
    )
    if row.get("one_time"):
        play_date = (datetime.fromisoformat(row["run_at"]).date() + timedelta(days=MAX_DAYS_AHEAD)).isoformat()
        out.update(kind="once", date=play_date, books_for=play_date)
    else:
        books_for = (nxt.date() + timedelta(days=MAX_DAYS_AHEAD)).isoformat() if nxt else None
        out.update(kind="book", day=WEEKDAYS[book_play_day(row["day_of_week"])], books_for=books_for)
    return out
