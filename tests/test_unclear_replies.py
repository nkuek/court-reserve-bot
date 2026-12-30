"""Replies that can hide a booking: the real request code against a fake CourtReserve."""

import unittest
from datetime import datetime
from unittest import mock

import httpx

from constants import now_eastern
from utils import direct_api

REAL_CLIENT = httpx.Client
REFUSED = {"isValid": False, "message": "No available courts"}


class UnclearReplyTest(unittest.TestCase):
    def fire(self, reply):
        def client(**kwargs):
            kwargs.pop("http2", None)
            return REAL_CLIENT(transport=httpx.MockTransport(lambda request: reply), **kwargs)

        with mock.patch.object(direct_api.httpx, "Client", client):
            return direct_api.fire_parallel_bookings(
                {"_headers": {}}, {}, [("Pickleball Court 5C (Bubble B)", 1)], datetime(2027, 1, 4), "20:00:00", 180,
                now_eastern(), fire_offsets_ms=[0], latency_probes=False,
            )

    def test_a_gateway_error_and_an_unreadable_page_are_unclear_and_a_refusal_is_not(self):
        self.assertTrue(hasattr(direct_api, "count_unclear"), "direct_api.count_unclear is missing")
        for name, reply, want in (
            ("refused", httpx.Response(200, json=REFUSED), 0),
            ("blocked", httpx.Response(403, text="challenge"), 0),
            ("first gateway error", httpx.Response(500, text="oops"), 1),
            ("gateway timeout", httpx.Response(504, text="timeout"), 1),
            ("a page in place of JSON", httpx.Response(200, text="<html>"), 1),
        ):
            with self.subTest(name):
                [result] = self.fire(reply)
                self.assertFalse(result["success"])
                self.assertEqual(direct_api.count_unclear([result]), want)


if __name__ == "__main__":
    unittest.main()
