"""Stores the "Are you playing?" prompts that follow a booking, so Discord and the HTTP API act on one record.

Stages and actions, from the API contract (contract-notes.md, "Prompts"):

| action         | allowed from                     | sign-up app / CourtReserve                 | new stage      | new answer           |
|----------------|----------------------------------|--------------------------------------------|----------------|----------------------|
| playing        | any stage                        | signs the booker up                        | playing        | playing              |
| cant_play      | playing, cant_play_menu          | nothing (fetches signups)                  | cant_play_menu | unchanged            |
| keep           | cant_play_menu, confirm_cancel   | takes the booker off the list              | playing        | kept                 |
| cancel         | cant_play_menu                   | nothing                                    | confirm_cancel | unchanged            |
| confirm_cancel | confirm_cancel                   | off the list, then cancels the court       | unchanged *    | unchanged *          |
| handoff        | cant_play_menu, needs player     | off the list, then hands the court over    | unchanged *    | unchanged *          |

* The reply comes back at once with pending_action set. When the job ends, pending_action clears and a
cancel_note alert goes out. Success sets stage playing and answer cancelled or handed_off. Failure
returns the stage to cant_play_menu and leaves the answer as it was.

Any action while pending_action is set raises busy. An action the stage does not allow raises bad_request.
Discord's buttons share the claim: its cancel and hand-off take it through run_from_discord, and its other
answers check busy_text first.
"""

import asyncio
import json
import logging
import os
import threading
import time
import urllib.error
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from pathlib import Path

import utils.roster_loop as roster_loop
from constants import now_eastern
from utils import signup_app
from utils.alerts import send_alert
from utils.roster_loop import LOCAL_TZ, QUIET_END, _quiet_now

log = logging.getLogger(__name__)

STORE_PATH = Path(__file__).resolve().parent.parent / "data" / "booker_prompts.json"

ACTIONS = ("playing", "cant_play", "keep", "cancel", "confirm_cancel", "handoff")
ALLOWED_FROM = {
    "playing": ("playing", "cant_play_menu", "confirm_cancel"),
    "cant_play": ("playing", "cant_play_menu"),
    "keep": ("cant_play_menu", "confirm_cancel"),
    "cancel": ("cant_play_menu",),
    "confirm_cancel": ("confirm_cancel",),
    "handoff": ("cant_play_menu",),
}

# Held only for the in-memory change and the file write, never across an await or network I/O.
_lock = threading.Lock()
_state: dict | None = None
# Strong references, so a running cancel or hand-off job is not garbage collected.
_jobs: set[asyncio.Task] = set()
# Prompt ids of courts a Discord or Courts-route job holds, so a court with no stored prompt is guarded too.
_held: set[str] = set()


class PromptError(Exception):
    """An action the API must refuse. code is one of the contract's error codes."""

    def __init__(self, code: str, message: str, retry_at: str | None = None):
        super().__init__(message)
        self.code, self.message, self.retry_at = code, message, retry_at


def when(day: str) -> str:
    return f"{date.fromisoformat(day):%a %-m/%-d}"


def _id_for(day: str, court: str) -> str:
    return f"{day}-{court}"


def others(day: str, court: str) -> list[dict]:
    """Everyone signed up for the session except the booker, as the app sends them."""
    booker = os.environ.get("SIGNUP_BOOKER_NAME", "").lower()
    return [p for p in signup_app.players(day, court) if p["name"].lower() != booker]


def _signups(players: list[dict]) -> list[dict]:
    """The API's view of others(): one entry per CourtReserve name, as the Discord hand-off menu shows them."""
    seen, out = set(), []
    for p in players:
        if p["crName"] in seen:
            continue
        seen.add(p["crName"])
        out.append({"name": p["name"], "waitlisted": p.get("waitlisted"), "crName": p["crName"]})
    return out


