"""bot.py as a real process: no Discord token, the discord library blocked, a stub court_booking.py, and a stub board."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography.fernet import Fernet

from constants import now_eastern

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "test-token"
USER = 4242
DEADLINE_S = 45

# Books nothing: it writes down its flags and prints the result line that a won court prints.
STUB_BOOKING = """
import json, sys
from pathlib import Path
flags = [a if a != "stub-password" else "***" for a in sys.argv[1:]]
Path("data/stub_run.json").write_text(json.dumps(flags))
print("===RESULT_JSON===" + json.dumps({"success": True, "date": "%s", "court": "Pickleball Court #7A (Bubble B)", "court_short": "#7A"}) + "===END_RESULT_JSON===")
"""

# Saves a login and a one-time schedule due in four seconds, then runs the program as python bot.py does.
# A finished scheduled run uploads its log to a public paste site, so the test turns that off.
LAUNCH = """
import sys
sys.modules["discord"] = None
from datetime import timedelta
import bot
from utils.user_store import save_user_credentials

async def no_upload(log_content):
    return None

bot.upload_log_to_paste = no_upload
save_user_credentials(%d, "me@example.com", "stub-password")
due = bot.now_eastern().replace(tzinfo=None) + timedelta(seconds=4)
bot.save_schedule(discord_id=%d, task_type="book", day_of_week=due.weekday(), hour=due.hour, minute=due.minute,
                  params={"booking_time": "21:00", "duration": 2.0, "court": "5C,7A"}, run_at=due.isoformat(), one_time=True)
bot.main()
"""


class StubSites(BaseHTTPRequestHandler):
    """The board and the sign-up app on one port."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        self.server.posts.append((self.path, body))
        self.reply()

    def do_GET(self):
        self.reply()

    def reply(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


class BotProcessTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        for path in ROOT.glob("*.py"):
            shutil.copy(path, self.repo)
        shutil.copytree(ROOT / "utils", self.repo / "utils", ignore=shutil.ignore_patterns("__pycache__"))
        self.day = (now_eastern() + timedelta(days=3)).strftime("%Y-%m-%d")
        (self.repo / "court_booking.py").write_text(STUB_BOOKING % self.day)
        (self.repo / "launch.py").write_text(LAUNCH % (USER, USER))

        self.sites = ThreadingHTTPServer(("127.0.0.1", 0), StubSites)
        self.sites.posts = []
        threading.Thread(target=self.sites.serve_forever, daemon=True).start()
        self.addCleanup(self.sites.server_close)
        self.addCleanup(self.sites.shutdown)

    def start_bot(self):
        url = f"http://127.0.0.1:{self.sites.server_port}"
        env = {
            "PATH": os.environ["PATH"], "HOME": str(self.repo), "PYTHONUNBUFFERED": "1",
            "ENCRYPTION_KEY": Fernet.generate_key().decode(), "ADMIN_USER_IDS": str(USER),
            "COURTBOT_API_TOKEN": TOKEN, "COURTBOT_API_HOST": "127.0.0.1", "COURTBOT_API_PORT": "0",
            "CLAWD_OFFICE_URL": url, "CLAWD_OFFICE_COURT_TOKEN": "t",
            "SIGNUP_APP_URL": url, "SIGNUP_BOT_TOKEN": "t", "SIGNUP_BOOKER_NAME": "Me",
        }
        self.log = self.repo / "bot.log"
        with self.log.open("w") as out:
            proc = subprocess.Popen([sys.executable, "launch.py"], cwd=self.repo, env=env, stdout=out, stderr=subprocess.STDOUT)

        def stop():
            proc.terminate()
            proc.wait(10)

        self.addCleanup(stop)
        return proc

    def wait_for(self, what, pred):
        deadline = time.monotonic() + DEADLINE_S
        while time.monotonic() < deadline:
            value = pred()
            if value:
                return value
            if self.proc.poll() is not None:
                break
            time.sleep(0.05)
        self.fail(f"no {what}. The bot's log:\n{self.log.read_text()[-3000:]}")

    def get(self, path):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers={"Authorization": f"Bearer {TOKEN}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def alerts(self):
        return {body["kind"]: body for path, body in list(self.sites.posts) if path == "/api/court/alerts"}

    def test_a_due_schedule_books_records_a_prompt_and_alerts_the_board(self):
        self.proc = self.start_bot()
        self.port = self.wait_for("API", lambda: (m := re.search(r"HTTP API listening on 127\.0\.0\.1:(\d+)", self.log.read_text())) and m[1])
        self.assertIs(self.get("/health")["ok"], True)

        ran = self.repo / "data" / "stub_run.json"
        self.wait_for("booking run", ran.exists)
        prompt = self.wait_for("prompt alert", lambda: self.alerts().get("prompt"))
        flags = json.loads(ran.read_text())
        self.assertEqual(flags[flags.index("--email") + 1], "me@example.com")
        self.assertEqual(flags[flags.index("--password") + 1], "***")
        self.assertEqual(flags[flags.index("--courts") + 1], "5C,7A")

        self.assertEqual(prompt["prompt_id"], f"{self.day}-7A")
        self.assertIn("Booked 7A", prompt["title"])
        self.assertNotIn("booking_ok", self.alerts())
        self.assertEqual([p["id"] for p in self.get("/prompts")], [f"{self.day}-7A"])
        self.assertEqual([(t["status"], t["schedule_id"]) for t in self.get("/tasks")], [("done", 1)])
        self.wait_for("cleanup of the one-time schedule", lambda: self.get("/schedules") == [])
        self.assertIsNone(self.proc.poll())
        self.assertIn("All 1 CourtReserve login(s) that bookings use can be read", self.log.read_text())
        self.assertNotIn("stub-password", self.log.read_text())


if __name__ == "__main__":
    unittest.main()
