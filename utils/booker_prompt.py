"""Asks the booker after each booking whether they're playing. Clawd Office shows the question and sends back the answer."""

import logging

from utils import signup_app
from utils.alerts import is_known, send_alert
from utils.prompt_store import record_prompt, when

log = logging.getLogger(__name__)


def ask_booker(result: dict | None, at: str | None = None, length: str | None = None, replaces: str | None = None) -> bool:
    """Records the prompt and sends the one alert that says the court is booked and asks the question.

    at and length are the booked time and duration in words. Returns False when no such alert went out,
    and the caller then owes the booker a plain booking alert."""
    if not signup_app.is_configured() or not result or not result.get("success") or not result.get("date"):
        return False
    # A private booking never reached the app, so there is no sign-up to keep or hand off.
    if result.get("private"):
        return False
    # Bubble B courts carry a "#" ("#7A"), which the app's court names leave out.
    day, court = result["date"], str(result.get("court_short") or "").lstrip("#")
    if not court:
        return False
    try:
        pid = record_prompt(day, court)["id"]
        # A court booked again after a cancel keeps its prompt id, and send_alert skips an id it has seen.
        if is_known(f"prompt-{pid}"):
            log.info(f"The board already has the prompt alert for {pid}, so this booking gets a plain alert")
            return False
        sent = send_alert(
            "prompt",
            f"Booked {court}, {when(day)}{f' at {at}' if at else ''}. Are you playing?",
            f"Court {court}{f' for {length}' if length else ''}. You're on the sign-up list. Tap \"I can't play\" to hand it to someone, cancel it, or keep it.",
            alert_id=f"prompt-{pid}",
            prompt_id=pid,
            actions=[{"id": "playing", "label": "I'm playing"}, {"id": "cant_play", "label": "I can't play"}],
            replaces=replaces,
        )
        return sent is not None
    except Exception as e:
        log.error(f"Could not record or alert the booker prompt for {day} court {court}: {e}")
        return False