async def cancel_outcome(day: str, court: str, result: dict) -> tuple[bool, str]:
    """Turns a cancel job's result into (succeeded, sentence), and takes a cancelled court off the sign-up app."""
    when_text = f"court {court} on {when(day)}"
    if result.get("status") not in ("cancelled", "not_found"):
        return False, f"Couldn't cancel {when_text}: {result.get('error', 'unknown error')[:300]}. Cancel it in CourtReserve instead."
    try:
        await asyncio.to_thread(signup_app.remove_court, day, court)
        note = "It's off the sign-up app too."
    except Exception as e:
        log.warning(f"Could not remove {court} on {day} from the sign-up app: {e}")
        note = "Remove it from the sign-up app by hand."
    done = "Cancelled" if result["status"] == "cancelled" else "Your reservation was already gone for"
    return True, f"{done} {when_text}. {note}"


def _app_failure(e: Exception) -> str:
    """A sign-up app failure in a few words: the HTTP status, or the exception's first line."""
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    return (str(e).strip().splitlines() or [type(e).__name__])[0][:200]


async def _handoff_in_signup_app(day: str, court: str, name: str, still_mine: bool, booker_off: bool) -> str:
    """Takes the booker off the session, then records the new booker when the reservation moved.

    Returns "" or one sentence naming what failed, because a sign-up app failure must not undo a hand-off that
    went through in CourtReserve. The booker comes off first: /bot/booker finds the session by the booker's name,
    and hand_off_court rewrites it.
    """
    if not signup_app.is_configured():
        log.info(f"Hand-off of {court} on {day}: the sign-up app is not configured, so it is left alone")
        return ""
    failed = []
    if not booker_off:
        try:
            await asyncio.to_thread(signup_app.set_booker_playing, day, False, court)
        except Exception as e:
            log.warning(f"Hand-off of {court} on {day}: could not take the booker off the session: {e}")
            failed.append(f"it didn't take you off the session ({_app_failure(e)})")
    if not still_mine:
        try:
            await asyncio.to_thread(signup_app.hand_off_court, day, court, name)
        except Exception as e:
            log.warning(f"Could not record {name} as the booker of {court} on {day}: {e}")
            failed.append(f"it didn't record {name} as the booker ({_app_failure(e)})")
    if not failed:
        log.info(f"Hand-off of {court} on {day}: the sign-up app updated (booker off, {'booker kept' if still_mine else name + ' recorded as booker'})")
        return ""
    return f" The sign-up app didn't update: {'; '.join(failed)}."


async def handoff_outcome(day: str, court: str, name: str, result: dict, booker_off: bool = False) -> str:
    """The hand-off's sentence. On a transfer it updates the sign-up app too.

    booker_off says the caller already took the booker off the session, as a prompt's hand-off does before its job.
    """
    when_text = f"court {court} on {when(day)}"
    status = result.get("status")
    if status == "transferred":
        still_mine = bool(result.get("still_mine"))
        note = await _handoff_in_signup_app(day, court, name, still_mine, booker_off)
        if still_mine:
            return f"Handed {when_text} to {name}. The reservation stays under your account, so the bot keeps managing it." + note
        return f"Handed {when_text} to {name}. The reservation moved to their account, so they manage it from now on." + note
    if status == "already_out":
        return f"You're already off the reservation for {when_text}."
    if status == "not_found":
        return f"Couldn't find your reservation for {when_text}."
    if status == "unmatched":
        return f"Couldn't hand {when_text} to {name}: {result.get('reason')}. Use Sub in CourtReserve instead."
    return f"Couldn't hand {when_text} to {name}: {result.get('error', 'unknown error')[:300]}. Use Sub in CourtReserve instead."


async def _job_result(job: dict) -> dict:
    """One roster_sync.py job's result. A job that raises comes back as status error."""
    try:
        [result] = await roster_loop.run_jobs([job])
    except Exception as e:
        result = {"status": "error", "error": str(e)}
    return result


async def run_cancel(day: str, court: str) -> tuple[bool, str, dict]:
    """Cancels the court in CourtReserve (about a minute). Returns (succeeded, sentence, job result)."""
    result = await _job_result({"action": "cancel", "date": day, "court": court})
    log.info(f"Booker cancel of {court} on {day}: {result.get('status')}")
    ok, text = await cancel_outcome(day, court, result)
    return ok, text, result


async def run_handoff(day: str, court: str, name: str, booker_off: bool = False) -> tuple[bool, str, dict]:
    """Hands the reservation to the CourtReserve name (about a minute). Returns (succeeded, sentence, job result)."""
    result = await _job_result({"action": "transfer", "date": day, "court": court, "to": name})
    text = await handoff_outcome(day, court, name, result, booker_off)
    log.info(f"Hand-off of {court} on {day} to {name}: {result.get('status')}")
    return result.get("status") in ("transferred", "already_out"), text, result


