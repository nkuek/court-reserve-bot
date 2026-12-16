"""Run the Python that scripts/autodeploy.sh runs on a failed deploy, against a stub board and a stub Discord.

notify_failure's snippet sends the Discord notice, then the Clawd Office alert, and exits non-zero only
when the Discord notice failed. test_autodeploy_sidecar stubs python, so it never runs the snippet.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SNIPPET = re.search(r"\"\$PYTHON\" -c '(.*?)' \"\$1\"", (ROOT / "scripts" / "autodeploy.sh").read_text(), re.S).group(1)

STUB_DISCORD = '''import os


def send_discord_notification(message, title=None, success=True):
    if os.environ.get("DISCORD_DOWN"):
        raise RuntimeError("webhook down")
    with open(os.environ["NOTICES"], "a") as f:
        f.write(f"{title}: {message}\\n")
'''


class Board:
    """A stub Clawd Office board that answers each alert POST with status and keeps the bodies."""

    def __init__(self, status):
        self.alerts = []
        board = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                board.alerts.append((self.path, self.headers["Authorization"], json.loads(body)))
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class NotifyFailureTest(unittest.TestCase):
    def run_snippet(self, board_status, discord_down=False):
        board = Board(board_status)
        self.addCleanup(board.close)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "utils").mkdir()
        (tmp / "utils" / "__init__.py").write_text("")
        shutil.copy(ROOT / "utils" / "alerts.py", tmp / "utils" / "alerts.py")
        (tmp / "utils" / "discord.py").write_text(STUB_DISCORD)
        (tmp / ".env").write_text(f"CLAWD_OFFICE_URL=http://127.0.0.1:{board.srv.server_address[1]}\nCLAWD_OFFICE_COURT_TOKEN=tok\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAWD_OFFICE")}
        env["NOTICES"] = str(tmp / "notices")
        if discord_down:
            env["DISCORD_DOWN"] = "1"
        proc = subprocess.run([sys.executable, "-c", SNIPPET, "git pull failed"], cwd=tmp, env=env,
                              capture_output=True, text=True, timeout=60)
        notices = (tmp / "notices").read_text() if (tmp / "notices").exists() else ""
        return proc, notices, board.alerts

    def assert_one_alert(self, alerts):
        [(path, auth, alert)] = alerts
        self.assertEqual((path, auth), ("/api/court/alerts", "Bearer tok"))
        self.assertEqual((alert["kind"], alert["title"], alert["body"]), ("info", "Bot auto-deploy failed", "git pull failed"))

    def test_both_notices_go_out(self):
        proc, notices, alerts = self.run_snippet(200)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(notices, "Bot auto-deploy failed: git pull failed\n")
        self.assertIn("Clawd Office alert sent", proc.stdout)
        self.assert_one_alert(alerts)

    def test_a_failed_discord_notice_still_sends_the_alert_and_fails_the_step(self):
        proc, notices, alerts = self.run_snippet(200, discord_down=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("webhook down", proc.stderr)
        self.assertIn("Clawd Office alert sent", proc.stdout)
        self.assert_one_alert(alerts)

    def test_a_refused_alert_only_logs_a_line(self):
        proc, notices, alerts = self.run_snippet(500)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(notices, "Bot auto-deploy failed: git pull failed\n")
        self.assertIn("Clawd Office alert not sent: the board did not accept it", proc.stderr)
        self.assert_one_alert(alerts)


if __name__ == "__main__":
    unittest.main()
