"""The schedule routes against a real server on 127.0.0.1 and a temp users.db, with the timers and scripts faked."""

import asyncio
import importlib.util
import socket
import threading
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import bot
from constants import LOCAL_TZ, MAX_DAYS_AHEAD
from tests.test_api_routes import API_USER, NOON, QUIET, FakeProcess, RoutesCase, flag, wait_for
from tests.test_api_server import TOKEN, call
from utils import user_store

OTHER_USER = 5151


def _schedules_module():
    assert importlib.util.find_spec("utils.api.schedules") is not None, "utils/api/schedules.py is missing"
    from utils.api import schedules

    return schedules


class ScheduleMappingTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("utils.api.schedules"), "utils/api/schedules.py is missing")
        self.m = _schedules_module()

    def test_play_day_maps_to_the_run_day_six_days_before_for_every_weekday(self):
        # A Monday game runs on the Tuesday of the week before.
        expected_run = ["tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "monday"]
        for play, run_name in enumerate(expected_run):
            with self.subTest(play=self.m.WEEKDAYS[play]):
                run = self.m.book_run_day(play)
                self.assertEqual(self.m.WEEKDAYS[run], run_name)
                self.assertEqual(self.m.book_play_day(run), play)
                # The run date plus MAX_DAYS_AHEAD lands on the play weekday.
                run_date = date(2026, 12, 14) + timedelta(days=run)
                self.assertEqual((run_date + timedelta(days=MAX_DAYS_AHEAD)).weekday(), play)

    def test_run_starts_five_minutes_before_the_slot_and_refuses_one_on_the_day_before(self):
        self.assertEqual(self.m.run_clock(20, 0), (19, 55))
        self.assertEqual(self.m.run_clock(10, 2), (9, 57))
        self.assertEqual(self.m.run_clock(0, 5), (0, 0))
        with self.assertRaises(ValueError):
            self.m.run_clock(0, 4)

    def test_stored_court_text_reads_as_short_names(self):
        courts = bot.COURTS
        self.assertEqual(self.m.courts_from_param("any", courts), [])
        self.assertEqual(self.m.courts_from_param("ANY", courts), [])
        self.assertEqual(self.m.courts_from_param(None, courts), [])
        self.assertEqual(self.m.courts_from_param("Pickleball Court #7A (Bubble B)", courts), ["7A"])
        self.assertEqual(self.m.courts_from_param("pickleball court 5b (bubble b)", courts), ["5B"])
        self.assertEqual(self.m.courts_from_param(" 5c , 6A,", courts), ["5C", "6A"])
        self.assertEqual(self.m.courts_from_param("8b,Court Nine ", courts), ["8B", "Court Nine"])

    def test_api_courts_write_as_any_a_full_name_or_a_comma_list(self):
        courts = bot.COURTS
        self.assertEqual(self.m.court_param([], courts), "any")
        self.assertEqual(self.m.court_param(["6C"], courts), "Pickleball Court 6C (Bubble B)")
        self.assertEqual(self.m.court_param(["5C", "8A", "6B"], courts), "5C,8A,6B")
        for names in ([], ["8A"], ["5D", "7B"]):
            self.assertEqual(self.m.courts_from_param(self.m.court_param(names, courts), courts), names)


class NextRunTest(unittest.TestCase):
    """next_run against what schedule_next_run itself waits for, with the clock fixed."""

    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("utils.api.schedules"), "utils/api/schedules.py is missing")
        self.m = _schedules_module()

    def timer_fires_at(self, row: dict, now: datetime) -> datetime:
        """Run the real schedule_next_run until its first sleep and read when it means to fire."""
        sleeps = []

        async def stop(seconds):
            sleeps.append(seconds)
            raise asyncio.CancelledError

        sched = dict(row, discord_id=API_USER, task_type="book", params=None)
        with mock.patch.object(bot, "now_eastern", return_value=now), mock.patch("asyncio.sleep", stop):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(bot.schedule_next_run(sched))
        # Each case is over an hour out, so the first sleep ends an hour before the run, at the reminder.
        return now + timedelta(seconds=sleeps[0] + 3600)

    def test_cases_match_the_timer(self):
        wed_noon = NOON
        wed_evening = datetime(2026, 12, 16, 20, 30, tzinfo=LOCAL_TZ)
        cases = [
            ("run day later this week", {"day_of_week": 4, "hour": 19, "minute": 55, "last_run": None}, wed_noon, datetime(2026, 12, 18, 19, 55)),
            ("run day earlier in the week", {"day_of_week": 0, "hour": 7, "minute": 0, "last_run": "2026-12-14"}, wed_noon, datetime(2026, 12, 21, 7, 0)),
            ("today, before the run time", {"day_of_week": 2, "hour": 19, "minute": 55, "last_run": None}, wed_noon, datetime(2026, 12, 16, 19, 55)),
            ("today, at the run minute", {"day_of_week": 2, "hour": 19, "minute": 55, "last_run": "2026-12-09"}, datetime(2026, 12, 16, 19, 55, tzinfo=LOCAL_TZ), datetime(2026, 12, 23, 19, 55)),
            ("today, after the run time", {"day_of_week": 2, "hour": 19, "minute": 55, "last_run": "2026-12-09"}, wed_evening, datetime(2026, 12, 23, 19, 55)),
            ("today, already ran today", {"day_of_week": 2, "hour": 21, "minute": 0, "last_run": "2026-12-16"}, wed_noon, datetime(2026, 12, 23, 21, 0)),
        ]
        for name, row, now, expected in cases:
            with self.subTest(name):
                row = dict(row, id=1, enabled=True)
                got = self.m.next_run(row, now)
                self.assertEqual(got, expected.replace(tzinfo=LOCAL_TZ))
                self.assertEqual(got, self.timer_fires_at(row, now))

    def test_paused_has_no_next_run_and_a_one_time_run_is_its_run_at(self):
        weekly = {"id": 1, "day_of_week": 4, "hour": 19, "minute": 55, "last_run": None, "enabled": False}
        self.assertIsNone(self.m.next_run(weekly, NOON))
        once = {"id": 2, "day_of_week": 6, "hour": 20, "minute": 55, "enabled": True, "one_time": True, "run_at": "2026-12-20T20:55:00"}
        self.assertEqual(self.m.next_run(once, NOON).isoformat(), "2026-12-20T20:55:00-05:00")


