"""The task table behind GET /tasks: final statuses, the finished-task limit, and order."""

import asyncio
import importlib.util
import unittest
from datetime import datetime, timedelta
from unittest import mock

from constants import LOCAL_TZ


class RegistryCase(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("utils.task_registry"), "utils/task_registry.py is missing")
        from utils import task_registry

        self.reg = task_registry
        task_registry._reset_for_tests()
        self.addCleanup(task_registry._reset_for_tests)


class FinalStatusTest(RegistryCase):
    def test_exit_code_sets_the_final_status(self):
        for code, cancelled, want in [
            (0, False, "done"),
            (1, False, "failed"),
            (2, False, "failed"),
            (-15, False, "cancelled"),
            (-9, False, "cancelled"),
            (None, False, "failed"),
            (0, True, "cancelled"),
        ]:
            with self.subTest(code=code, cancelled=cancelled):
                self.reg.register(f"t{code}{cancelled}", "book", "Court Booking")
                self.assertEqual(self.reg.finish(f"t{code}{cancelled}", code, cancelled), want)
                self.assertEqual(self.reg.get(f"t{code}{cancelled}")["status"], want)

    def test_a_cancel_request_wins_over_a_clean_exit(self):
        self.reg.register("a", "book", "Court Booking")
        task = asyncio.run(self.reg.cancel("a"))
        self.assertEqual(task["status"], "cancelled")
        self.assertTrue(self.reg.is_running("a"))
        self.assertEqual(self.reg.finish("a", 0), "cancelled")
        self.assertFalse(self.reg.is_running("a"))

    def test_finish_reports_once(self):
        self.reg.register("a", "book", "Court Booking: latest")
        self.assertEqual(self.reg.finish("a", 1), "failed")
        self.assertIsNone(self.reg.finish("a", 0))
        self.assertEqual(self.reg.get("a")["status"], "failed")
        self.assertIsNone(self.reg.finish("never-registered", 0))

    def test_cancel_after_the_process_exits_keeps_its_outcome(self):
        class Exited:
            returncode = 0

        self.reg.register("a", "book", "Court Booking", Exited())
        self.assertIsNone(asyncio.run(self.reg.cancel("a")))
        self.assertEqual(self.reg.finish("a", 0), "done")

    def test_cancel_of_an_ended_task_returns_none(self):
        self.reg.register("a", "book", "Court Booking")
        self.reg.finish("a", 0)
        self.assertIsNone(asyncio.run(self.reg.cancel("a")))
        self.assertEqual(self.reg.get("a")["status"], "done")


class CancelProcessTest(RegistryCase):
    def test_cancel_kills_a_process_that_ignores_sigterm(self):
        class Stubborn:
            returncode = None

            def __init__(self):
                self.calls = []

            def terminate(self):
                self.calls.append("terminate")

            def kill(self):
                self.calls.append("kill")
                self.returncode = -9

            async def wait(self):
                while self.returncode is None:
                    await asyncio.sleep(0.01)  # flake-lint: polls a fake process that only kill() ends.
                return self.returncode

        proc = Stubborn()
        self.reg.register("a", "book", "Court Booking", proc)
        with mock.patch.object(self.reg, "CANCEL_GRACE_S", 0.05):  # flake-lint: the fake ignores SIGTERM forever, so the grace always expires.
            asyncio.run(self.reg.cancel("a"))
        self.assertEqual(proc.calls, ["terminate", "kill"])


class ListTest(RegistryCase):
    def test_lists_running_and_the_last_twenty_finished_newest_first(self):
        start = datetime(2026, 12, 16, 9, 0, tzinfo=LOCAL_TZ)
        for i in range(25):
            with mock.patch.object(self.reg, "now_eastern", return_value=start + timedelta(minutes=i)):
                self.reg.register(f"t{i:02d}", "book", f"run {i}")
        for i in range(1, 25):
            self.reg.finish(f"t{i:02d}", 0)
        ids = [t["id"] for t in self.reg.list_tasks()]
        # t00 still runs, so it stays however old it is. Of the 24 finished, t01 to t04 fell off.
        self.assertEqual(ids, [f"t{i:02d}" for i in range(24, 4, -1)] + ["t00"])
        first = self.reg.list_tasks()[0]
        self.assertEqual(first["started_at"], (start + timedelta(minutes=24)).isoformat())
        self.assertEqual(set(first), {"id", "kind", "status", "started_at", "summary"})

    def test_a_schedule_run_carries_its_schedule_id(self):
        self.reg.register("sched-7-20261216-1955", "book", "Court Booking (Scheduled)", schedule_id=7)
        self.assertEqual(self.reg.list_tasks()[0]["schedule_id"], 7)


if __name__ == "__main__":
    unittest.main()