def _write_locked() -> None:
    """Persist the store atomically. Callers hold _lock."""
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE_PATH.with_name(STORE_PATH.name + ".tmp")
    tmp.write_text(json.dumps(_state, indent=1))
    os.replace(tmp, STORE_PATH)


def _read_file() -> dict:
    try:
        raw = STORE_PATH.read_text()
    except FileNotFoundError:
        return {"prompts": {}}
    try:
        data = json.loads(raw)
        if not isinstance(data.get("prompts"), dict):
            raise ValueError("prompts must be an object")
        return data
    except Exception as e:
        corrupt = STORE_PATH.with_name(STORE_PATH.name + ".corrupt")
        try:
            os.replace(STORE_PATH, corrupt)
        except Exception:
            pass
        log.error(f"Booker prompt store did not parse ({e}). Moved it to {corrupt} and started empty.")
        return {"prompts": {}}


def _load_locked() -> tuple[dict, list[dict]]:
    """Read the store once per process. Returns the state and the prompts whose job a restart cut off. Callers hold _lock."""
    global _state
    if _state is not None:
        return _state, []
    _state = _read_file()
    stale = []
    for p in _state["prompts"].values():
        if not p.get("pending_action"):
            continue
        what = "cancel" if p["pending_action"] == "cancel" else "hand-off"
        log.warning(f"Booker prompt {p['id']}: the bot restarted during its {what}, clearing the stale pending action")
        p["message"] = f"The bot restarted during the {what} of court {p['court']} on {when(p['session_date'])}, so check CourtReserve before you try again."
        stale.append({"id": p["id"], "action": p["pending_action"], "court": p["court"], "day": p["session_date"], "message": p["message"]})
        p["pending_action"] = None
        p["stage"] = "cant_play_menu"
    if stale:
        _write_locked()
    return _state, stale


def _state_now() -> dict:
    """The loaded store. The first call in a process clears pending actions a restart cut off, and alerts on each."""
    with _lock:
        state, stale = _load_locked()
    for s in stale:
        _alert_outcome(s["id"], s["action"], s["day"], s["court"], s["message"], f"restart-{int(time.time())}")
    return state


def _alert_outcome(pid: str, action: str, day: str, court: str, text: str, stamp: str) -> None:
    send_alert("cancel_note", f"Court {court} on {when(day)}", text, alert_id=f"prompt-{pid}-{'cancel' if action == 'cancel' else 'handoff'}-{stamp}")


def _save(pid: str, **changes) -> dict:
    """Apply changes to one stored prompt, persist, and return a copy."""
    with _lock:
        p = _state["prompts"][pid]
        p.update(changes)
        _write_locked()
        return dict(p)


def record_prompt(day: str, court: str) -> dict:
    """Create the prompt for a booked court at stage playing. A prompt already stored comes back unchanged."""
    _state_now()
    pid = _id_for(day, court)
    with _lock:
        if pid in _state["prompts"]:
            return dict(_state["prompts"][pid])
        p = {
            "id": pid,
            "session_date": day,
            "court": court,
            "created_at": now_eastern().isoformat(timespec="seconds"),
            "stage": "playing",
            "answer": None,
            "pending_action": None,
            "message": f"Are you playing {when(day)} on court {court}?",
        }
        _state["prompts"][pid] = p
        _write_locked()
        log.info(f"Recorded booker prompt {pid}")
        return dict(p)


def mark_answer(day: str, court: str, answer: str | None, stage: str = "playing", message: str | None = None) -> None:
    """Record an answer given in Discord. Does nothing when no prompt is stored for that court, and never raises."""
    try:
        _state_now()
        pid = _id_for(day, court)
        with _lock:
            p = _state["prompts"].get(pid)
            if p is None:
                return
            p["answer"], p["stage"] = answer, stage
            if message:
                p["message"] = message
            _write_locked()
        log.info(f"Booker prompt {pid} answered in Discord: stage {stage}, answer {answer}")
    except Exception as e:
        log.error(f"Could not record the Discord answer for {day} court {court}: {e}")


