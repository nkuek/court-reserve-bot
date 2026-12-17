"""The API's routes against the real bot backend, with the bot's loop on a thread and the scripts faked."""

import asyncio
import json
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import bot
from constants import LOCAL_TZ
from tests.test_api_server import TOKEN, call

# A Wednesday at noon, outside the 19:40 to 20:15 quiet window.
NOON = datetime(2026, 12, 16, 12, 0, tzinfo=LOCAL_TZ)
QUIET = datetime(2026, 12, 16, 19, 50, tzinfo=LOCAL_TZ)
API_USER = 4242

SLOTS_OUTPUT = (
    "Checking slots\n===JSON_START===\n"
    + json.dumps({
        "date": "Fri 12/18",
        "slots": {
            "Pickleball Court #7A (Bubble B)": ["9:00 PM", "8:30 PM"],
            "Pickleball Court 5C (Bubble B)": ["9:00 PM", "10:00 AM"],
        },
        "ranges": {},
        "total_slots": 4,
    })
    + "\n===JSON_END===\n"
)
BOOKED = '===RESULT_JSON===' + json.dumps({"success": True, "date": "2026-12-18", "court": "Pickleball Court #7A (Bubble B)", "court_short": "#7A", "elapsed_ms": 120.0, "offset_ms": 0}) + '===END_RESULT_JSON==='
NOT_BOOKED = '===RESULT_JSON===' + json.dumps({"success": False, "courts_tried": ["5C", "#7A"], "total_attempts": 4, "timed_out": 1, "failure_reasons": ["No available courts", "Read timed out", "No available courts"]}) + '===END_RESULT_JSON==='


class FakeProcess:
    def __init__(self, loop, output: str, code: int, hold: bool):
        self.loop, self.output, self.code = loop, output.encode(), code
        self.returncode = None
        self.pid = 99999
        self.done = asyncio.Event()
        self.signals = []
        if not hold:
            self.done.set()
        lines = [ln + b"\n" for ln in self.output.splitlines()]
        proc = self

        class Stdout:
            async def readline(self):
                if lines:
                    return lines.pop(0)
                await proc.wait()
                return b""

        self.stdout = Stdout()

    def release(self):
        self.loop.call_soon_threadsafe(self.done.set)

    async def wait(self):
        await self.done.wait()
        if self.returncode is None:
            self.returncode = self.code
        return self.returncode

    async def communicate(self, input=None):
        await self.wait()
        return self.output, None

    def terminate(self):
        self.signals.append("terminate")
        if self.returncode is None:
            self.returncode = -15
        self.done.set()

    def kill(self):
        self.signals.append("kill")
        if self.returncode is None:
            self.returncode = -9
        self.done.set()


class Spawner:
    """Stands in for asyncio.create_subprocess_exec. plan maps a script name to (output, exit code, hold)."""

    def __init__(self):
        self.plan: dict[str, tuple[str, int, bool]] = {}
        self.calls: list[tuple[list[str], dict, FakeProcess]] = []
        self.lock = threading.Lock()

    async def __call__(self, *cmd, **kwargs):
        output, code, hold = self.plan.get(Path(cmd[1]).name, ("", 0, False))
        proc = FakeProcess(asyncio.get_running_loop(), output, code, hold)
        with self.lock:
            self.calls.append((list(cmd), kwargs, proc))
        return proc

    def scripts(self):
        return [Path(c[0][1]).name for c in self.calls]


def flag(cmd, name):
    return cmd[cmd.index(name) + 1]


def wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = pred()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("condition not met before the deadline")


