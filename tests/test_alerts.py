import importlib.util
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

TOKEN = "board-secret"


def wait_for(pred, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)  # flake-lint: polling interval inside a deadline loop
    return pred()


class StubBoard:
    """A board server on 127.0.0.1 that records requests and answers a chosen status."""

    def __init__(self, port=0):
        self.requests = []
        self.statuses = []  # popped one per request, then 200
        self.status_by_title = {}
        self.hold = None  # an Event the handler waits on before answering
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"null")
                outer.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                if outer.hold is not None:
                    outer.hold.wait(15)
                status = outer.status_by_title.get(body.get("title")) or (outer.statuses.pop(0) if outer.statuses else 200)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *args):
                pass

        ThreadingHTTPServer.daemon_threads = True
        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def ids(self):
        return [r["body"]["id"] for r in list(self.requests)]

    def close(self):
        if self.hold is not None:
            self.hold.set()
        self.server.shutdown()
        self.server.server_close()


class AlertsTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("utils.alerts"))
        from utils import alerts

        self.alerts = alerts
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.outbox = Path(tmp.name) / "data" / "alert_outbox.json"
        patch = lambda name, value: mock.patch.object(alerts, name, new=value).start()
        patch("OUTBOX_PATH", self.outbox)
        patch("BACKOFF_START_S", 0.05)
        patch("BACKOFF_MAX_S", 0.2)
        patch("TIMEOUT_S", 2)
        self.addCleanup(mock.patch.stopall)
        self.board = StubBoard()
        self.addCleanup(self.board.close)
        self.configure(self.board.url)
        # Registered last so it runs first: the sender stops before the stub and the patches go.
        self.addCleanup(alerts._reset_for_tests)
        alerts._reset_for_tests()

    def configure(self, url):
        env = mock.patch.dict(os.environ, {"CLAWD_OFFICE_URL": url, "CLAWD_OFFICE_COURT_TOKEN": TOKEN, "NO_PROXY": "127.0.0.1"})
        env.start()
        self.addCleanup(env.stop)

    def arrived(self, alert_id):
        return wait_for(lambda: alert_id in self.board.ids())

    def settle_behind(self, board=None):
        """Queue a sentinel and wait for it. Alerts are sent in order, so anything queued earlier has been dealt with."""
        board = board or self.board
        sentinel = self.alerts.send_alert("info", "sentinel", "x", alert_id=f"sentinel-{time.monotonic_ns()}")
        self.assertTrue(wait_for(lambda: sentinel in board.ids()))

    def test_alert_arrives_with_bearer_token_and_contract_body(self):
        self.configure(self.board.url + "/")
        actions = [{"id": "playing", "label": "I'm playing"}]
        self.alerts.send_alert("info", "Plain", "no extras", alert_id="a-plain")
        self.alerts.send_alert("prompt", "Ask", "are you in", alert_id="a-prompt", prompt_id="2030-06-12-5C", actions=actions)
        self.assertTrue(self.arrived("a-prompt"))
        plain, prompt = self.board.requests[:2]
        self.assertEqual(plain["path"], "/api/court/alerts")
        self.assertEqual(plain["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(plain["headers"]["Content-Type"], "application/json")
        self.assertEqual(plain["body"], {"id": "a-plain", "kind": "info", "title": "Plain", "body": "no extras"})
        self.assertEqual(
            prompt["body"],
            {"id": "a-prompt", "kind": "prompt", "title": "Ask", "body": "are you in", "prompt_id": "2030-06-12-5C", "actions": actions},
        )

    def test_same_id_reaches_the_board_once_even_after_delivery(self):
        self.alerts.send_alert("info", "T", "b", alert_id="dup")
        self.alerts.send_alert("info", "T", "b", alert_id="dup")
        self.assertTrue(self.arrived("dup"))
        self.alerts.send_alert("info", "T", "b", alert_id="dup")
        self.settle_behind()
        self.assertEqual(self.board.ids().count("dup"), 1)

    def test_generated_id_is_returned_and_sent(self):
        alert_id = self.alerts.send_alert("info", "T", "b")
        self.assertTrue(alert_id)
        self.assertTrue(self.arrived(alert_id))

    def test_alert_queued_while_board_is_down_arrives_later_with_same_id(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        self.configure(f"http://127.0.0.1:{port}")
        with mock.patch.object(urllib.request, "urlopen", wraps=urllib.request.urlopen) as opened:
            self.alerts.send_alert("roster", "T", "b", alert_id="late")
            self.assertTrue(wait_for(lambda: opened.call_count >= 2))
            late_board = StubBoard(port)
            self.addCleanup(late_board.close)
            self.assertTrue(wait_for(lambda: "late" in late_board.ids()))
        self.assertTrue(wait_for(lambda: not json.loads(self.outbox.read_text())["queue"]))
        self.settle_behind(late_board)
        self.assertEqual(late_board.ids().count("late"), 1)

    def fake_proxy(self):
        """A server that answers 200 to anything and records what it was asked, like an HTTP proxy would."""
        proxy = StubBoard()
        self.addCleanup(proxy.close)
        return proxy

    def closed_port(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        return port

    def test_proxy_setting_sends_the_post_through_the_proxy(self):
        proxy = self.fake_proxy()
        # configure sets NO_PROXY=127.0.0.1, so the board host must be a name.
        self.configure("http://clawd-office.test.ts.net")
        with mock.patch.dict(os.environ, {"CLAWD_OFFICE_PROXY": proxy.url}):
            self.alerts.send_alert("info", "T", "b", alert_id="via-proxy")
            self.assertTrue(wait_for(lambda: "via-proxy" in proxy.ids()))
            self.assertTrue(self.alerts.send_alert_now("info", "T2", "b2", alert_id="via-proxy-now"))
        self.assertEqual(proxy.ids(), ["via-proxy", "via-proxy-now"])
        first = proxy.requests[0]
        self.assertEqual(first["path"], "http://clawd-office.test.ts.net/api/court/alerts")
        self.assertEqual(first["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(first["body"], {"id": "via-proxy", "kind": "info", "title": "T", "body": "b"})
        self.assertEqual(self.board.requests, [])

    def test_empty_proxy_setting_posts_direct(self):
        proxy = self.fake_proxy()
        with mock.patch.dict(os.environ, {"CLAWD_OFFICE_PROXY": ""}):
            self.alerts.send_alert("info", "T", "b", alert_id="direct")
            self.assertTrue(self.arrived("direct"))
            self.settle_behind()
        self.assertEqual(self.board.requests[0]["path"], "/api/court/alerts")
        self.assertEqual(proxy.requests, [])

    def test_an_outage_logs_one_warning_with_the_cause_and_recovery_once(self):
        port = self.closed_port()
        self.configure(f"http://127.0.0.1:{port}")
        with self.assertLogs("utils.alerts", "INFO") as logs:
            with mock.patch.object(urllib.request, "urlopen", wraps=urllib.request.urlopen) as opened:
                self.alerts.send_alert("roster", "T", "b", alert_id="outage")
                self.assertTrue(wait_for(lambda: opened.call_count >= 3))
                late_board = StubBoard(port)
                self.addCleanup(late_board.close)
                self.assertTrue(wait_for(lambda: "outage" in late_board.ids()))
            self.assertTrue(wait_for(lambda: any("getting through again" in r.getMessage() for r in logs.records)))
        warnings = [r.getMessage() for r in logs.records if r.levelname == "WARNING"]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("not getting through", warnings[0])
        self.assertIn("refused", warnings[0].lower())
        self.assertNotIn("proxy", warnings[0])
        self.assertEqual(sum("getting through again" in r.getMessage() for r in logs.records), 1)

    def test_an_outage_warning_names_the_proxy_when_it_is_set(self):
        proxy_url = f"http://127.0.0.1:{self.closed_port()}"
        self.configure("http://clawd-office.test.ts.net")
        with mock.patch.dict(os.environ, {"CLAWD_OFFICE_PROXY": proxy_url}):
            with self.assertLogs("utils.alerts", "WARNING") as logs:
                with mock.patch.object(urllib.request.OpenerDirector, "open", autospec=True, side_effect=OSError("proxy down")) as opened:
                    self.alerts.send_alert("info", "T", "b", alert_id="dead-proxy")
                    self.assertTrue(wait_for(lambda: opened.call_count >= 3))
        warnings = [r.getMessage() for r in logs.records]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("not getting through", warnings[0])
        self.assertIn("proxy down", warnings[0])
        self.assertIn(proxy_url, warnings[0])

    def test_url_without_a_scheme_keeps_the_alert_until_the_url_is_fixed(self):
        with mock.patch.dict(os.environ, {"CLAWD_OFFICE_URL": "boardmac.local"}):
            with mock.patch.object(urllib.request, "Request", wraps=urllib.request.Request) as built:
                self.alerts.send_alert("info", "T", "b", alert_id="no-scheme")
                self.assertTrue(wait_for(lambda: built.call_count >= 2))
            self.assertFalse(self.alerts.send_alert_now("info", "T", "b"))
        self.assertTrue(self.arrived("no-scheme"))

    def test_nothing_is_queued_when_alerts_are_off(self):
        for env in ({"CLAWD_OFFICE_URL": ""}, {"CLAWD_OFFICE_COURT_TOKEN": ""}):
            with mock.patch.dict(os.environ, env):
                self.assertIsNone(self.alerts.send_alert("info", "T", "b", alert_id="off"))
                self.assertFalse(self.alerts.send_alert_now("info", "T", "b"))
        self.assertFalse(self.outbox.exists())
        self.assertEqual(self.board.requests, [])

    def test_invalid_kind_is_not_queued(self):
        self.assertIsNone(self.alerts.send_alert("nonsense", "T", "b", alert_id="bad-kind"))
        self.assertFalse(self.outbox.exists())
        self.assertEqual(self.board.requests, [])

    def test_send_alert_returns_while_the_board_holds_the_request(self):
        self.board.hold = threading.Event()
        started = time.monotonic()
        self.alerts.send_alert("info", "T", "b", alert_id="slow")
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertTrue(self.arrived("slow"))
        self.board.hold.set()

    def test_a_4xx_drops_the_alert_and_the_next_one_still_arrives(self):
        self.board.status_by_title["bad body"] = 400
        self.alerts.send_alert("info", "bad body", "b", alert_id="rejected")
        self.alerts.send_alert("info", "good", "b", alert_id="behind")
        self.assertTrue(self.arrived("behind"))
        self.assertEqual(self.board.ids().count("rejected"), 1)
        self.assertTrue(wait_for(lambda: not json.loads(self.outbox.read_text())["queue"]))

    def test_5xx_401_and_403_keep_the_alert_and_retry_with_the_same_id(self):
        for status in (500, 401, 403):
            with self.subTest(status=status):
                alert_id = f"retry-{status}"
                self.board.statuses = [status, status]
                self.alerts.send_alert("info", "T", "b", alert_id=alert_id)
                self.assertTrue(wait_for(lambda: self.board.ids().count(alert_id) >= 3))
                self.assertTrue(wait_for(lambda: not json.loads(self.outbox.read_text())["queue"]))
                self.settle_behind()
                self.assertEqual(self.board.ids().count(alert_id), 3)

    def test_alert_older_than_the_age_limit_is_dropped(self):
        self.outbox.parent.mkdir(parents=True)
        old = {"id": "ancient", "kind": "info", "title": "T", "body": "b", "queued_at": time.time() - self.alerts.MAX_AGE_S - 60}
        self.outbox.write_text(json.dumps({"queue": [old], "delivered": []}))
        self.alerts.send_alert("info", "T", "b", alert_id="fresh")
        self.assertTrue(self.arrived("fresh"))
        self.assertNotIn("ancient", self.board.ids())

    def test_alert_left_in_the_file_by_a_previous_run_is_sent_in_order(self):
        self.outbox.parent.mkdir(parents=True)
        left = {"id": "left-behind", "kind": "info", "title": "T", "body": "b", "queued_at": time.time() - 60}
        self.outbox.write_text(json.dumps({"queue": [left], "delivered": []}))
        self.alerts.send_alert("info", "T", "b", alert_id="after")
        self.assertTrue(self.arrived("after"))
        self.assertEqual(self.board.ids(), ["left-behind", "after"])
        self.assertNotIn("queued_at", self.board.requests[0]["body"])

    def test_start_sends_alerts_left_in_the_file_once_with_no_new_alert(self):
        self.outbox.parent.mkdir(parents=True)
        left = {"id": "left-at-boot", "kind": "info", "title": "T", "body": "b", "queued_at": time.time() - 60}
        self.outbox.write_text(json.dumps({"queue": [left], "delivered": []}))
        self.alerts.start()
        self.alerts.start()
        self.assertTrue(self.arrived("left-at-boot"))
        self.settle_behind()
        self.assertEqual(self.board.ids().count("left-at-boot"), 1)

    def test_corrupt_outbox_is_set_aside_and_the_alert_still_sends(self):
        self.outbox.parent.mkdir(parents=True)
        self.outbox.write_text("{not json")
        self.assertEqual(self.alerts.send_alert("info", "T", "b", alert_id="after-corrupt"), "after-corrupt")
        self.assertTrue(self.arrived("after-corrupt"))
        self.assertTrue(self.outbox.with_name(self.outbox.name + ".corrupt").exists())

    def test_send_alert_now_reports_the_outcome_and_leaves_the_outbox_alone(self):
        self.assertTrue(self.alerts.send_alert_now("info", "T", "b", alert_id="now-ok"))
        self.assertIn("now-ok", self.board.ids())
        self.board.statuses = [500]
        self.assertFalse(self.alerts.send_alert_now("info", "T", "b", alert_id="now-500"))
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        with mock.patch.dict(os.environ, {"CLAWD_OFFICE_URL": f"http://127.0.0.1:{port}"}):
            self.assertFalse(self.alerts.send_alert_now("info", "T", "b"))
        self.assertFalse(self.outbox.exists())


class RosterLoopAlertTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("utils.alerts"))
        from utils import alerts, roster_loop

        self.alerts, self.roster_loop = alerts, roster_loop
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.outbox = Path(tmp.name) / "alert_outbox.json"
        mock.patch.object(alerts, "OUTBOX_PATH", new=self.outbox).start()
        mock.patch.object(alerts, "BACKOFF_START_S", new=0.05).start()
        self.addCleanup(mock.patch.stopall)
        self.board = StubBoard()
        self.addCleanup(self.board.close)
        env = mock.patch.dict(os.environ, {"CLAWD_OFFICE_URL": self.board.url, "CLAWD_OFFICE_COURT_TOKEN": TOKEN, "NO_PROXY": "127.0.0.1"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(alerts._reset_for_tests)
        alerts._reset_for_tests()

    def test_roster_sync_failure_queues_one_roster_alert_and_still_posts_to_discord(self):
        job = {"key": "2030-06-12 8A", "fingerprint": "abc", "date": "2030-06-12", "court": "8A", "players": []}
        result = {"status": "error", "error": "boom"}
        with mock.patch.object(self.roster_loop, "send_discord_notification") as discord:
            self.roster_loop._record({}, dict(job), result, 1000.0)
            discord.assert_called_once()
            self.assertTrue(wait_for(lambda: len(self.board.requests) >= 1))
            first = self.board.requests[0]["body"]
            self.assertEqual(first["kind"], "roster")
            self.assertIn("boom", first["body"])
            self.assertNotIn("**", first["body"])
            state = {}
            for _ in range(2):
                self.roster_loop._record(state, dict(job), result, 2000.0)
            self.roster_loop._record({}, dict(job), result, 3000.0)
        sentinel = self.alerts.send_alert("info", "sentinel", "x", alert_id="sentinel")
        self.assertTrue(wait_for(lambda: sentinel in self.board.ids()))
        self.assertEqual([r["body"]["kind"] for r in self.board.requests].count("roster"), 1)


if __name__ == "__main__":
    unittest.main()
