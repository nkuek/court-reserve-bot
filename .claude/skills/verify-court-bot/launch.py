"""Runs the temp copy's real bot.py with only its outside services, its quiet-window clock, and its loop intervals changed.

verify.py copies this file beside bot.py in the temp copy and starts it. Do not run it in a checkout.
"""

import ipaddress
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
EVENTS = ROOT / "data" / "verify_events.jsonl"
CLOCK = ROOT / "data" / "verify_clock.txt"
LOOP_SECONDS = 1.0


def refuse(why):
    print(f"verify launch refused: {why}", flush=True)
    sys.exit(3)


def record(kind, **fields):
    with EVENTS.open("a") as f:
        f.write(json.dumps({"kind": kind, **fields}) + "\n")


def is_loopback(host):
    if host in (None, "", "localhost", b"localhost"):
        return True
    try:
        return ipaddress.ip_address(host.decode() if isinstance(host, bytes) else host).is_loopback
    except ValueError:
        return False


def guard(event, args):
    """Blocks and records every connection but the stub's and every outside lookup, and records every program the bot starts."""
    port = None
    if event == "socket.connect" and isinstance(args[1], tuple):
        host, port = args[1][:2]
    elif event == "socket.getaddrinfo":
        host = args[0]
    elif event == "subprocess.Popen":
        argv = args[1] if isinstance(args[1], (list, tuple)) else [args[1]]
        # The program and script names only, because a later argument is the login's password.
        record("program", names=[Path(os.fsdecode(a)).name for a in argv[:2]])
        return
    else:
        return
    # Another local port can be a real service, such as the live WhatsApp sidecar.
    if not is_loopback(host) or port not in (None, STUB_PORT):
        where = f"{host}:{port}" if port else str(host)
        record("outside", host=where)
        raise ConnectionRefusedError(f"verify blocked a connection to {where}")


stub = os.environ.get("VERIFY_STUB_URL", "")
if not (ROOT / "verify_temp_copy").exists():
    refuse("this is not a temp copy that verify.py made")
if not stub.startswith("http://127.0.0.1:"):
    refuse("VERIFY_STUB_URL is not a local stub")
for name in ("CLAWD_OFFICE_URL", "SIGNUP_APP_URL", "WHATSAPP_SIDECAR_URL"):
    if os.environ.get(name) != stub:
        refuse(f"{name} is not the stub's URL")
if (ROOT / ".env").exists():
    refuse("the temp copy holds a .env file")

STUB_PORT = urlsplit(stub).port
(ROOT / "data").mkdir(exist_ok=True)
sys.addaudithook(guard)

import bot
from utils import court_offers, poll_dispatcher, roster_loop
from utils.api import backend, server
from utils.user_store import save_user_credentials, saved_login_ids


async def record_upload(log_content):
    record("upload_skipped", length=len(log_content or ""))


def tripwire(name):
    async def ran(log_content):
        record("real_upload", name=name)

    return ran


bot.upload_log_to_paste = record_upload
for name in ("_upload_github_gist", "_upload_paste_rs", "_upload_dpaste"):
    # Read first, so a renamed upload function stops the launch instead of slipping past the tripwire.
    getattr(bot, name)
    setattr(bot, name, tripwire(name))


def quiet_clock():
    """Today's real date at the wall time verify.py wrote."""
    hour, minute = map(int, CLOCK.read_text().split(":"))
    return bot.now_eastern().replace(hour=hour, minute=minute, second=0, microsecond=0)


class RosterClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return quiet_clock()


real_quiet_error = backend.quiet_error
backend.quiet_error = lambda now=None: real_quiet_error(now or quiet_clock())
roster_loop.datetime = RosterClock

for loop in (
    poll_dispatcher.dispatch_due_polls,
    poll_dispatcher.relay_app_outbox,
    poll_dispatcher.sync_group_members,
    roster_loop.sync_rosters,
    court_offers.watch_offer_claims,
):
    loop.seconds = LOOP_SECONDS

if "--break-scheduler" in sys.argv:
    bot.check_schedules.start = lambda: record("scheduler_not_started")

user = next(iter(bot.ADMIN_USER_IDS))
if not saved_login_ids():
    save_user_credentials(user, os.environ["VERIFY_EMAIL"], os.environ["VERIFY_PASSWORD"])

(ROOT / "data" / "verify_routes.json").write_text(json.dumps([[m, p.pattern] for m, p, _ in server.ROUTES]))
bot.main()
