"""The booker prompt store: stages, actions, background jobs, and persistence."""

import asyncio
import json
import unittest
from datetime import datetime
from unittest import mock

from tests.prompt_store_case import COURT, DAY, PID, StoreCase
from utils import prompt_store


class RecordTest(StoreCase):
    def test_record_creates_a_pending_prompt_and_a_repeat_returns_the_stored_one(self):
        first = self.ps.record_prompt(DAY, COURT)
        self.assertEqual((first["id"], first["stage"], first["answer"], first["pending_action"]), (PID, "playing", None, None))
        self.assertEqual(first["created_at"], "2026-12-16T10:00:00-05:00")
        self.assertTrue(first["message"])
        self.run_actions("cant_play", "keep")
        again = self.ps.record_prompt(DAY, COURT)
        self.assertEqual(again["answer"], "kept")
        self.assertEqual(self.stored()["answer"], "kept")

    def test_a_corrupt_store_starts_empty(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json")
        self.assertEqual(self.ps.record_prompt(DAY, COURT)["stage"], "playing")
        self.assertTrue(self.path.with_name("booker_prompts.json.corrupt").exists())


class ActionTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.ps.record_prompt(DAY, COURT)

    def test_cant_play_changes_only_the_stage_and_returns_fresh_signups(self):
        [reply] = self.run_actions("cant_play")
        self.assertEqual((reply["stage"], reply["answer"]), ("cant_play_menu", None))
        # The booker is left out, a repeated CourtReserve name shows once, and waitlisted is None when the app is silent.
        self.assertEqual(reply["signups"], [{"name": "Ann", "waitlisted": False}, {"name": "Bo", "waitlisted": True}, {"name": "Cy", "waitlisted": None}])
        self.assertTrue(reply["message"])
        self.set_booker.assert_not_called()
        self.remove_court.assert_not_called()
        self.run_jobs.assert_not_called()
        self.assertEqual(self.stored()["stage"], "cant_play_menu")
        self.assertNotIn("signups", self.stored())

    def test_cant_play_again_refreshes_signups(self):
        self.run_actions("cant_play")
        self.players.return_value = [{"name": "Dee", "crName": "Dee Ray"}]
        [reply] = self.run_actions("cant_play")
        self.assertEqual(reply["signups"], [{"name": "Dee", "waitlisted": None}])

    def test_keep_takes_the_booker_off_the_list(self):
        _, reply = self.run_actions("cant_play", "keep")
        self.set_booker.assert_called_once_with(DAY, False, COURT)
        self.assertEqual((reply["stage"], reply["answer"]), ("playing", "kept"))
        self.assertEqual(reply["message"], "You're out for Sun 12/20. Court 5C stays in your name.")
        self.assertEqual(self.stored()["answer"], "kept")

    def test_keep_is_allowed_from_confirm_cancel(self):
        *_, reply = self.run_actions("cant_play", "cancel", "keep")
        self.assertEqual(reply["answer"], "kept")

    def test_playing_signs_the_booker_up_from_any_stage(self):
        *_, reply = self.run_actions("cant_play", "cancel", "playing")
        self.set_booker.assert_called_once_with(DAY, True, COURT)
        self.assertEqual((reply["stage"], reply["answer"]), ("playing", "playing"))
        self.assertEqual(reply["message"], "You're playing Sun 12/20. You're on the sign-up list.")

    def test_cancel_then_confirm_cancel_runs_one_cancel_job(self):
        _, cancel, confirm = self.run_actions("cant_play", "cancel", "confirm_cancel")
        self.assertEqual((cancel["stage"], cancel["answer"]), ("confirm_cancel", None))
        self.assertTrue(cancel["message"])
        self.assertEqual(confirm["pending_action"], "cancel")
        self.assertEqual(confirm["message"], "Cancelling court 5C on Sun 12/20 in CourtReserve. This takes a minute.")
        self.run_jobs.assert_awaited_once_with([{"action": "cancel", "date": DAY, "court": COURT}])
        self.set_booker.assert_called_once_with(DAY, False, COURT)
        self.remove_court.assert_called_once_with(DAY, COURT)
        p = self.stored()
        self.assertEqual((p["answer"], p["pending_action"]), ("cancelled", None))
        self.assertEqual(p["message"], "Cancelled court 5C on Sun 12/20. It's off the sign-up app too.")
        [call] = self.alert.call_args_list
        self.assertEqual(call.args, ("cancel_note", "Court 5C on Sun 12/20", p["message"]))
        self.assertRegex(call.kwargs["alert_id"], r"^prompt-2026-12-20-5C-cancel-\d{10}$")

    def test_a_failed_cancel_job_returns_to_the_menu_and_clears_pending(self):
        self.run_jobs.return_value = [{"status": "error", "error": "login failed"}]
        self.run_actions("cant_play", "cancel", "confirm_cancel")
        p = self.stored()
        self.assertEqual((p["stage"], p["answer"], p["pending_action"]), ("cant_play_menu", None, None))
        self.assertEqual(p["message"], "Couldn't cancel court 5C on Sun 12/20: login failed. Cancel it in CourtReserve instead.")
        self.remove_court.assert_not_called()
        self.assertEqual(self.alert.call_args.args[2], p["message"])

    def test_a_cancel_job_that_raises_still_clears_pending(self):
        self.run_jobs.side_effect = RuntimeError("roster_sync.py exited 1 without a result")
        self.run_actions("cant_play", "cancel", "confirm_cancel")
        p = self.stored()
        self.assertEqual((p["stage"], p["pending_action"]), ("cant_play_menu", None))
        self.assertIn("roster_sync.py exited 1", p["message"])
        self.alert.assert_called_once()

    def test_handoff_transfers_to_the_picked_players_courtreserve_name(self):
        self.run_jobs.return_value = [{"status": "transferred"}]
        _, reply = self.run_actions("cant_play", ("handoff", "aNN"))
        self.assertEqual(reply["pending_action"], "handoff")
        self.assertEqual(reply["message"], "Handing court 5C on Sun 12/20 to Ann Lee in CourtReserve. This takes a minute.")
        # Annie shares Ann's account, and Bo is waitlisted.
        self.run_jobs.assert_awaited_once_with([{"action": "transfer", "date": DAY, "court": COURT, "to": "Ann Lee", "players": [{"name": "Cy", "crName": "Cy Park"}]}])
        self.set_booker.assert_called_once_with(DAY, False, COURT)
        self.hand_off.assert_called_once_with(DAY, COURT, "Ann Lee")
        p = self.stored()
        self.assertEqual((p["stage"], p["answer"], p["pending_action"]), ("playing", "handed_off", None))
        self.assertIn("Handed court 5C on Sun 12/20 to Ann Lee.", p["message"])
        self.assertRegex(self.alert.call_args.kwargs["alert_id"], r"^prompt-2026-12-20-5C-handoff-\d+$")

    def test_already_out_is_a_handed_off_success(self):
        self.run_jobs.return_value = [{"status": "already_out"}]
        self.run_actions("cant_play", ("handoff", "Bo"))
        self.assertEqual(self.stored()["answer"], "handed_off")

    def test_an_unmatched_handoff_returns_to_the_menu(self):
        self.run_jobs.return_value = [{"status": "unmatched", "reason": "no such member"}]
        self.run_actions("cant_play", ("handoff", "Bo"))
        p = self.stored()
        self.assertEqual((p["stage"], p["answer"], p["pending_action"]), ("cant_play_menu", None, None))
        self.assertEqual(p["message"], "Couldn't hand court 5C on Sun 12/20 to Bo Chen: no such member. Use Sub in CourtReserve instead.")

    def test_handoff_to_an_unknown_or_missing_player_is_a_bad_request(self):
        # Annie shares Ann's CourtReserve name, so the list shows only Ann. Nick is the booker.
        for player in ("Zed", None, "Nick", "Annie"):
            with self.subTest(player=player):
                e = self.error_of("cant_play", ("handoff", player))
                self.assertEqual(e.code, "bad_request")
                self.assertTrue(e.message)
        self.run_jobs.assert_not_called()
        self.set_booker.assert_not_called()
        self.assertEqual((self.stored()["stage"], self.stored()["pending_action"]), ("cant_play_menu", None))

    def test_quiet_window_refuses_confirm_cancel_and_handoff(self):
        self.run_actions("cant_play")
        self.quiet.return_value = True
        clock = mock.Mock(wraps=datetime)
        clock.now.side_effect = lambda tz=None: datetime(2026, 12, 16, 20, 41, tzinfo=tz)
        patcher = mock.patch.object(prompt_store, "datetime", clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        e = self.error_of(("handoff", "Ann"))
        self.assertEqual(e.code, "quiet_window")
        self.run_actions("cancel")
        e = self.error_of("confirm_cancel")
        self.assertEqual((e.code, e.retry_at), ("quiet_window", "2026-12-16T21:15:00-05:00"))
        self.run_jobs.assert_not_called()
        self.set_booker.assert_not_called()
        self.assertEqual((self.stored()["stage"], self.stored()["pending_action"]), ("confirm_cancel", None))

    def test_an_action_the_stage_does_not_allow_changes_nothing(self):
        before = self.stored()
        for action in ("keep", "cancel", "confirm_cancel", "handoff"):
            with self.subTest(action=action):
                e = self.error_of((action, "Ann"))
                self.assertEqual(e.code, "bad_request")
        self.assertEqual(self.stored(), before)
        self.run_actions("cant_play", "cancel")
        e = self.error_of(("handoff", "Ann"))
        self.assertEqual(e.code, "bad_request")
        self.assertEqual(self.stored()["stage"], "confirm_cancel")
        self.set_booker.assert_not_called()

    def test_unknown_prompt_and_unknown_action(self):
        async def go(pid, action):
            await self.ps.apply_action(pid, action)

        with self.assertRaises(self.ps.PromptError) as cm:
            asyncio.run(go("2026-12-20-9Z", "playing"))
        self.assertEqual(cm.exception.code, "not_found")
        with self.assertRaises(self.ps.PromptError) as cm:
            asyncio.run(go(PID, "dance"))
        self.assertEqual(cm.exception.code, "bad_request")

    def test_any_action_while_a_job_runs_is_busy(self):
        async def go():
            release = asyncio.Event()

            async def slow(jobs):
                await release.wait()
                return [{"status": "cancelled"}]

            self.run_jobs.side_effect = slow
            for a in ("cant_play", "cancel", "confirm_cancel"):
                await self.ps.apply_action(PID, a)
            codes = []
            for a in ("playing", "keep", "confirm_cancel"):
                try:
                    await self.ps.apply_action(PID, a)
                except self.ps.PromptError as e:
                    codes.append(e.code)
            self.assertEqual(self.stored()["pending_action"], "cancel")
            release.set()
            await self.ps.wait_idle()
            return codes

        self.assertEqual(asyncio.run(go()), ["busy", "busy", "busy"])
        self.assertIsNone(self.stored()["pending_action"])
        self.set_booker.assert_called_once_with(DAY, False, COURT)

    def test_two_quick_confirm_cancels_start_one_job(self):
        self.run_actions("cant_play", "cancel")

        async def go():
            results = await asyncio.gather(
                self.ps.apply_action(PID, "confirm_cancel"), self.ps.apply_action(PID, "confirm_cancel"), return_exceptions=True
            )
            await self.ps.wait_idle()
            return results

        results = asyncio.run(go())
        self.assertEqual(sorted(type(r).__name__ for r in results), ["PromptError", "dict"])
        self.assertEqual([r.code for r in results if isinstance(r, Exception)], ["busy"])
        self.run_jobs.assert_awaited_once()
        self.assertEqual(self.stored()["answer"], "cancelled")

    def test_a_signup_app_failure_is_upstream_and_keeps_the_stage(self):
        self.run_actions("cant_play")
        self.set_booker.side_effect = OSError("app down")
        e = self.error_of("keep")
        self.assertEqual(e.code, "upstream")
        self.assertEqual(self.stored()["stage"], "cant_play_menu")
        self.run_actions("cancel")
        e = self.error_of("confirm_cancel")
        self.assertEqual(e.code, "upstream")
        self.assertEqual((self.stored()["stage"], self.stored()["pending_action"]), ("confirm_cancel", None))
        self.run_jobs.assert_not_called()

    def test_a_request_cancelled_before_its_job_starts_releases_the_prompt(self):
        import threading

        self.run_actions("cant_play", "cancel")
        entered, release = threading.Event(), threading.Event()

        def slow_app(*args):
            entered.set()
            release.wait(5)

        self.set_booker.side_effect = slow_app

        async def go():
            task = asyncio.create_task(self.ps.apply_action(PID, "confirm_cancel"))
            while not entered.is_set():
                await asyncio.sleep(0.01)  # flake-lint: polls until the worker thread enters the sign-up call
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            release.set()
            await self.ps.wait_idle()

        asyncio.run(go())
        self.assertEqual((self.stored()["stage"], self.stored()["pending_action"]), ("confirm_cancel", None))
        self.run_jobs.assert_not_called()

    def test_cant_play_with_the_signup_app_down_is_upstream(self):
        self.players.side_effect = OSError("app down")
        e = self.error_of("cant_play")
        self.assertEqual(e.code, "upstream")
        self.assertEqual(self.stored()["stage"], "playing")


class LoadTest(StoreCase):
    def write_store(self, *prompts):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"prompts": {p["id"]: p for p in prompts}}))

    def prompt(self, day=DAY, court=COURT, **kw):
        base = {
            "id": f"{day}-{court}", "session_date": day, "court": court, "created_at": "2026-12-14T21:00:00-05:00",
            "stage": "playing", "answer": None, "pending_action": None, "message": "Are you playing?",
        }
        return {**base, **kw}

    def test_a_pending_action_left_by_a_restart_is_cleared_at_load(self):
        self.write_store(self.prompt(stage="confirm_cancel", pending_action="cancel", answer="playing"))
        [p] = asyncio.run(self.ps.list_prompts(include_answered=True))
        self.assertEqual((p["stage"], p["pending_action"], p["answer"]), ("cant_play_menu", None, "playing"))
        self.assertEqual(p["message"], "The bot restarted during the cancel of court 5C on Sun 12/20, so check CourtReserve before you try again.")
        self.assertIsNone(self.stored()["pending_action"])
        [call] = self.alert.call_args_list
        self.assertEqual(call.args, ("cancel_note", "Court 5C on Sun 12/20", p["message"]))
        asyncio.run(self.ps.list_prompts())
        self.alert.assert_called_once()

    def test_list_carries_signups_at_the_menu_and_survives_the_app_failing(self):
        self.write_store(self.prompt(stage="cant_play_menu"))
        [p] = asyncio.run(self.ps.list_prompts())
        self.assertEqual([s["name"] for s in p["signups"]], ["Ann", "Bo", "Cy"])
        self.players.side_effect = OSError("app down")
        [p] = asyncio.run(self.ps.list_prompts())
        self.assertEqual(p["id"], PID)
        self.assertNotIn("signups", p)

    def test_list_leaves_out_and_prunes_past_sessions(self):
        self.write_store(self.prompt(day="2026-12-15"), self.prompt(day="2026-12-16", court="7A"))
        listed = asyncio.run(self.ps.list_prompts(include_answered=True))
        self.assertEqual([p["id"] for p in listed], ["2026-12-16-7A"])
        self.assertIsNone(self.stored("2026-12-15-5C"))
        self.assertNotIn("signups", listed[0])

    def test_list_is_oldest_first_and_hides_answered_unless_asked(self):
        self.write_store(
            self.prompt(court="1A", created_at="2026-12-15T21:00:00-05:00"),
            self.prompt(court="2B", created_at="2026-12-13T21:00:00-05:00", answer="kept"),
            self.prompt(court="3C", created_at="2026-12-14T21:00:00-05:00"),
        )
        self.assertEqual([p["court"] for p in asyncio.run(self.ps.list_prompts())], ["3C", "1A"])
        self.assertEqual([p["court"] for p in asyncio.run(self.ps.list_prompts(include_answered=True))], ["2B", "3C", "1A"])


if __name__ == "__main__":
    unittest.main()
