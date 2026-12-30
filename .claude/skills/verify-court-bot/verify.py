#!/usr/bin/env python3
"""Runs the real bot.py in a temp copy against local stubs and proves what the Courts panel, the scheduler, and the loops do.

Usage:
    verify.py                    every check
    verify.py --doctor           only whether this checkout can run them
    verify.py --break-scheduler  prove that the checks catch a dead scheduler: due-booking must fail
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

SKILL = Path(__file__).resolve().parent
ROOT = SKILL.parents[2]
EASTERN = ZoneInfo("America/New_York")
# With the doctor's 30 seconds, a run stays inside 5 minutes.
RUN_CAP_S = 270
WAIT_S = 30
# Longer than two passes of a loop, which launch.py runs every second.
SETTLE_S = 2.5
# The time a restarted bot gets to import and start its timers before the booking is due.
DUE_IN_S = 10
# Room for a busy machine to start court_booking.py.
LATE_S = 5

TOKEN = "verify-token"
USER = 4242
EMAIL = "verify@example.com"
PASSWORD = "verify-password-never-logged"
BOOKER = "Verify Booker"
GROUP = "verify-group@g.us"

# Every route in utils/api/server.py ROUTES is in exactly one of these two tables. The key is its method and pattern.
COVERED = {
    ("GET", "/availability"),
    ("POST", "/book"),
    ("GET", "/tasks"),
    ("GET", "/prompts"),
    ("GET", "/schedules"),
    ("POST", "/schedules"),
    ("POST", "/schedules/([^/]+)/(pause|resume|skip|cancel)"),
    ("DELETE", "/schedules/([^/]+)"),
    ("GET", "/courts/players"),
    ("GET", "/courts"),
}
SKIPPED = {
    ("POST", "/tasks/([^/]+)/cancel"): "needs a run that is still going, and the stub booking ends at once",
    ("POST", "/prompts/([^/]+)"): "prompt answers change the sign-up app and CourtReserve",
    ("POST", "/courts/cancel"): "cancels a reservation in CourtReserve",
    ("POST", "/courts/handoff"): "moves a reservation in CourtReserve",
    ("POST", "/courts/leave"): "changes the sign-up app",
}


class CheckFailed(Exception):
    pass


class Stop(BaseException):
    """The time cap or a signal. A BaseException, so no check can swallow it."""


def expect(what, got, want):
    if got != want:
        raise CheckFailed(f"{what}: got {got!r}, want {want!r}")


def need(what, ok):
    if not ok:
        raise CheckFailed(what)


def settle(seconds=SETTLE_S):
    """Waits for something that must not happen, such as a second post. There is no event to poll for."""
    time.sleep(seconds)  # flake-lint: proves that a call never arrives


def find_python():
    """The checkout's own venv, else the one .task-gate names. A clean checkout has no .venv, because git ignores it."""
    tried = [ROOT / ".venv/bin/python"]
    gate = ROOT / ".task-gate"
    if gate.exists():
        tried += [Path(p) for p in re.findall(r"^(/\S+/python\S*)", gate.read_text(), re.M)]
    for python in tried:
        if python.exists():
            return python
    sys.exit(
        "No interpreter with the bot's packages. Looked for:\n  " + "\n  ".join(map(str, tried))
        + f"\nSet one up:\n  cd {ROOT} && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
    )


def doctor(python):
    probe = "import aiohttp, cryptography, dotenv, playwright, sys; print(sys.version.split()[0])"
    out = subprocess.run([str(python), "-c", probe], capture_output=True, text=True, timeout=30)
    if out.returncode:
        sys.exit(f"{python} cannot import the bot's packages: {out.stderr.strip().splitlines()[-1]}\nRun: {python} -m pip install -r {ROOT}/requirements.txt")
    git = subprocess.run(["git", "status", "--porcelain", "--branch"], cwd=ROOT, capture_output=True, text=True)
    sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    dirty = len([ln for ln in git.stdout.splitlines() if not ln.startswith("##")])
    print(f"checkout  {ROOT} at {sha or 'unknown'}, {dirty} uncommitted file(s)")
    print(f"python    {python} ({out.stdout.strip()})")


