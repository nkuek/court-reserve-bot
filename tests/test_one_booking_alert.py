"""One alert per finished booking run: the real scheduler, finish path, and outbox, with a stub board and a faked script."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import bot
from constants import LOCAL_TZ
from tests.test_alerts import StubBoard, wait_for
from tests.test_api_routes import BOOKED, NOON, NOT_BOOKED, FakeProcess, Spawner
from utils import alerts, prompt_store, task_registry

PID = "2026-12-18-7A"
REMINDER = "reminder-5-20261216"


def result(**fields):
    return "===RESULT_JSON===" + json.dumps({"success": True, **fields}) + "===END_RESULT_JSON==="


class OneAlertCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.board = StubBoard()
        self.addCleanup(self.board.close)
        self.spawn = Spawner()
        self.rows = []
        self.credentials = mock.Mock(return_value=("me@example.com", "stub-password"))
        for p in (
            mock.patch.object(alerts, "OUTBOX_PATH", Path(tmp.name) / "alert_outbox.json"),
            mock.patch.object(prompt_store, "STORE_PATH", Path(tmp.name) / "booker_prompts.json"),
            mock.patch.dict(os.environ, {
                "CLAWD_OFFICE_URL": self.board.url, "CLAWD_OFFICE_COURT_TOKEN": "t", "NO_PROXY": "127.0.0.1",
                "SIGNUP_APP_URL": "https://signup.example", "SIGNUP_BOT_TOKEN": "t", "SIGNUP_BOOKER_NAME": "Nick",
            }),
            mock.patch("asyncio.create_subprocess_exec", self.spawn),
            # The scheduler's waits for the reminder and the run.
            mock.patch("asyncio.sleep", mock.AsyncMock()),
            mock.patch.object(bot, "now_eastern", return_value=NOON),
            mock.patch.object(bot, "get_all_schedules", side_effect=lambda: list(self.rows)),
            # A recorded run empties the table, so the scheduler does not set the next one.
            mock.patch.object(bot, "update_schedule_last_run", side_effect=lambda *a: self.rows.clear()),
            mock.patch.object(bot, "admin_delete_schedule"),
            mock.patch.object(bot, "get_user_credentials", self.credentials),
            mock.patch.object(bot, "upload_log_to_paste", mock.AsyncMock()),
            mock.patch.object(bot, "send_discord_notification"),
        ):
            p.start()
            self.addCleanup(p.stop)
        for module in (alerts, prompt_store, task_registry):
            module._reset_for_tests()
            self.addCleanup(module._reset_for_tests)

    def run_schedule(self, output=BOOKED, code=0, **changes):
        """Run schedule 5 from its timer to its end. It is due at 20:55 today unless changes say otherwise."""
        self.spawn.plan["court_booking.py"] = (output, code, False)
        sched = {"id": 5, "discord_id": 42, "task_type": "book", "day_of_week": NOON.weekday(), "hour": 20, "minute": 55,
                 "params": {"booking_time": "20:00", "duration": 2.0}, "last_run": None, **changes}
        self.rows[:] = [sched]
        asyncio.run(bot.schedule_next_run(sched))

    def sent(self):
        """Every alert the board got, in order. The outbox delivers in order, so a last marker means the rest arrived."""
        marker = alerts.send_alert("info", "marker", "")
        self.assertTrue(wait_for(lambda: marker in self.board.ids()))
        return [r["body"] for r in self.board.requests if r["body"]["title"] != "marker"]

    def outcome(self, reminder=REMINDER):
        """The one alert that followed the reminder."""
        first, *rest = self.sent()
        self.assertEqual(first["id"], reminder)
        self.assertEqual(len(rest), 1, rest)
        return rest[0]


class ScheduledRunTest(OneAlertCase):
    def test_a_booking_sends_one_alert_that_asks_and_replaces_the_reminder(self):
        self.run_schedule()
        self.assertEqual(self.outcome(), {
            "id": f"prompt-{PID}",
            "kind": "prompt",
            "title": "Booked 7A, Fri 12/18 at 8 PM. Are you playing?",
            "body": "Court 7A for 2 hours. You're on the sign-up list. Tap \"I can't play\" to hand it to someone, cancel it, or keep it.",
            "prompt_id": PID,
            "actions": [{"id": "playing", "label": "I'm playing"}, {"id": "cant_play", "label": "I can't play"}],
            "replaces": REMINDER,
        })

    def test_the_title_keeps_the_minutes_of_a_half_hour_start(self):
        self.run_schedule(params={"booking_time": "20:30", "duration": 1.0})
        alert = self.outcome()
        self.assertIn("at 8:30 PM.", alert["title"])
        self.assertIn("for 1 hour.", alert["body"])

    def test_a_private_booking_sends_one_plain_alert_that_replaces_the_reminder(self):
        self.run_schedule(result(date="2026-12-18", court_short="#7A", private=True))
        alert = self.outcome()
        self.assertEqual((alert["kind"], alert["title"], alert["replaces"]), ("booking_ok", "Booked court 7A", REMINDER))
        self.assertEqual(alert["body"], "Court 7A on Fri 12/18 at 8:00 PM for 2 hours.")

    def test_a_failed_run_sends_one_alert_that_replaces_the_reminder(self):
        self.run_schedule(NOT_BOOKED, 1)
        alert = self.outcome()
        self.assertEqual((alert["kind"], alert["replaces"]), ("booking_failed", REMINDER))

    def test_an_unreadable_login_replaces_the_reminder(self):
        self.credentials.return_value = None
        self.run_schedule()
        alert = self.outcome()
        self.assertEqual((alert["id"], alert.get("replaces")), ("no-login-5-20261216", REMINDER))

    def test_a_script_that_cannot_start_replaces_the_reminder(self):
        with mock.patch("asyncio.create_subprocess_exec", mock.AsyncMock(side_effect=OSError("too many open files"))):
            self.run_schedule()
        alert = self.outcome()
        self.assertEqual((alert["id"], alert.get("replaces")), ("error-sched-5-20261216-1200", REMINDER))

    def test_a_bot_error_during_the_run_replaces_the_reminder(self):
        with mock.patch.object(FakeProcess, "communicate", side_effect=RuntimeError("pipe broke")):
            self.run_schedule()
        alert = self.outcome()
        self.assertEqual((alert["kind"], alert.get("replaces")), ("booking_failed", REMINDER))

    def test_the_replaced_id_carries_the_run_day_not_the_day_the_timer_was_set(self):
        self.run_schedule(one_time=True, run_at="2026-12-17T00:20:00")
        self.assertEqual(self.outcome("reminder-5-20261217").get("replaces"), "reminder-5-20261217")

    def test_a_run_that_sent_no_reminder_replaces_nothing(self):
        self.run_schedule(hour=12, minute=30)
        [alert] = self.sent()
        self.assertEqual(alert["kind"], "prompt")
        self.assertNotIn("replaces", alert)

    def test_a_restart_between_the_reminder_and_the_run_still_replaces_it(self):
        alerts.send_alert("info", "Scheduled book #5 runs in 1 hour", "", alert_id=REMINDER)
        self.sent()
        alerts._reset_for_tests()
        self.run_schedule(hour=12, minute=30)
        self.assertEqual(self.outcome().get("replaces"), REMINDER)


class NoPromptTest(OneAlertCase):
    """Nick hears of every booking that worked, also when the question cannot go out."""

    def assert_plain(self):
        alert = self.outcome()
        self.assertEqual((alert["kind"], alert["id"]), ("booking_ok", "task-sched-5-20261216-1200"))

    def test_no_sign_up_app(self):
        with mock.patch.dict(os.environ, {"SIGNUP_APP_URL": ""}):
            self.run_schedule()
        self.assert_plain()

    def test_a_result_with_no_court_or_no_date(self):
        for fields in ({"date": "2026-12-18"}, {"date": "2026-12-18", "court_short": None}, {"court_short": "#7A"}):
            with self.subTest(fields=fields):
                self.board.requests.clear()
                for module in (alerts, task_registry):
                    module._reset_for_tests()
                alerts.OUTBOX_PATH.unlink(missing_ok=True)
                self.run_schedule(result(**fields))
                self.assert_plain()

    def test_a_prompt_that_cannot_be_recorded(self):
        with mock.patch("utils.booker_prompt.record_prompt", side_effect=OSError("disk full")):
            self.run_schedule()
        self.assert_plain()

    def test_a_prompt_that_cannot_be_queued(self):
        with mock.patch("utils.booker_prompt.send_alert", return_value=None):
            self.run_schedule()
        self.assert_plain()

    def test_a_court_booked_again_after_the_board_got_its_question(self):
        self.run_schedule()
        self.assertEqual(self.outcome()["kind"], "prompt")
        with mock.patch.object(bot, "now_eastern", return_value=datetime(2026, 12, 16, 12, 5, tzinfo=LOCAL_TZ)):
            self.run_schedule(BOOKED, hour=12, minute=30)
        again = self.sent()[2:]
        self.assertEqual([(a["kind"], a["id"]) for a in again], [("booking_ok", "task-sched-5-20261216-1205")])


def book_by_hand():
    async def book():
        await bot.start_api_task([bot.get_python_path(), "court_booking.py", "--time", "21:00", "--duration", "2"], "Court Booking", "s")
        await asyncio.gather(*bot._api_runs)

    asyncio.run(book())


class LateCancelTest(OneAlertCase):
    """A cancel that lands after the script printed its result. The court is booked, whatever the exit code says."""

    def cancel_after(self, output, code):
        async def communicate(process):
            [task] = task_registry.list_tasks()
            await task_registry.cancel(task["id"])
            process.returncode = code
            return output.encode(), None

        return mock.patch.object(FakeProcess, "communicate", communicate)

    def assert_one(self, kind):
        self.assertEqual([t["status"] for t in task_registry.list_tasks()], ["cancelled"])
        self.assertEqual(self.outcome()["kind"], kind)

    def test_a_scheduled_booking_still_sends_the_question(self):
        with self.cancel_after(BOOKED, 0):
            self.run_schedule()
        self.assert_one("prompt")

    def test_a_script_killed_after_it_booked_still_sends_its_alert(self):
        with self.cancel_after(result(date="2026-12-18", court_short="#7A", private=True), -15):
            self.run_schedule()
        self.assert_one("booking_ok")

    def test_a_booking_started_by_hand_still_sends_the_question(self):
        with self.cancel_after(BOOKED, 0):
            book_by_hand()
        self.assertEqual([a["kind"] for a in self.sent()], ["prompt"])

    def stop_schedule(self, stop, output):
        """Stop schedule 5 through stop while a real child process that printed output is still going."""
        printed = Path(alerts.OUTBOX_PATH.parent) / "printed"
        child = f"import pathlib, time; print({output!r}, flush=True); pathlib.Path({str(printed)!r}).touch(); time.sleep(60)"
        sched = {"id": 5, "discord_id": 42, "enabled": 1, "last_run": None}

        async def run():
            spawned = asyncio.subprocess.create_subprocess_exec(sys.executable, "-c", child, stdout=-1, stderr=-2)
            cmd = ["python", "court_booking.py", "--time", "20:00", "--duration", "2"]
            with mock.patch("asyncio.create_subprocess_exec", mock.AsyncMock(return_value=await spawned)):
                timer = bot._scheduled_tasks[5] = asyncio.create_task(bot.run_scheduled_script(cmd, "Court Booking", 5, REMINDER))
                while not printed.exists():
                    await asyncio.tasks.sleep(0.01)  # flake-lint: polls for the child's marker file
            await stop(42, 5)
            await asyncio.wait({timer}, timeout=10)

        with mock.patch.object(bot, "_user_schedule", return_value=sched), mock.patch.object(bot, "delete_schedule", return_value=True), \
             mock.patch.object(bot, "schedule_next_run", mock.AsyncMock()):
            asyncio.run(asyncio.wait_for(run(), 30))
        bot._scheduled_tasks.clear()
        self.assertEqual([t["status"] for t in task_registry.list_tasks()], ["cancelled"])
        return [(a["kind"], a.get("replaces")) for a in self.sent()]

    def test_cancelling_the_schedule_after_its_script_booked_still_sends_the_question(self):
        self.assertEqual(self.stop_schedule(bot.cancel_schedule, BOOKED), [("prompt", REMINDER)])

    def test_deleting_the_schedule_after_its_script_booked_still_sends_the_question(self):
        self.assertEqual(self.stop_schedule(bot.remove_schedule, BOOKED), [("prompt", REMINDER)])

    def test_cancelling_the_schedule_before_its_script_booked_sends_nothing(self):
        self.assertEqual(self.stop_schedule(bot.cancel_schedule, "Waiting for the window"), [])

    def test_a_cancelled_run_that_booked_nothing_sends_nothing(self):
        with self.cancel_after(NOT_BOOKED, -15):
            book_by_hand()
        self.assertEqual(self.sent(), [])


class HandBookingTest(OneAlertCase):
    def test_a_booking_started_by_hand_sends_one_alert_and_replaces_nothing(self):
        self.spawn.plan["court_booking.py"] = (BOOKED, 0, False)
        book_by_hand()
        [alert] = self.sent()
        self.assertEqual((alert["kind"], alert["title"]), ("prompt", "Booked 7A, Fri 12/18 at 9 PM. Are you playing?"))
        self.assertNotIn("replaces", alert)


class ReplacesFieldTest(OneAlertCase):
    def test_an_id_of_1_to_200_characters_reaches_the_board_and_any_other_leaves_the_alert_without_it(self):
        with self.assertLogs(alerts.log, "ERROR") as logs:
            for i, replaces in enumerate(("x", "x" * 200, "", "x" * 201, 7)):
                alerts.send_alert("info", "T", "b", alert_id=f"r{i}", replaces=replaces)
            sent = self.sent()
        self.assertEqual([(a["id"], a.get("replaces")) for a in sent], [("r0", "x"), ("r1", "x" * 200), ("r2", None), ("r3", None), ("r4", None)])
        self.assertEqual(len(logs.output), 3)


if __name__ == "__main__":
    unittest.main()
