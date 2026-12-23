"""The interval loop behind the scheduler, the polls, the roster sync, and the court offers."""

import asyncio
import importlib.util
import unittest
from unittest import mock


class LoopTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("utils.loops"), "utils/loops.py is missing")
        from utils import loops

        self.loops = loops
        self.now = 0.0
        self.sleeps = []

    def run_until(self, runs, work, **interval):
        """Start a loop on a fake clock, let work(run number) act in each run, and stop at the sleep after the last one."""
        count = 0

        @self.loops.every(**interval)
        async def job():
            nonlocal count
            count += 1
            work(count)

        async def sleep(seconds):
            self.sleeps.append(seconds)
            self.now += seconds
            if count >= runs:
                raise asyncio.CancelledError

        async def go():
            with mock.patch.object(asyncio.get_running_loop(), "time", lambda: self.now), mock.patch("asyncio.sleep", sleep):
                job.start()
                self.assertTrue(job.is_running())
                with self.assertRaises(RuntimeError):
                    job.start()
                await asyncio.wait({job._task})
            self.assertFalse(job.is_running())

        asyncio.run(go())
        return count

    def test_a_run_that_raises_is_logged_and_the_next_run_still_comes(self):
        def work(n):
            if n == 1:
                raise ValueError("boom")

        with self.assertLogs("utils.loops", "ERROR") as logs:
            self.assertEqual(self.run_until(3, work, minutes=5), 3)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("boom", logs.output[0])
        self.assertEqual(self.sleeps, [300, 300, 300])

    def test_the_interval_counts_from_the_start_of_each_run(self):
        def work(n):
            # The second run outlasts the interval, so the third starts right after it.
            self.now += [20, 90, 0][n - 1]

        self.run_until(3, work, minutes=1)
        self.assertEqual(self.sleeps, [40, 0, 60])

    def test_units_add_up(self):
        self.run_until(1, lambda n: None, hours=1, minutes=2, seconds=5)
        self.assertEqual(self.sleeps, [3725])


if __name__ == "__main__":
    unittest.main()