async def _with_signups(p: dict) -> dict:
    """A copy of p with fresh signups, which the caller lets raise."""
    players = await asyncio.to_thread(others, p["session_date"], p["court"])
    return {**p, "signups": [{"name": s["name"], "waitlisted": s["waitlisted"]} for s in _signups(players)]}


# How long GET /prompts waits on the sign-up app for one prompt's signups before listing it without them.
# The sign-up app's own timeout is 20s, too long to hold up the whole list.
SIGNUPS_TIMEOUT_S = 5


async def _listed(p: dict) -> dict:
    """p as GET /prompts lists it: a cant_play_menu prompt with fresh signups, or without them when the app fails."""
    if p["stage"] != "cant_play_menu":
        return p
    try:
        return await asyncio.wait_for(_with_signups(p), SIGNUPS_TIMEOUT_S)
    except Exception as e:
        log.warning(f"Could not fetch signups for booker prompt {p['id']}, listing it without them: {e!r}")
        return p


async def list_prompts(include_answered: bool = False) -> list[dict]:
    """Prompts whose session has not passed, oldest first. Prunes past ones from the file."""
    state = _state_now()
    today = now_eastern().date().isoformat()
    with _lock:
        past = [pid for pid, p in state["prompts"].items() if p["session_date"] < today]
        for pid in past:
            del state["prompts"][pid]
        if past:
            _write_locked()
            log.info(f"Pruned {len(past)} past booker prompt(s): {', '.join(past)}")
        kept = [dict(p) for p in state["prompts"].values() if include_answered or p["answer"] is None]
    kept.sort(key=lambda p: p["created_at"])
    # Fetched side by side, so one slow fetch per prompt bounds the whole list.
    return list(await asyncio.gather(*(_listed(p) for p in kept)))


def _busy_text(p: dict) -> str:
    return f"The {p['pending_action']} of court {p['court']} is still running. Try again in a minute."


def busy_text(day: str, court: str) -> str | None:
    """The busy sentence while a cancel or hand-off holds the court's prompt, else None. Never raises."""
    try:
        _state_now()
        with _lock:
            p = _state["prompts"].get(_id_for(day, court))
            return _busy_text(p) if p is not None and p.get("pending_action") else None
    except Exception as e:
        log.error(f"Could not read the booker prompt for {day} court {court}: {e}")
        return None


def _check(pid: str, action: str) -> dict:
    """Raise unless the action may run on the prompt now. No await, so callers can act on the answer atomically."""
    p = _state["prompts"].get(pid)
    if p is None:
        raise PromptError("not_found", f"No booker prompt {pid}.")
    if p.get("pending_action"):
        raise PromptError("busy", _busy_text(p))
    if p["stage"] not in ALLOWED_FROM[action]:
        raise PromptError("bad_request", f"{action} is not allowed at stage {p['stage']}.")
    return p


def _quiet_error() -> PromptError:
    end = datetime.now(LOCAL_TZ).replace(hour=QUIET_END[0], minute=QUIET_END[1], second=0, microsecond=0)
    return PromptError("quiet_window", f"The bot doesn't log in to CourtReserve while scheduled bookings run. Try again after {end:%-I:%M %p}.", end.isoformat())


