"""`core/rpc.py`: the usage journal records an endpoint label, never the URL.
Offline."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from core import rpc
from core.tests.fake_endpoint import SlowEndpoint


class TestEndpointLabel(unittest.TestCase):

    def test_default_endpoint_is_public(self):
        with mock.patch.dict(os.environ, {"MEL_RPC_URL": ""}):
            self.assertEqual(rpc.endpoint_label(), "public")

    def test_override_is_custom_and_url_not_recorded(self):
        url = "https://rpc.example.com/v1/SECRET-KEY"
        with mock.patch.dict(os.environ, {"MEL_RPC_URL": url}):
            self.assertEqual(rpc.endpoint_label(), "custom")

    def test_override_equal_to_default_is_public(self):
        with mock.patch.dict(os.environ, {"MEL_RPC_URL": rpc.protected_config()["rpc_url"]}):
            self.assertEqual(rpc.endpoint_label(), "public")

    def test_usage_row_has_label_not_url(self):
        import json
        import tempfile
        url = "https://rpc.example.com/v1/SECRET-KEY"
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "rpc-usage.jsonl"
            with mock.patch.dict(os.environ, {"MEL_RPC_URL": url}), \
                    mock.patch.object(rpc, "USAGE_LOG", log), \
                    mock.patch.object(rpc.STATS, "http_requests", 1):
                rpc._append_usage()
            text = log.read_text()
        self.assertNotIn("SECRET-KEY", text)
        self.assertEqual(json.loads(text)["endpoint"], "custom")


class TestTimeLimit(unittest.TestCase):
    """One read can be hundreds of requests, and one request can retry for
    minutes, so the limit is checked at each request and each wait."""

    def test_a_scan_stops_at_the_limit_and_says_it_was_cut(self):
        with SlowEndpoint(20).serving() as end:
            with self.assertRaises(rpc.TimeUp), rpc.time_limit(100, end.clock) as limit:
                rpc.scan_logs(1, 10_000_000, "0x" + "a" * 40, span=10_000)
        self.assertTrue(limit.cut)
        self.assertEqual(end.requests, 5)

    def test_a_default_scan_stays_inside_what_the_public_endpoint_accepts(self):
        """Wider windows were all refused and halved three times over, and
        bigger batches drew a 429 on the third (2026-12-23)."""
        sent = []
        with mock.patch.object(rpc, "_post", side_effect=lambda body: sent.append(body) or [
                {"id": i["id"], "result": []} for i in body]):
            rpc.scan_logs(1, 1_050_000)
        self.assertEqual([len(body) for body in sent], [10, 1])
        windows = [(int(i["params"][0]["fromBlock"], 16), int(i["params"][0]["toBlock"], 16))
                   for body in sent for i in body]
        self.assertEqual(max(hi - lo + 1 for lo, hi in windows), 100_000)
        self.assertEqual((windows[0][0], windows[-1][1]), (1, 1_050_000))

    def test_a_throttled_request_does_not_back_off_past_the_limit(self):
        with SlowEndpoint(1, throttled=True).serving() as end:
            with self.assertRaises(rpc.TimeUp), rpc.time_limit(10, end.clock):
                rpc.block_number()
        # A request sent just inside the limit may still finish; no wait crosses it.
        self.assertLessEqual(end.now, 10 + end.seconds)

    def test_a_read_inside_the_limit_is_untouched_and_the_limit_ends_with_its_block(self):
        with SlowEndpoint(20).serving() as end:
            with rpc.time_limit(100, end.clock) as limit:
                rpc.block_number()
            self.assertFalse(limit.cut)
            for _ in range(10):         # 200 s more, with no limit set
                rpc.block_number()
        self.assertEqual(end.requests, 11)


if __name__ == "__main__":
    unittest.main()
