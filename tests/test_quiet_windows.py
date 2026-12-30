"""Both quiet windows, as each caller that would log in to CourtReserve sees them."""

import unittest
from datetime import datetime
from unittest import mock

from constants import LOCAL_TZ
from utils import prompt_store, roster_loop
from utils.api import backend

# Each clock time, with the end of the window it is in.
CASES = [
    ((19, 39), None), ((19, 40), (20, 15)), ((20, 14), (20, 15)), ((20, 15), None),
    ((20, 39), None), ((20, 40), (21, 15)), ((21, 14), (21, 15)), ((21, 15), None),
]


class QuietWindowsTest(unittest.TestCase):
    def test_every_caller_refuses_in_both_windows_and_names_the_end(self):
        for (hour, minute), end in CASES:
            now = datetime(2026, 12, 29, hour, minute, 30, tzinfo=LOCAL_TZ)
            want = now.replace(hour=end[0], minute=end[1], second=0).isoformat() if end else None
            with self.subTest(f"{hour}:{minute}"):
                error = backend.quiet_error(now)
                self.assertEqual(error.retry_at if error else None, want)
                with mock.patch.object(roster_loop, "datetime") as clock, mock.patch.object(prompt_store, "datetime") as store_clock:
                    clock.now.return_value = store_clock.now.return_value = now
                    self.assertIs(roster_loop._quiet_now(), end is not None)
                    if end:
                        self.assertEqual(prompt_store._quiet_error().retry_at, want)


if __name__ == "__main__":
    unittest.main()