class ScheduleRoutesCase(RoutesCase):
    def setUp(self):
        super().setUp()
        self.assertIsNotNone(importlib.util.find_spec("utils.api.schedules"), "utils/api/schedules.py is missing")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.timers: list[dict] = []

        async def fake_timer(sched):
            # Stands in for schedule_next_run, which would sleep until the run time.
            self.timers.append(sched)
            await asyncio.Event().wait()

        for p in (
            mock.patch.object(user_store, "_get_db_path", return_value=Path(tmp.name) / "users.db"),
            mock.patch.object(bot, "schedule_next_run", fake_timer),
            mock.patch.object(bot, "now_eastern", side_effect=lambda: self.now),
        ):
            p.start()
            self.addCleanup(p.stop)

        def drop_timers():
            async def drop():
                for task in list(bot._scheduled_tasks.values()):
                    task.cancel()
                bot._scheduled_tasks.clear()
                bot._running_scheduled.clear()

            asyncio.run_coroutine_threadsafe(drop(), self.loop).result(5)

        # Registered after the loop's own cleanup, so it runs first, while the loop is still up.
        self.addCleanup(drop_timers)

    def on_loop(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(5)

    def rows(self, uid=API_USER):
        return user_store.get_user_schedules(uid)

    def create(self, body):
        status, out = self.call("POST", "/schedules", body)
        self.assertEqual(status, 200, out)
        return out

    def listed(self, sid):
        status, out = self.call("GET", "/schedules")
        self.assertEqual(status, 200, out)
        return next(s for s in out if s["id"] == sid)

    def in_flight(self, sid):
        proc = FakeProcess(self.loop, "", 0, hold=True)
        bot._running_scheduled[sid] = (proc, "Court Booking (Scheduled)")
        return proc


class CreateTest(ScheduleRoutesCase):
    def test_weekly_book_stores_the_run_day_and_time_and_reads_back_in_play_terms(self):
        out = self.create({"kind": "book", "day": "monday", "time": "20:00", "duration": 3, "run_time": "07:00"})
        [row] = self.rows()
        self.assertEqual((row["task_type"], row["day_of_week"], row["hour"], row["minute"]), ("book", 1, 19, 55))
        self.assertFalse(row["one_time"])
        self.assertEqual(row["params"], {"booking_time": "20:00", "duration": 3.0, "court": "any", "private": False})

        listed = self.listed(row["id"])
        self.assertEqual(listed, out)
        self.assertEqual(listed["kind"], "book")
        self.assertEqual((listed["day"], listed["time"]), ("monday", "20:00"))
        self.assertEqual((listed["run_day"], listed["run_time"]), ("tuesday", "19:55"))
        self.assertEqual((listed["duration"], listed["courts"], listed["private"]), (3.0, [], False))
        self.assertEqual((listed["paused"], listed["skip_next"], listed["running"]), (False, False, False))
        self.assertEqual(listed["next_run"], "2026-12-22T19:55:00-05:00")
        books_for = date.fromisoformat(listed["books_for"])
        self.assertEqual(books_for.weekday(), 0)
        self.assertEqual(books_for, date(2026, 12, 22) + timedelta(days=MAX_DAYS_AHEAD))
        # The timer starts at once, not at the next 5-minute check.
        wait_for(lambda: [t for t in self.timers if t["id"] == row["id"]])
        self.assertIn(row["id"], bot._scheduled_tasks)

    def test_once_runs_six_days_before_the_date_five_minutes_before_the_slot(self):
        play = NOON.date() + timedelta(days=10)
        out = self.create({"kind": "once", "date": play.isoformat(), "time": "21:00", "duration": 2, "courts": ["7A"], "private": True})
        [row] = self.rows()
        self.assertTrue(row["one_time"])
        self.assertEqual(row["run_at"], "2026-12-20T20:55:00")
        self.assertEqual((row["day_of_week"], row["hour"], row["minute"]), (6, 20, 55))
        self.assertEqual(row["params"]["court"], "Pickleball Court #7A (Bubble B)")
        self.assertIs(row["params"]["private"], True)

        listed = self.listed(row["id"])
        self.assertEqual(listed, out)
        self.assertEqual((listed["kind"], listed["date"], listed["time"]), ("once", "2026-12-26", "21:00"))
        self.assertEqual((listed["run_day"], listed["run_time"]), ("sunday", "20:55"))
        self.assertEqual(listed["next_run"], "2026-12-20T20:55:00-05:00")
        self.assertEqual((listed["courts"], listed["private"]), (["7A"], True))
        self.assertNotIn("day", listed)

    def test_once_whose_run_moment_has_passed_is_400_and_saves_nothing(self):
        # Played 6 days out at 12:04, it would have run today at 11:59, before noon.
        status, out = self.call("POST", "/schedules", {"kind": "once", "date": "2026-12-22", "time": "12:04", "duration": 2})
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_request")
        self.assertIn("/book", out["message"])
        self.assertEqual(self.rows(), [])
        # At 12:05 it would run at noon, which is now: too late as well.
        self.assertEqual(self.call("POST", "/schedules", {"kind": "once", "date": "2026-12-22", "time": "12:05", "duration": 2})[0], 400)
        self.assertEqual(self.rows(), [])
        # At 12:06 the run is 12:01, still ahead.
        self.create({"kind": "once", "date": "2026-12-22", "time": "12:06", "duration": 2})
        self.assertEqual(self.rows()[0]["run_at"], "2026-12-16T12:01:00")

    def test_openplay_runs_on_its_table_day_at_the_given_time(self):
        out = self.create({"kind": "openplay", "day": "tuesday", "time": "19:00", "duration": 2, "courts": ["5C"]})
        [row] = self.rows()
        self.assertEqual((row["task_type"], row["day_of_week"], row["hour"], row["minute"]), ("openplay", 3, 19, 0))
        self.assertIsNone(row["params"])
        self.assertEqual((out["kind"], out["day"], out["time"]), ("openplay", "tuesday", "19:00"))
        self.assertEqual((out["run_day"], out["run_time"]), ("thursday", "19:00"))
        self.assertEqual(out["next_run"], "2026-12-17T19:00:00-05:00")
        self.assertEqual(out["books_for"], "2026-12-22")
        for key in ("duration", "courts", "private", "date"):
            self.assertNotIn(key, out)

        thursday = self.create({"kind": "openplay", "day": "thursday", "time": "08:30"})
        self.assertEqual((thursday["run_day"], thursday["run_time"]), ("saturday", "08:30"))
        self.assertEqual(thursday["books_for"], "2026-12-24")

    def test_several_courts_round_trip_as_a_list_and_run_with_courts(self):
        out = self.create({"kind": "book", "day": "friday", "time": "21:00", "duration": 2, "courts": ["5C", "6a"]})
        self.assertEqual(out["courts"], ["5C", "6A"])
        [row] = self.rows()
        self.assertEqual(row["params"]["court"], "5C,6A")
        cmd = self.scheduled_command(row)
        self.assertEqual(flag(cmd, "--courts"), "5C,6A")
        self.assertNotIn("--court", cmd)
        self.assertEqual(flag(cmd, "--date"), "latest")
        self.assertEqual(flag(cmd, "--time"), "21:00")
        self.assertIn("--no-wait", cmd)

    def test_one_court_runs_with_court_by_full_name(self):
        self.create({"kind": "book", "day": "friday", "time": "21:00", "duration": 2, "courts": ["8B"], "private": True})
        cmd = self.scheduled_command(self.rows()[0])
        self.assertEqual(flag(cmd, "--court"), "Pickleball Court #8B (Bubble B)")
        self.assertNotIn("--courts", cmd)
        self.assertIn("--private", cmd)
        self.assertIn("--no-wait", cmd)

    def scheduled_command(self, row) -> list[str]:
        run = mock.AsyncMock()
        with mock.patch.object(bot, "run_scheduled_script", run), \
             mock.patch.object(bot.client, "fetch_user", new=mock.AsyncMock(return_value=None)):
            self.on_loop(bot.run_scheduled_task(dict(row, discord_id=API_USER)))
        return run.call_args.args[0]

    def test_missing_or_bad_fields_are_400_and_save_nothing(self):
        bodies = [
            {},
            {"kind": "weekly", "day": "monday", "time": "20:00", "duration": 2},
            {"kind": "book", "time": "20:00", "duration": 2},
            {"kind": "book", "day": "Mon", "time": "20:00", "duration": 2},
            {"kind": "book", "day": "monday", "duration": 2},
            {"kind": "book", "day": "monday", "time": "25:00", "duration": 2},
            {"kind": "book", "day": "monday", "time": "00:04", "duration": 2},
            {"kind": "book", "day": "monday", "time": "20:00"},
            {"kind": "book", "day": "monday", "time": "20:00", "duration": 4},
            {"kind": "book", "day": "monday", "time": "20:00", "duration": "2"},
            {"kind": "book", "day": "monday", "time": "20:00", "duration": 2, "courts": "5C"},
            {"kind": "book", "day": "monday", "time": "20:00", "duration": 2, "courts": ["9Z"]},
            {"kind": "book", "day": "monday", "time": "20:00", "duration": 2, "private": "yes"},
            {"kind": "once", "date": "12/26/2026", "time": "21:00", "duration": 2},
            {"kind": "once", "time": "21:00", "duration": 2},
            {"kind": "once", "date": "2026-12-26", "time": "00:02", "duration": 2},
            {"kind": "once", "date": "2026-12-26", "time": "21:00"},
            {"kind": "openplay", "day": "monday", "time": "19:00"},
            {"kind": "openplay", "day": "tuesday"},
        ]
        for body in bodies:
            with self.subTest(body=body):
                status, out = self.call("POST", "/schedules", body)
                self.assertEqual(status, 400, out)
                self.assertEqual(out["error"], "bad_request")
        self.assertEqual(self.rows(), [])
        self.assertEqual(bot._scheduled_tasks, {})

    def test_schedule_routes_work_in_the_quiet_window(self):
        self.now = QUIET
        out = self.create({"kind": "book", "day": "monday", "time": "20:00", "duration": 2})
        self.assertEqual(self.call("POST", f"/schedules/{out['id']}/skip")[0], 200)
        self.assertEqual(self.call("GET", "/schedules")[0], 200)
        self.assertEqual(self.spawn.calls, [])


class ManageTest(ScheduleRoutesCase):
    def setUp(self):
        super().setUp()
        self.sid = self.create({"kind": "book", "day": "monday", "time": "20:00", "duration": 3})["id"]

    def test_pause_clears_next_run_and_resume_restores_it(self):
        before = self.listed(self.sid)["next_run"]
        status, out = self.call("POST", f"/schedules/{self.sid}/pause")
        self.assertEqual(status, 200, out)
        self.assertEqual((out["paused"], out["next_run"]), (True, None))
        self.assertEqual((self.listed(self.sid)["paused"], self.listed(self.sid)["next_run"]), (True, None))
        self.assertFalse(self.rows()[0]["enabled"])

        status, out = self.call("POST", f"/schedules/{self.sid}/resume")
        self.assertEqual(status, 200, out)
        self.assertEqual((out["paused"], out["next_run"]), (False, before))
        self.assertTrue(self.rows()[0]["enabled"])

    def test_a_paused_open_play_schedule_still_lists(self):
        sid = self.create({"kind": "openplay", "day": "tuesday", "time": "19:00"})["id"]
        self.call("POST", f"/schedules/{sid}/pause")
        status, out = self.call("GET", "/schedules")
        self.assertEqual(status, 200, out)
        row = next(r for r in out if r["id"] == sid)
        self.assertEqual((row["paused"], row["next_run"], row["books_for"], row["day"]), (True, None, None, "tuesday"))

    def test_skip_sets_skip_next(self):
        status, out = self.call("POST", f"/schedules/{self.sid}/skip")
        self.assertEqual(status, 200, out)
        self.assertIs(out["skip_next"], True)
        self.assertIs(self.rows()[0]["skip_next"], True)

    def test_cancel_stops_the_run_in_flight_and_marks_today_as_run(self):
        proc = self.in_flight(self.sid)
        self.assertIs(self.listed(self.sid)["running"], True)
        first_timer = bot._scheduled_tasks[self.sid]

        status, out = self.call("POST", f"/schedules/{self.sid}/cancel")
        self.assertEqual(status, 200, out)
        self.assertEqual(proc.signals, ["terminate"])
        self.assertIs(out["running"], False)
        self.assertNotIn(self.sid, bot._running_scheduled)
        self.assertEqual(self.rows()[0]["last_run"], "2026-12-16")
        # The old timer is stopped and a new one starts that knows today already ran.
        self.assertTrue(first_timer.cancelled())
        wait_for(lambda: [t for t in self.timers if t["id"] == self.sid and t["last_run"] == "2026-12-16"])
        self.assertIsNot(bot._scheduled_tasks[self.sid], first_timer)

    def test_cancel_and_delete_record_the_stopped_run_as_cancelled(self):
        self.spawn.plan["court_booking.py"] = ("", 0, True)
        for p in (mock.patch.object(bot.client, "fetch_user", mock.AsyncMock(return_value=None)),):
            p.start()
            self.addCleanup(p.stop)
        other = self.create({"kind": "book", "day": "friday", "time": "18:00", "duration": 2})["id"]
        for sid, method, path in ((self.sid, "POST", f"/schedules/{self.sid}/cancel"), (other, "DELETE", f"/schedules/{other}")):
            row = dict(next(r for r in self.rows() if r["id"] == sid), discord_id=API_USER)

            async def start_run():
                bot._scheduled_tasks.pop(sid).cancel()
                bot._scheduled_tasks[sid] = asyncio.create_task(bot.run_scheduled_task(row))

            asyncio.run_coroutine_threadsafe(start_run(), self.loop).result(5)
            wait_for(lambda: sid in bot._running_scheduled)
            status, out = self.call(method, path)
            self.assertEqual(status, 200, out)
            [task] = [t for t in self.reg.list_tasks() if t.get("schedule_id") == sid]
            wait_for(lambda: self.reg.get(task["id"])["status"] != "running")
            self.assertEqual(self.reg.get(task["id"])["status"], "cancelled")

    def test_cancel_before_the_run_day_skips_the_coming_run(self):
        # Wednesday noon, and this schedule runs Tuesday: the run to skip is next Tuesday's.
        timer = bot._scheduled_tasks[self.sid]
        status, out = self.call("POST", f"/schedules/{self.sid}/cancel")
        self.assertEqual(status, 200, out)
        self.assertIs(out["skip_next"], True)
        [row] = self.rows()
        self.assertEqual((row["skip_next"], row["last_run"]), (True, None))
        # The pending timer stays, and reads skip_next when it wakes.
        self.assertIs(bot._scheduled_tasks[self.sid], timer)
        self.assertFalse(timer.cancelled())

    def test_cancel_after_todays_run_leaves_next_week_alone(self):
        user_store.update_schedule_last_run(self.sid, "2026-12-16")
        status, out = self.call("POST", f"/schedules/{self.sid}/cancel")
        self.assertEqual(status, 200, out)
        self.assertIs(out["skip_next"], False)
        self.assertEqual(self.rows()[0]["last_run"], "2026-12-16")

    def test_cancel_after_a_missed_run_time_skips_the_coming_run(self):
        # Runs Wednesday 11:59, and it is Wednesday noon with no run today, since the schedule was made after
        # its run time. The timer waits for next Wednesday, so that is the run to skip.
        sid = self.create({"kind": "book", "day": "tuesday", "time": "12:04", "duration": 2})["id"]
        timer = bot._scheduled_tasks[sid]
        status, out = self.call("POST", f"/schedules/{sid}/cancel")
        self.assertEqual(status, 200, out)
        self.assertIs(out["skip_next"], True)
        row = next(r for r in self.rows() if r["id"] == sid)
        self.assertEqual((row["skip_next"], row["last_run"]), (True, None))
        self.assertIs(bot._scheduled_tasks[sid], timer)
        self.assertEqual(timer.cancelling(), 0)

    def test_cancel_stops_a_run_that_is_waiting_on_discord(self):
        # The timer has woken and run_scheduled_task is fetching the Discord user, before any process starts.
        sid = self.create({"kind": "book", "day": "tuesday", "time": "12:04", "duration": 2})["id"]
        fetching = threading.Event()

        async def slow_fetch(uid):
            fetching.set()
            await asyncio.Event().wait()

        run_script = mock.AsyncMock()
        for p in (mock.patch.object(bot.client, "fetch_user", slow_fetch), mock.patch.object(bot, "run_scheduled_script", run_script)):
            p.start()
            self.addCleanup(p.stop)
        row = dict(next(r for r in self.rows() if r["id"] == sid), discord_id=API_USER)

        async def start_run():
            bot._scheduled_tasks.pop(sid).cancel()
            bot._scheduled_tasks[sid] = asyncio.create_task(bot.run_scheduled_task(row))
            return bot._scheduled_tasks[sid]

        run = asyncio.run_coroutine_threadsafe(start_run(), self.loop).result(5)
        self.assertTrue(fetching.wait(5))
        status, out = self.call("POST", f"/schedules/{sid}/cancel")
        self.assertEqual(status, 200, out)
        wait_for(run.done)
        self.assertTrue(run.cancelled())
        run_script.assert_not_awaited()

    def test_cancel_on_a_paused_schedule_leaves_the_run_after_resume(self):
        self.call("POST", f"/schedules/{self.sid}/pause")
        self.call("POST", f"/schedules/{self.sid}/cancel")
        status, out = self.call("POST", f"/schedules/{self.sid}/resume")
        self.assertEqual(status, 200, out)
        self.assertIs(out["skip_next"], False)

    def test_cancel_on_a_once_stops_its_run_and_deletes_it(self):
        once = self.create({"kind": "once", "date": "2026-12-26", "time": "21:00", "duration": 2})["id"]
        proc = self.in_flight(once)
        status, out = self.call("POST", f"/schedules/{once}/cancel")
        self.assertEqual((status, out), (200, {"ok": True}))
        self.assertEqual(proc.signals, ["terminate"])
        self.assertEqual([r["id"] for r in self.rows()], [self.sid])
        self.assertNotIn(once, bot._scheduled_tasks)

    def test_delete_stops_the_run_in_flight_and_removes_the_schedule(self):
        proc = self.in_flight(self.sid)
        timer = bot._scheduled_tasks[self.sid]
        status, out = self.call("DELETE", f"/schedules/{self.sid}")
        self.assertEqual((status, out), (200, {"ok": True}))
        self.assertEqual(proc.signals, ["terminate"])
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.call("GET", "/schedules"), (200, []))
        self.assertTrue(timer.cancelled())
        self.assertNotIn(self.sid, bot._running_scheduled)

    def test_unknown_id_and_another_users_schedule_are_404(self):
        theirs = user_store.save_schedule(discord_id=OTHER_USER, task_type="book", day_of_week=1, hour=19, minute=55,
                                          params={"booking_time": "20:00", "duration": 2.0, "court": "any"})
        proc = self.in_flight(theirs)
        self.assertNotIn(theirs, [s["id"] for s in self.call("GET", "/schedules")[1]])
        for target in (theirs, 9999, "abc"):
            for method, path in [("POST", f"/schedules/{target}/{a}") for a in ("pause", "resume", "skip", "cancel")] + [("DELETE", f"/schedules/{target}")]:
                with self.subTest(method=method, path=path):
                    status, out = self.call(method, path)
                    self.assertEqual(status, 404, out)
                    self.assertEqual(out["error"], "not_found")
        # The server reads the request line as latin-1, so a raw 0xB2 byte arrives as "²", which isdigit()
        # accepts and int() refuses. urllib will not send a non-ASCII path, so this one goes over a socket.
        with socket.create_connection(("127.0.0.1", self.srv.port), timeout=10) as sock:
            sock.sendall(b"POST /schedules/\xb2/pause HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer "
                         + TOKEN.encode() + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            reply = b""
            while chunk := sock.recv(4096):
                reply += chunk
        self.assertTrue(reply.startswith(b"HTTP/1.0 404") or reply.startswith(b"HTTP/1.1 404"), reply[:80])
        [row] = self.rows(OTHER_USER)
        self.assertEqual((row["enabled"], row["skip_next"], row["last_run"]), (True, False, None))
        self.assertEqual(proc.signals, [])
        self.assertIn(theirs, bot._running_scheduled)

    def test_a_schedule_deleted_after_the_lookup_is_404(self):
        # Discord's /schedule remove can delete the row while the route hops to the bot's loop.
        import dataclasses

        backend = self.srv._httpd.backend
        real = backend.sched

        def deleting_first(op):
            def run(uid, sid):
                user_store.delete_schedule(uid, sid)
                return op(uid, sid)
            return run

        backend.sched = dataclasses.replace(real, **{name: deleting_first(getattr(real, name)) for name in ("pause", "skip", "cancel", "remove")})
        self.addCleanup(setattr, backend, "sched", real)
        once = self.create({"kind": "once", "date": "2026-12-26", "time": "21:00", "duration": 2})["id"]
        for method, path in [("POST", f"/schedules/{self.sid}/pause"), ("POST", f"/schedules/{once}/cancel")]:
            with self.subTest(path=path):
                status, out = self.call(method, path)
                self.assertEqual((status, out["error"]), (404, "not_found"))
        for method, path in [("POST", "/schedules/{}/skip"), ("POST", "/schedules/{}/cancel"), ("DELETE", "/schedules/{}")]:
            sid = self.create({"kind": "book", "day": "monday", "time": "20:00", "duration": 3})["id"]
            with self.subTest(method=method, path=path):
                status, out = self.call(method, path.format(sid))
                self.assertEqual((status, out["error"]), (404, "not_found"))
        self.assertEqual(self.rows(), [])

    def test_every_schedule_route_is_401_without_the_token(self):
        routes = [("GET", "/schedules"), ("POST", "/schedules")] + [
            ("POST", f"/schedules/{self.sid}/{a}") for a in ("pause", "resume", "skip", "cancel")
        ] + [("DELETE", f"/schedules/{self.sid}")]
        for method, path in routes:
            for token in (None, "wrong-token"):
                with self.subTest(method=method, path=path, token=token):
                    body = {"kind": "book", "day": "monday", "time": "20:00", "duration": 2} if method == "POST" else None
                    status, out = call(self.srv.port, method, path, body, token=token)
                    self.assertEqual(status, 401)
                    self.assertEqual(out["error"], "unauthorized")
        [row] = self.rows()
        self.assertEqual((row["enabled"], row["skip_next"], row["last_run"]), (True, False, None))


class DiscordReadBackTest(ScheduleRoutesCase):
    def run_command(self, command, **kwargs):
        interaction = mock.Mock()
        interaction.user.id = API_USER
        interaction.response.send_message = mock.AsyncMock()
        with mock.patch.object(bot, "user_exists", return_value=True):
            self.on_loop(command.callback(interaction, **kwargs))
        return interaction.response.send_message

    def test_a_discord_weekly_book_reads_back_with_its_own_run_time(self):
        reply = self.run_command(bot.schedule_book, day=1, run_time="07:00", booking_time="21:00", duration=2.0, court="5C,6A")
        self.assertIn("Booking Schedule Created", reply.call_args.kwargs["embed"].title)
        [row] = self.rows()
        listed = self.listed(row["id"])
        self.assertEqual((listed["kind"], listed["day"], listed["time"]), ("book", "monday", "21:00"))
        self.assertEqual((listed["run_day"], listed["run_time"]), ("tuesday", "07:00"))
        self.assertEqual(listed["next_run"], "2026-12-22T07:00:00-05:00")
        self.assertEqual(listed["books_for"], "2026-12-28")
        self.assertEqual((listed["courts"], listed["duration"], listed["private"]), (["5C", "6A"], 2.0, False))
        wait_for(lambda: [t for t in self.timers if t["id"] == row["id"]])

    def test_a_discord_openplay_and_a_row_saved_before_the_private_option_read_back(self):
        self.run_command(bot.schedule_openplay, day=5, time="10:00")
        legacy = user_store.save_schedule(discord_id=API_USER, task_type="book", day_of_week=4, hour=7, minute=0,
                                          params={"booking_time": "9:00", "duration": 1.5, "court": "Pickleball Court #7A (Bubble B)"})
        by_kind = {s["kind"]: s for s in self.call("GET", "/schedules")[1]}
        openplay = by_kind["openplay"]
        self.assertEqual((openplay["day"], openplay["time"], openplay["run_day"]), ("thursday", "10:00", "saturday"))
        old = by_kind["book"]
        self.assertEqual(old["id"], legacy)
        self.assertEqual((old["day"], old["time"], old["run_day"], old["run_time"]), ("thursday", "09:00", "friday", "07:00"))
        self.assertEqual((old["courts"], old["private"], old["duration"]), (["7A"], False, 1.5))

    def test_discord_cancel_and_remove_still_reply_as_before(self):
        self.run_command(bot.schedule_book, day=1, run_time="07:00", booking_time="21:00", duration=2.0)
        sid = self.rows()[0]["id"]
        proc = self.in_flight(sid)
        reply = self.run_command(bot.schedule_cancel, schedule_id=sid)
        self.assertIn("Cancelled running task", reply.call_args.args[0])
        self.assertIn("Next run: Tuesday, Dec 22", reply.call_args.args[0])
        self.assertEqual(proc.signals, ["terminate"])
        once = self.create({"kind": "once", "date": "2026-12-26", "time": "21:00", "duration": 2})["id"]
        self.in_flight(once)
        reply = self.run_command(bot.schedule_cancel, schedule_id=once)
        self.assertIn("Cancelled running task", reply.call_args.args[0])
        # The restarted timer still knows it is one-time, so it deletes the schedule rather than run it weekly.
        wait_for(lambda: [t for t in self.timers if t["id"] == once and t["last_run"] == "2026-12-16"])
        restarted = [t for t in self.timers if t["id"] == once][-1]
        self.assertEqual((bool(restarted["one_time"]), restarted["run_at"]), (True, "2026-12-20T20:55:00"))
        # Runs Tuesday. Cancelled on Wednesday, it skips Tuesday Dec 22, so the next run is Dec 29.
        other = self.create({"kind": "book", "day": "monday", "time": "20:00", "duration": 2})["id"]
        reply = self.run_command(bot.schedule_cancel, schedule_id=other)
        self.assertIn("Skipped this week's run", reply.call_args.args[0])
        self.assertIn("Next run: Tuesday, Dec 29", reply.call_args.args[0])
        # A one-time run whose timer woke a minute ago is starting: cancel stops it, not a later run.
        due = user_store.save_schedule(discord_id=API_USER, task_type="book", day_of_week=2, hour=11, minute=59,
                                       params={"booking_time": "12:04", "duration": 2.0, "court": "any"},
                                       run_at="2026-12-16T11:59:00", one_time=True)
        bot._runs_in_progress.add(due)
        self.addCleanup(bot._runs_in_progress.discard, due)
        self.run_command(bot.schedule_cancel, schedule_id=due)
        row = next(r for r in self.rows() if r["id"] == due)
        self.assertEqual((row["skip_next"], row["last_run"]), (False, "2026-12-16"))
        self.run_command(bot.schedule_pause, schedule_id=other)
        reply = self.run_command(bot.schedule_cancel, schedule_id=other)
        self.assertIn("It is paused", reply.call_args.args[0])
        self.assertIs(next(r for r in self.rows() if r["id"] == other)["skip_next"], True)
        reply = self.run_command(bot.schedule_remove, schedule_id=sid)
        self.assertEqual(reply.call_args.args[0], f"✅ Schedule **#{sid}** has been removed.")
        reply = self.run_command(bot.schedule_pause, schedule_id=sid)
        self.assertIn("not found", reply.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
