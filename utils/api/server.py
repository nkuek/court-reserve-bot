"""Token-protected HTTP server on its own thread, so request handling never runs on the bot's loop."""

import hmac
import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from utils.api.errors import ApiError

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent.parent
MAX_BODY = 64 * 1024
DEFAULT_PORT = 8770
DEFAULT_HOST = "0.0.0.0"

# Each route maps to the backend method that serves it. Groups in the pattern become arguments.
ROUTES = [
    ("GET", re.compile(r"/availability"), "availability"),
    ("POST", re.compile(r"/book"), "book"),
    ("GET", re.compile(r"/tasks"), "tasks"),
    ("POST", re.compile(r"/tasks/([^/]+)/cancel"), "cancel_task"),
    ("GET", re.compile(r"/prompts"), "prompts"),
    ("POST", re.compile(r"/prompts/([^/]+)"), "prompt_action"),
    ("GET", re.compile(r"/schedules"), "schedules"),
    ("POST", re.compile(r"/schedules"), "create_schedule"),
    ("POST", re.compile(r"/schedules/([^/]+)/(pause|resume|skip|cancel)"), "schedule_action"),
    ("DELETE", re.compile(r"/schedules/([^/]+)"), "delete_schedule"),
    # Above GET /courts, so the order stays safe even if dispatch stops using fullmatch.
    ("GET", re.compile(r"/courts/players"), "court_players"),
    ("GET", re.compile(r"/courts"), "booked_courts"),
    ("POST", re.compile(r"/courts/cancel"), "cancel_court"),
    ("POST", re.compile(r"/courts/handoff"), "handoff_court"),
    ("POST", re.compile(r"/courts/leave"), "leave_court"),
]


def read_version() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=5)
        return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else "unknown"
    except Exception as e:
        log.warning(f"API: could not read the git version: {e}")
        return "unknown"


class _Handler(BaseHTTPRequestHandler):
    server: "_Server"

    def log_message(self, format, *args):
        # The per-request line in _handle replaces http.server's stderr log.
        pass

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_PATCH(self):
        self._handle("PATCH")

    def _handle(self, method: str):
        started = time.monotonic()
        url = urlsplit(self.path)
        try:
            status, body = self._route(method, url)
        except ApiError as e:
            status, body = e.status, e.body()
        except Exception:
            log.exception(f"API {method} {url.path} raised")
            status, body = 500, {"error": "internal", "message": "The bot hit an unexpected error. Check its log."}
        try:
            self._send(status, body)
        except (BrokenPipeError, ConnectionResetError):
            log.warning(f"API {method} {url.path}: the client hung up before the reply")
        log.info(f"API {method} {url.path} -> {status} in {(time.monotonic() - started) * 1000:.0f}ms")

    def _route(self, method: str, url) -> tuple[int, object]:
        if not self._authorized():
            raise ApiError("unauthorized", "Send Authorization: Bearer <COURTBOT_API_TOKEN>.")
        path = url.path.rstrip("/") or "/"
        backend = self.server.backend
        if method == "GET" and path == "/health":
            return 200, {"ok": True, "version": self.server.version}
        for route_method, pattern, name in ROUTES:
            m = pattern.fullmatch(path)
            if m and route_method == method:
                args = list(m.groups())
                if method == "POST":
                    args.append(self._json_body())
                if method == "GET":
                    args.append({k: v[-1] for k, v in parse_qs(url.query).items()})
                return 200, getattr(backend, name)(*args)
        raise ApiError("not_found", f"No route for {method} {path}.")

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[len("Bearer "):].encode(), self.server.token.encode())

    def _json_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError("bad_request", "Content-Length is not a number.")
        if length > MAX_BODY:
            raise ApiError("bad_request", f"The body is over {MAX_BODY // 1024} KB.")
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw.strip():
            return {}
        try:
            body = json.loads(raw)
        except ValueError:
            raise ApiError("bad_request", "The body is not valid JSON.")
        if not isinstance(body, dict):
            raise ApiError("bad_request", "The body must be a JSON object.")
        return body

    def _send(self, status: int, body) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, token: str, backend, version: str):
        self.token, self.backend, self.version = token, backend, version
        super().__init__(addr, _Handler)


class ApiServer:
    """A running server: the bound port and a stop() that shuts it down and joins its thread."""

    def __init__(self, httpd: _Server, thread: threading.Thread):
        self._httpd, self._thread = httpd, thread
        self.port = httpd.server_address[1]

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=10)


def start_server(host: str, port: int, token: str, backend, version: str | None = None) -> ApiServer:
    """Bind and serve on a daemon thread. Raises OSError when the port is taken."""
    if not token:
        raise ValueError("The API needs a token")
    httpd = _Server((host, port), token, backend, version if version is not None else read_version())
    thread = threading.Thread(target=httpd.serve_forever, name="courtbot-api", daemon=True)
    thread.start()
    return ApiServer(httpd, thread)


def admin_ids_from_env(env: Mapping[str, str]) -> set[int]:
    """The ids in ADMIN_USER_IDS, a comma-separated list. Entries that are not numbers are left out."""
    ids = set()
    for raw in (env.get("ADMIN_USER_IDS") or "").split(","):
        try:
            ids.add(int(raw.strip()))
        except ValueError:
            pass
    return ids


def resolve_discord_id(env: dict, admin_ids: set[int]) -> tuple[int | None, str]:
    """The user id the API acts as, which keys its login and schedules, or None and the reason it can't pick one."""
    raw = (env.get("COURTBOT_API_DISCORD_ID") or "").strip()
    if raw:
        try:
            return int(raw), ""
        except ValueError:
            return None, f"COURTBOT_API_DISCORD_ID {raw!r} is not a number"
    if len(admin_ids) == 1:
        return next(iter(admin_ids)), ""
    return None, f"COURTBOT_API_DISCORD_ID is unset and ADMIN_USER_IDS holds {len(admin_ids)} ids, not one"


def start_from_env(env: dict, admin_ids: set[int], make_backend) -> ApiServer | None:
    """Start the server from the COURTBOT_API_* vars. Logs why and returns None when it can't."""
    token = env.get("COURTBOT_API_TOKEN") or ""
    if not token:
        log.info("HTTP API off: COURTBOT_API_TOKEN is not set")
        return None
    discord_id, why = resolve_discord_id(env, admin_ids)
    if discord_id is None:
        log.error(f"HTTP API not started: {why}")
        return None
    host = env.get("COURTBOT_API_HOST") or DEFAULT_HOST
    try:
        port = int(env.get("COURTBOT_API_PORT") or DEFAULT_PORT)
    except ValueError:
        log.error(f"HTTP API not started: COURTBOT_API_PORT {env.get('COURTBOT_API_PORT')!r} is not a number")
        return None
    try:
        server = start_server(host, port, token, make_backend(discord_id))
    except OSError as e:
        log.error(f"HTTP API not started: could not bind {host}:{port}: {e}")
        return None
    log.info(f"HTTP API listening on {host}:{server.port}, acting as user {discord_id}")
    return server
