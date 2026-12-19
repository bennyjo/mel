"""A JSON-RPC endpoint and a clock for offline tests. Not a test module."""
from __future__ import annotations

import contextlib
import io
import json
from unittest import mock

from core import rpc


class SlowEndpoint:
    """Answers through the real `core/rpc.py` transport. Each HTTP request
    takes `seconds` on the fake clock, and so does every sleep. Logs are
    empty, and `eth_call` gives `answer(params)`, zero by default; an answer
    that is a dict is returned as a JSON-RPC error."""

    def __init__(self, seconds: float, answer=None, throttled: bool = False) -> None:
        self.seconds, self.throttled = seconds, throttled
        self.answer = answer or (lambda params: "0x" + "0" * 64)
        self.now = 0.0
        self.requests = 0

    def clock(self) -> float:
        return self.now

    def _sleep(self, seconds: float) -> None:
        self.now += seconds

    def _result(self, item: dict) -> dict:
        out = {"jsonrpc": "2.0", "id": item["id"]}
        if self.throttled:
            return {**out, "error": {"code": 429, "message": "Too Many Requests"}}
        value = [] if item["method"] == "eth_getLogs" else self.answer(item["params"])
        return {**out, "error" if isinstance(value, dict) else "result": value}

    def _urlopen(self, request, timeout=None):
        self.requests += 1
        self.now += self.seconds
        body = json.loads(request.data)
        payload = ([self._result(i) for i in body] if isinstance(body, list)
                   else self._result(body))
        return contextlib.closing(io.BytesIO(json.dumps(payload).encode()))

    @contextlib.contextmanager
    def serving(self):
        """Route `core/rpc.py` here. The counters are fresh, so a test adds
        no row to the usage journal, and real time does not pass."""
        with mock.patch.object(rpc.urllib.request, "urlopen", self._urlopen), \
                mock.patch.object(rpc, "_forbidden", None), \
                mock.patch.object(rpc, "STATS", rpc._Stats()), \
                mock.patch.object(rpc, "_min_gap", 0.0), \
                mock.patch.object(rpc, "MIN_GAP_START", 0.0), \
                mock.patch.object(rpc, "_last_request_at", 0.0), \
                mock.patch.object(rpc, "time", mock.Mock(
                    time=self.clock, monotonic=self.clock, sleep=self._sleep)):
            yield self
