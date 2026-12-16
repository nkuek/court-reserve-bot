"""The Discord booker prompt and the stored prompt the HTTP API reads stay in step."""

import asyncio
import threading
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


class DiscordClaimTest(BookerPromptCase):
    """Discord answers and API jobs share the prompt's pending_action claim, so neither runs over the other."""

    def setUp(self):
        super().setUp()
        self.ps.record_prompt(DAY, COURT)

    def hold_first_job(self, result):
        """Make the first CourtReserve job wait for the returned release event. Later jobs return result at once.

        Call inside the loop. Only the first job waits, so a second job the code should never start cannot hang the test."""
        release, started = asyncio.Event(), asyncio.Event()

        async def held(jobs):
            if not started.is_set():
                started.set()
                await release.wait()
            return [result]

        self.run_jobs.side_effect = held
        return release, started

    def test_a_discord_cancel_while_an_api_hand_off_runs_says_busy_and_starts_nothing(self):
        async def go():
            release, started = self.hold_first_job({"status": "transferred", "still_mine": True})
            await self.ps.apply_action(PID, "cant_play")
            await self.ps.apply_action(PID, "handoff", "Bo")
            # The API job must hold the first slot. Waits for it to start, or to end without one, so neither outcome hangs.
            await asyncio.wait({asyncio.create_task(started.wait()), asyncio.create_task(self.ps.wait_idle())}, return_when=asyncio.FIRST_COMPLETED)
            i = interaction()
            await self.bp.CancelCourtButton("yes", DAY, COURT).callback(i)
            release.set()
            await self.ps.wait_idle()
            return i

        i = asyncio.run(go())
        self.assertEqual(i.response.send_message.await_args_list, [mock.call("The handoff of court 5C is still running. Try again in a minute.")])
        self.assertEqual(self.run_jobs.await_args_list, [mock.call([{"action": "transfer", "date": DAY, "court": COURT, "to": "Bo Chen"}])])
        self.assertEqual(self.stored()["answer"], "handed_off")

    def test_an_api_action_while_a_discord_hand_off_runs_is_busy(self):
        async def go():
            release, started = self.hold_first_job({"status": "transferred", "still_mine": True})
            await self.bp.LeaveButton("yes", DAY, COURT).callback(interaction())
            tap = asyncio.create_task(self.bp.HandoffSelect(DAY, COURT).callback(interaction(["Bo Chen"])))
            # Waits for the job to start, or for the tap to end without one, so neither outcome hangs.
            await asyncio.wait({tap, asyncio.create_task(started.wait())}, return_when=asyncio.FIRST_COMPLETED)
            try:
                await self.ps.apply_action(PID, "cancel")
                code = None
            except self.ps.PromptError as e:
                code = e.code
            release.set()
            await tap
            return code

        self.assertEqual(asyncio.run(go()), "busy")
        self.assertEqual((self.stored()["stage"], self.stored()["answer"], self.stored()["pending_action"]), ("playing", "handed_off", None))

    def test_a_discord_cancel_sends_the_cancel_note_alert(self):
        self.tap(lambda: self.bp.CancelCourtButton("yes", DAY, COURT))
        notes = [c for c in self.alert.call_args_list if c.args[0] == "cancel_note"]
        self.assertEqual([c.args for c in notes], [("cancel_note", "Court 5C on Sun 12/20", "Cancelled court 5C on Sun 12/20. It's off the sign-up app too.")])
        self.assertRegex(notes[0].kwargs["alert_id"], rf"^prompt-{PID}-cancel-\d+$")

    def test_im_playing_while_a_cancel_runs_says_busy_and_leaves_the_list_alone(self):
        async def go():
            release, _ = self.hold_first_job({"status": "cancelled"})
            for action in ("cant_play", "cancel", "confirm_cancel"):
                await self.ps.apply_action(PID, action)
            self.set_booker.reset_mock()
            i = interaction()
            await self.bp.PlayingButton("in", DAY, COURT).callback(i)
            release.set()
            await self.ps.wait_idle()
            return i

        i = asyncio.run(go())
        self.assertEqual(i.response.send_message.await_args_list, [mock.call("The cancel of court 5C is still running. Try again in a minute.")])
        self.set_booker.assert_not_called()
        self.assertEqual(self.stored()["answer"], "cancelled")

    def test_yes_i_cant_play_while_a_hand_off_runs_says_busy_and_leaves_the_list_alone(self):
        async def go():
            release, started = self.hold_first_job({"status": "transferred", "still_mine": True})
            await self.ps.apply_action(PID, "cant_play")
            await self.ps.apply_action(PID, "handoff", "Bo")
            await asyncio.wait({asyncio.create_task(started.wait()), asyncio.create_task(self.ps.wait_idle())}, return_when=asyncio.FIRST_COMPLETED)
            self.set_booker.reset_mock()
            i = interaction()
            await self.bp.LeaveButton("yes", DAY, COURT).callback(i)
            release.set()
            await self.ps.wait_idle()
            return i

        i = asyncio.run(go())
        self.assertEqual(i.response.send_message.await_args_list, [mock.call("The handoff of court 5C is still running. Try again in a minute.")])
        self.set_booker.assert_not_called()
        self.assertEqual(self.stored()["answer"], "handed_off")

    def test_keep_while_a_cancel_runs_says_busy(self):
        async def go():
            release, _ = self.hold_first_job({"status": "cancelled"})
            for action in ("cant_play", "cancel", "confirm_cancel"):
                await self.ps.apply_action(PID, action)
            i = interaction([self.bp.KEEP])
            await self.bp.HandoffSelect(DAY, COURT).callback(i)
            release.set()
            await self.ps.wait_idle()
            return i

        i = asyncio.run(go())
        self.assertEqual(i.response.send_message.await_args_list, [mock.call("The cancel of court 5C is still running. Try again in a minute.")])
        self.assertEqual(self.stored()["answer"], "cancelled")

    def tap_during_api_job(self, make_item, before, during, result):
        """Tap a Discord item, and run the API action during while the tap's sign-up app call is still going.

        Returns the tap's interaction and the stored prompt while the API job still holds its claim.
        """

        async def go():
            release, _ = self.hold_first_job(result)
            for step in before:
                await self.ps.apply_action(PID, *step)
            in_call, gate = threading.Event(), threading.Event()

            def slow_signup(*args):
                in_call.set()
                gate.wait()

            self.set_booker.side_effect = slow_signup
            i = interaction()
            tap = asyncio.create_task(make_item().callback(i))
            await asyncio.wait({tap, asyncio.create_task(asyncio.to_thread(in_call.wait))}, return_when=asyncio.FIRST_COMPLETED)
            # Frees the waiting thread when the tap ended without a sign-up call.
            in_call.set()
            self.set_booker.side_effect = None
            try:
                await self.ps.apply_action(PID, *during)
            finally:
                gate.set()
            await tap
            mid_job = self.stored()
            release.set()
            await self.ps.wait_idle()
            return i, mid_job

        return asyncio.run(go())

    def test_an_api_cancel_that_starts_during_im_playing_gets_a_busy_reply_in_discord(self):
        i, mid_job = self.tap_during_api_job(lambda: self.bp.PlayingButton("in", DAY, COURT), [("cant_play",), ("cancel",)], ("confirm_cancel",), {"status": "cancelled"})
        self.assertEqual(i.response.send_message.await_args_list, [mock.call("The cancel of court 5C is still running. Try again in a minute.")])
        self.assertEqual((mid_job["answer"], mid_job["pending_action"]), (None, "cancel"))

    def test_an_api_hand_off_that_starts_during_yes_i_cant_play_gets_a_busy_reply_in_discord(self):
        i, mid_job = self.tap_during_api_job(
            lambda: self.bp.LeaveButton("yes", DAY, COURT), [("cant_play",)], ("handoff", "Bo"), {"status": "transferred", "still_mine": True}
        )
        self.assertEqual(i.response.send_message.await_args_list, [mock.call("The handoff of court 5C is still running. Try again in a minute.")])
        self.assertEqual(
            (mid_job["message"], mid_job["pending_action"]), ("Handing court 5C on Sun 12/20 to Bo Chen in CourtReserve. This takes a minute.", "handoff")
        )

    def break_the_store(self):
        """Make every store read fail, as an unreadable data folder would."""
        self.ps._reset_for_tests()
        self.path.unlink()
        self.path.mkdir()

    def test_a_discord_cancel_still_runs_when_the_store_cannot_be_read(self):
        self.break_the_store()
        i = self.tap(lambda: self.bp.CancelCourtButton("yes", DAY, COURT))
        self.assertEqual(self.run_jobs.await_args_list, [mock.call([{"action": "cancel", "date": DAY, "court": COURT}])])
        i.followup.send.assert_awaited_once_with("Cancelled court 5C on Sun 12/20. It's off the sign-up app too.")

    def test_im_playing_still_answers_when_the_store_cannot_be_read(self):
        self.break_the_store()
        i = self.tap(lambda: self.bp.PlayingButton("in", DAY, COURT))
        self.set_booker.assert_called_once_with(DAY, True, COURT)
        self.assertEqual(i.response.edit_message.await_args.kwargs["content"], "You're playing Sun 12/20. You're on the sign-up list.")

    def test_a_discord_cancel_whose_reply_fails_releases_the_claim(self):
        i = interaction()
        i.response.edit_message.side_effect = RuntimeError("Discord is down")

        async def go():
            with self.assertRaises(RuntimeError):
                await self.bp.CancelCourtButton("yes", DAY, COURT).callback(i)

        asyncio.run(go())
        self.assertIsNone(self.stored()["pending_action"])
        self.run_jobs.assert_not_called()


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