class RoutesCase(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(bot, "make_api_backend"), "bot.make_api_backend is missing")
        self.assertTrue((Path(bot.__file__).parent / "utils" / "api" / "backend.py").exists(), "utils/api/backend.py is missing")
        from utils import task_registry
        from utils.api import backend, server

        self.backend_mod, self.reg = backend, task_registry
        task_registry._reset_for_tests()
        self.addCleanup(task_registry._reset_for_tests)

        self.loop = asyncio.new_event_loop()
        thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        thread.start()

        def stop_loop():
            self.loop.call_soon_threadsafe(self.loop.stop)
            thread.join(5)
            self.loop.close()

        self.addCleanup(stop_loop)

        self.spawn = Spawner()
        self.alerts = mock.Mock(return_value="id")
        self.ask_booker = mock.AsyncMock()
        self.now = NOON
        self.creds = ("me@example.com", "hunter2-secret")
        for p in (
            mock.patch("asyncio.create_subprocess_exec", self.spawn),
            mock.patch.object(bot, "send_alert", self.alerts),
            mock.patch.object(bot, "ask_booker", self.ask_booker),
            # A failed Discord run posts its log to a public paste site.
            mock.patch.object(bot, "upload_log_to_paste", mock.AsyncMock(return_value=None)),
            mock.patch.object(bot, "get_user_credentials", side_effect=lambda uid: self.creds if uid == API_USER else None),
            mock.patch.object(backend, "now_eastern", side_effect=lambda: self.now),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(bot.running_tasks.pop, API_USER, None)

        self.srv = server.start_server("127.0.0.1", 0, TOKEN, bot.make_api_backend(self.loop, API_USER), version="v")
        self.addCleanup(self.srv.stop)

    def call(self, method, path, body=None):
        return call(self.srv.port, method, path, body)

    def task(self, task_id):
        return next((t for t in self.call("GET", "/tasks")[1] if t["id"] == task_id), None)

    def finished(self, task_id):
        task = wait_for(lambda: (t := self.task(task_id)) and t["status"] != "running" and not self.reg.is_running(task_id) and t)
        # The runner sends the alert and asks the booker after the registry records the end, then leaves running_tasks.
        wait_for(lambda: all(task_id not in [r[0] for r in runs] for runs in list(bot.running_tasks.values())))
        return task

    def result_alerts(self):
        return [c for c in self.alerts.call_args_list if c.args[0] in ("booking_ok", "booking_failed")]


class BookTest(RoutesCase):
    def test_book_launches_court_booking_with_the_body_flags(self):
        self.spawn.plan["court_booking.py"] = ("", 0, True)
        status, out = self.call("POST", "/book", {"date": "2026-12-18", "time": "21:00", "duration": 2, "courts": ["7A"], "private": True, "wait": False})
        self.assertEqual(status, 200)
        [(cmd, kwargs, proc)] = self.spawn.calls
        self.assertEqual(Path(cmd[1]).name, "court_booking.py")
        self.assertEqual(flag(cmd, "--date"), "+2d")
        self.assertEqual(flag(cmd, "--time"), "21:00")
        self.assertEqual(float(flag(cmd, "--duration")), 2.0)
        self.assertEqual(flag(cmd, "--court"), "Pickleball Court #7A (Bubble B)")
        self.assertEqual(flag(cmd, "--email"), "me@example.com")
        self.assertIn("--no-wait", cmd)
        self.assertIn("--private", cmd)
        self.assertNotIn("--courts", cmd)
        self.assertEqual(kwargs["env"]["HEADLESS"], "true")
        self.assertEqual(kwargs["env"]["ENABLE_TRACING"], "true")
        self.assertEqual(Path(kwargs["cwd"]), bot.get_script_dir())

        task = self.task(out["task_id"])
        self.assertEqual(task["kind"], "book")
        self.assertEqual(task["status"], "running")
        self.assertIn("2026-12-18 @ 21:00", task["summary"])
        # Discord's /cancel and the admin views read running_tasks.
        self.assertIn(out["task_id"], [t[0] for t in bot.running_tasks[API_USER]])
        proc.release()
        self.finished(out["task_id"])
        wait_for(lambda: API_USER not in bot.running_tasks)

    def test_several_courts_become_a_priority_list_and_none_means_any(self):
        self.call("POST", "/book", {"date": "2026-12-16", "time": "09:30", "duration": 1.5, "courts": ["5c", "#7A"]})
        self.call("POST", "/book", {"date": "2026-12-22", "time": "18:00", "duration": 3})
        [(many, _, _), (anyc, _, _)] = self.spawn.calls
        self.assertEqual(flag(many, "--courts"), "5C,7A")
        self.assertEqual(flag(many, "--date"), "today")
        self.assertNotIn("--no-wait", many)
        self.assertNotIn("--private", many)
        self.assertNotIn("--court", anyc)
        self.assertNotIn("--courts", anyc)
        self.assertEqual(flag(anyc, "--date"), "+6d")

    def test_bad_fields_are_400_and_launch_nothing(self):
        good = {"date": "2026-12-18", "time": "21:00", "duration": 2}
        for change, field in [
            ({"date": None}, "date"),
            ({"date": "12/18"}, "date"),
            ({"date": "2026-12-15"}, "date"),
            ({"date": "2026-12-23"}, "date"),
            ({"time": "25:00"}, "time"),
            ({"time": 2100}, "time"),
            ({"time": None}, "time"),
            ({"duration": 4}, "duration"),
            ({"duration": "2"}, "duration"),
            ({"duration": True}, "duration"),
            ({"courts": ["9Z"]}, "9Z"),
            ({"courts": "5C"}, "courts"),
            ({"courts": [5]}, "courts"),
            ({"courts": ""}, "courts"),
            ({"courts": 0}, "courts"),
            ({"private": "yes"}, "private"),
            ({"wait": 0}, "wait"),
        ]:
            with self.subTest(change=change):
                body = {k: v for k, v in {**good, **change}.items() if v is not None}
                status, out = self.call("POST", "/book", body)
                self.assertEqual(status, 400)
                self.assertEqual(out["error"], "bad_request")
                self.assertIn(field, out["message"])
        self.assertEqual(self.spawn.calls, [])

    def test_no_saved_login_is_503(self):
        self.creds = None
        status, out = self.call("POST", "/book", {"date": "2026-12-18", "time": "21:00", "duration": 2})
        self.assertEqual((status, out["error"]), (503, "unavailable"))
        self.assertEqual(self.spawn.calls, [])

    def test_the_password_never_reaches_the_log(self):
        with self.assertLogs(level="INFO") as logs:
            self.call("POST", "/book", {"date": "2026-12-18", "time": "21:00", "duration": 2})
            wait_for(lambda: self.spawn.calls)
        text = "\n".join(logs.output)
        self.assertIn("--password ***", text)
        self.assertNotIn("hunter2-secret", text)


class QuietWindowTest(RoutesCase):
    def test_login_routes_refuse_in_the_quiet_window_and_launch_nothing(self):
        self.now = QUIET
        for method, path, body in [
            ("POST", "/book", {"date": "2026-12-18", "time": "21:00", "duration": 2}),
            ("GET", "/availability?date=2026-12-18", None),
        ]:
            with self.subTest(path=path):
                status, out = self.call(method, path, body)
                self.assertEqual((status, out["error"]), (409, "quiet_window"))
                self.assertEqual(datetime.fromisoformat(out["retry_at"]), datetime(2026, 12, 16, 20, 15, tzinfo=LOCAL_TZ))
        self.assertEqual(self.spawn.calls, [])
        self.assertEqual(self.call("GET", "/tasks")[0], 200)

    def test_the_window_ends_at_20_15(self):
        body = {"date": "2026-12-18", "time": "21:00", "duration": 2}
        self.now = datetime(2026, 12, 16, 20, 15, tzinfo=LOCAL_TZ)
        self.assertEqual(self.call("POST", "/book", body)[0], 200)
        self.now = datetime(2026, 12, 16, 19, 39, tzinfo=LOCAL_TZ)
        self.assertEqual(self.call("POST", "/book", body)[0], 200)
        self.assertEqual(len(self.spawn.calls), 2)


class TaskEndTest(RoutesCase):
    def run_book(self, output, code):
        self.spawn.plan["court_booking.py"] = (output, code, False)
        task_id = self.call("POST", "/book", {"date": "2026-12-18", "time": "21:00", "duration": 2})[1]["task_id"]
        return self.finished(task_id)

    def test_a_clean_exit_is_done_with_one_booking_ok_alert(self):
        task = self.run_book("log line\n" + BOOKED, 0)
        self.assertEqual(task["status"], "done")
        [alert] = self.result_alerts()
        self.assertEqual(alert.args[0], "booking_ok")
        self.assertEqual(alert.kwargs["alert_id"], f"task-{task['id']}")
        self.assertIn("7A", alert.args[1])
        for fact in ("Court 7A", "Fri 12/18", "9:00 PM", "2 hours"):
            self.assertIn(fact, alert.args[2])
        self.ask_booker.assert_awaited_once()
        self.assertEqual(self.ask_booker.await_args.args[0], None)
        self.assertEqual(self.ask_booker.await_args.args[1]["court_short"], "#7A")

    def test_a_failed_exit_is_failed_with_one_booking_failed_alert(self):
        task = self.run_book(NOT_BOOKED, 1)
        self.assertEqual(task["status"], "failed")
        [alert] = self.result_alerts()
        self.assertEqual(alert.args[0], "booking_failed")
        body = alert.args[2]
        self.assertIn("Courts tried: 5C, 7A", body)
        self.assertIn("1 request(s) timed out", body)
        self.assertEqual(body.count("Someone else booked the court"), 1)
        self.assertIn("too slow", body)
        self.ask_booker.assert_not_awaited()

    def test_a_crash_with_no_result_json_reports_the_last_three_lines(self):
        self.run_book("one\ntwo\n\nthree\nfour\n", 2)
        [alert] = self.result_alerts()
        self.assertEqual(alert.args[0], "booking_failed")
        self.assertEqual(alert.args[2], "two\nthree\nfour")
        self.assertIn("Court Booking", alert.args[1])

    def test_a_clean_exit_with_no_result_json_names_the_run(self):
        task = self.run_book("Booked\n", 0)
        self.assertEqual(task["status"], "done")
        [alert] = self.result_alerts()
        self.assertEqual(alert.args[0], "booking_ok")
        self.assertEqual(alert.args[1], "Court Booking succeeded")
        self.assertIn("2026-12-18 @ 21:00", alert.args[2])


class CancelTest(RoutesCase):
    def test_cancel_terminates_the_task_and_sends_no_alert(self):
        self.spawn.plan["court_booking.py"] = ("", 0, True)
        task_id = self.call("POST", "/book", {"date": "2026-12-18", "time": "21:00", "duration": 2})[1]["task_id"]
        status, task = self.call("POST", f"/tasks/{task_id}/cancel")
        self.assertEqual(status, 200)
        self.assertEqual(task["id"], task_id)
        self.assertEqual(task["status"], "cancelled")
        self.assertEqual(self.spawn.calls[0][2].signals, ["terminate"])
        self.assertEqual(self.finished(task_id)["status"], "cancelled")
        self.assertEqual(self.result_alerts(), [])
        self.ask_booker.assert_not_awaited()
        status, out = self.call("POST", f"/tasks/{task_id}/cancel")
        self.assertEqual((status, out["error"]), (400, "bad_request"))

    def test_a_discord_cancel_marks_the_task_cancelled(self):
        self.spawn.plan["court_booking.py"] = ("", 0, True)
        task_id = self.call("POST", "/book", {"date": "2026-12-18", "time": "21:00", "duration": 2})[1]["task_id"]
        # Discord's /cancel terminates the process it finds in running_tasks.
        self.loop.call_soon_threadsafe(bot.running_tasks[API_USER][0][1].terminate)
        self.assertEqual(self.finished(task_id)["status"], "cancelled")
        self.assertEqual(self.result_alerts(), [])

    def test_cancel_of_an_unknown_task_is_404(self):
        status, out = self.call("POST", "/tasks/nope/cancel")
        self.assertEqual((status, out["error"]), (404, "not_found"))


class AvailabilityTest(RoutesCase):
    def test_availability_reshapes_check_slots_output(self):
        self.spawn.plan["check_slots.py"] = (SLOTS_OUTPUT, 0, False)
        status, out = self.call("GET", "/availability?date=2026-12-18")
        self.assertEqual(status, 200)
        self.assertEqual(out, {"date": "2026-12-18", "slots": [
            {"time": "10:00", "courts": ["5C"]},
            {"time": "20:30", "courts": ["7A"]},
            {"time": "21:00", "courts": ["5C", "7A"]},
        ]})
        [(cmd, kwargs, _)] = self.spawn.calls
        self.assertEqual(flag(cmd, "--date"), "+2d")
        self.assertEqual(flag(cmd, "--format"), "json")
        self.assertEqual(flag(cmd, "--email"), "me@example.com")
        self.assertEqual(self.call("GET", "/tasks")[1], [])

    def test_a_fresh_answer_is_cached_and_served_in_the_quiet_window(self):
        self.spawn.plan["check_slots.py"] = (SLOTS_OUTPUT, 0, False)
        first = self.call("GET", "/availability?date=2026-12-18")
        self.now = QUIET
        self.assertEqual(self.call("GET", "/availability?date=2026-12-18"), first)
        self.assertEqual(len(self.spawn.calls), 1)

    def test_a_stale_answer_is_fetched_again(self):
        self.spawn.plan["check_slots.py"] = (SLOTS_OUTPUT, 0, False)
        self.call("GET", "/availability?date=2026-12-18")
        later = time.monotonic() + 61
        with mock.patch.object(self.backend_mod.time, "monotonic", return_value=later):
            self.call("GET", "/availability?date=2026-12-18")
        self.assertEqual(len(self.spawn.calls), 2)

    def test_two_requests_for_one_date_share_one_login(self):
        self.spawn.plan["check_slots.py"] = (SLOTS_OUTPUT, 0, True)
        results = []
        with mock.patch.object(self.backend_mod, "AVAILABILITY_CACHE_S", 0):
            threads = [threading.Thread(target=lambda: results.append(self.call("GET", "/availability?date=2026-12-18"))) for _ in range(2)]
            for t in threads:
                t.start()
            wait_for(lambda: self.spawn.calls)
            time.sleep(0.3)  # flake-lint: the second request has no observable waiting state, so it gets time to reach the shared fetch.
            self.spawn.calls[0][2].release()
            for t in threads:
                t.join(10)
        self.assertEqual(len(self.spawn.calls), 1)
        self.assertEqual([r[0] for r in results], [200, 200])
        self.assertEqual(results[0], results[1])

    def test_a_failed_check_is_502_and_not_cached(self):
        self.spawn.plan["check_slots.py"] = ("Login failed: bad password\n", 1, False)
        with self.assertLogs(self.backend_mod.log, "ERROR") as logs:
            status, out = self.call("GET", "/availability?date=2026-12-18")
        self.assertEqual((status, out["error"]), (502, "upstream"))
        self.assertNotIn("bad password", out["message"])
        self.assertIn("Login failed: bad password", "\n".join(logs.output))
        self.spawn.plan["check_slots.py"] = ("no markers here\n", 0, False)
        self.assertEqual(self.call("GET", "/availability?date=2026-12-18")[0], 502)
        self.spawn.plan["check_slots.py"] = (SLOTS_OUTPUT, 0, False)
        self.assertEqual(self.call("GET", "/availability?date=2026-12-18")[0], 200)
        self.assertEqual(len(self.spawn.calls), 3)

    def test_a_slow_check_is_killed_and_504(self):
        self.spawn.plan["check_slots.py"] = ("", 0, True)
        with mock.patch.object(self.backend_mod, "CHECK_SLOTS_TIMEOUT_S", 0.2):  # flake-lint: the fake check never ends, so any limit expires.
            status, out = self.call("GET", "/availability?date=2026-12-18")
        self.assertEqual((status, out["error"]), (504, "timeout"))
        self.assertEqual(self.spawn.calls[0][2].signals, ["kill"])

    def test_a_bad_date_is_400(self):
        for q in ("", "?date=", "?date=2026-12-15", "?date=2026-12-23", "?date=12/18", "?date=20261218"):
            with self.subTest(q=q):
                status, out = self.call("GET", f"/availability{q}")
                self.assertEqual((status, out["error"]), (400, "bad_request"))
        self.assertEqual(self.spawn.calls, [])


class PromptTest(RoutesCase):
    def test_prompts_pass_through_to_the_store(self):
        from utils import prompt_store

        listed = [{"id": "2026-12-20-5C", "stage": "cant_play_menu", "signups": [{"name": "Ann", "waitlisted": None}]}]
        lister = mock.AsyncMock(return_value=listed)
        with mock.patch.object(prompt_store, "list_prompts", lister):
            self.assertEqual(self.call("GET", "/prompts"), (200, listed))
            self.call("GET", "/prompts?all=1")
        self.assertEqual([c.args for c in lister.await_args_list], [(False,), (True,)])

        actor = mock.AsyncMock(return_value={"id": "2026-12-20-5C", "pending_action": "handoff"})
        with mock.patch.object(prompt_store, "apply_action", actor):
            status, out = self.call("POST", "/prompts/2026-12-20-5C", {"action": "handoff", "player": "Ann"})
        self.assertEqual((status, out["pending_action"]), (200, "handoff"))
        actor.assert_awaited_once_with("2026-12-20-5C", "handoff", "Ann")

    def test_prompt_errors_map_to_the_contract_status(self):
        from utils import prompt_store

        for code, want in [("not_found", 404), ("bad_request", 400), ("busy", 409), ("quiet_window", 409), ("upstream", 502)]:
            with self.subTest(code=code):
                err = prompt_store.PromptError(code, f"{code} message", "2026-12-16T20:15:00-05:00" if code == "quiet_window" else None)
                with mock.patch.object(prompt_store, "apply_action", mock.AsyncMock(side_effect=err)):
                    status, out = self.call("POST", "/prompts/2026-12-20-5C", {"action": "confirm_cancel"})
                self.assertEqual((status, out["error"], out["message"]), (want, code, f"{code} message"))
                self.assertEqual(out.get("retry_at"), err.retry_at)

    def test_a_prompt_a_discord_job_holds_is_busy_and_stays_unchanged(self):
        import tempfile

        from utils import prompt_store, signup_app

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "booker_prompts.json"
        set_booker = mock.Mock()
        for p in (mock.patch.object(prompt_store, "STORE_PATH", path), mock.patch.object(signup_app, "set_booker_playing", set_booker)):
            p.start()
            self.addCleanup(p.stop)
        prompt_store._reset_for_tests()
        self.addCleanup(prompt_store._reset_for_tests)
        prompt_store.record_prompt("2026-12-20", "5C")
        # The claim a Discord hand-off takes through run_from_discord before its job runs.
        prompt_store._claim_for_discord("2026-12-20", "5C", "handoff")
        before = path.read_text()

        for body in ({"action": "playing"}, {"action": "cant_play"}):
            with self.subTest(body=body):
                status, out = self.call("POST", "/prompts/2026-12-20-5C", body)
                self.assertEqual((status, out["error"]), (409, "busy"))
                self.assertEqual(out["message"], "The handoff of court 5C is still running. Try again in a minute.")
        self.assertEqual(path.read_text(), before)
        set_booker.assert_not_called()

    def test_a_missing_action_is_400(self):
        for body in ({}, {"action": 3}, {"action": "playing", "player": 5}):
            with self.subTest(body=body):
                self.assertEqual(self.call("POST", "/prompts/2026-12-20-5C", body)[0], 400)


class DiscordRunTest(RoutesCase):
    def test_a_slash_command_run_is_listed_and_alerts_once(self):
        self.spawn.plan["court_booking.py"] = (NOT_BOOKED, 1, False)
        cmd = [bot.get_python_path(), str(bot.get_script_dir() / "court_booking.py"), "--time", "21:00", "--duration", "2"]
        user = mock.MagicMock(id=42, mention="<@42>")
        user.send = mock.AsyncMock()
        interaction = mock.MagicMock(user=user)
        interaction.followup.send = mock.AsyncMock()
        asyncio.run_coroutine_threadsafe(bot._run_script(interaction, cmd, "Court Booking", "Court Booking: Fri 12/18"), self.loop).result(15)
        [task] = self.call("GET", "/tasks")[1]
        self.assertEqual((task["kind"], task["summary"], task["status"]), ("book", "Court Booking: Fri 12/18", "failed"))
        [alert] = self.result_alerts()
        self.assertEqual(alert.args[0], "booking_failed")
        self.assertEqual(alert.kwargs["alert_id"], f"task-{task['id']}")

    def test_a_scheduled_run_is_listed_with_its_schedule_and_alerts_once(self):
        self.spawn.plan["court_booking.py"] = (NOT_BOOKED, 1, False)
        cmd = [bot.get_python_path(), str(bot.get_script_dir() / "court_booking.py"), "--time", "21:00", "--duration", "2"]
        with mock.patch.object(bot, "now_eastern", return_value=datetime(2026, 12, 16, 19, 55, tzinfo=LOCAL_TZ)):
            asyncio.run_coroutine_threadsafe(bot.run_scheduled_script(cmd, "Court Booking (Scheduled)", 42, None, 7), self.loop).result(15)
        [task] = self.call("GET", "/tasks")[1]
        self.assertEqual(task["id"], "sched-7-20261216-1955")
        self.assertEqual(task["schedule_id"], 7)
        self.assertEqual(task["status"], "failed")
        [alert] = self.result_alerts()
        self.assertEqual(alert.kwargs["alert_id"], "task-sched-7-20261216-1955")
        self.assertEqual(alert.args[0], "booking_failed")


class OnReadyTest(unittest.TestCase):
    def test_a_reconnect_does_not_start_a_second_server(self):
        self.assertTrue(hasattr(bot, "_api_start_attempted"), "bot has no API start guard")
        starts = []
        with mock.patch.object(bot, "_api_start_attempted", False), mock.patch.object(bot, "_api_server", None), \
             mock.patch.object(bot.tree, "sync", mock.AsyncMock(return_value=[])), \
             mock.patch.object(bot.client, "add_dynamic_items"), \
             mock.patch.object(bot, "check_schedules"), \
             mock.patch.object(bot, "start_poll_dispatcher"), \
             mock.patch.object(bot, "start_api_from_env", side_effect=lambda *a: starts.append(a) or "handle"):
            async def twice():
                await bot.on_ready()
                await bot.on_ready()

            asyncio.run(twice())
            self.assertEqual(bot._api_server, "handle")
        self.assertEqual(len(starts), 1)


class ScheduleAlertTest(unittest.TestCase):
    def test_reminder_and_skip_queue_info_alerts_beside_the_dms(self):
        now = datetime(2026, 12, 16, 12, 0, tzinfo=LOCAL_TZ)
        sched = {"id": 5, "discord_id": 42, "task_type": "book", "day_of_week": (now.weekday() + 3) % 7, "hour": 20,
                 "minute": 55, "params": {"booking_time": "21:00"}, "last_run": None}
        user = mock.Mock()
        user.send = mock.AsyncMock()
        alerts = mock.Mock(return_value="id")
        with mock.patch.object(bot, "now_eastern", return_value=now), \
             mock.patch("asyncio.sleep", mock.AsyncMock()), \
             mock.patch.object(bot.client, "fetch_user", mock.AsyncMock(return_value=user)), \
             mock.patch.object(bot, "get_all_schedules", side_effect=[[sched], [{**sched, "skip_next": True}], []]), \
             mock.patch.object(bot, "clear_schedule_skip"), mock.patch.object(bot, "update_schedule_last_run"), \
             mock.patch.object(bot, "send_alert", alerts):
            asyncio.run(bot.schedule_next_run(sched))
        self.assertEqual(user.send.await_count, 2)
        [reminder, skipped] = alerts.call_args_list
        self.assertEqual(reminder.args[0], "info")
        self.assertEqual(reminder.kwargs["alert_id"], "reminder-5-20261219")
        self.assertIn("1 hour", reminder.args[1])
        self.assertIn("9:00 PM", reminder.args[2])
        self.assertEqual(skipped.args[0], "info")
        self.assertEqual(skipped.kwargs["alert_id"], "skip-5-2026-12-16")
        self.assertIn("Skipped", skipped.args[1])


if __name__ == "__main__":
    unittest.main()
