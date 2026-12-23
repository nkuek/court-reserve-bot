"""Asks the booker after each booking whether they're playing. Clawd Office shows the question and sends back the answer."""

import logging

from utils import signup_app
from utils.alerts import send_alert
from utils.prompt_store import record_prompt, when

log = logging.getLogger(__name__)


async def ask_booker(result: dict | None) -> None:
    """Records the prompt and alerts Clawd Office after a booking that listed the court in the app."""
    if not signup_app.is_configured() or not result or not result.get("success") or not result.get("date"):
        return
    # A private booking never reached the app, so there is no sign-up to keep or hand off.
    if result.get("private"):
        return
    # Bubble B courts carry a "#" ("#7A"), which the app's court names leave out.
    day, court = result["date"], result.get("court_short", "").lstrip("#")
    if not court:
        return
    try:
        pid = record_prompt(day, court)["id"]
        send_alert(
            "prompt",
            f"Are you playing {when(day)}?",
            f"You booked court {court} and you're on the sign-up list. Tap \"I can't play\" to hand it to someone, cancel it, or keep it.",
            alert_id=f"prompt-{pid}",
            prompt_id=pid,
            actions=[{"id": "playing", "label": "I'm playing"}, {"id": "cant_play", "label": "I can't play"}],
        )
    except Exception as e:
        log.error(f"Could not record or alert the booker prompt for {day} court {court}: {e}")