class Stub(ThreadingHTTPServer):
    """Clawd Office, the sign-up app, and the WhatsApp sidecar on one local port."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), StubHandler)
        self.lock = threading.Lock()
        self.requests = []
        self.unknown = []
        self.rosters = []
        self.lineups = []
        self.offers = []
        self.messages = []
        self.members = [{"id": "1@lid", "phone": "15550001234", "name": "Pat"}, {"id": "2@lid", "phone": "15550005678", "name": None}]
        self.url = f"http://127.0.0.1:{self.server_port}"

    def seen(self, method, path):
        with self.lock:
            return [r for r in self.requests if r["method"] == method and r["path"] == path]

    def alerts(self, kind):
        return [r["body"] for r in self.seen("POST", "/api/court/alerts") if r["body"]["kind"] == kind]

    def answer(self, method, path, query, body):
        """The reply each real service gives, or None for a request the stub does not know."""
        if (method, path) == ("POST", "/api/court/alerts"):
            return {"ok": True}
        # The sign-up app
        if (method, path) == ("GET", "/api/bot/outbox"):
            return {"lineups": list(self.lineups), "notices": [], "offers": list(self.offers)}
        if method == "POST" and re.fullmatch(r"/api/bot/lineups/[^/]+/posted", path):
            self.lineups = [x for x in self.lineups if x["sessionId"] != path.split("/")[4]]
            return {"ok": True}
        if (method, path) == ("POST", "/api/bot/offers/posted"):
            self.offers = []
            return {"ok": True}
        if (method, path) == ("GET", "/api/bot/rosters"):
            return {"sessions": list(self.rosters)}
        if (method, path) == ("GET", "/api/bot/cancellations"):
            return {"cancellations": []}
        if (method, path) == ("GET", "/api/bot/post"):
            return {"text": f"Sign up for {query['date']}"}
        if (method, path) == ("POST", "/api/bot/members"):
            return {"count": len(body["members"])}
        if (method, path) == ("POST", "/api/bot/courts/takeover"):
            return {"court": {"court": body["court"], "bookedBy": body["name"]}, "crName": "Patricia Doe"}
        if (method, path) in (("POST", "/api/bot/rosters/result"), ("POST", "/api/bot/courts/handoff")):
            return {"ok": True}
        if (method, path) == ("GET", "/api/bot/courts"):
            row = {"date": query["from"], "start": "21:00", "end": "23:00", "takenBy": None, "offered": False, "players": 4, "waitlist": 0}
            return {"courts": [{**row, "court": "7A", "bookedBy": BOOKER}, {**row, "court": "8A", "bookedBy": "Someone Else"}]}
        if (method, path) == ("GET", "/api/bot/players"):
            return {"players": [{"name": BOOKER, "crName": BOOKER}, {"name": "Pat", "crName": "Patricia Doe"}, {"name": "Lee", "crName": "", "waitlisted": True}]}
        # The WhatsApp sidecar
        if (method, path) in (("POST", "/send-message"), ("POST", "/send-poll")):
            return {"id": f"sent-{len(self.requests)}", "pinned": True}
        if (method, path) == ("GET", "/group-members"):
            return self.members
        if (method, path) == ("GET", "/messages"):
            return [m for m in self.messages if m["at"] > int(query["since"])]
        return None


class StubHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def handle_any(self, method):
        url = urlsplit(self.path)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        with self.server.lock:
            self.server.requests.append({"method": method, "path": url.path, "query": query, "body": body})
            reply = self.server.answer(method, url.path, query, body)
            if reply is None:
                self.server.unknown.append(f"{method} {url.path}")
        self.send_response(404 if reply is None else 200)
        self.end_headers()
        self.wfile.write(json.dumps({"error": "unknown"} if reply is None else reply).encode())

    def log_message(self, *args):
        pass


class Run:
    def __init__(self, python, break_scheduler, evidence):
        self.python, self.break_scheduler, self.evidence = python, break_scheduler, evidence
        self.repo = Path(tempfile.mkdtemp(prefix="verify-court-bot-"))
        self.data = self.repo / "data"
        self.results = []
        self.transcript = []
        self.called = set()
        self.proc = None
        self.pgids = []
        self.boots = 0
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.stub = None

    # Set up and take down

    def prepare(self):
        for path in ROOT.glob("*.py"):
            shutil.copy(path, self.repo)
        shutil.copytree(ROOT / "utils", self.repo / "utils", ignore=shutil.ignore_patterns("__pycache__"))
        for path in (SKILL / "stubs").glob("*.py"):
            need(f"{path.name} has no script to stand in for", (ROOT / path.name).exists())
            shutil.copy(path, self.repo)
        shutil.copy(SKILL / "launch.py", self.repo / "verify_launch.py")
        (self.repo / "verify_temp_copy").touch()
        self.data.mkdir()
        # The roster loop reads the clock on its first pass, right at the start.
        self.clock("12:00")
        self.stub = Stub()
        threading.Thread(target=self.stub.serve_forever, daemon=True).start()
        # Built from nothing, so no setting of the person who runs this reaches the bot.
        self.env = {
            "PATH": "/usr/bin:/bin", "HOME": str(self.repo), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "NO_PROXY": "127.0.0.1", "ENCRYPTION_KEY": base64.urlsafe_b64encode(os.urandom(32)).decode(),
            "ADMIN_USER_IDS": str(USER), "VERIFY_EMAIL": EMAIL, "VERIFY_PASSWORD": PASSWORD, "VERIFY_STUB_URL": self.stub.url,
            "COURTBOT_API_TOKEN": TOKEN, "COURTBOT_API_HOST": "127.0.0.1", "COURTBOT_API_PORT": "0",
            "CLAWD_OFFICE_URL": self.stub.url, "CLAWD_OFFICE_COURT_TOKEN": "verify",
            "SIGNUP_APP_URL": self.stub.url, "SIGNUP_BOT_TOKEN": "verify", "SIGNUP_BOOKER_NAME": BOOKER,
            "WHATSAPP_GROUP_JID": GROUP, "WHATSAPP_SIDECAR_URL": self.stub.url,
        }

    def boot(self):
        self.boots += 1
        self.log = self.data / f"bot-{self.boots}.log"
        argv = [str(self.python), "verify_launch.py"] + (["--break-scheduler"] if self.break_scheduler else [])
        with self.log.open("w") as out:
            # Its own process group, so stopping it also stops the scripts it started.
            self.proc = subprocess.Popen(argv, cwd=self.repo, env=self.env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        self.pgids.append(self.proc.pid)
        self.note(f"$ python bot.py    (boot {self.boots}, pid {self.proc.pid})")
        found = self.wait("the line 'HTTP API listening' in the bot's log", lambda: re.search(r"HTTP API listening on 127\.0\.0\.1:(\d+)", self.log.read_text()))
        self.port = int(found[1])

    def stop_bot(self):
        if self.proc is None:
            return
        self.kill_group(self.proc.pid, signal.SIGTERM)
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            pass
        self.kill_group(self.proc.pid, signal.SIGKILL)
        self.proc.wait(5)
        self.proc = None

    @staticmethod
    def kill_group(pgid, sig):
        try:
            os.killpg(pgid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            # macOS answers PermissionError for a group whose last member has exited and is not reaped yet.
            return False

    def close(self):
        """Stops the bot, saves the evidence, and deletes the temp copy. Returns what was left behind."""
        try:
            self.stop_bot()
            if self.stub:
                self.stub.shutdown()
                self.stub.server_close()
            for path in list(self.data.glob("bot-*.log")) + list(self.data.glob("*.jsonl")):
                shutil.copy(path, self.evidence)
            if self.stub:
                (self.evidence / "stub-requests.jsonl").write_text("".join(json.dumps(r) + "\n" for r in self.stub.requests))
        finally:
            # A full disk must not keep the temp copy, which holds the run's login and key.
            shutil.rmtree(self.repo, ignore_errors=True)
        left = [f"process group {pgid}" for pgid in self.pgids if self.kill_group(pgid, 0)]
        return left + ([str(self.repo)] if self.repo.exists() else [])

    # Talking to the bot

    def note(self, line):
        self.transcript.append(line)

    def call(self, method, path, body=None, token=TOKEN):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=20) as r:
                status, reply = r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            status, reply = e.code, json.loads(e.read())
        self.note(f"$ {method} {path}{' ' + json.dumps(body) if body is not None else ''} -> {status}\n  {json.dumps(reply)}")
        if status == 200:
            bare = urlsplit(path).path
            self.called |= {(m, p) for m, p in COVERED if m == method and re.fullmatch(p, bare)}
        return status, reply

    def ok(self, method, path, body=None):
        status, reply = self.call(method, path, body)
        need(f"{method} {path} answered {status}: {reply}", status == 200)
        return reply

    def wait(self, what, pred, seconds=WAIT_S):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = pred()
            if value:
                return value
            if self.proc.poll() is not None:
                raise CheckFailed(f"the bot exited with {self.proc.returncode} before {what}: {self.log.read_text()[-1500:]}")
            time.sleep(0.05)
        raise CheckFailed(f"waited {seconds}s for {what}")

    def rows(self, sql, *args):
        db = sqlite3.connect(self.data / "users.db", timeout=10)
        db.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in db.execute(sql, args)]
        finally:
            db.close()

    def schedule_row(self, sid):
        return next(iter(self.rows("SELECT * FROM schedules WHERE id = ?", sid)), None)

    def jsonl(self, name):
        path = self.data / name
        return [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []

    def clock(self, hhmm):
        """Sets the time that the quiet window sees. A rename, so the bot never reads half a file."""
        draft = self.data / "verify_clock.new"
        draft.write_text(hhmm)
        draft.rename(self.data / "verify_clock.txt")
        self.note(f"# The quiet window's clock now reads {hhmm} Eastern")

    # Running checks

    def check(self, name, fn, needs=()):
        blocked = [n for n in needs if dict((r["name"], r["status"]) for r in self.results).get(n) != "PASS"]
        started = time.monotonic()
        self.note(f"\n## {name}")
        if blocked:
            status, detail = "BLOCKED", f"needs {', '.join(blocked)}"
        else:
            try:
                status, detail = "PASS", fn() or ""
            except CheckFailed as e:
                status, detail = "FAIL", str(e)
            except Exception as e:
                status, detail = "FAIL", f"{type(e).__name__}: {e}"
                self.note(traceback.format_exc())
        self.results.append({"name": name, "status": status, "detail": detail, "seconds": round(time.monotonic() - started, 1)})
        line = f"{status:<8}{name:<24}{detail}"
        self.note(line)
        print(line, flush=True)


def eastern_day(ahead):
    return (datetime.now(EASTERN) + timedelta(days=ahead)).strftime("%Y-%m-%d")


def weekday(ahead):
    return (datetime.now(EASTERN) + timedelta(days=ahead)).strftime("%A").lower()


def flag_value(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


def run_checks(run):
    stub = run.stub
    once = {}

    def start():
        run.boot()
        expect("GET /health", run.ok("GET", "/health"), {"ok": True, "version": "unknown"})
        return "the real bot.py answers GET /health"

    def auth():
        for token in (None, "wrong"):
            status, body = run.call("GET", "/schedules", token=token)
            expect(f"token {token}", (status, body.get("error")), (401, "unauthorized"))
        return "401 with no token and with a wrong one"

    def schedule_create():
        play, opens = eastern_day(8), eastern_day(2)
        made = run.ok("POST", "/schedules", {"kind": "once", "date": play, "time": "21:00", "duration": 2, "courts": ["5C", "7A"]})
        row = run.schedule_row(made["id"])
        expect("stored run time", row["run_at"], f"{opens}T20:55:00")
        expect("stored params", json.loads(row["params"]), {"booking_time": "21:00", "duration": 2.0, "court": "5C,7A", "private": False})
        expect("GET /schedules", [(s["id"], s["date"], s["courts"]) for s in run.ok("GET", "/schedules")], [(made["id"], play, ["5C", "7A"])])
        once.update(id=made["id"], play=play)
        return f"play {play} 21:00 is stored to run {row['run_at']}"

    def schedule_actions():
        # Due in three days, so neither its reminder nor its run comes up during the checks.
        body = {"kind": "book", "day": weekday(3 + 6), "time": "20:00", "duration": 1.5, "courts": ["7B"]}
        first, second = run.ok("POST", "/schedules", body)["id"], run.ok("POST", "/schedules", body)["id"]
        expect("paused", run.ok("POST", f"/schedules/{first}/pause", {})["paused"], True)
        expect("enabled after pause", run.schedule_row(first)["enabled"], 0)
        expect("paused after resume", run.ok("POST", f"/schedules/{first}/resume", {})["paused"], False)
        expect("enabled after resume", run.schedule_row(first)["enabled"], 1)
        for sid, action in ((first, "skip"), (second, "cancel")):
            expect(f"skip_next before {action}", run.schedule_row(sid)["skip_next"], 0)
            expect(f"skip_next after {action}", run.ok("POST", f"/schedules/{sid}/{action}", {})["skip_next"], True)
            expect(f"stored skip_next after {action}", run.schedule_row(sid)["skip_next"], 1)
        for sid in (first, second):
            run.ok("DELETE", f"/schedules/{sid}")
            expect("row after delete", run.schedule_row(sid), None)
        left = [s["id"] for s in run.ok("GET", "/schedules")]
        need(f"a deleted schedule is still listed: {left}", not {first, second} & set(left))
        return "pause, resume, skip, cancel, and delete each change the stored row"

    def booked_task(body, want_flags):
        before = len(run.jsonl("stub_booking.jsonl"))
        task_id = run.ok("POST", "/book", body)["task_id"]
        run.wait(f"task {task_id} to end", lambda: any(t["id"] == task_id and t["status"] != "running" for t in run.ok("GET", "/tasks")))
        task = next(t for t in run.ok("GET", "/tasks") if t["id"] == task_id)
        expect("task status", task["status"], "done")
        runs = run.jsonl("stub_booking.jsonl")[before:]
        expect("court_booking.py runs", len(runs), 1)
        argv = runs[0]["argv"]
        expect("court_booking.py flags", {k: flag_value(argv, k) for k in want_flags}, want_flags)
        expect("the saved login reached the run", (flag_value(argv, "--email"), runs[0]["has_password"]), (EMAIL, True))
        alert = run.wait("the booking_ok alert", lambda: next((a for a in stub.alerts("booking_ok") if a["id"] == f"task-{task_id}"), None))
        return argv, alert

    def book():
        run.clock("12:00")
        body = {"date": eastern_day(2), "time": "19:00", "duration": 1.5, "courts": ["7B"], "private": True, "wait": False}
        argv, alert = booked_task(body, {"--date": "+2d", "--time": "19:00", "--duration": "1.5", "--court": "Pickleball Court #7B (Bubble B)"})
        need("--private and --no-wait reach the run", {"--private", "--no-wait"} <= set(argv))
        expect("alert title", alert["title"], "Booked court 7B")
        settle(0.5)
        expect("prompts for a private booking", run.ok("GET", "/prompts"), [])
        return "POST /book runs court_booking.py, lists the task, and alerts Clawd Office"

    def quiet_window():
        body = {"date": eastern_day(1), "time": "19:00", "duration": 1, "private": True}
        before = len(run.jsonl("stub_booking.jsonl")), len(run.jsonl("stub_slots.jsonl"))
        for inside, end in (("19:40", "20:15"), ("20:14", "20:15"), ("20:40", "21:15"), ("21:14", "21:15")):
            run.clock(inside)
            for reply in (run.call("POST", "/book", body), run.call("GET", f"/availability?date={eastern_day(1)}")):
                expect(f"at {inside}", (reply[0], reply[1].get("error")), (409, "quiet_window"))
                need(f"retry_at is not {end}: {reply[1]}", f"T{end}:00" in reply[1].get("retry_at", ""))
        expect("scripts run inside the window", (len(run.jsonl("stub_booking.jsonl")), len(run.jsonl("stub_slots.jsonl"))), before)
        for outside, ahead in (("19:39", 1), ("20:15", 2), ("20:39", 3), ("21:15", 4)):
            run.clock(outside)
            booked_task({**body, "date": eastern_day(ahead)}, {"--date": f"+{ahead}d"})
            # Two dates, because the bot caches each date's answer for a minute.
            slots = run.ok("GET", f"/availability?date={eastern_day(ahead)}")["slots"]
            expect(f"slots at {outside}", slots, [{"time": "20:30", "courts": ["5C"]}, {"time": "21:00", "courts": ["5C", "7A"]}])
        return "409 at 19:40, 20:14, 20:40, and 21:14, normal at 19:39, 20:15, 20:39, and 21:15"

    def courts():
        day = eastern_day(1)
        rows = run.ok("GET", f"/courts?from={day}&to={day}")["courts"]
        expect("GET /courts", [(r["court"], r["mine"]) for r in rows], [("7A", True), ("8A", False)])
        expect("range asked of the sign-up app", stub.seen("GET", "/api/bot/courts")[-1]["query"], {"from": day, "to": day})
        players = run.ok("GET", f"/courts/players?date={day}&court=7A")["players"]
        want = [{"name": "Pat", "crName": "Patricia Doe", "waitlisted": False}, {"name": "Lee", "crName": "Lee", "waitlisted": True}]
        expect("GET /courts/players", players, want)
        return "marks the booker's courts and lists who can take one"

    # Each loop's work appears after its first pass, so the check also proves that the loop comes back.

    def poll_dispatcher():
        settle(1.5)
        day = eastern_day(3)
        seed = (
            "import sys; from datetime import datetime, timezone; from utils.poll_queue import enqueue_post; "
            "print(enqueue_post(sys.argv[1], datetime.now(timezone.utc), sys.argv[2]))"
        )
        out = subprocess.run([str(run.python), "-c", seed, day, GROUP], cwd=run.repo, env=run.env, capture_output=True, text=True, timeout=60)
        expect("queued the post", (out.stdout.strip(), out.returncode), ("True", 0))

        def posts():
            return [r["body"] for r in stub.seen("POST", "/send-message") if r["body"]["text"] == f"Sign up for {day}"]

        run.wait("the group post", posts)
        settle()
        expect("group posts", posts(), [{"text": f"Sign up for {day}", "mentions": [], "to": GROUP, "pinSeconds": 7 * 24 * 3600}])
        db = sqlite3.connect(run.data / "polls.db", timeout=10)
        sent = db.execute("SELECT sent_at IS NOT NULL, attempts FROM polls").fetchall()
        db.close()
        expect("queue row", sent, [(1, 1)])
        return "sends one due sign-up post to the group, once"

    def outbox_relay():
        run.wait("a first read of the outbox", lambda: stub.seen("GET", "/api/bot/outbox"))
        text = "Lineup: @1 on 7A"
        stub.lineups = [{"sessionId": "s1", "date": eastern_day(1), "text": text, "mentions": ["1@lid"]}]
        run.wait("the lineup marked posted", lambda: stub.seen("POST", "/api/bot/lineups/s1/posted"))
        settle()
        sent = [r["body"] for r in stub.seen("POST", "/send-message") if r["body"]["text"] == text]
        expect("lineup posts", sent, [{"text": text, "mentions": ["1@lid"]}])
        return "posts a final lineup to the group, once"

    def member_sync():
        pushes = run.wait("a second member sync", lambda: (p := stub.seen("POST", "/api/bot/members"))[1:] and p)
        expect("members sent", pushes[-1]["body"], {"members": [{"id": "1@lid", "label": "Pat"}, {"id": "2@lid", "label": "••5678"}]})
        return "shares member names, and only four digits of a number"

    def roster_loop():
        day = eastern_day(2)
        players = [{"name": "Pat", "crName": "Patricia Doe"}]
        run.wait("a first read of the rosters", lambda: stub.seen("GET", "/api/bot/rosters"))
        run.clock("19:55")
        settle(1.5)
        before = len(stub.seen("GET", "/api/bot/rosters"))
        stub.rosters = [{"date": day, "courts": [{"court": "7A", "bookedBy": BOOKER, "players": players}, {"court": "8A", "bookedBy": "Someone Else", "players": players}]}]
        settle()
        expect("roster reads inside the quiet window", len(stub.seen("GET", "/api/bot/rosters")) - before, 0)
        run.clock("12:00")
        run.wait("the roster result", lambda: stub.seen("POST", "/api/bot/rosters/result"))
        settle()
        expect("roster_sync.py jobs", [j for j in run.jsonl("stub_roster.jsonl") if "players" in j], [{"date": day, "court": "7A", "players": players}])
        results = [r["body"] for r in stub.seen("POST", "/api/bot/rosters/result")]
        expect("results sent", results, [{"date": day, "court": "7A", "status": "edited", "problems": [], "error": ""}])
        return "copies the booker's lineup once, and waits out the quiet window"

    def court_offers():
        day = eastern_day(1)
        offer = {"date": day, "start": "21:00", "cutoff": f"{day}T15:00", "text": "Short court. Reply take 8B.", "courts": [{"court": "8B", "phrase": "take 8B"}]}
        stub.offers = [offer]
        run.wait("the offer marked posted", lambda: stub.seen("POST", "/api/bot/offers/posted"))
        settle(0.1)
        now = int(time.time() * 1000)
        stub.messages = [
            {"at": now, "id": "m1", "from": "1@lid", "fromAlt": None, "name": "Pat", "text": "Take 8b please"},
            {"at": now + 1, "id": "m2", "from": "2@lid", "fromAlt": None, "name": "Lee", "text": "I would take 8BC"},
        ]
        run.wait("the hand-off recorded in the sign-up app", lambda: stub.seen("POST", "/api/bot/courts/handoff"))
        settle()
        claims = [r["body"] for r in stub.seen("POST", "/api/bot/courts/takeover")]
        expect("takeovers", claims, [{"date": day, "start": "21:00", "court": "8B", "name": "Pat", "wa": "1@lid"}])
        moves = [j for j in run.jsonl("stub_roster.jsonl") if j.get("action") == "transfer"]
        expect("CourtReserve transfers", moves, [{"action": "transfer", "date": day, "court": "8B", "to": "Patricia Doe"}])
        texts = [r["body"]["text"] for r in stub.seen("POST", "/send-message")]
        expect("group messages", (texts.count(offer["text"]), texts.count("*Pat* took *Court 8B*.")), (1, 1))
        return "posts the offer, takes the first claim, and moves the court"

    def restart():
        run.stop_bot()
        due = datetime.now(EASTERN).replace(tzinfo=None) + timedelta(seconds=DUE_IN_S)
        run.note(f"# Moved schedule {once['id']} from its own run time to {due.isoformat()}")
        once["due"] = due.replace(tzinfo=EASTERN).timestamp()
        db = sqlite3.connect(run.data / "users.db", timeout=10)
        with db:
            db.execute(
                "UPDATE schedules SET run_at = ?, day_of_week = ?, hour = ?, minute = ? WHERE id = ?",
                (due.isoformat(), due.weekday(), due.hour, due.minute, once["id"]),
            )
        db.close()
        # The run is due in seconds, so its reminder counts as sent before the restart.
        outbox = run.data / "alert_outbox.json"
        state = json.loads(outbox.read_text())
        once["reminder"] = f"reminder-{once['id']}-{due:%Y%m%d}"
        state["delivered"].append({"id": once["reminder"], "at": time.time()})
        outbox.write_text(json.dumps(state))
        run.boot()
        expect("schedules after a restart", [s["id"] for s in run.ok("GET", "/schedules")], [once["id"]])
        need("the saved login reads back after a restart", "login(s) that bookings use can be read" in run.wait("the login check", lambda: (t := run.log.read_text()) and "login(s)" in t and t))
        return "the schedule and the saved login survive"

    def latest_runs():
        # Only a schedule asks for the latest open date.
        return [r for r in run.jsonl("stub_booking.jsonl") if flag_value(r["argv"], "--date") == "latest"]

    def due_booking():
        run.wait("the due schedule to start court_booking.py", latest_runs)
        run.wait("the one-time schedule to be deleted", lambda: run.schedule_row(once["id"]) is None)
        runs = latest_runs()
        expect("scheduled runs", len(runs), 1)
        # CourtReserve refuses a request sent before its window opens, so early is as wrong as late.
        late = runs[0]["at"] - once["due"]
        need(f"the run started {late:+.1f}s from its due time, want 0 to {LATE_S}s after it", 0 <= late <= LATE_S)
        want = {"--time": "21:00", "--duration": "2.0", "--courts": "5C,7A", "--email": EMAIL}
        expect("court_booking.py flags", {k: flag_value(runs[0]["argv"], k) for k in want}, want)
        need("--no-wait and a password reach the run", "--no-wait" in runs[0]["argv"] and runs[0]["has_password"])
        tasks = [(t["status"], t["schedule_id"]) for t in run.ok("GET", "/tasks")]
        expect("GET /tasks", tasks, [("done", once["id"])])
        return f"the schedule made through the API ran {late:.1f}s after its due time"

    def due_alerts():
        pid = f"{eastern_day(6)}-5C"
        prompt = run.wait("the prompt alert", lambda: next(iter(stub.alerts("prompt")), None))
        expect("prompt alert", (prompt["prompt_id"], [a["id"] for a in prompt["actions"]]), (pid, ["playing", "cant_play"]))
        day = datetime.strptime(eastern_day(6), "%Y-%m-%d")
        expect("alert title", prompt["title"], f"Booked 5C, {day:%a %-m/%-d} at 9 PM. Are you playing?")
        expect("the alert it replaces", prompt.get("replaces"), once["reminder"])
        settle()
        expect("prompt alerts", len(stub.alerts("prompt")), 1)
        others = [a["id"] for kind in ("booking_ok", "booking_failed") for a in stub.alerts(kind) if a["id"].startswith(f"task-sched-{once['id']}-")]
        expect("other alerts for the run", others, [])
        expect("GET /prompts", [(p["id"], p["stage"]) for p in run.ok("GET", "/prompts")], [(pid, "playing")])
        return "Clawd Office gets one alert, which says the court is booked, asks the question, and replaces the reminder"

    def upload_replaced():
        events = run.jsonl("verify_events.jsonl")
        expect("log uploads asked for", [e["kind"] for e in events if e["kind"] == "upload_skipped"], ["upload_skipped"])
        return "the scheduled run reached the upload step, and the recorder took it"

    def no_upload():
        real = [e["name"] for e in run.jsonl("verify_events.jsonl") if e["kind"] == "real_upload"]
        expect("real uploads", real, [])
        return "no gist or paste upload function ran"

    def no_outside():
        events = run.jsonl("verify_events.jsonl")
        expect("outside connections tried", [e["host"] for e in events if e["kind"] == "outside"], [])
        programs = {" ".join(e["names"][1:2] if e["names"][0].startswith("python") else e["names"][:1]) for e in events if e["kind"] == "program"}
        extra = programs - {"court_booking.py", "check_slots.py", "roster_sync.py", "git"}
        need(f"the bot started other programs: {sorted(extra)}", not extra)
        need("no program was recorded, so the guard is not working", programs)
        expect("requests the stub does not know", sorted(set(stub.unknown)), [])
        return f"only the local stubs and {', '.join(sorted(programs))}"

    def routes():
        listed = {tuple(r) for r in json.loads((run.data / "verify_routes.json").read_text())}
        known = COVERED | set(SKIPPED)
        expect("routes in both tables", COVERED & set(SKIPPED), set())
        expect("routes in ROUTES that verify.py neither covers nor skips", sorted(listed - known), [])
        expect("routes in verify.py that ROUTES no longer has", sorted(known - listed), [])
        expect("covered routes that never answered 200", sorted(COVERED - run.called), [])
        return f"{len(COVERED)} covered, {len(SKIPPED)} skipped"

    def clean_logs():
        need("the bot is not running", run.proc and run.proc.poll() is None)
        for path in sorted(run.data.glob("bot-*.log")):
            text = path.read_text()
            need(f"{path.name} holds the saved password", PASSWORD not in text)
            bad = [ln for ln in text.splitlines() if "[ERROR]" in ln or ln.startswith("Traceback")]
            need(f"{path.name} has errors: {bad[:3]}", not bad)
        return "the bot is still up, with no error and no password in its logs"

    up = ("start",)
    run.check("start", start)
    run.check("auth", auth, up)
    run.check("schedule-create", schedule_create, up)
    run.check("schedule-actions", schedule_actions, up)
    run.check("book", book, up)
    run.check("quiet-window", quiet_window, up)
    run.check("courts", courts, up)
    run.check("loop-polls", poll_dispatcher, up)
    run.check("loop-outbox", outbox_relay, up)
    run.check("loop-members", member_sync, up)
    run.check("loop-roster", roster_loop, up)
    run.check("loop-offers", court_offers, up)
    run.check("restart", restart, ("schedule-create",))
    run.check("due-booking", due_booking, ("restart",))
    run.check("due-booking-alerts", due_alerts, ("due-booking",))
    run.check("upload-replaced", upload_replaced, ("due-booking",))
    run.check("no-upload", no_upload, up)
    run.check("no-outside-calls", no_outside, up)
    run.check("routes", routes, up)
    run.check("clean-logs", clean_logs, up)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--doctor", action="store_true", help="only check that this checkout can run")
    parser.add_argument("--break-scheduler", action="store_true", help="leave the scheduler off, so due-booking must fail")
    parser.add_argument("--evidence", type=Path, help="folder for the logs and transcript (default: a new one under /tmp/claude-scratch/verify-court-bot)")
    args = parser.parse_args()

    python = find_python()
    doctor(python)
    if args.doctor:
        return 0

    evidence = args.evidence or Path("/tmp/claude-scratch/verify-court-bot") / f"{datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}"

    try:
        evidence.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        sys.exit(f"cannot write evidence to {evidence}: {e.strerror}")

    signals = (signal.SIGALRM, signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

    def ignore_signals():
        # A signal during the cleanup must not interrupt it.
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN)

    def stop(signum, frame):
        ignore_signals()
        raise Stop(f"the {RUN_CAP_S}s cap" if signum == signal.SIGALRM else signal.Signals(signum).name)

    for sig in signals:
        signal.signal(sig, stop)
    signal.alarm(RUN_CAP_S)

    started = time.monotonic()
    stopped = None
    run = Run(python, args.break_scheduler, evidence)
    try:
        run.prepare()
        run_checks(run)
    except Stop as e:
        stopped = str(e)
    finally:
        ignore_signals()
        left = run.close()
    run.check("cleanup", lambda: expect("left behind", left, []) or "the bot is stopped and the temp copy is deleted")

    for key, why in sorted(SKIPPED.items()):
        print(f"skipped  {key[0]} {key[1]}: {why}")
    bad = [r["name"] for r in run.results if r["status"] != "PASS"]
    verdict = f"stopped by {stopped}" if stopped else f"FAILED: {', '.join(bad)}" if bad else f"PASS: {len(run.results)} checks"
    verdict += f" in {time.monotonic() - started:.0f}s"
    (evidence / "transcript.txt").write_text("\n".join(run.transcript + ["", verdict]) + "\n")
    (evidence / "results.json").write_text(json.dumps({"verdict": verdict, "checks": run.results}, indent=1))
    print(f"evidence {evidence}\n{verdict}")
    return 1 if bad or stopped else 0


if __name__ == "__main__":
    sys.exit(main())
