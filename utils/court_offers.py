"""Offers short courts to the WhatsApp group and hands each one to the first member who claims it.

The sign-up app lists the offers from 11:30 AM the day before a session until its 3 PM cutoff. A
member claims a court by replying with the phrase the post names, such as "take 7A".
"""

import asyncio
import json
import logging
import re
import time
import urllib.error
from datetime import datetime
from pathlib import Path

from discord.ext import tasks

from constants import LOCAL_TZ
from utils import signup_app
from utils.discord import send_discord_notification
from utils.roster_loop import run_jobs
from utils.whatsapp import group_messages, send_message

log = logging.getLogger(__name__)

STATE_PATH = Path(__file__).resolve().parent.parent / "data" / "court_offers.json"

# One coroutine at a time reads and rewrites the state file. The outbox relay, the claim check, and
# finished subs all write it from the same event loop.
_lock = asyncio.Lock()

# Subs that are running in this process, by state key. A sub left in the state file and missing
# here was cut off by a restart, and the next check starts it again.
_running: dict[str, asyncio.Task] = {}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _load_state() -> dict:
    try:
        state = json.loads(STATE_PATH.read_text())
    except (FileNotFoundError, ValueError):
        state = {}
    state.setdefault("offers", {})
    state.setdefault("subs", {})
    state.setdefault("cursor", 0)
    return state


def _save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=1, sort_keys=True))


def _cutoff_ms(offer: dict) -> int:
    """The app sends the cutoff as the group's local time with no offset."""
    return int(datetime.fromisoformat(offer["cutoff"]).replace(tzinfo=LOCAL_TZ).timestamp() * 1000)


# Replies that name no court. They claim a court only when one court is on offer.
GENERIC_PHRASES = ("take it", "take the court")


def _claims(text: str, phrase: str) -> bool:
    """Case-insensitive, and only as whole words, so "take 7A" never claims court 7AB."""
    return re.search(rf"(?<![0-9a-z]){re.escape(phrase.lower())}(?![0-9a-z])", text.lower()) is not None


async def post_offer(item: dict) -> None:
    """Posts an offer to the group once, then tells the app. A failed mark retries without reposting."""
    key = f"{item['date']} {item['start']}"
    async with _lock:
        state = _load_state()
        if key not in state["offers"]:
            message_id = await asyncio.to_thread(send_message, item["text"])
            state["offers"][key] = {
                "date": item["date"],
                "start": item["start"],
                "cutoff": item["cutoff"],
                "courts": [{"court": c["court"], "phrase": c["phrase"]} for c in item["courts"]],
                "messageId": message_id,
                # Replies count only when the sidecar saw them after this moment.
                "sentAt": _now_ms(),
                "answered": [],
            }
            _save_state(state)
            log.info(f"Offered {', '.join(c['court'] for c in item['courts'])} on {key} to the WhatsApp group ({message_id})")
    await asyncio.to_thread(signup_app.mark_offer_posted, item["date"], item["start"])


async def _reply(text: str) -> None:
    # The claim is already recorded, so a lost reply is logged rather than retried.
    try:
        await asyncio.to_thread(send_message, text)
    except Exception as e:
        log.warning(f"Could not post the takeover reply \"{text}\": {e}")


async def _ask_which_court(state: dict, offers: list[dict], msg: dict) -> None:
    seen = f"which {msg['from']}"
    if any(seen in o["answered"] for o in offers):
        return
    for o in offers:
        o["answered"].append(seen)
    _save_state(state)
    phrases = [f'"*{c["phrase"]}*"' for o in offers for c in o["courts"]]
    choices = " or ".join(phrases) if len(phrases) == 2 else ", ".join(phrases[:-1]) + f", or {phrases[-1]}"
    await _reply(f"Which court? Reply {choices}.")


async def _claim(state: dict, offer: dict, court: str, msg: dict) -> None:
    """Raises on a transient failure, which leaves the message for the next check to retry."""
    seen = f"{court} {msg['from']}"
    if seen in offer["answered"]:
        return
    # The app refuses names over 40 characters.
    name = (msg.get("name") or "")[:40].strip()
    if not name:
        offer["answered"].append(seen)
        log.warning(f"Claim of {court} on {offer['date']} from {msg['from']} has no display name, skipped")
        return
    label = f"Court {court} on {offer['date']} {offer['start']}"
    try:
        result = await asyncio.to_thread(signup_app.take_over_court, offer["date"], offer["start"], court, name, msg["from"])
    except urllib.error.HTTPError as e:
        if e.code >= 500:
            raise
        error = _error_text(e)
        # A retry after a lost response finds the court already taken under the claimant's own name.
        taker = re.match(r"(.+) already took over Court ", error)
        if e.code == 409 and taker and taker[1].lower() == name.lower():
            log.info(f"{label}: {name}'s earlier claim went through before its response was lost")
            result = {"court": {"court": court, "bookedBy": taker[1]}}
        else:
            offer["answered"].append(seen)
            _save_state(state)
            if e.code == 409:
                log.info(f"{label}: {name}'s claim refused: {error}")
                await _reply(f"Sorry, *Court {court}* is already taken." if "already" in error else f"Sorry, *Court {court}* is closed now.")
            else:
                log.warning(f"{label}: {name}'s claim got {e.code}: {error}")
            return
    winner = result["court"]["bookedBy"]
    offer["answered"].append(seen)
    sub = {"date": offer["date"], "start": offer["start"], "court": court, "name": winner, "crName": result.get("crName") or ""}
    state["subs"][f"{offer['date']} {offer['start']} {court}"] = sub
    _save_state(state)
    log.info(f"{label}: {winner} took it over")
    # WhatsApp bolds text between asterisks, so an asterisk inside the name would end the bold early.
    await _reply(f"*{winner.replace('*', '')}* took *Court {court}*.")


