"""The 9 PM try after a failed 8 PM booking: the real API, scheduler functions, and a temp users.db, with the script faked."""

import asyncio
import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

import bot
from constants import LOCAL_TZ
from tests.test_api_routes import API_USER, flag, wait_for
from tests.test_api_schedules import ScheduleRoutesCase
from utils import user_store

REAL_TIMER = bot.schedule_next_run
NO_COURT = "Scanning courts\nNo courts available at the requested time!\n"
TOO_EARLY = "Member is only allowed to reserve up to 6 days in advance"


def at(hour, minute, second=0, micro=0):
    """A moment on Tuesday 2026-12-29, the run day of a Monday 8 PM game."""
    return datetime(2026, 12, 29, hour, minute, second, micro, tzinfo=LOCAL_TZ)


def lost(**fields):
    """The result of a run whose every request was refused."""
    body = {"success": False, "courts_tried": ["5C"], "timed_out": 0, "failure_reasons": [TOO_EARLY, "No available courts"], **fields}
    return "===REQUESTS_START===\n===RESULT_JSON===" + json.dumps(body) + "===END_RESULT_JSON===\n"


class FallbackCase(ScheduleRoutesCase):
    def setUp(self):
        super().setUp()
        self.assertTrue(hasattr(bot, "_plan_fallback"), "bot has no 9 PM try")
        self.now = at(12, 0)
        self.sid = self.create({"kind": "book", "day": "monday", "time": "20:00", "duration": 3})["id"]
        self.now = at(20, 0, 5)

    def start(self, sid):
        """Run a schedule the way its woken timer does."""
        row = next(s for s in user_store.get_all_schedules() if s["id"] == sid)

        async def begin():
            return asyncio.create_task(bot.run_scheduled_task(row))

        return self.on_loop(begin())

    def run_8pm(self, output=NO_COURT, code=1, sid=None):
        self.spawn.plan["court_booking.py"] = (output, code, False)
        run = self.start(sid or self.sid)
        wait_for(run.done)
        self.assertIsNone(run.exception())
        user_store.update_schedule_last_run(sid or self.sid, "2026-12-29")

    def fallbacks(self):
        return [r for r in self.rows() if (r["params"] or {}).get("fallback_for")]

    def last_body(self):
        return self.result_alerts()[-1].args[2]


