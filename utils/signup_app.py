"""Adds booked courts to the pickleball sign-up app and fetches its WhatsApp post."""

import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timedelta


def is_configured() -> bool:
    return all(os.environ.get(k) for k in ("SIGNUP_APP_URL", "SIGNUP_BOT_TOKEN", "SIGNUP_BOOKER_NAME"))


def _request(method: str, path: str, body: dict | None = None) -> dict:
    url = os.environ["SIGNUP_APP_URL"].rstrip("/") + "/api" + path
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {os.environ['SIGNUP_BOT_TOKEN']}",
            "Content-Type": "application/json",
            # Cloudflare turns away requests that carry urllib's default user agent.
            "User-Agent": "court-reserve-bot",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def add_court(start: datetime, duration_hours: float, court_short: str) -> None:
    """List a booked court in the app. The booker is signed up and placed on that court."""
    end = start + timedelta(hours=duration_hours)
    _request("POST", "/bot/courts", {
        "date": f"{start:%Y-%m-%d}",
        "court": court_short,
        "name": os.environ["SIGNUP_BOOKER_NAME"],
        "play": True,
        "start": f"{start:%H:%M}",
        "end": f"{end:%H:%M}",
    })


def signup_post(date: str) -> str:
    """The day's sign-up post as it reads right now, link and passcode included."""
    return _request("GET", "/bot/post?" + urllib.parse.urlencode({"date": date}))["text"]


def push_members(members: list[dict]) -> int:
    """Share the WhatsApp group's members, so the organizer can link names to them."""
    return _request("POST", "/bot/members", {"members": members})["count"]


def outbox() -> dict:
    """Final lineups, waitlist move-ups, and short-court offers that are ready to post."""
    return _request("GET", "/bot/outbox")


def mark_lineup_posted(session_id: str) -> None:
    _request("POST", f"/bot/lineups/{session_id}/posted", {})


def mark_notice_sent(notice_id: int) -> None:
    _request("POST", f"/bot/notices/{notice_id}/sent", {})


def rosters() -> list[dict]:
    """Each upcoming session's placed players per court, for sessions whose lineup is posted."""
    return _request("GET", "/bot/rosters")["sessions"]


def report_sync(date: str, court: str, status: str, problems: list[dict], error: str = "") -> None:
    """Tells the app who missed a court's CourtReserve reservation, by their name in the app."""
    _request("POST", "/bot/rosters/result", {"date": date, "court": court, "status": status, "problems": problems, "error": error})


def cancellations() -> list[dict]:
    """Courts the app dropped for too few players that still need cancelling."""
    return _request("GET", "/bot/cancellations")["cancellations"]


def mark_cancelled(cancellation_id: int) -> None:
    _request("POST", f"/bot/cancellations/{cancellation_id}/done", {})


def set_booker_playing(date: str, playing: bool, court: str = "") -> None:
    """Signs the booker up for the session holding their court that day, or takes them off it."""
    _request("POST", "/bot/booker", {"date": date, "court": court, "name": os.environ["SIGNUP_BOOKER_NAME"], "playing": playing})


def players(date: str, court: str = "") -> list[dict]:
    """Everyone signed up for the session holding that court as {name, crName}, waitlist last.

    The court picks the session when the date has several.
    """
    return _request("GET", "/bot/players?" + urllib.parse.urlencode({"date": date, "court": court}))["players"]


def hand_off_court(date: str, court: str, name: str, start: str = "") -> None:
    """Records a new booker for a court whose reservation moved to their account.

    The start time picks the session when the court is booked for two that day.
    """
    _request("POST", "/bot/courts/handoff", {"date": date, "start": start, "court": court, "name": name})


def mark_offer_posted(date: str, start: str) -> None:
    """Opens the session's short courts to takeover, as the group saw them in the offer post."""
    _request("POST", "/bot/offers/posted", {"date": date, "start": start})


def take_over_court(date: str, start: str, court: str, name: str, wa_id: str) -> dict:
    """Gives an offered court to the member who claimed it. The first claim wins.

    Raises HTTPError 409 when someone took it first or the offer closed, and 404 when the court is gone.
    The app matches the name to a person by app name or CourtReserve name. It ignores the WhatsApp ID
    until it can look up a linked person by it.
    """
    return _request("POST", "/bot/courts/takeover", {"date": date, "start": start, "court": court, "name": name, "wa": wa_id})


def booked_courts(start: str = "", end: str = "") -> list[dict]:
    """Every booked court from start through end (YYYY-MM-DD), ordered by date, start, and court.

    Each row is {date, start, end, court, bookedBy, takenBy, offered, players, waitlist}. The app defaults a blank
    start to today and a blank end to 30 days later, and answers 400 for a bad date or a range over 60 days.
    """
    query = {k: v for k, v in (("from", start), ("to", end)) if v}
    return _request("GET", "/bot/courts" + ("?" + urllib.parse.urlencode(query) if query else ""))["courts"]


def remove_court(date: str, court: str) -> None:
    """Takes a court the booker cancelled off that day's session."""
    _request("POST", "/bot/courts/remove", {"date": date, "court": court})
