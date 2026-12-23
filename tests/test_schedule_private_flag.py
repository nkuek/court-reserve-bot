import asyncio
import unittest
from unittest import mock

import bot


def _run_book_schedule(params: dict) -> list[str]:
    sched = {"id": 1, "discord_id": 42, "task_type": "book", "params": params}
    with mock.patch.object(bot, "get_user_credentials", return_value=("a@b.c", "pw")), \
         mock.patch.object(bot, "run_scheduled_script", new=mock.AsyncMock()) as run_script:
        asyncio.run(bot.run_scheduled_task(sched))
    return run_script.call_args.args[0]


class ScheduledBookPrivateFlagTest(unittest.TestCase):
    def test_private_schedule_passes_private_flag(self):
        cmd = _run_book_schedule({"booking_time": "21:00", "duration": 2.0, "court": "any", "private": True})
        self.assertIn("--private", cmd)

    def test_schedule_saved_before_private_option_omits_flag(self):
        cmd = _run_book_schedule({"booking_time": "21:00", "duration": 2.0, "court": "any"})
        self.assertNotIn("--private", cmd)
        self.assertEqual(cmd[cmd.index("--time") + 1], "21:00")


if __name__ == "__main__":
    unittest.main()