class PlanTest(FallbackCase):
    def test_a_scan_that_finds_no_court_saves_a_two_hour_try_at_9_and_says_so(self):
        self.now = at(19, 55, 40)
        self.run_8pm()
        [row] = self.fallbacks()
        self.assertEqual((row["run_at"], row["one_time"], row["enabled"]), ("2026-12-29T20:55:00", True, True))
        self.assertEqual((row["params"]["booking_time"], row["params"]["duration"]), ("21:00", 2.0))
        self.assertIn(row["id"], bot._scheduled_tasks)
        self.assertEqual(self.last_body().splitlines()[0], "The bot tries again at 9 PM tonight, for 2 hours from 9 PM.")
        listed = self.listed(row["id"])
        self.assertEqual((listed["kind"], listed["date"], listed["time"]), ("once", "2027-01-04", "21:00"))

    def test_a_lost_race_saves_a_try_and_its_alert_leaves_out_the_early_refusal(self):
        self.run_8pm(lost())
        self.assertEqual(len(self.fallbacks()), 1)
        self.assertIn("The bot tries again at 9 PM", self.last_body())
        self.assertIn("Someone else booked the court", self.last_body())
        self.assertNotIn("too early", self.last_body())

    def test_an_early_refusal_stays_in_the_alert_when_it_is_the_only_answer(self):
        self.run_8pm(lost(failure_reasons=[TOO_EARLY]))
        self.assertIn("too early", self.last_body())

    def test_the_try_keeps_the_courts_the_private_flag_and_a_shorter_duration(self):
        self.now = at(12, 0)
        sid = self.create({"kind": "once", "date": "2027-01-04", "time": "20:00", "duration": 1, "courts": ["5C", "7A"], "private": True})["id"]
        self.now = at(20, 0, 5)
        self.run_8pm(sid=sid)
        [row] = self.fallbacks()
        self.assertEqual((row["params"]["court"], row["params"]["private"], row["params"]["duration"]), ("5C,7A", True, 1.0))
        self.assertIn("for 1 hour from", self.last_body())

    def test_a_run_that_may_have_booked_gets_no_try_and_the_alert_says_why(self):
        for name, output in (
            ("a timeout", lost(timed_out=1)),
            ("a gateway error", lost(unclear=1)),
            ("a crash after the requests began", "===REQUESTS_START===\nTraceback\n"),
        ):
            with self.subTest(name):
                self.now += timedelta(minutes=1)
                self.run_8pm(output)
                self.assertEqual(self.fallbacks(), [])
                self.assertIn("There is no 9 PM try", self.last_body())

    def test_no_try_when_the_run_or_the_member_already_has_a_court_or_the_command_was_bad(self):
        for name, output, code in (
            ("booked", lost(success=True), 0),
            ("booked, then failed", lost(success=True), 1),
            ("has a reservation", lost(failure_reasons=["Member already has a reservation"]), 1),
            ("prime time limit", lost(failure_reasons=["Member is restricted to 1 Prime Time reservation"]), 1),
            ("bad flags", "Usage: court_booking.py", 2),
        ):
            with self.subTest(name):
                self.now += timedelta(minutes=1)
                self.run_8pm(output, code)
                self.assertEqual(self.fallbacks(), [])
                self.assertNotIn("9 PM", self.last_body())

    def test_only_an_8_pm_booking_gets_a_try(self):
        for time in ("19:30", "21:00"):
            with self.subTest(time):
                self.now = at(12, 0)
                sid = self.create({"kind": "book", "day": "monday", "time": time, "duration": 1})["id"]
                self.now = at(20, 0, 5)
                self.run_8pm(sid=sid)
                self.assertEqual(self.fallbacks(), [])

    def test_a_run_that_ends_after_the_try_was_due_saves_none(self):
        self.now = at(20, 55)
        self.run_8pm()
        self.assertEqual(self.fallbacks(), [])

    def test_another_9_pm_booking_tonight_takes_the_place_of_the_try(self):
        self.now = at(12, 0)
        own = self.create({"kind": "book", "day": "monday", "time": "21:00", "duration": 2})["id"]
        self.now = at(20, 0, 5)
        self.run_8pm()
        self.assertEqual(self.fallbacks(), [])
        self.assertIn("Another schedule already tries for 9 PM", self.last_body())

        # One that will not run tonight leaves the try in place.
        for action in ("skip", "pause"):
            with self.subTest(action):
                self.call("POST", f"/schedules/{own}/{action}")
                self.now += timedelta(minutes=1)
                self.run_8pm()
                [row] = self.fallbacks()
                self.call("DELETE", f"/schedules/{row['id']}")
        self.call("DELETE", f"/schedules/{own}")
        self.create({"kind": "book", "day": "tuesday", "time": "21:00", "duration": 2})
        self.now += timedelta(minutes=1)
        self.run_8pm()
        self.assertEqual(len(self.fallbacks()), 1)

    def test_a_database_error_still_sends_the_failure_alert(self):
        with mock.patch.object(bot, "save_schedule", side_effect=OSError("disk full")), self.assertLogs(level="ERROR"):
            self.run_8pm()
        self.assertEqual(len(self.result_alerts()), 1)
        self.assertNotIn("9 PM", self.last_body())