def _error_text(e: urllib.error.HTTPError) -> str:
    try:
        return json.loads(e.read().decode()).get("error", "")
    except Exception:
        return ""


async def _cr_name(sub: dict) -> str:
    """The taker's CourtReserve name, from the app when it knows one, else the name itself."""
    if sub["crName"]:
        return sub["crName"]
    try:
        players = await asyncio.to_thread(signup_app.players, sub["date"], sub["court"])
    except Exception as e:
        log.warning(f"Could not read players for {sub['court']} on {sub['date']}: {e}")
        players = []
    return next((p["crName"] for p in players if p["name"].lower() == sub["name"].lower()), sub["name"])


async def _sub(key: str, sub: dict) -> None:
    """Moves the reservation to the taker with the same Sub flow the booker's hand-off uses."""
    label = f"Court {sub['court']} on {sub['date']}"
    to = await _cr_name(sub)
    try:
        [result] = await run_jobs([{"action": "transfer", "date": sub["date"], "court": sub["court"], "to": to}])
    except Exception as e:
        result = {"status": "error", "error": str(e)}
    status = result.get("status")
    log.info(f"{label}: sub to {to} after the group takeover: {status}")
    if status == "transferred" and not result.get("still_mine"):
        try:
            await asyncio.to_thread(signup_app.hand_off_court, sub["date"], sub["court"], sub["name"], sub["start"])
        except Exception as e:
            log.warning(f"Could not record {sub['name']} as the booker of {label}: {e}")
    elif status != "transferred":
        why = {"not_found": "No reservation for it under the bot's account.", "already_out": "The bot's account is already off the reservation."}.get(
            status, result.get("reason") or result.get("error", "unknown error")[:300]
        )
        send_discord_notification(
            f"**{label}:** {sub['name']} took it over from the group, but the CourtReserve sub to {to} failed.\n{why}\nSub them by hand.",
            title="Court Takeover Not Subbed",
            success=False,
        )
    async with _lock:
        state = _load_state()
        state["subs"].pop(key, None)
        _save_state(state)


def _start_subs(state: dict) -> None:
    for key in [k for k, t in _running.items() if t.done()]:
        del _running[key]
    for key, sub in state["subs"].items():
        if key not in _running or _running[key].done():
            _running[key] = asyncio.create_task(_sub(key, sub))


async def check_claims() -> None:
    """Reads the group's new messages and claims each court whose phrase a reply contains, or the only offered court for "take it"."""
    async with _lock:
        state = _load_state()
        if state["offers"]:
            messages = await asyncio.to_thread(group_messages, state["cursor"])
            for msg in messages:
                text = msg.get("text", "")
                offers = [o for o in state["offers"].values() if o["sentAt"] < msg["at"] < _cutoff_ms(o)]
                offered = [(o, c) for o in offers for c in o["courts"]]
                named = [(o, c) for o, c in offered if _claims(text, c["phrase"])]
                if not named and any(_claims(text, p) for p in GENERIC_PHRASES):
                    if len(offered) == 1:
                        named = offered
                    elif offered:
                        await _ask_which_court(state, offers, msg)
                for offer, c in named:
                    await _claim(state, offer, c["court"], msg)
                state["cursor"] = msg["at"]
            now = _now_ms()
            for key in [k for k, o in state["offers"].items() if _cutoff_ms(o) <= now]:
                log.info(f"Offer for {key} closed")
                del state["offers"][key]
            _save_state(state)
        _start_subs(state)


_watch_failing = False


@tasks.loop(seconds=5)
async def watch_offer_claims():
    global _watch_failing
    try:
        await check_claims()
        _watch_failing = False
    except Exception as e:
        # This repeats every few seconds while the app or sidecar is down. One line is enough.
        if not _watch_failing:
            log.warning(f"Court offer replies not checked yet: {e}")
        _watch_failing = True
