"""The Discord booker prompt and the stored prompt the HTTP API reads stay in step."""

import asyncio
import unittest
from unittest import mock

from tests.prompt_store_case import COURT, DAY, PID, StoreCase


def interaction(values=None):
    i = mock.Mock()
    i.response.edit_message = mock.AsyncMock()
    i.response.send_message = mock.AsyncMock()
    i.followup.send = mock.AsyncMock()
    i.data = {"values": values or []}
    return i


class BookerPromptCase(StoreCase):
    def setUp(self):
        super().setUp()
        from utils import booker_prompt, signup_app

        self.bp = booker_prompt
        self.bp_alert = mock.Mock(return_value="id")
        for p in (mock.patch.object(booker_prompt, "send_alert", self.bp_alert), mock.patch.object(signup_app, "is_configured", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    def tap(self, make_item, values=None):
        """Build a Discord item inside a running loop, as discord.py needs, and run its callback."""
        i = interaction(values)

        async def go():
            await make_item().callback(i)

        asyncio.run(go())
        return i


class AskBookerTest(BookerPromptCase):
    RESULT = {"success": True, "date": DAY, "court_short": "#5C"}

    def test_no_discord_user_still_records_the_prompt_and_queues_one_alert(self):
        asyncio.run(self.bp.ask_booker(None, dict(self.RESULT)))
        self.assertEqual(self.stored()["stage"], "playing")
        self.assertIsNone(self.stored()["answer"])
        [call] = self.bp_alert.call_args_list
        self.assertEqual(call.args[0], "prompt")
        self.assertIn("Sun 12/20", call.args[1])
        self.assertIn("5C", call.args[2])
        self.assertEqual(call.kwargs["alert_id"], f"prompt-{PID}")
        self.assertEqual(call.kwargs["prompt_id"], PID)
        self.assertEqual(call.kwargs["actions"], [{"id": "playing", "label": "I'm playing"}, {"id": "cant_play", "label": "I can't play"}])

    def test_a_user_gets_the_dm_as_before(self):
        user = mock.Mock()
        user.send = mock.AsyncMock()
        asyncio.run(self.bp.ask_booker(user, dict(self.RESULT)))
        user.send.assert_awaited_once()
        self.assertTrue(user.send.await_args.args[0].startswith("Are you playing Sun 12/20 on court 5C?"))
        self.assertEqual(self.stored()["id"], PID)

    def test_a_store_failure_does_not_stop_the_dm(self):
        user = mock.Mock()
        user.send = mock.AsyncMock()
        with mock.patch.object(self.bp, "record_prompt", side_effect=OSError("disk full")):
            asyncio.run(self.bp.ask_booker(user, dict(self.RESULT)))
        user.send.assert_awaited_once()
        self.bp_alert.assert_not_called()

    def test_a_private_booking_makes_no_prompt(self):
        asyncio.run(self.bp.ask_booker(None, {**self.RESULT, "private": True}))
        self.assertFalse(self.path.exists())
        self.bp_alert.assert_not_called()


class DiscordAnswerTest(BookerPromptCase):
    def setUp(self):
        super().setUp()
        self.ps.record_prompt(DAY, COURT)

    def test_im_playing_marks_the_stored_prompt_answered(self):
        self.tap(lambda: self.bp.PlayingButton("in", DAY, COURT))
        self.assertEqual((self.stored()["stage"], self.stored()["answer"]), ("playing", "playing"))
        self.assertEqual(asyncio.run(self.ps.list_prompts()), [])

    def test_yes_i_cant_play_moves_the_prompt_to_the_menu(self):
        self.tap(lambda: self.bp.LeaveButton("yes", DAY, COURT))
        self.set_booker.assert_called_once_with(DAY, False, COURT)
        self.assertEqual((self.stored()["stage"], self.stored()["answer"]), ("cant_play_menu", None))

    def test_keep_in_the_menu_marks_kept(self):
        self.tap(lambda: self.bp.HandoffSelect(DAY, COURT), [self.bp.KEEP])
        self.assertEqual(self.stored()["answer"], "kept")

    def test_a_discord_cancel_that_succeeds_marks_cancelled(self):
        i = self.tap(lambda: self.bp.CancelCourtButton("yes", DAY, COURT))
        i.followup.send.assert_awaited_once_with("Cancelled court 5C on Sun 12/20. It's off the sign-up app too.")
        self.assertEqual(self.stored()["answer"], "cancelled")

    def test_a_discord_cancel_that_fails_leaves_the_answer(self):
        self.run_jobs.return_value = [{"status": "error", "error": "timeout"}]
        i = self.tap(lambda: self.bp.CancelCourtButton("yes", DAY, COURT))
        i.followup.send.assert_awaited_once_with("Couldn't cancel court 5C on Sun 12/20: timeout. Cancel it in CourtReserve instead.")
        self.assertIsNone(self.stored()["answer"])

    def test_a_discord_handoff_that_succeeds_marks_handed_off(self):
        self.run_jobs.return_value = [{"status": "transferred", "still_mine": True}]
        self.tap(lambda: self.bp.HandoffSelect(DAY, COURT), ["Bo Chen"])
        self.run_jobs.assert_awaited_once_with([{"action": "transfer", "date": DAY, "court": COURT, "to": "Bo Chen"}])
        self.assertEqual(self.stored()["answer"], "handed_off")


class CancelOutcomeWordingTest(BookerPromptCase):
    """Pins the Discord cancel sentences that moved out of CancelCourtButton.callback."""

    def outcome(self, status):
        return asyncio.run(self.ps.cancel_outcome(DAY, COURT, {"status": status}))

    def test_cancelled(self):
        self.assertEqual(self.outcome("cancelled"), (True, "Cancelled court 5C on Sun 12/20. It's off the sign-up app too."))

    def test_not_found(self):
        self.remove_court.side_effect = OSError("app down")
        self.assertEqual(self.outcome("not_found"), (True, "Your reservation was already gone for court 5C on Sun 12/20. Remove it from the sign-up app by hand."))


if __name__ == "__main__":
    unittest.main()