class StopTest(FallbackCase):
    ACTIONS = {"pause": ("POST", "/pause"), "cancel": ("POST", "/cancel"), "delete": ("DELETE", "")}

    def stop(self, name, sid):
        method, path = self.ACTIONS[name]
        status, out = self.call(method, f"/schedules/{sid}{path}")
        self.assertEqual(status, 200, out)

    def new_8pm(self):
        now, self.now = self.now, at(12, 0)
        sid = self.create({"kind": "book", "day": "monday", "time": "20:00", "duration": 3})["id"]
        self.now = now + timedelta(minutes=1)
        return sid

    def test_stopping_the_8_pm_schedule_drops_its_waiting_try_only(self):
        self.run_8pm()
        [other] = self.fallbacks()
        self.call("POST", f"/schedules/{other['id']}/skip")
        for name in self.ACTIONS:
            with self.subTest(name):
                sid = self.new_8pm()
                self.run_8pm(sid=sid)
                [row] = [r for r in self.fallbacks() if r["params"]["fallback_for"] == sid]
                timer = bot._scheduled_tasks[row["id"]]
                self.stop(name, sid)
                self.assertEqual([r["id"] for r in self.fallbacks()], [other["id"]])
                wait_for(timer.cancelled)
                # Tonight's run is over, so the stop must not cost next week's.
                self.assertFalse(any(r["skip_next"] for r in self.rows() if r["id"] == sid))

    def test_stopping_the_8_pm_schedule_during_its_run_leaves_no_try(self):
        for name in self.ACTIONS:
            with self.subTest(name):
                sid = self.new_8pm()
                self.spawn.plan["court_booking.py"] = (NO_COURT, 1, True)
                run = self.start(sid)
                wait_for(lambda: sid in bot._running_scheduled)
                self.stop(name, sid)
                self.spawn.calls[-1][2].release()
                wait_for(run.done)
                self.assertEqual(self.fallbacks(), [])
                self.assertNotIn(sid, bot._no_fallback)

    def test_a_cancel_between_the_script_exit_and_its_output_leaves_no_try(self):
        self.spawn.plan["court_booking.py"] = (NO_COURT, 1, True)
        run = self.start(self.sid)
        wait_for(lambda: self.sid in bot._running_scheduled)
        proc = self.spawn.calls[-1][2]
        proc.returncode = 1
        self.stop("cancel", self.sid)
        proc.release()
        wait_for(run.done)
        self.assertEqual(self.fallbacks(), [])

    def test_a_task_cancel_leaves_no_try(self):
        # A script that catches the signal exits with 1 like a failed booking.
        with mock.patch("tests.test_api_routes.FakeProcess.terminate", lambda proc: proc.done.set()):
            self.spawn.plan["court_booking.py"] = (NO_COURT, 1, True)
            run = self.start(self.sid)
            wait_for(lambda: self.sid in bot._running_scheduled)
            [task] = [t for t in self.reg.list_tasks() if t["status"] == "running"]
            self.assertEqual(self.call("POST", f"/tasks/{task['id']}/cancel")[0], 200)
            wait_for(run.done)
        self.assertEqual(self.fallbacks(), [])

    def test_pausing_the_8_pm_schedule_stops_a_try_in_flight(self):
        self.run_8pm()
        [row] = self.fallbacks()
        proc = self.in_flight(row["id"])
        self.stop("pause", self.sid)
        self.assertEqual(proc.signals, ["terminate"])
        self.assertEqual(self.fallbacks(), [])


class RestartTest(FallbackCase):
    def restart(self):
        """Drop every timer, then start them from the database, as a new bot process does."""
        async def again():
            for timer in bot._scheduled_tasks.values():
                timer.cancel()
            bot._scheduled_tasks.clear()
            with mock.patch.object(bot, "schedule_next_run", REAL_TIMER):
                await bot.check_schedules.coro()

        self.on_loop(again())

    def test_a_restart_before_9_keeps_the_try_and_it_books_9_pm_once(self):
        self.run_8pm()
        [row] = self.fallbacks()
        self.now = at(20, 54, 59, 900000)
        self.restart()
        wait_for(lambda: len(self.spawn.calls) == 2)
        cmd = self.spawn.calls[-1][0]
        self.assertEqual((flag(cmd, "--time"), float(flag(cmd, "--duration")), flag(cmd, "--date")), ("21:00", 2.0, "latest"))
        wait_for(lambda: not self.fallbacks())
        # The failed try sets no third one.
        self.assertEqual([r["id"] for r in self.rows()], [self.sid])
        self.assertEqual(self.result_alerts()[-1].args[1], "Court Booking (9 PM try) failed")
        self.assertNotIn(row["id"], bot._scheduled_tasks)

    def test_a_restart_after_the_try_was_due_does_not_run_it_and_tells_nick(self):
        self.run_8pm()
        [row] = self.fallbacks()
        self.now = at(20, 55, 1)
        self.restart()
        wait_for(lambda: not self.fallbacks())
        alert = wait_for(lambda: self.result_alerts()[1:])[0]
        self.assertEqual((alert.args[1], alert.kwargs["alert_id"]), ("The 9 PM try has no result", f"missed-fallback-{row['id']}"))
        self.assertEqual(len(self.spawn.calls), 1)

    def test_a_missed_one_time_booking_that_is_no_try_stays_silent(self):
        self.now = at(12, 0)
        once = self.create({"kind": "once", "date": "2027-01-04", "time": "20:30", "duration": 1})["id"]
        self.now = at(20, 40)
        self.restart()
        wait_for(lambda: once not in [r["id"] for r in self.rows()])
        self.assertEqual(self.result_alerts(), [])


if __name__ == "__main__":
    unittest.main()
