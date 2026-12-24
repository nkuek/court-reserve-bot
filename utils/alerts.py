"""Sends the bot's notices to Clawd Office as alerts that survive restarts and never post twice."""

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

log = logging.getLogger(__name__)

KINDS = ("booking_ok", "booking_failed", "prompt", "roster", "cancel_note", "info")
OUTBOX_PATH = Path(__file__).resolve().parent.parent / "data" / "alert_outbox.json"
REPLACES_MAX = 200
BACKOFF_START_S = 30
BACKOFF_MAX_S = 300
MAX_AGE_S = 24 * 3600
TIMEOUT_S = 5
DELIVERED_MAX = 500
DELIVERED_MAX_AGE_S = 7 * 24 * 3600

# Held only for the in-memory change and the file write, never across network I/O.
_lock = threading.Lock()
_wake = threading.Event()
_state: dict | None = None
_thread: threading.Thread | None = None
_stop: threading.Event | None = None
_outage = False
_logged_off = False
_last_error = ""


def is_configured() -> bool:
    return bool(os.environ.get("CLAWD_OFFICE_URL") and os.environ.get("CLAWD_OFFICE_COURT_TOKEN"))


def _payload(alert: dict) -> dict:
    # The stored copy carries queued_at, which the board's contract has no field for.
    out = {k: alert[k] for k in ("id", "kind", "title", "body")}
    for k in ("prompt_id", "actions", "replaces"):
        if alert.get(k) is not None:
            out[k] = alert[k]
    return out


def _post(payload: dict) -> int:
    """POST one alert and return the final HTTP status, or 0 when the board could not be reached."""
    global _last_error
    try:
        # Built inside the try: a URL with no scheme raises here, and that must not end the sender thread.
        req = urllib.request.Request(
            os.environ["CLAWD_OFFICE_URL"].rstrip("/") + "/api/court/alerts",
            data=json.dumps(payload).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {os.environ['CLAWD_OFFICE_COURT_TOKEN']}",
                "Content-Type": "application/json",
                "User-Agent": "court-reserve-bot",
            },
        )
        proxy = os.environ.get("CLAWD_OFFICE_PROXY", "").strip()
        if proxy:
            # A private opener, so CourtReserve and Discord traffic never goes through the tailnet proxy.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            opened = opener.open(req, timeout=TIMEOUT_S)
        else:
            opened = urllib.request.urlopen(req, timeout=TIMEOUT_S)
        with opened as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        e.close()
        return e.code
    except Exception as e:
        _last_error = str(e) or type(e).__name__
        log.debug(f"Alert post could not reach the board: {e}")
        return 0


def _write_locked() -> None:
    """Persist the outbox atomically. Callers hold _lock."""
    try:
        OUTBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = OUTBOX_PATH.with_name(OUTBOX_PATH.name + ".tmp")
        tmp.write_text(json.dumps(_state))
        os.replace(tmp, OUTBOX_PATH)
    except Exception as e:
        log.error(f"Could not write the alert outbox {OUTBOX_PATH}: {e}")


def _load_locked() -> dict:
    """Read the outbox once per process. Callers hold _lock."""
    global _state
    if _state is not None:
        return _state
    _state = {"queue": [], "delivered": []}
    try:
        raw = OUTBOX_PATH.read_text()
    except FileNotFoundError:
        return _state
    except Exception as e:
        log.error(f"Could not read the alert outbox {OUTBOX_PATH}: {e}")
        return _state
    try:
        data = json.loads(raw)
        queue, delivered = data["queue"], data["delivered"]
        if not isinstance(queue, list) or not isinstance(delivered, list):
            raise ValueError("queue and delivered must be lists")
        if not all(isinstance(a, dict) and "id" in a for a in queue + delivered):
            raise ValueError("an entry has no id")
        _state = {"queue": queue, "delivered": delivered}
    except Exception as e:
        corrupt = OUTBOX_PATH.with_name(OUTBOX_PATH.name + ".corrupt")
        try:
            os.replace(OUTBOX_PATH, corrupt)
        except Exception:
            pass
        log.error(f"Alert outbox did not parse ({e}). Moved it to {corrupt} and started empty.")
    return _state


def _known_locked(alert_id: str) -> bool:
    state = _load_locked()
    return any(a["id"] == alert_id for a in state["queue"] + state["delivered"])


def is_known(alert_id: str) -> bool:
    """True when the board has this alert or will get it. The outbox answers, so an alert sent before a restart counts."""
    if not is_configured():
        return False
    with _lock:
        return _known_locked(alert_id)


def _ensure_thread_locked() -> None:
    global _thread, _stop
    if _thread is not None and _thread.is_alive():
        return
    _stop = threading.Event()
    _thread = threading.Thread(target=_run, args=(_stop,), name="alert-sender", daemon=True)
    _thread.start()


def _log_off_once() -> None:
    global _logged_off
    if not _logged_off:
        _logged_off = True
        log.info("Clawd Office alerts are off: CLAWD_OFFICE_URL or CLAWD_OFFICE_COURT_TOKEN is not set")