async def _signup_call(pid: str, fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except Exception as e:
        log.warning(f"Booker prompt {pid}: the sign-up app call failed: {e}")
        raise PromptError("upstream", f"Couldn't update the sign-up app: {e}") from e


async def apply_action(prompt_id: str, action: str, player: str | None = None) -> dict:
    """Apply one action and return the prompt's new state. Raises PromptError."""
    pid = prompt_id
    if action not in ACTIONS:
        raise PromptError("bad_request", f"Unknown action {action!r}. Use one of {', '.join(ACTIONS)}.")
    _state_now()
    p = _check(pid, action)
    day, court = p["session_date"], p["court"]
    log.info(f"Booker prompt {pid}: {action}" + (f" to {player}" if player else ""))

    if action == "playing":
        await _signup_call(pid, signup_app.set_booker_playing, day, True, court)
        _check(pid, action)
        return _save(pid, stage="playing", answer="playing", message=f"You're playing {when(day)}. You're on the sign-up list.")

    if action == "cant_play":
        fresh = await _with_signups_or_upstream(p)
        _check(pid, action)
        choices = "hand it to someone, cancel it, or keep it in your name" if fresh["signups"] else "cancel it or keep it in your name, since nobody else has signed up yet"
        saved = _save(pid, stage="cant_play_menu", message=f"You're still on the sign-up list for {when(day)} until you pick what to do with court {court}: {choices}.")
        return {**saved, "signups": fresh["signups"]}

    if action == "keep":
        await _signup_call(pid, signup_app.set_booker_playing, day, False, court)
        _check(pid, action)
        return _save(pid, stage="playing", answer="kept", message=f"You're out for {when(day)}. Court {court} stays in your name.")

    if action == "cancel":
        return _save(pid, stage="confirm_cancel", message=f"Cancel court {court} on {when(day)} in CourtReserve? Anyone can book it after that, and it comes off the sign-up app.")

    if _quiet_now():
        log.info(f"Booker prompt {pid}: refused {action} inside the quiet window")
        raise _quiet_error()

    if action == "confirm_cancel":
        return await _start_job(pid, "cancel", day, court, None, f"Cancelling court {court} on {when(day)} in CourtReserve. This takes a minute.")

    if not player:
        raise PromptError("bad_request", "handoff needs a player from signups.")
    try:
        players = await asyncio.to_thread(others, day, court)
    except Exception as e:
        log.warning(f"Booker prompt {pid}: could not fetch signups for the hand-off: {e}")
        raise PromptError("upstream", f"Couldn't read the sign-up list: {e}") from e
    match = next((s for s in _signups(players) if s["name"].lower() == player.lower()), None)
    if match is None:
        raise PromptError("bad_request", f"{player} is not signed up for court {court} on {when(day)}.")
    # The fetch above awaited, so the stage and pending action are checked again before the job claims the prompt.
    _check(pid, action)
    name = match["crName"]
    return await _start_job(pid, "handoff", day, court, name, f"Handing court {court} on {when(day)} to {name} in CourtReserve. This takes a minute.")


async def _with_signups_or_upstream(p: dict) -> dict:
    try:
        return await _with_signups(p)
    except Exception as e:
        log.warning(f"Booker prompt {p['id']}: could not fetch signups: {e}")
        raise PromptError("upstream", f"Couldn't read the sign-up list: {e}") from e


async def _start_job(pid: str, action: str, day: str, court: str, name: str | None, message: str) -> dict:
    # Claim the prompt before the first await, so a second quick call gets busy instead of starting a second job.
    _save(pid, pending_action=action)
    try:
        await asyncio.to_thread(signup_app.set_booker_playing, day, False, court)
    except Exception as e:
        log.warning(f"Booker prompt {pid}: could not take the booker off the list before the {action}: {e}")
        _save(pid, pending_action=None)
        raise PromptError("upstream", f"Couldn't update the sign-up app: {e}") from e
    except BaseException:
        # The caller was cancelled, as when an HTTP client hangs up. No job starts, so the claim must go too.
        log.warning(f"Booker prompt {pid}: the {action} request was cancelled before its job started")
        _save(pid, pending_action=None)
        raise
    saved = _save(pid, message=message)
    # The booker came off the list above, so the hand-off need not take them off again.
    task = asyncio.create_task(_finish_job(pid, action, day, court, name, int(time.time()), booker_off=True))
    _jobs.add(task)
    task.add_done_callback(_jobs.discard)
    log.info(f"Booker prompt {pid}: started the {action} job")
    return saved


async def _finish_job(pid: str, action: str, day: str, court: str, name: str | None, started: int, booker_off: bool = False) -> tuple[bool, str, dict]:
    what = "cancel" if action == "cancel" else "hand-off"
    ok, text = False, f"The {what} of court {court} on {when(day)} stopped before it finished, so check CourtReserve."
    result: dict = {"status": "error", "error": text}
    try:
        ok, text, result = await (run_cancel(day, court) if action == "cancel" else run_handoff(day, court, name, booker_off))
    except Exception as e:
        log.error(f"Booker prompt {pid}: the {action} job raised: {e}")
    finally:
        _held.discard(pid)
        changes = {"pending_action": None, "message": text}
        if ok:
            changes.update(stage="playing", answer="cancelled" if action == "cancel" else "handed_off")
        else:
            changes["stage"] = "cant_play_menu"
        try:
            if pid in _state["prompts"]:
                _save(pid, **changes)
        except Exception as e:
            log.error(f"Booker prompt {pid}: could not save the {action} outcome: {e}")
        # In the finally too, so a job cut off by shutdown still tells Nick to check CourtReserve.
        log.info(f"Booker prompt {pid}: {action} {'succeeded' if ok else 'failed'}")
        _alert_outcome(pid, action, day, court, text, str(started))
    return ok, text, result


def _claim_for_discord(day: str, court: str, action: str) -> str:
    """Claim the court for a job tapped in Discord or sent to POST /courts/*, and return its prompt id.

    Raises busy while another job holds the court, through its prompt or, when it has none, through _held.
    A store failure only logs, so a broken file never stops the job, as mark_answer never raises.
    """
    pid = _id_for(day, court)
    try:
        _state_now()
        with _lock:
            p = _state["prompts"].get(pid)
            if p is not None and p.get("pending_action"):
                raise PromptError("busy", _busy_text(p))
            if pid in _held:
                raise PromptError("busy", f"A cancel or hand-off of court {court} is still running. Try again in a minute.")
            if p is not None:
                p["pending_action"] = action
                _write_locked()
    except PromptError:
        raise
    except Exception as e:
        log.error(f"Could not claim booker prompt {pid} for the Discord {action}: {e}")
        if pid in _held:
            raise PromptError("busy", f"A cancel or hand-off of court {court} is still running. Try again in a minute.") from e
    _held.add(pid)
    return pid


async def run_from_discord(day: str, court: str, action: str, name: str | None, announce: Callable[[], Awaitable]) -> tuple[bool, str]:
    """Run a cancel or hand-off tapped in Discord under the prompt's claim, as API jobs run. Returns (succeeded, sentence).

    Raises PromptError busy, before announce runs, while another job holds the prompt. announce tells the booker the
    job started. The job then clears the claim, saves the outcome, and sends the cancel_note alert.
    """
    pid = _claim_for_discord(day, court, action)
    started = int(time.time())
    try:
        await announce()
    except BaseException:
        # No job starts, so the claim must go too.
        log.warning(f"Booker prompt {pid}: could not tell Discord the {action} started, and it never ran")
        _held.discard(pid)
        try:
            if pid in _state["prompts"]:
                _save(pid, pending_action=None)
        except Exception as e:
            log.error(f"Booker prompt {pid}: could not clear the {action} claim: {e}")
        raise
    log.info(f"Booker prompt {pid}: started the Discord {action} job")
    ok, text, _ = await _finish_job(pid, action, day, court, name, started)
    return ok, text


async def run_for_courts(day: str, court: str, action: str, name: str | None = None) -> dict:
    """Run a cancel or hand-off from the API's Courts routes under Discord's claim, and wait for it.

    Raises PromptError quiet_window inside the quiet window and busy while another job holds the court. Returns the
    CourtReserve job's result with ok and message added. The job runs as its own task, so a caller that stops
    waiting, such as an HTTP hop that times out, leaves it to finish, save its outcome, and send its alert.
    """
    if _quiet_now():
        log.info(f"Courts route: refused the {action} of {court} on {day} inside the quiet window")
        raise _quiet_error()
    pid = _claim_for_discord(day, court, action)
    log.info(f"Courts route: started the {action} of {court} on {day}" + (f" to {name}" if name else ""))
    task = asyncio.create_task(_finish_job(pid, action, day, court, name, int(time.time())))
    _jobs.add(task)
    task.add_done_callback(_jobs.discard)
    ok, text, result = await asyncio.shield(task)
    return {**result, "ok": ok, "message": text}


async def wait_idle() -> None:
    """Wait for every cancel or hand-off job in flight. Tests use it to see a job's outcome."""
    while _jobs:
        await asyncio.gather(*list(_jobs), return_exceptions=True)


def _reset_for_tests() -> None:
    """Forget the loaded store and any job references, so each test starts clean."""
    global _state
    _state = None
    _jobs.clear()
    _held.clear()
