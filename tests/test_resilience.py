import unittest
from unittest import mock

import httpx

from app import bybit_private as bp


def reply(status=200, body=None):
    return httpx.Response(status, json=body or {}, request=httpx.Request("GET", "https://x"))


class Resilience(unittest.TestCase):
    def setUp(self):
        self.client = bp.Client("bybit_demo", "key", "secret")
        sleeper = mock.patch.object(bp.time, "sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_read_retries_then_succeeds(self):
        answers = [httpx.ReadTimeout("t"), reply(200, {"retCode": 0, "result": {"ok": 1}})]
        with mock.patch.object(bp.httpx, "request", side_effect=answers) as call:
            self.assertEqual(self.client.request("/v5/x"), {"ok": 1})
        self.assertEqual(call.call_count, 2)

    def test_read_gives_up_with_transient(self):
        with mock.patch.object(bp.httpx, "request", side_effect=httpx.ConnectError("c")) as call:
            with self.assertRaises(bp.Transient):
                self.client.request("/v5/x")
        self.assertEqual(call.call_count, bp.RETRIES + 1)

    def test_post_is_never_retried(self):
        with mock.patch.object(bp.httpx, "request", side_effect=httpx.ReadTimeout("t")) as call:
            with self.assertRaises(bp.Transient):
                self.client.request("/v5/order/create", {"a": 1}, post=True)
        self.assertEqual(call.call_count, 1)

    def test_rate_limit_and_server_errors_are_transient(self):
        for status in (429, 502):
            with mock.patch.object(bp.httpx, "request", return_value=reply(status)):
                with self.assertRaises(bp.Transient):
                    self.client.request("/v5/x", post=True)

    def test_business_refusal_is_not_transient(self):
        with mock.patch.object(bp.httpx, "request", return_value=reply(200, {"retCode": 110017})) as call:
            with self.assertRaises(bp.Refused):
                self.client.request("/v5/x")
        self.assertEqual(call.call_count, 1)

    def test_timestamp_error_syncs_clock_and_retries(self):
        bad = reply(200, {"retCode": 10002})
        good = reply(200, {"retCode": 0, "result": {}})
        with mock.patch.object(bp.httpx, "request", side_effect=[bad, good]), \
                mock.patch.object(bp, "sync_clock") as sync:
            self.client.request("/v5/x")
        sync.assert_called_once()

    def test_sync_clock_applies_offset(self):
        server = int(bp.time.time() * 1000) + 3000
        with mock.patch.object(bp.httpx, "get", return_value=reply(200, {"time": server})):
            bp.sync_clock()
        try:
            self.assertTrue(2000 < bp._clock_offset_ms < 4000)
        finally:
            bp._clock_offset_ms = 0


if __name__ == "__main__":
    unittest.main()
