"""Bugs that sit between the HTTP API plan's pieces: each case drives two pieces together, as production does."""

import asyncio
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import bot
from tests.test_api_routes import API_USER, NOON, RoutesCase
from tests.test_api_server import TOKEN
from tests.test_api_schedules import ScheduleRoutesCase
from utils import user_store

DAY, COURT, PID = "2026-12-20", "5C", "2026-12-20-5C"


class PromptListTest(RoutesCase):
    """GET /prompts (the API server) over the prompt store, when the sign-up app hangs."""

    def setUp(self):
        super().setUp()
        from utils import prompt_store, signup_app

        self.ps = prompt_store
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.players = mock.Mock(return_value=[{"name": "Ann", "crName": "Ann Lee"}])
        for p in (
            mock.patch.object(prompt_store, "STORE_PATH", Path(tmp.name) / "booker_prompts.json"),
            mock.patch.object(prompt_store, "now_eastern", return_value=NOON),
            mock.patch.object(signup_app, "players", self.players),
            mock.patch.object(signup_app, "set_booker_playing", mock.Mock()),
            mock.patch.object(prompt_store, "send_alert", mock.Mock()),
            mock.patch.dict(os.environ, {"SIGNUP_BOOKER_NAME": "Nick"}),
        ):
            p.start()
            self.addCleanup(p.stop)
        prompt_store._reset_for_tests()
        self.addCleanup(prompt_store._reset_for_tests)

    def test_a_hung_signup_app_lists_the_menu_prompt_without_signups(self):
        self.ps.record_prompt(DAY, COURT)
        status, out = self.call("POST", f"/prompts/{PID}", {"action": "cant_play"})
        self.assertEqual((status, out["stage"]), (200, "cant_play_menu"), out)

        def hung(*args):
            self.release.wait(30)
            return []

        self.players.side_effect = hung
        with mock.patch.object(self.ps, "SIGNUPS_TIMEOUT_S", 0.2, create=True):  # flake-lint: the stub hangs until the test ends, so any limit expires.
            try:
                status, out = self.call("GET", "/prompts")
            except OSError as e:
                self.fail(f"GET /prompts never answered: {e!r}")
        self.assertEqual(status, 200, out)
        [prompt] = out
        self.assertEqual((prompt["id"], prompt["stage"]), (PID, "cant_play_menu"))
        self.assertNotIn("signups", prompt)

    def test_an_answer_the_signup_app_takes_long_on_still_reports_its_outcome(self):
        # The sign-up app's calls time out at 20s. Past the API's usual 10s, the answer must still come back.
        from utils import signup_app

        self.ps.record_prompt(DAY, COURT)
        started = threading.Event()

        def slow(*args):
            started.set()
            self.release.wait(30)

        signup_app.set_booker_playing.side_effect = slow
        answer = {}

        def post():
            req = urllib.request.Request(f"http://127.0.0.1:{self.srv.port}/prompts/{PID}", data=b'{"action": "playing"}',
                                         method="POST", headers={"Authorization": f"Bearer {TOKEN}"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    answer["status"] = r.status
            except urllib.error.HTTPError as e:
                answer["status"] = e.code

        client = threading.Thread(target=post, daemon=True)
        client.start()
        self.assertTrue(started.wait(5))
        client.join(10.5)
        self.assertEqual(answer, {}, "the API answered before the sign-up app did")
        self.release.set()
        client.join(10)
        self.assertEqual(answer, {"status": 200})


class EndedRunTest(ScheduleRoutesCase):
    """Cancel and DELETE (the schedule routes) while the timer posts the result of a run whose script has exited."""

    def setUp(self):
        super().setUp()
        self.sid = self.create({"kind": "book", "day": "monday", "time": "20:00", "duration": 3})["id"]

    def ended_run(self):
        async def run_to_the_end():
            proc = await asyncio.subprocess.create_subprocess_exec(sys.executable, "-c", "pass")
            await proc.wait()
            # The transport closes a moment after the exit. From then on terminate raises ProcessLookupError.
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    return proc
                await asyncio.sleep(0.01)
            raise AssertionError("the ended process never closed its transport")

        proc = self.on_loop(run_to_the_end())
        # run_scheduled_script keeps the entry until its finally, after the result alert and the booker prompt.
        bot._running_scheduled[self.sid] = (proc, "Court Booking (Scheduled)")
        # run_scheduled_task holds the id for the whole run, the result included. The set is absent before the fix.
        in_progress = getattr(bot, "_runs_in_progress", set())
        in_progress.add(self.sid)
        self.addCleanup(in_progress.discard, self.sid)

    def assert_timer_left_running(self, timer):
        self.on_loop(asyncio.sleep(0))
        self.assertEqual((timer.cancelling(), timer.done()), (0, False))

    def test_cancel_after_the_script_exits_lets_the_timer_finish_the_run(self):
        self.ended_run()
        timer = bot._scheduled_tasks[self.sid]
        status, out = self.call("POST", f"/schedules/{self.sid}/cancel")
        self.assertEqual(status, 200, out)
        self.assertIs(out["skip_next"], False)
        # This week's run is over. Its timer still owes Nick the result and the booker prompt, then moves to next week.
        self.assert_timer_left_running(timer)

    def test_delete_after_the_script_exits_removes_the_schedule_and_keeps_the_result(self):
        self.ended_run()
        timer = bot._scheduled_tasks[self.sid]
        status, out = self.call("DELETE", f"/schedules/{self.sid}")
        self.assertEqual((status, out), (200, {"ok": True}))
        self.assertEqual(self.rows(), [])
        self.assert_timer_left_running(timer)
        # The 5-minute sweep cancels the timer of each schedule missing from the table.
        self.on_loop(bot.check_schedules.coro())
        self.assert_timer_left_running(timer)


class PausedRunTest(ScheduleRoutesCase):
    """Pause (the schedule routes) while a run is going, then the scheduler's 5-minute sweep."""

    def test_the_sweep_lets_a_paused_schedules_run_finish(self):
        sid = self.create({"kind": "book", "day": "monday", "time": "20:00", "duration": 3})["id"]
        running = threading.Event()

        async def slow_script(*args):
            running.set()
            await asyncio.Event().wait()

        p = mock.patch.object(bot, "run_scheduled_script", slow_script)
        p.start()
        self.addCleanup(p.stop)
        row = dict(next(r for r in self.rows() if r["id"] == sid), discord_id=API_USER)

        async def start_run():
            bot._scheduled_tasks.pop(sid).cancel()
            bot._scheduled_tasks[sid] = asyncio.create_task(bot.run_scheduled_task(row))
            return bot._scheduled_tasks[sid]

        run = asyncio.run_coroutine_threadsafe(start_run(), self.loop).result(5)
        self.assertTrue(running.wait(5))
        self.assertEqual(self.call("POST", f"/schedules/{sid}/pause")[0], 200)
        # get_all_schedules leaves paused rows out, so the sweep finds no row for this run.
        self.on_loop(bot.check_schedules.coro())
        self.on_loop(asyncio.sleep(0))
        self.assertEqual((run.cancelling(), run.done()), (0, False))


class HashCourtReadBackTest(ScheduleRoutesCase):
    """Courts saved as the club writes them, such as #7A, read back by GET /schedules."""

    def test_courts_saved_with_a_hash_read_back_as_short_names(self):
        sid = user_store.save_schedule(discord_id=API_USER, task_type="book", day_of_week=1, hour=7, minute=0,
                                       params={"booking_time": "21:00", "duration": 2.0, "court": "#7A, #8b"})
        self.assertEqual(self.listed(sid)["courts"], ["7A", "8B"])


class ReminderTest(unittest.TestCase):
    """The timer's one-hour reminder for a schedule that the API paused or skipped after the timer started."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.alerts = mock.Mock(return_value="id")
        for p in (
            mock.patch.object(user_store, "_get_db_path", return_value=Path(tmp.name) / "users.db"),
            mock.patch.object(bot, "now_eastern", return_value=NOON),
            mock.patch.object(bot, "send_alert", self.alerts),
        ):
            p.start()
            self.addCleanup(p.stop)

    def reminders_after(self, change) -> list:
        """Start the real timer, apply change at the reminder moment, and return the reminders it sent."""
        sid = user_store.save_schedule(discord_id=API_USER, task_type="book", day_of_week=2, hour=19, minute=55,
                                       params={"booking_time": "20:00", "duration": 2, "court": "any"})
        sched = next(s for s in user_store.get_all_schedules() if s["id"] == sid)
        sleeps = []

        async def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 1:
                change(sid)
                return
            raise asyncio.CancelledError  # The hour after the reminder: stop here.

        with mock.patch("asyncio.sleep", sleep), self.assertRaises(asyncio.CancelledError):
            asyncio.run(bot.schedule_next_run(sched))
        self.assertEqual(len(sleeps), 2, "the timer never reached the hour after its reminder")
        return [c for c in self.alerts.call_args_list if c.kwargs.get("alert_id", "").startswith("reminder-")]

    def test_a_paused_or_skipped_run_sends_no_reminder(self):
        for name, change in [
            ("paused", lambda sid: user_store.set_schedule_enabled(API_USER, sid, False)),
            ("skipped", lambda sid: user_store.set_schedule_skip_next(API_USER, sid, True)),
        ]:
            with self.subTest(name):
                self.alerts.reset_mock()
                self.assertEqual(self.reminders_after(change), [])


if __name__ == "__main__":
    unittest.main()
