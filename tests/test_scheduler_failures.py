"""What the scheduler does when a run cannot start: it tells Nick, and the schedule keeps going."""

import asyncio
import unittest
from unittest import mock

import bot
from tests.test_api_routes import API_USER, NOT_BOOKED
from tests.test_api_schedules import ScheduleRoutesCase
from utils import user_store

BODY = {"kind": "book", "day": "friday", "time": "21:00", "duration": 2}


class RunFailureTest(ScheduleRoutesCase):
    def setUp(self):
        self.assertTrue(hasattr(bot, "notify_bot_failure"), "bot.notify_bot_failure is missing")
        super().setUp()
        self.sid = self.create(BODY)["id"]

    def run_schedule(self):
        row = next(s for s in user_store.get_all_schedules() if s["id"] == self.sid)
        self.on_loop(bot.run_scheduled_task(row))

    def assert_told_once(self, alert_id):
        [alert] = self.result_alerts()
        self.assertEqual((alert.args[0], alert.kwargs["alert_id"]), ("booking_failed", alert_id))
        [notice] = self.notice.call_args_list
        self.assertIs(notice.kwargs["success"], False)
        return notice

    def test_no_saved_login_runs_nothing_and_tells_the_webhook_and_the_board(self):
        self.creds = None
        self.run_schedule()
        self.assertEqual(self.spawn.calls, [])
        self.assert_told_once(f"no-login-{self.sid}-20261216")

    def test_a_login_the_key_does_not_open_counts_as_none_and_stays_out_of_the_log(self):
        with mock.patch.object(bot, "get_user_credentials", side_effect=ValueError("ciphertext-secret")), self.assertLogs(level="ERROR") as logs:
            self.run_schedule()
            self.assertEqual(self.call("GET", "/availability?date=2026-12-18")[0], 503)
        self.assertEqual(self.spawn.calls, [])
        self.assert_told_once(f"no-login-{self.sid}-20261216")
        self.assertNotIn("ciphertext-secret", "\n".join(logs.output))

    def test_a_script_that_cannot_start_tells_the_webhook_and_the_board(self):
        with mock.patch("asyncio.create_subprocess_exec", mock.AsyncMock(side_effect=OSError("too many open files"))):
            self.run_schedule()
        notice = self.assert_told_once(f"error-sched-{self.sid}-20261216-1200")
        self.assertIn("too many open files", notice.args[0])
        self.assertNotIn(self.sid, bot._running_scheduled)

    def test_a_bot_error_after_the_script_starts_sends_one_alert(self):
        self.spawn.plan["court_booking.py"] = (NOT_BOOKED, 1, False)
        with mock.patch("tests.test_api_routes.FakeProcess.communicate", side_effect=RuntimeError("pipe broke")):
            self.run_schedule()
        notice = self.assert_told_once(f"task-sched-{self.sid}-20261216-1200")
        self.assertIn("pipe broke", notice.args[0])

    def test_a_bot_error_during_a_cancel_sends_nothing(self):
        async def cancelled_then_broken(process):
            await self.reg.cancel(f"sched-{self.sid}-20261216-1200")
            raise RuntimeError("pipe broke")

        with mock.patch("tests.test_api_routes.FakeProcess.communicate", cancelled_then_broken):
            self.run_schedule()
        self.assertEqual([t["status"] for t in self.reg.list_tasks()], ["cancelled"])
        self.assertEqual((self.result_alerts(), self.notice.call_args_list), ([], []))

    def test_a_failure_after_the_result_alert_sends_no_second_one(self):
        self.spawn.plan["court_booking.py"] = (NOT_BOOKED, 1, False)
        with mock.patch.object(bot, "upload_log_to_paste", side_effect=RuntimeError("paste down")):
            self.run_schedule()
        [alert] = self.result_alerts()
        self.assertEqual(alert.kwargs["alert_id"], f"task-sched-{self.sid}-20261216-1200")
        self.notice.assert_not_called()


class StartupTest(unittest.TestCase):
    def test_an_api_that_cannot_start_leaves_the_scheduler_running(self):
        self.assertTrue(hasattr(bot, "start_bot"), "bot.start_bot is missing")
        with mock.patch.object(bot, "check_schedules") as scheduler, mock.patch.object(bot, "start_poll_dispatcher") as dispatcher, \
             mock.patch.object(bot, "start_api_from_env", side_effect=OverflowError("port must be 0-65535")), \
             mock.patch.object(bot, "check_saved_logins", mock.AsyncMock()) as logins, self.assertLogs(level="ERROR") as logs:
            asyncio.run(bot.start_bot())
        scheduler.start.assert_called_once_with()
        dispatcher.assert_called_once_with()
        logins.assert_awaited_once_with()
        self.assertIn("port must be 0-65535", "\n".join(logs.output))


class SweepTest(ScheduleRoutesCase):
    def test_the_sweep_replaces_a_timer_that_ended_early_and_leaves_a_live_one(self):
        broken, live = self.create(BODY)["id"], self.create({**BODY, "day": "sunday"})["id"]

        async def crash():
            raise RuntimeError("database is locked")

        async def crash_the_timer():
            bot._scheduled_tasks.pop(broken).cancel()
            bot._scheduled_tasks[broken] = asyncio.create_task(crash())
            await asyncio.wait({bot._scheduled_tasks[broken]})
            return bot._scheduled_tasks[broken]

        crashed, kept = self.on_loop(crash_the_timer()), bot._scheduled_tasks[live]
        with self.assertLogs(level="ERROR") as logs:
            self.on_loop(bot.check_schedules.coro())
        self.assertIsNot(bot._scheduled_tasks[broken], crashed)
        self.assertFalse(bot._scheduled_tasks[broken].done())
        self.assertIs(bot._scheduled_tasks[live], kept)
        self.assertIn("database is locked", "\n".join(logs.output))


class LoginCheckTest(ScheduleRoutesCase):
    def setUp(self):
        self.assertTrue(hasattr(bot, "check_saved_logins"), "bot.check_saved_logins is missing")
        super().setUp()
        p = mock.patch.object(bot, "ADMIN_USER_IDS", {API_USER})
        p.start()
        self.addCleanup(p.stop)

    def test_startup_warns_once_when_a_login_bookings_need_cannot_be_read(self):
        self.on_loop(bot.check_saved_logins())
        self.assertEqual((self.result_alerts(), self.notice.call_args_list), ([], []))
        # Another user's schedule needs its owner's login too, and get_user_credentials knows only the API user.
        user_store.save_schedule(discord_id=5151, task_type="book", day_of_week=1, hour=19, minute=55, params={})
        self.on_loop(bot.check_saved_logins())
        [alert] = self.result_alerts()
        self.assertEqual(alert.kwargs["alert_id"], "unreadable-login-20261216")
        self.assertIn("1 of the 2", alert.args[2])
        self.notice.assert_called_once()


if __name__ == "__main__":
    unittest.main()
