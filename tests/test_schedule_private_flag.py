import asyncio
import unittest
from unittest import mock

import bot


def _run_book_schedule(params: dict) -> list[str]:
    sched = {"id": 1, "discord_id": 42, "task_type": "book", "params": params}
    with mock.patch.object(bot, "get_user_credentials", return_value=("a@b.c", "pw")), \
         mock.patch.object(bot.client, "fetch_user", new=mock.AsyncMock(return_value=None)), \
         mock.patch.object(bot, "run_scheduled_script", new=mock.AsyncMock()) as run_script:
        asyncio.run(bot.run_scheduled_task(sched))
    return run_script.call_args.args[0]


def _saved_params(command, **kwargs) -> dict:
    interaction = mock.Mock()
    interaction.response.send_message = mock.AsyncMock()
    with mock.patch.object(bot, "user_exists", return_value=True), \
         mock.patch.object(bot, "save_schedule", return_value=999999) as save, \
         mock.patch.object(bot, "schedule_next_run", new=mock.Mock()), \
         mock.patch.object(bot.asyncio, "create_task"):
        asyncio.run(command.callback(interaction, **kwargs))
    return save.call_args.kwargs["params"]


class ScheduledBookPrivateFlagTest(unittest.TestCase):
    def test_private_schedule_passes_private_flag(self):
        cmd = _run_book_schedule({"booking_time": "21:00", "duration": 2.0, "court": "any", "private": True})
        self.assertIn("--private", cmd)

    def test_schedule_saved_before_private_option_omits_flag(self):
        cmd = _run_book_schedule({"booking_time": "21:00", "duration": 2.0, "court": "any"})
        self.assertNotIn("--private", cmd)
        self.assertEqual(cmd[cmd.index("--time") + 1], "21:00")

    def test_schedule_book_saves_private(self):
        params = _saved_params(
            bot.schedule_book, day=0, run_time="07:00", booking_time="21:00", duration=2.0, private=True,
        )
        self.assertIs(params["private"], True)

    def test_schedule_once_saves_private(self):
        params = _saved_params(
            bot.schedule_once, date="+3d", run_time="07:00", booking_time="21:00", duration=2.0, private=True,
        )
        self.assertIs(params["private"], True)


if __name__ == "__main__":
    unittest.main()
