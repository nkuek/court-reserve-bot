import asyncio
import importlib.util
import io
import json
import tempfile
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path
from unittest import mock

from constants import LOCAL_TZ

DAY, START, CUTOFF = "2030-06-12", "20:00", "2030-06-11T15:00"
CUTOFF_MS = int(datetime(2030, 6, 11, 15, 0, tzinfo=LOCAL_TZ).timestamp() * 1000)
POSTED_MS = CUTOFF_MS - 3 * 3600 * 1000
OFFER = {
    "date": DAY,
    "start": START,
    "courts": [{"court": "8A", "shortBy": 3, "phrase": "take 8A"}, {"court": "7B", "shortBy": 1, "phrase": "take 7B"}],
    "cutoff": CUTOFF,
    "text": 'Court 8A needs 3 more players. To take it over, reply "take 8A".',
}


def http_error(code: int, error: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://app/api/bot/courts/takeover", code, "", {}, io.BytesIO(json.dumps({"error": error}).encode()))


def msg(at_offset: int, sender: str, name: str, text: str) -> dict:
    return {"at": POSTED_MS + at_offset, "id": f"m{at_offset}", "from": sender, "fromAlt": None, "name": name, "text": text}


class CourtOfferTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec("utils.court_offers"))
        from utils import court_offers

        self.co = court_offers
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = lambda name, **kw: mock.patch.object(court_offers, name, **kw).start()
        patch("STATE_PATH", new=Path(tmp.name) / "court_offers.json")
        patch("_running", new={})
        patch("_lock", new=asyncio.Lock())
        self.now = POSTED_MS
        patch("_now_ms", side_effect=lambda: self.now)
        self.send = patch("send_message", return_value="offer-msg-id")
        self.messages = []
        self.reads = patch("group_messages", side_effect=lambda since: [m for m in self.messages if m["at"] > since])
        self.run_jobs = patch("run_jobs", new=mock.AsyncMock(return_value=[{"status": "transferred", "still_mine": False}]))
        self.discord = patch("send_discord_notification")
        app = court_offers.signup_app
        self.mark = mock.patch.object(app, "mark_offer_posted").start()
        self.take = mock.patch.object(app, "take_over_court").start()
        self.handoff = mock.patch.object(app, "hand_off_court").start()
        self.players = mock.patch.object(app, "players", return_value=[]).start()
        self.addCleanup(mock.patch.stopall)

    def run_async(self, coro):
        async def go():
            await coro
            # Subs run beside the claim check. The test waits for them to finish.
            await asyncio.gather(*self.co._running.values())

        asyncio.run(go())

    def replies(self) -> list[str]:
        return [c.args[0] for c in self.send.call_args_list[1:]]

    def post(self):
        self.run_async(self.co.post_offer(OFFER))

    def test_first_claim_gets_the_court_and_a_second_gets_the_taken_reply(self):
        self.post()
        self.assertEqual(self.send.call_args.args[0], OFFER["text"])
        self.mark.assert_called_once_with(DAY, START)
        self.messages = [
            msg(-5, "early@lid", "Early", "take 8A"),
            msg(10, "kim@lid", "K Lee", "Take 8a please!"),
            msg(20, "di@lid", "Di", "take 8A"),
        ]
        self.take.side_effect = [{"ok": True, "court": {"court": "8A", "bookedBy": "Kimberly Lee"}}, http_error(409, "Kimberly Lee already took over Court 8A.")]
        # The app maps a display name that matches a CourtReserve name to that person's app name.
        self.players.return_value = [{"name": "Bo", "crName": "Bo B"}, {"name": "Kimberly Lee", "crName": "Kim L"}]
        self.run_async(self.co.check_claims())
        self.assertEqual([c.args for c in self.take.call_args_list], [(DAY, START, "8A", "K Lee", "kim@lid"), (DAY, START, "8A", "Di", "di@lid")])
        self.assertEqual(self.replies(), ["*Kimberly Lee* took *Court 8A*.", "Sorry, *Court 8A* is already taken."])
        self.run_jobs.assert_awaited_once_with([{"action": "transfer", "date": DAY, "court": "8A", "to": "Kim L"}])
        self.handoff.assert_called_once_with(DAY, "8A", "Kimberly Lee", START)
        self.discord.assert_not_called()
        self.assertEqual(json.loads(self.co.STATE_PATH.read_text())["subs"], {})
        self.run_async(self.co.check_claims())
        self.assertEqual(self.reads.call_args.args, (POSTED_MS + 20,))
        self.assertEqual(self.take.call_count, 2)

    def test_closed_gone_repeat_and_non_matching_replies(self):
        self.post()
        self.messages = [
            msg(10, "ann@lid", "Ann", "take 7B"),
            msg(20, "ann@lid", "Ann", "TAKE 7B??"),
            msg(30, "bo@lid", "Bo", "I could take 8AB or retake 8A"),
            msg(35, "anon@lid", None, "take 8A"),
            msg(40, "cy@lid", "Cy", "take 8A"),
        ]
        self.take.side_effect = [http_error(409, "Court 7B isn't open to take over."), http_error(404, "That court isn't listed on that date.")]
        self.run_async(self.co.check_claims())
        self.assertEqual([c.args[2:4] for c in self.take.call_args_list], [("7B", "Ann"), ("8A", "Cy")])
        self.assertEqual(self.replies(), ["Sorry, *Court 7B* is closed now."])
        self.run_jobs.assert_not_awaited()

    def test_a_reply_at_the_cutoff_is_ignored_and_the_offer_stops_being_watched(self):
        self.post()
        self.messages = [msg(CUTOFF_MS - POSTED_MS, "ann@lid", "Ann", "take 8A")]
        self.now = CUTOFF_MS
        self.run_async(self.co.check_claims())
        self.take.assert_not_called()
        self.assertEqual(json.loads(self.co.STATE_PATH.read_text())["offers"], {})
        self.reads.reset_mock()
        self.run_async(self.co.check_claims())
        self.reads.assert_not_called()

    def test_take_it_claims_the_only_offered_court(self):
        self.run_async(self.co.post_offer({**OFFER, "courts": OFFER["courts"][:1]}))
        self.messages = [
            msg(5, "bo@lid", "Bo", "I'll take items to the party"),
            msg(10, "ann@lid", "Ann", "I'll take it!"),
            msg(20, "di@lid", "Di", "ok I'll TAKE THE COURT"),
        ]
        self.take.side_effect = [{"ok": True, "court": {"court": "8A", "bookedBy": "Ann"}}, http_error(409, "Ann already took over Court 8A.")]
        self.run_async(self.co.check_claims())
        self.assertEqual([c.args[2:4] for c in self.take.call_args_list], [("8A", "Ann"), ("8A", "Di")])
        self.assertEqual(self.replies(), ["*Ann* took *Court 8A*.", "Sorry, *Court 8A* is already taken."])

    def test_take_it_asks_which_court_when_several_are_offered(self):
        self.post()
        self.messages = [
            msg(10, "ann@lid", "Ann", "I'll take it"),
            msg(20, "ann@lid", "Ann", "I'll take the court"),
            msg(30, "di@lid", "Di", "I'll take it, take 7B"),
        ]
        self.take.return_value = {"ok": True, "court": {"court": "7B", "bookedBy": "Di"}}
        self.run_async(self.co.check_claims())
        self.assertEqual([c.args[2:4] for c in self.take.call_args_list], [("7B", "Di")])
        self.assertEqual(self.replies(), ['Which court? Reply "*take 8A*" or "*take 7B*".', "*Di* took *Court 7B*."])

    def test_an_app_outage_retries_the_claim_on_the_next_check(self):
        self.post()
        self.messages = [msg(10, "ann@lid", "Ann", "take 8A")]
        self.take.side_effect = [http_error(503, "down"), {"ok": True, "court": {"court": "8A", "bookedBy": "Ann"}}]
        with self.assertRaises(urllib.error.HTTPError):
            self.run_async(self.co.check_claims())
        self.assertEqual(self.replies(), [])
        self.run_async(self.co.check_claims())
        self.assertEqual(self.replies(), ["*Ann* took *Court 8A*."])
        self.run_jobs.assert_awaited_once_with([{"action": "transfer", "date": DAY, "court": "8A", "to": "Ann"}])

    def test_a_lost_win_retried_into_a_409_naming_the_claimant_still_counts(self):
        self.post()
        self.messages = [msg(10, "ann@lid", "Ann", "take 8A")]
        self.take.side_effect = [TimeoutError("read timed out"), http_error(409, "ann already took over Court 8A.")]
        with self.assertRaises(TimeoutError):
            self.run_async(self.co.check_claims())
        self.run_async(self.co.check_claims())
        self.assertEqual(self.replies(), ["*ann* took *Court 8A*."])
        self.handoff.assert_called_once_with(DAY, "8A", "ann", START)

    def test_a_failed_mark_retries_without_posting_again(self):
        self.mark.side_effect = [OSError("app down"), None]
        with self.assertRaises(OSError):
            self.post()
        self.post()
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.mark.call_count, 2)
        self.assertEqual(json.loads(self.co.STATE_PATH.read_text())["offers"][f"{DAY} {START}"]["messageId"], "offer-msg-id")

    def test_a_failed_sub_alerts_discord_and_records_no_handoff(self):
        self.post()
        self.messages = [msg(10, "ann@lid", "Ann", "take 8A")]
        self.take.return_value = {"ok": True, "court": {"court": "8A", "bookedBy": "Ann"}, "crName": "Ann CR"}
        self.run_jobs.return_value = [{"status": "unmatched", "reason": "No member named Ann CR"}]
        self.run_async(self.co.check_claims())
        self.assertEqual(self.run_jobs.await_args.args[0][0]["to"], "Ann CR")
        self.handoff.assert_not_called()
        self.assertIn("No member named Ann CR", self.discord.call_args.args[0])

    def test_a_sub_that_leaves_the_reservation_on_this_account_records_no_handoff(self):
        self.post()
        self.messages = [msg(10, "ann@lid", "Ann", "take 8A")]
        self.take.return_value = {"ok": True, "court": {"court": "8A", "bookedBy": "Ann"}}
        self.run_jobs.return_value = [{"status": "transferred", "still_mine": True}]
        self.run_async(self.co.check_claims())
        self.run_jobs.assert_awaited_once()
        self.handoff.assert_not_called()
        self.discord.assert_not_called()

    def test_a_long_display_name_is_cut_to_the_app_limit(self):
        self.post()
        long_name = "Alexandra " + "x" * 40
        self.messages = [msg(10, "al@lid", long_name, "take 8A")]
        self.take.return_value = {"ok": True, "court": {"court": "8A", "bookedBy": long_name[:40]}}
        self.run_async(self.co.check_claims())
        self.assertEqual(self.take.call_args.args[3], long_name[:40])

    def test_a_finished_sub_is_forgotten_on_the_next_check(self):
        self.post()
        self.messages = [msg(10, "ann@lid", "Ann", "take 8A")]
        self.take.return_value = {"ok": True, "court": {"court": "8A", "bookedBy": "Ann"}}
        self.run_async(self.co.check_claims())
        self.run_async(self.co.check_claims())
        self.assertEqual(self.co._running, {})
        self.run_jobs.assert_awaited_once()

    def test_a_sub_cut_off_by_a_restart_runs_on_the_next_check(self):
        sub = {"date": DAY, "start": START, "court": "8A", "name": "Ann", "crName": ""}
        self.co.STATE_PATH.write_text(json.dumps({"subs": {f"{DAY} {START} 8A": sub}}))
        self.run_async(self.co.check_claims())
        self.reads.assert_not_called()
        self.handoff.assert_called_once_with(DAY, "8A", "Ann", START)


class RelayOffersTest(unittest.TestCase):
    def test_the_outbox_relay_posts_each_offer(self):
        from utils import poll_dispatcher

        with mock.patch.object(poll_dispatcher.signup_app, "outbox", return_value={"lineups": [], "notices": [], "offers": [OFFER]}), \
                mock.patch.object(poll_dispatcher, "post_offer", new=mock.AsyncMock()) as post:
            asyncio.run(poll_dispatcher.relay_app_outbox.coro())
        post.assert_awaited_once_with(OFFER)


if __name__ == "__main__":
    unittest.main()
