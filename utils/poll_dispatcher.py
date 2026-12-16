"""Background loops for the WhatsApp group.

One sends queued posts once their send time passes. One relays the sign-up app's final lineups,
waitlist move-ups, and short-court offers. One shares the group's members with the app for tagging.
The roster loop in utils/roster_loop.py copies posted lineups onto the bot's CourtReserve
reservations. The claim loop in utils/court_offers.py hands offered courts to the members who reply.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from discord.ext import tasks

from utils.alerts import send_alert, start as start_alert_sender
from utils.discord import send_discord_notification
from utils.poll_queue import due_polls, mark_attempt, mark_failed, mark_sent
from utils import signup_app
from utils.court_offers import post_offer, watch_offer_claims
from utils.roster_loop import sync_rosters
from utils.signup_app import signup_post
from utils.whatsapp import POLL_OPTIONS, group_members, is_configured, member_label, send_message, send_poll

log = logging.getLogger(__name__)

# A post still unsent this long after its send time is abandoned.
GIVE_UP_AFTER = timedelta(hours=24)
# Sign-up posts go out about five days ahead, so a 7-day pin lasts past sign-up close.
SIGNUP_PIN_SECONDS = 7 * 24 * 3600
# One-time skip. Final lineups for these dates stay unposted in the app, and the day passing drops them.
SKIPPED_LINEUP_DATES = {"2026-11-06"}


@tasks.loop(minutes=1)
async def dispatch_due_polls():
    now = datetime.now(timezone.utc)
    for poll in due_polls(now):
        question = poll["question"]
        if now - poll["send_at"] > GIVE_UP_AFTER:
            mark_failed(poll["id"], now)
            log.error(f"Giving up on WhatsApp {poll['kind']} \"{question}\" after {poll['attempts']} attempts")
            msg = f"**Post:** {question}\nCould not send it for a day. Post it by hand."
            send_discord_notification(msg, title="WhatsApp Post Not Sent", success=False)
            send_alert("info", "WhatsApp Post Not Sent", msg.replace("**", ""), alert_id=f"whatsapp-unsent-{poll['id']}")
            continue
        try:
            if poll["kind"] == "signup":
                text = await asyncio.to_thread(signup_post, poll["session_date"])
                message_id = await asyncio.to_thread(send_message, text, poll["target"], None, SIGNUP_PIN_SECONDS)
            else:
                message_id = await asyncio.to_thread(send_poll, question, POLL_OPTIONS, poll["target"])
            mark_sent(poll["id"], now)
            log.info(f"Sent WhatsApp {poll['kind']} \"{question}\" ({message_id})")
        except Exception as e:
            mark_attempt(poll["id"], str(e))
            # First failure is worth a line. Later ones repeat every minute until it sends.
            if poll["attempts"] == 0:
                log.warning(f"WhatsApp {poll['kind']} \"{question}\" not sent yet: {e}")


# Posts this process already sent. If telling the app fails, the next run retries only the
# telling, so a flaky app can never make the bot repost to the group every minute.
_sent: set[tuple[str, str]] = set()
_skipped_lineups: set[str] = set()
_outbox_failing = False


async def _post_once(key: tuple[str, str], text: str, mentions: list[str], mark) -> None:
    if key not in _sent:
        await asyncio.to_thread(send_message, text, None, mentions)
        _sent.add(key)
        log.info(f"Posted {key[0]} {key[1]} to the WhatsApp group with {len(mentions)} tags")
    await asyncio.to_thread(mark)


@tasks.loop(minutes=1)
async def relay_app_outbox():
    global _outbox_failing
    try:
        box = await asyncio.to_thread(signup_app.outbox)
        for item in box["lineups"]:
            sid = item["sessionId"]
            if item.get("date") in SKIPPED_LINEUP_DATES:
                if sid not in _skipped_lineups:
                    _skipped_lineups.add(sid)
                    log.info(f"Skipped the group lineup for {item['date']} (session {sid})")
                continue
            await _post_once(("lineup", sid), item["text"], item["mentions"], lambda: signup_app.mark_lineup_posted(sid))
        for item in box["notices"]:
            nid = item["id"]
            await _post_once(("notice", str(nid)), item["text"], item["mentions"], lambda: signup_app.mark_notice_sent(nid))
        # The app lists no offers before its takeover routes ship.
        for item in box.get("offers", []):
            await post_offer(item)
        _outbox_failing = False
    except Exception as e:
        # This repeats every minute while the app or sidecar is down. One line is enough.
        if not _outbox_failing:
            log.warning(f"Sign-up app outbox not relayed yet: {e}")
        _outbox_failing = True


@tasks.loop(hours=1)
async def sync_group_members():
    try:
        members = await asyncio.to_thread(group_members)
        payload = [{"id": m["id"], "label": member_label(m)} for m in members]
        count = await asyncio.to_thread(signup_app.push_members, payload)
        log.info(f"Shared {count} WhatsApp group members with the sign-up app")
    except Exception as e:
        log.warning(f"Could not share WhatsApp group members: {e}")


def start_poll_dispatcher() -> None:
    # Runs at bot startup, so alerts a deploy restart left queued go out without waiting for a new one.
    start_alert_sender()
    if not is_configured():
        log.info("WHATSAPP_GROUP_JID not set, poll dispatcher disabled")
        return
    if not dispatch_due_polls.is_running():
        dispatch_due_polls.start()
        log.info("WhatsApp poll dispatcher started")
    if not signup_app.is_configured():
        log.info("Sign-up app not configured, lineup relay disabled")
        return
    for loop in (relay_app_outbox, sync_group_members, sync_rosters, watch_offer_claims):
        if not loop.is_running():
            loop.start()
    log.info("Sign-up app lineup relay, member sync, CourtReserve roster sync, and court offer claims started")