def start() -> None:
    """Start the sender at bot startup, so alerts left by the last run go out without waiting for a new one."""
    try:
        if not is_configured():
            _log_off_once()
            return
        with _lock:
            _load_locked()
            _ensure_thread_locked()
        _wake.set()
    except Exception as e:
        log.error(f"Could not start the alert sender: {e}")


def send_alert(
    kind: str,
    title: str,
    body: str,
    *,
    alert_id: str | None = None,
    prompt_id: str | None = None,
    actions: list | None = None,
    replaces: str | None = None,
) -> str | None:
    """Queue an alert for Clawd Office. Returns its id, or None when alerts are off or the kind is invalid.

    replaces is the id of an earlier alert, whose place on the phone this one takes."""
    try:
        if not is_configured():
            _log_off_once()
            return None
        if kind not in KINDS:
            log.error(f"Alert not queued: kind {kind!r} is not one of {', '.join(KINDS)}")
            return None
        alert_id = alert_id or uuid.uuid4().hex
        with _lock:
            state = _load_locked()
            if _known_locked(alert_id):
                return alert_id
            alert = {"id": alert_id, "kind": kind, "title": title, "body": body, "queued_at": time.time()}
            if prompt_id is not None:
                alert["prompt_id"] = prompt_id
            if actions is not None:
                alert["actions"] = actions
            if replaces is not None:
                # The board refuses a bad id with a 400, which would drop the whole alert.
                if isinstance(replaces, str) and 1 <= len(replaces) <= REPLACES_MAX:
                    alert["replaces"] = replaces
                else:
                    log.error(f"Alert {alert_id} goes out without replaces: the id must be 1 to {REPLACES_MAX} characters")
            state["queue"].append(alert)
            _write_locked()
            _ensure_thread_locked()
        _wake.set()
        return alert_id
    except Exception as e:
        log.error(f"Could not queue alert {title!r}: {e}")
        return None


def send_alert_now(kind: str, title: str, body: str, *, alert_id: str | None = None) -> bool:
    """One synchronous attempt with no outbox, for a process that exits right after."""
    try:
        if not is_configured() or kind not in KINDS:
            return False
        alert = {"id": alert_id or uuid.uuid4().hex, "kind": kind, "title": title, "body": body}
        return 200 <= _post(_payload(alert)) < 300
    except Exception:
        return False


def _take_next() -> dict | None:
    """Return a copy of the oldest sendable alert, dropping ones past MAX_AGE_S."""
    with _lock:
        state = _load_locked()
        now = time.time()
        stale = [a for a in state["queue"] if now - a.get("queued_at", now) > MAX_AGE_S]
        if stale:
            state["queue"] = [a for a in state["queue"] if a not in stale]
            _write_locked()
            for a in stale:
                log.error(f"Dropped alert {a['id']} ({a.get('title')!r}): it sat unsent for over {MAX_AGE_S // 3600} hours")
        return dict(state["queue"][0]) if state["queue"] else None


def _finish(alert_id: str, delivered: bool) -> None:
    with _lock:
        state = _load_locked()
        state["queue"] = [a for a in state["queue"] if a["id"] != alert_id]
        if delivered:
            now = time.time()
            state["delivered"].append({"id": alert_id, "at": now})
            kept = [d for d in state["delivered"] if now - d.get("at", now) <= DELIVERED_MAX_AGE_S]
            state["delivered"] = kept[-DELIVERED_MAX:]
        _write_locked()


def _wait(stop: threading.Event, seconds: float) -> None:
    """Sleep on the wake event, but a new alert does not cut a backoff short."""
    deadline = time.monotonic() + seconds
    while not stop.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        _wake.wait(remaining)
        _wake.clear()


def _run(stop: threading.Event) -> None:
    global _outage
    backoff = BACKOFF_START_S
    while not stop.is_set():
        _wake.clear()
        alert = _take_next()
        if alert is None:
            _wake.wait()
            continue
        status = _post(_payload(alert)) if is_configured() else 0
        if stop.is_set():
            return
        if 200 <= status < 300:
            _finish(alert["id"], delivered=True)
            backoff = BACKOFF_START_S
            if _outage:
                _outage = False
                log.info("Clawd Office alerts are getting through again")
            continue
        if 400 <= status < 500 and status not in (401, 403):
            _finish(alert["id"], delivered=False)
            log.error(f"Dropped alert {alert['id']} ({alert['title']!r}): the board answered {status}")
            continue
        if not _outage:
            _outage = True
            if status:
                why = f"HTTP {status}"
            else:
                why = f"no connection: {_last_error}" if _last_error else "no connection"
                proxy = os.environ.get("CLAWD_OFFICE_PROXY", "").strip()
                if proxy:
                    why += f", via proxy {proxy}"
            log.warning(f"Clawd Office alerts are not getting through ({why}). Retrying with backoff, alerts stay queued.")
        _wait(stop, backoff)
        backoff = min(backoff * 2, BACKOFF_MAX_S)


def _reset_for_tests() -> None:
    """Stop the sender and forget in-memory state, so each test starts clean."""
    global _state, _thread, _stop, _outage, _logged_off, _last_error
    if _stop is not None:
        _stop.set()
    _wake.set()
    if _thread is not None:
        _thread.join(timeout=10)
    _state = _thread = _stop = None
    _outage = _logged_off = False
    _last_error = ""
    _wake.clear()
