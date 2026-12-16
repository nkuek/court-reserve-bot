"""The HTTP layer: auth, errors, body limits, logging, and start-up, against a fake backend."""

import json
import socket
import subprocess
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TOKEN = "test-token-abc"
ROUTES = [
    ("GET", "/health"),
    ("GET", "/availability?date=2026-12-18"),
    ("POST", "/book"),
    ("POST", "/openplay"),
    ("GET", "/tasks"),
    ("POST", "/tasks/abc123/cancel"),
    ("GET", "/prompts"),
    ("POST", "/prompts/2026-12-20-5C"),
    ("GET", "/no-such-route"),
]


def call(port, method, path, body=None, token=TOKEN, raw=None, headers=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


class FakeBackend:
    def __init__(self):
        self.calls = []
        self.hold = threading.Event()
        self.held = threading.Event()

    def availability(self, query):
        self.calls.append(("availability", query))
        return {"date": query.get("date"), "slots": []}

    def book(self, body):
        self.calls.append(("book", body))
        return {"task_id": "t1"}

    def openplay(self, body):
        self.calls.append(("openplay", body))
        return {"task_id": "t2"}

    def tasks(self, query):
        # Stands in for a hop to the bot's loop that has not come back yet.
        self.calls.append(("tasks", query))
        if query.get("hold"):
            self.held.set()
            self.hold.wait(10)
        return []

    def cancel_task(self, task_id, body):
        self.calls.append(("cancel_task", task_id))
        raise RuntimeError("secret detail from a crash")

    def prompts(self, query):
        self.calls.append(("prompts", query))
        return []

    def prompt_action(self, prompt_id, body):
        self.calls.append(("prompt_action", prompt_id, body))
        return {"id": prompt_id}


class ServerCase(unittest.TestCase):
    def setUp(self):
        # A source check, because a stale utils/api/__pycache__ makes find_spec find a namespace package.
        self.assertTrue((ROOT / "utils" / "api" / "server.py").exists(), "utils/api/server.py is missing")
        from utils.api import server

        self.server_mod = server
        self.backend = FakeBackend()
        self.srv = server.start_server("127.0.0.1", 0, TOKEN, self.backend, version="abc1234")
        self.addCleanup(self.srv.stop)
        self.port = self.srv.port


class AuthTest(ServerCase):
    def test_every_route_refuses_a_missing_or_wrong_token(self):
        for method, path in ROUTES:
            for token in (None, "wrong-token", "", TOKEN + "x"):
                with self.subTest(method=method, path=path, token=token):
                    body = {} if method == "POST" else None
                    status, out = call(self.port, method, path, body, token=token)
                    self.assertEqual(status, 401)
                    self.assertEqual(out["error"], "unauthorized")
                    self.assertTrue(out["message"])
        self.assertEqual(self.backend.calls, [])

    def test_a_non_bearer_scheme_is_refused(self):
        status, _ = call(self.port, "GET", "/health", token=None, headers={"Authorization": f"Basic {TOKEN}"})
        self.assertEqual(status, 401)

    def test_the_token_never_reaches_the_log(self):
        with self.assertLogs("utils.api.server", "INFO") as logs:
            call(self.port, "GET", "/health")
            call(self.port, "GET", "/health", token="wrong-token")
            # The server thread logs after it sends the reply, so the client can get here first.
            deadline = time.monotonic() + 5
            while not all(line in "\n".join(logs.output) for line in ("GET /health -> 200", "GET /health -> 401")) and time.monotonic() < deadline:
                time.sleep(0.01)  # flake-lint: polls the server thread's log line against a deadline.
        text = "\n".join(logs.output)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("wrong-token", text)
        self.assertIn("GET /health -> 200", text)
        self.assertIn("GET /health -> 401", text)


class RoutingTest(ServerCase):
    def test_health_returns_ok_and_version(self):
        self.assertEqual(call(self.port, "GET", "/health"), (200, {"ok": True, "version": "abc1234"}))

    def test_version_defaults_to_the_short_git_sha(self):
        root = Path(self.server_mod.__file__).resolve().parent.parent.parent
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
        srv = self.server_mod.start_server("127.0.0.1", 0, TOKEN, self.backend)
        self.addCleanup(srv.stop)
        self.assertEqual(call(srv.port, "GET", "/health")[1]["version"], sha)

    def test_unknown_path_and_wrong_method_are_404(self):
        for method, path in [("GET", "/nope"), ("GET", "/book"), ("POST", "/health"), ("DELETE", "/tasks")]:
            with self.subTest(method=method, path=path):
                status, out = call(self.port, method, path, {} if method == "POST" else None)
                self.assertEqual(status, 404)
                self.assertEqual(out["error"], "not_found")

    def test_routes_reach_the_backend_with_their_arguments(self):
        self.assertEqual(call(self.port, "POST", "/book", {"date": "2026-12-18"}), (200, {"task_id": "t1"}))
        self.assertEqual(call(self.port, "POST", "/openplay"), (200, {"task_id": "t2"}))
        call(self.port, "GET", "/prompts?all=1")
        call(self.port, "POST", "/prompts/2026-12-20-5C", {"action": "playing"})
        self.assertEqual(self.backend.calls, [
            ("book", {"date": "2026-12-18"}),
            ("openplay", {}),
            ("prompts", {"all": "1"}),
            ("prompt_action", "2026-12-20-5C", {"action": "playing"}),
        ])

    def test_a_crash_is_500_with_a_generic_message(self):
        with self.assertLogs("utils.api.server", "ERROR") as logs:
            status, out = call(self.port, "POST", "/tasks/abc123/cancel")
        self.assertEqual(status, 500)
        self.assertEqual(out["error"], "internal")
        self.assertNotIn("secret detail", out["message"])
        self.assertIn("secret detail from a crash", "\n".join(logs.output))


class BodyTest(ServerCase):
    def test_a_body_that_is_not_a_json_object_is_400(self):
        for raw in (b"not json", b"[1, 2]", b'"text"', b"null", b"{bad"):
            with self.subTest(raw=raw):
                status, out = call(self.port, "POST", "/book", raw=raw)
                self.assertEqual(status, 400)
                self.assertEqual(out["error"], "bad_request")
        self.assertEqual(self.backend.calls, [])

    def test_a_body_over_64_kb_is_400(self):
        status, out = call(self.port, "POST", "/book", raw=b'{"a": "' + b"x" * (64 * 1024) + b'"}')
        self.assertEqual(status, 400)
        self.assertIn("64 KB", out["message"])
        self.assertEqual(self.backend.calls, [])

    def test_a_body_just_under_the_cap_is_read(self):
        raw = b'{"a": "' + b"x" * (64 * 1024 - 10) + b'"}'
        self.assertEqual(call(self.port, "POST", "/book", raw=raw)[0], 200)


class ConcurrencyTest(ServerCase):
    def test_health_answers_while_another_request_waits_on_the_bot(self):
        results = []
        t = threading.Thread(target=lambda: results.append(call(self.port, "GET", "/tasks?hold=1")))
        t.start()
        self.assertTrue(self.backend.held.wait(5))
        self.assertEqual(call(self.port, "GET", "/health")[0], 200)
        self.assertFalse(results, "the held request finished before /health was asked")
        self.backend.hold.set()
        t.join(10)
        self.assertEqual(results, [(200, [])])


class StartFromEnvTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue((ROOT / "utils" / "api" / "server.py").exists(), "utils/api/server.py is missing")
        from utils.api import server

        self.server = server
        self.made = []

    def make(self, discord_id):
        self.made.append(discord_id)
        return FakeBackend()

    def start(self, env, admins):
        srv = self.server.start_from_env({"COURTBOT_API_HOST": "127.0.0.1", "COURTBOT_API_PORT": "0", **env}, admins, self.make)
        if srv:
            self.addCleanup(srv.stop)
        return srv

    def test_no_token_means_no_server(self):
        with self.assertLogs("utils.api.server", "INFO") as logs:
            self.assertIsNone(self.start({}, {1}))
        self.assertIn("COURTBOT_API_TOKEN", "\n".join(logs.output))
        self.assertEqual(self.made, [])

    def test_the_api_user_comes_from_the_env_or_the_only_admin(self):
        for env, admins, want in [
            ({"COURTBOT_API_DISCORD_ID": "42"}, {1, 2}, 42),
            ({}, {7}, 7),
        ]:
            with self.subTest(env=env, admins=admins):
                self.made.clear()
                srv = self.start({"COURTBOT_API_TOKEN": TOKEN, **env}, admins)
                self.assertIsNotNone(srv)
                self.assertEqual(self.made, [want])
                self.assertEqual(call(srv.port, "GET", "/health")[0], 200)

    def test_no_api_user_means_no_server(self):
        for env, admins in [({}, {1, 2}), ({}, set()), ({"COURTBOT_API_DISCORD_ID": "abc"}, {1})]:
            with self.subTest(env=env, admins=admins):
                with self.assertLogs("utils.api.server", "ERROR"):
                    self.assertIsNone(self.start({"COURTBOT_API_TOKEN": TOKEN, **env}, admins))
        self.assertEqual(self.made, [])

    def test_a_port_already_bound_logs_and_returns_none(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        self.addCleanup(sock.close)
        with self.assertLogs("utils.api.server", "ERROR") as logs:
            srv = self.start({"COURTBOT_API_TOKEN": TOKEN, "COURTBOT_API_PORT": str(sock.getsockname()[1])}, {1})
        self.assertIsNone(srv)
        self.assertIn("could not bind", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
