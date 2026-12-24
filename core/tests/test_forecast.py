"""The forecast ledger, replayed against recorded on-chain state.

PROTECTED ENGINE FILE. The allocating agent may not edit this file.

Two recordings. `settle-state.json` is the Morpho market and v3 pool read at
blocks 58,093,251 and 58,099,049 that `test_settle.py` replays; where a test
here needs a hold longer than the 586 seconds between them, it moves the exit
timestamp, exactly as `test_settle.py` does, and the realized number is then
a replay of the recorded borrow rate over a longer clock rather than a claim
about what the market paid. `forecast-state.json` holds the trailing anchors
`core/forecast.py` chose from the chain's own events for that Morpho market,
and two live vault quotes from 2026-09-24: Steakhouse USDG, whose simulated
withdraw executed, and ArcadiaV2 Global Dollar Debt, whose simulated withdraw
reverted for every recent depositor.

Nothing here touches the network: `rpc.forbid_network` is on for the module,
so a path that quietly reads the chain fails here rather than in CI.
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from core import forecast, ledger, rpc, settle, venues
from core.tests.fake_endpoint import SlowEndpoint

FIXTURES = Path(__file__).parent / "fixtures"
SETTLE = json.loads((FIXTURES / "settle-state.json").read_text())
STATE = json.loads((FIXTURES / "forecast-state.json").read_text())

ENTRY_TS = SETTLE["entry_ts"]
ENTRY_BLOCK = SETTLE["entry_block"]
EXIT_BLOCK = SETTLE["exit_block"]
MORPHO = SETTLE["morpho"]
V3 = SETTLE["v3"]
DAY = 1440

MORPHO_QUOTE = {"venue": MORPHO["venue"], "market_id": MORPHO["market_id"],
                "kind": "morpho_market", "block": ENTRY_BLOCK, "ts": ENTRY_TS,
                "advertised_apy": MORPHO["advertised_apy"], "depth_usdg": MORPHO["depth_usdg"],
                "rate_source": "market(bytes32) + irm borrowRateView",
                "settle_state": MORPHO["entry_state"]}
V3_QUOTE = {"venue": V3["venue"], "kind": "uniswap_v3_pool", "block": ENTRY_BLOCK,
            "ts": ENTRY_TS, "advertised_apy": 0.2351, "depth_usdg": V3["depth_usdg"],
            "rate_source": "feeGrowthGlobal delta", "settle_state": V3["entry_state"]}
VAULT_OK = STATE["vault_ok"]["quote"]
VAULT_STUCK = STATE["vault_stuck"]["quote"]
VAULT_PRICED = STATE["vault_priced"]["quote"]
PRICED_TRAILING = {name: (rate, {"source": "recorded 2026-09-24"})
                   for name, rate in STATE["vault_priced"]["trailing"].items()}

HAIRCUT = {"morpho_market": 0.6, "erc4626_usdg_vault": 0.75, "uniswap_v3_pool": 0.4}


def setUpModule() -> None:
    rpc.forbid_network("the forecast test replays recorded state and reads nothing")


def morpho_trailing() -> dict:
    return {name: forecast.trailing_from_anchor(MORPHO_QUOTE, name, v["anchor"])
            for name, v in STATE["morpho_trailing"].items()}


def exit_quote(quote: dict, hold_min: int, state: dict | None = None,
               block: int | None = None) -> dict:
    """The venue read again at the end of a hold: the recorded exit state on
    a clock moved to `hold_min` after entry."""
    return dict(quote, block=block or int(quote["block"]) + 1,
                ts=int(quote["ts"]) + hold_min * 60,
                settle_state=state if state is not None else quote["settle_state"])


def quoter(*quotes: dict):
    """A stand-in for the live exit read, returning recorded quotes."""
    by_key = {forecast.venue_key(q): q for q in quotes}
    return lambda targets: (by_key, None)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "forecasts.jsonl"
        risk = Path(self.dir.name) / "risk.json"
        risk.write_text(json.dumps({"forecast_haircut": HAIRCUT}))
        self._risk = forecast.RISK_PATH
        forecast.RISK_PATH = risk
        self.addCleanup(setattr, forecast, "RISK_PATH", self._risk)
        quiet = redirect_stderr(io.StringIO())      # settle_due's progress lines
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def baselines(self, quote: dict, trailing: dict | None = None,
                  now: int | None = None) -> dict:
        key = forecast.venue_key(quote)
        return forecast.record_baselines([quote], self.path,
                                         trailing={key: trailing or {}},
                                         now_ts=now or int(quote["ts"]) + 30)

    def agent(self, quote: dict, horizons: list[int], rates: list[float],
              note: str = "replay", now: int | None = None) -> dict:
        return forecast.record_from_quote(quote, horizons, rates, note, path=self.path,
                                          trailing=morpho_trailing()
                                          if quote is MORPHO_QUOTE else {},
                                          now_ts=now or int(quote["ts"]) + 30)

    def rows(self) -> list[dict]:
        return forecast.load(self.path)


# --------------------------------------------------------------------------
# Trailing baselines from recorded anchors
# --------------------------------------------------------------------------

class TestTrailing(unittest.TestCase):
    def test_the_recorded_morpho_anchors_reproduce_their_rates(self):
        """The anchors were chosen live from Supply and Withdraw events; the
        rate is recomputed here from the anchor and the accrued entry price."""
        for name, v in STATE["morpho_trailing"].items():
            rate, note = forecast.trailing_from_anchor(MORPHO_QUOTE, name, v["anchor"])
            self.assertAlmostEqual(rate, v["rate"], places=12)
            self.assertEqual(note["from_block"], v["anchor"]["block"])

    def test_the_vault_anchor_prices_against_convert_to_assets(self):
        for name, v in STATE["vault_ok"]["trailing"].items():
            rate, _ = forecast.trailing_from_anchor(VAULT_OK, name, v["anchor"])
            self.assertAlmostEqual(rate, v["rate"], places=12)
        # Steakhouse USDG paid about 3.9% over both windows.
        self.assertAlmostEqual(STATE["vault_ok"]["trailing"]["trailing_7d"]["rate"], 0.0389, places=3)

    def test_an_anchor_outside_the_band_is_null_with_the_reason(self):
        anchor = dict(STATE["morpho_trailing"]["trailing_24h"]["anchor"],
                      ts=ENTRY_TS - 3 * 86400)
        rate, note = forecast.trailing_from_anchor(MORPHO_QUOTE, "trailing_24h", anchor)
        self.assertIsNone(rate)
        self.assertIn("72.0 h before entry", note["reason"])

    def test_a_v3_pool_has_no_trailing_rate_and_reads_nothing_to_say_so(self):
        out = forecast.trailing_baselines([V3_QUOTE])[forecast.venue_key(V3_QUOTE)]
        for name in forecast.TRAILING:
            self.assertIsNone(out[name][0])
            self.assertIn("no share price", out[name][1]["reason"])

    def test_a_trailing_read_that_fails_nulls_the_baseline_instead_of_failing(self):
        out = forecast.trailing_baselines([MORPHO_QUOTE])[forecast.venue_key(MORPHO_QUOTE)]
        for name in forecast.TRAILING:
            self.assertIsNone(out[name][0])
            self.assertIn("network use is forbidden", out[name][1]["reason"])


# --------------------------------------------------------------------------
# A baseline row, from record to settle
# --------------------------------------------------------------------------

class TestBaselineRow(Case):
    def test_a_quote_records_one_baseline_row_per_horizon(self):
        out = self.baselines(MORPHO_QUOTE, morpho_trailing())
        self.assertEqual(sorted(r["horizon_min"] for r in out["recorded"]), list(forecast.HORIZONS))
        row = out["recorded"][0]
        self.assertEqual(row["forecaster"], "baseline")
        self.assertIsNone(row["forecast_gross_apy"])
        self.assertEqual(row["size_usdg"], "250.000000")
        self.assertEqual(row["entry_state"], MORPHO["entry_state"])
        b = row["baselines"]
        self.assertEqual(b["advertised"], MORPHO["advertised_apy"])
        self.assertAlmostEqual(b["haircut"], MORPHO["advertised_apy"] * 0.6)
        self.assertAlmostEqual(b["trailing_24h"], 0.23579, places=4)
        self.assertAlmostEqual(b["trailing_7d"], 0.34896, places=4)
        self.assertEqual(row["baseline_notes"]["haircut"]["factor"], 0.6)
        self.assertEqual(forecast.row_problems(row), [])

    def test_a_baseline_row_settles_on_the_arithmetic_settle_py_uses(self):
        self.baselines(MORPHO_QUOTE, morpho_trailing())
        exit_ = exit_quote(MORPHO_QUOTE, DAY + 2, MORPHO["exit_state"], EXIT_BLOCK)
        now = ENTRY_TS + (DAY + 5) * 60
        out = forecast.settle_due(self.path, now_ts=now, quoter=quoter(exit_))

        settled = [r for r in out["results"] if r["action"] == "settled"]
        self.assertEqual(len(settled), 1, "only the one-day row is due after a day")
        row = forecast.find(self.rows(), settled[0]["id"])
        self.assertEqual(row["status"], "settled")
        self.assertEqual(row["hold_minutes"], DAY + 2)

        # The same numbers, derived independently from settle.py and ledger.py.
        position = {"id": "x", "kind": "morpho_market", "size_usdg": "250.000000",
                    "entry_ts": ENTRY_TS, "entry_state": MORPHO["entry_state"]}
        gross = settle.realized_gross(position, MORPHO["exit_state"], exit_["ts"])["gross_usdg"]
        want = ledger.net_apy("250.000000", gross, DAY + 2)
        self.assertEqual(row["realized_gross_usdg"], gross)
        self.assertEqual(row["realized_gross_apy"], want)
        self.assertAlmostEqual(want, 0.6305, places=3)

        e = row["errors"]
        self.assertIsNone(e["agent"])
        self.assertAlmostEqual(e["advertised"], want - MORPHO["advertised_apy"])
        self.assertAlmostEqual(e["trailing_24h"], want - row["baselines"]["trailing_24h"])
        self.assertAlmostEqual(e["haircut"], want - row["baselines"]["haircut"])
        # The IRM's spot rate was the better predictor here: the market had
        # paid about 24% over the day before, and the replay pays about 63%.
        self.assertLess(abs(e["advertised"]), abs(e["trailing_24h"]))
        self.assertEqual(forecast.row_problems(row), [])

    def test_the_exit_quote_starts_the_next_baseline_row_on_the_same_block(self):
        self.baselines(MORPHO_QUOTE, morpho_trailing())
        exit_ = exit_quote(MORPHO_QUOTE, DAY + 2, MORPHO["exit_state"], EXIT_BLOCK)
        out = forecast.settle_due(self.path, now_ts=ENTRY_TS + (DAY + 5) * 60,
                                  quoter=quoter(exit_))
        fresh = out["baselines"]["recorded"]
        self.assertEqual([r["horizon_min"] for r in fresh], [DAY])
        self.assertEqual(fresh[0]["entry_block"], EXIT_BLOCK)
        self.assertEqual(fresh[0]["entry_state"], MORPHO["exit_state"])
        # Offline, the trailing read fails and says so rather than guessing.
        self.assertIsNone(fresh[0]["baselines"]["trailing_24h"])
        self.assertEqual(len([r for r in self.rows() if r["status"] == "open"]), 3)

    def test_a_row_is_not_settled_before_its_horizon(self):
        self.baselines(MORPHO_QUOTE, morpho_trailing())
        out = forecast.settle_due(self.path, now_ts=ENTRY_TS + (DAY - 1) * 60,
                                  quoter=quoter(MORPHO_QUOTE))
        self.assertEqual(out["results"], [])
        row = self.rows()[0]
        action, reason = forecast.settle_against(
            row, exit_quote(MORPHO_QUOTE, DAY - 1), ENTRY_TS + (DAY + 1) * 60)
        self.assertEqual((action, reason), ("retry", "the exit block is before the horizon"))

    def test_a_v3_row_settles_with_impermanent_loss_in_the_rate(self):
        self.baselines(V3_QUOTE)
        row = [r for r in self.rows() if r["horizon_min"] == DAY][0]
        self.assertIsNone(row["baselines"]["trailing_7d"])
        action, fields = forecast.settle_against(
            row, exit_quote(V3_QUOTE, DAY + 1, V3["exit_state"], EXIT_BLOCK),
            ENTRY_TS + (DAY + 2) * 60)
        self.assertEqual(action, "settled")
        # The price moved against the position over the recorded window and the
        # fees did not cover it, so the realized gross is negative.
        self.assertLess(fields["realized_gross_apy"], 0)
        self.assertIsNone(fields["errors"]["trailing_24h"])


# --------------------------------------------------------------------------
# An agent row
# --------------------------------------------------------------------------

class TestAgentRow(Case):
    def test_an_agent_row_carries_its_forecast_and_every_baseline(self):
        out = self.agent(MORPHO_QUOTE, [DAY, 4320, 10080], [0.30, 0.28, 0.25],
                         note="IRM at 63% but the market paid 24% last day")
        self.assertEqual(len(out["recorded"]), 3)
        row = out["recorded"][2]
        self.assertEqual(row["forecaster"], "agent")
        self.assertEqual(row["forecast_gross_apy"], 0.25)
        self.assertEqual(row["note"], "IRM at 63% but the market paid 24% last day")
        self.assertAlmostEqual(row["baselines"]["trailing_7d"], 0.34896, places=4)

    def test_an_agent_row_settles_and_is_scored_against_every_predictor(self):
        self.agent(MORPHO_QUOTE, [10080], [0.60])
        exit_ = exit_quote(MORPHO_QUOTE, 7 * DAY + 3, MORPHO["exit_state"], EXIT_BLOCK)
        out = forecast.settle_due(self.path, now_ts=ENTRY_TS + (7 * DAY + 5) * 60,
                                  quoter=quoter(exit_), rebaseline=False)
        self.assertEqual([r["action"] for r in out["results"]], ["settled"])
        row = self.rows()[0]
        realized = row["realized_gross_apy"]
        self.assertAlmostEqual(row["errors"]["agent"], realized - 0.60)
        self.assertAlmostEqual(row["errors"]["trailing_7d"],
                               realized - row["baselines"]["trailing_7d"])
        self.assertEqual(forecast.row_problems(row), [])

    def test_a_forecast_needs_a_note_a_known_horizon_and_a_sane_rate(self):
        with self.assertRaises(forecast.ForecastError):
            self.agent(MORPHO_QUOTE, [DAY], [0.3], note=" ")
        with self.assertRaises(forecast.ForecastError):
            self.agent(MORPHO_QUOTE, [720], [0.3])
        with self.assertRaises(forecast.ForecastError):
            self.agent(MORPHO_QUOTE, [DAY], [30.0])
        with self.assertRaises(forecast.ForecastError):
            self.agent(MORPHO_QUOTE, [DAY, 4320], [0.3])
        self.assertEqual(self.rows(), [])


# --------------------------------------------------------------------------
# One live row per forecaster, venue and horizon
# --------------------------------------------------------------------------

class TestUnitsGuard(Case):
    """f000187: `4.9` meaning 4.9% stored as 490% against 4.98% advertised."""

    def test_a_percentage_typed_as_a_number_is_refused(self):
        adv = MORPHO_QUOTE["advertised_apy"]
        with self.assertRaises(forecast.ForecastError) as caught:
            self.agent(MORPHO_QUOTE, [DAY], [adv * 10])
        self.assertIn("--confirm-extreme", str(caught.exception))
        self.assertEqual(self.rows(), [])

    def test_a_real_belief_above_the_line_passes_with_the_flag(self):
        adv = MORPHO_QUOTE["advertised_apy"]
        forecast.record_from_quote(MORPHO_QUOTE, [DAY], [adv * 4], "spike holds",
                                   path=self.path, trailing=morpho_trailing(),
                                   now_ts=int(MORPHO_QUOTE["ts"]) + 30,
                                   confirm_extreme=True)
        self.assertEqual(len(self.rows()), 1)

    def test_an_ordinary_forecast_above_advertised_passes(self):
        adv = MORPHO_QUOTE["advertised_apy"]
        self.agent(MORPHO_QUOTE, [DAY], [adv * 1.5])
        self.assertEqual(len(self.rows()), 1)

    def test_the_operator_void_keeps_the_record_and_takes_it_out(self):
        self.agent(MORPHO_QUOTE, [DAY], [0.04])
        rid = self.rows()[0]["id"]
        row = forecast.void_recording_error(rid, "units slip", self.path)
        self.assertEqual(row["status"], "void")
        self.assertIn("recording error (operator)", row["void_reason"])
        self.assertEqual(forecast.row_problems(row), []) if hasattr(forecast, "row_problems") else None
        with self.assertRaises(forecast.ForecastError):
            forecast.void_recording_error(rid, "again", self.path)


class TestOneLiveRow(Case):
    def test_a_second_forecast_on_a_live_key_is_refused_not_superseded(self):
        first = self.agent(MORPHO_QUOTE, [DAY], [0.30])["recorded"][0]
        again = self.agent(MORPHO_QUOTE, [DAY], [0.45], now=ENTRY_TS + 60)
        self.assertEqual(again["recorded"], [])
        self.assertIn(first["id"], again["refused"][0]["reason"])
        self.assertIn("never superseded", again["refused"][0]["reason"])
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["forecast_gross_apy"], 0.30)

    def test_the_free_horizons_are_recorded_and_the_live_one_refused(self):
        self.agent(MORPHO_QUOTE, [DAY], [0.30])
        out = self.agent(MORPHO_QUOTE, [DAY, 4320], [0.30, 0.29])
        self.assertEqual([r["horizon_min"] for r in out["recorded"]], [4320])
        self.assertEqual([r["horizon_min"] for r in out["refused"]], [DAY])

    def test_baseline_and_agent_rows_are_separate_streams(self):
        self.baselines(MORPHO_QUOTE, morpho_trailing())
        out = self.agent(MORPHO_QUOTE, [DAY], [0.30])
        self.assertEqual(len(out["recorded"]), 1)
        again = self.baselines(MORPHO_QUOTE, morpho_trailing())
        self.assertEqual(again["recorded"], [])
        self.assertEqual(again["already_live"], 3)

    def test_a_settled_key_is_free_again(self):
        self.agent(MORPHO_QUOTE, [DAY], [0.30])
        exit_ = exit_quote(MORPHO_QUOTE, DAY + 1, MORPHO["exit_state"], EXIT_BLOCK)
        forecast.settle_due(self.path, now_ts=ENTRY_TS + (DAY + 2) * 60,
                            quoter=quoter(exit_), rebaseline=False)
        later = dict(exit_, ts=exit_["ts"] + 60)
        out = self.agent(later, [DAY], [0.50], now=later["ts"] + 30)
        self.assertEqual(len(out["recorded"]), 1)


# --------------------------------------------------------------------------
# Rows that cannot settle honestly
# --------------------------------------------------------------------------

class TestVoid(Case):
    def test_a_vault_that_cannot_pay_the_position_back_is_void_with_the_reason(self):
        """ArcadiaV2 Global Dollar Debt, as read on 2026-09-24: its views
        answer and its share price moves, but a withdraw of twice the
        position reverted for every one of its largest recent depositors.
        A rate measured from that share price describes an exit that could
        not have happened."""
        out = self.baselines(VAULT_STUCK)
        self.assertEqual(len(out["recorded"]), 3)
        exit_ = exit_quote(VAULT_STUCK, DAY + 1)
        now = int(VAULT_STUCK["ts"]) + (DAY + 2) * 60
        res = forecast.settle_due(self.path, now_ts=now, quoter=quoter(exit_),
                                  rebaseline=False)
        self.assertEqual([r["action"] for r in res["results"]], ["void"])
        row = [r for r in self.rows() if r["status"] == "void"][0]
        self.assertIn("not exitable at the horizon", row["void_reason"])
        self.assertIn("reverted for every holder tried", row["void_reason"])
        self.assertIn("0xced4f633", row["void_reason"])
        self.assertNotIn("realized_gross_apy", row)
        self.assertEqual(forecast.row_problems(row), [])

    def test_a_vault_that_can_pay_settles_from_its_share_price(self):
        self.baselines(VAULT_OK)
        moved = dict(VAULT_OK["settle_state"], share_price="1008047")
        action, fields = forecast.settle_against(
            self.rows()[0], exit_quote(VAULT_OK, DAY + 1, moved),
            int(VAULT_OK["ts"]) + (DAY + 2) * 60)
        self.assertEqual(action, "settled")
        # 108 units on 1,007,939 over a day: 3.98% compounded.
        self.assertAlmostEqual(fields["realized_gross_apy"], 0.0399, places=3)

    def test_a_vault_with_no_share_price_is_never_recorded(self):
        blind = dict(VAULT_OK, settle_state=dict(VAULT_OK["settle_state"], share_price="None"))
        out = self.baselines(blind)
        self.assertEqual(out["recorded"], [])
        self.assertIn("could never settle", out["skipped"][0]["reason"])
        with self.assertRaises(forecast.ForecastError):
            forecast.record_from_quote(blind, [DAY], [0.04], "x", path=self.path,
                                       trailing={}, now_ts=int(VAULT_OK["ts"]) + 30)

    def test_a_v3_pool_with_no_liquidity_is_never_recorded(self):
        # Settlement dilutes the fee credit by the pool's liquidity at entry,
        # so a row without it could never settle.
        state = {k: v for k, v in V3_QUOTE["settle_state"].items() if k != "liquidity"}
        out = self.baselines(dict(V3_QUOTE, settle_state=state))
        self.assertEqual(out["recorded"], [])
        self.assertIn("entry state has no liquidity", out["skipped"][0]["reason"])

    def test_a_kind_without_settlement_maths_is_skipped(self):
        pair = {"venue": "0x8803", "kind": "uniswap_v2_pool", "block": 1, "ts": 1,
                "settle_state": {"reserve0": "1"}}
        out = forecast.record_baselines([pair], self.path, trailing={})
        self.assertEqual(out["recorded"], [])
        self.assertIn("no settlement maths", out["skipped"][0]["reason"])

    def test_a_vault_priced_by_a_leveraged_asset_gets_no_row(self):
        # Arcus HOOD (3x Long) holds USDG but its share is leveraged HOOD: its
        # own last week reads +15 million percent, its last day -100%.
        out = self.baselines(VAULT_PRICED, PRICED_TRAILING)
        self.assertEqual(out["recorded"], [])
        reason = out["skipped"][0]["reason"]
        self.assertIn("advertised +1364.86%", reason)
        self.assertIn("moves with a price, not a rate", reason)
        with self.assertRaises(forecast.ForecastError):
            forecast.record_from_quote(VAULT_PRICED, [DAY], [0.10], "x", path=self.path,
                                       trailing=PRICED_TRAILING,
                                       now_ts=int(VAULT_PRICED["ts"]) + 30)
        self.assertEqual(self.rows(), [])

    def test_an_unreadable_exit_is_retried_then_void_after_the_grace(self):
        self.baselines(MORPHO_QUOTE, morpho_trailing())
        row = [r for r in self.rows() if r["horizon_min"] == DAY][0]
        broken = {"error": "market(bytes32) did not answer"}
        soon = ENTRY_TS + (DAY + 60) * 60
        self.assertEqual(forecast.settle_against(row, broken, soon)[0], "retry")
        late = ENTRY_TS + (DAY + forecast.SETTLE_GRACE_MIN + 1) * 60
        action, reason = forecast.settle_against(row, broken, late)
        self.assertEqual(action, "void")
        self.assertIn("did not answer", reason)

    def test_an_inconclusive_exit_simulation_is_retried_not_voided_as_unexitable(self):
        """E-2026-11-21-a: no depositor that still holds the shares could be
        asked. That is not the vault refusing, so the row is retried like any
        unreadable exit, and only past the grace is it void, as unsettleable."""
        self.baselines(VAULT_OK)
        row = self.rows()[0]
        sim = {"ok": None, "assets": "500000000", "holder": None, "errors": [],
               "note": "inconclusive: no recent depositor found to simulate with"}
        unknown = exit_quote(VAULT_OK, DAY + 1,
                             dict(VAULT_OK["settle_state"], exit_simulation=sim))
        soon = int(VAULT_OK["ts"]) + (DAY + 60) * 60
        action, reason = forecast.settle_against(row, unknown, soon)
        self.assertEqual(action, "retry")
        self.assertIn("inconclusive", reason)
        late = int(VAULT_OK["ts"]) + (DAY + forecast.SETTLE_GRACE_MIN + 1) * 60
        action, reason = forecast.settle_against(row, unknown, late)
        self.assertEqual(action, "void")
        self.assertNotIn("not exitable", reason)
        self.assertIn("inconclusive", reason)

    def test_a_morpho_market_drained_at_exit_is_void(self):
        self.baselines(MORPHO_QUOTE, morpho_trailing())
        row = [r for r in self.rows() if r["horizon_min"] == DAY][0]
        supply = int(MORPHO["exit_state"]["total_supply_assets"])
        pinned = dict(MORPHO["exit_state"], total_borrow_assets=str(supply - 499_999_999))
        action, reason = forecast.settle_against(
            row, exit_quote(MORPHO_QUOTE, DAY + 1, pinned), ENTRY_TS + (DAY + 2) * 60)
        self.assertEqual(action, "void")
        self.assertIn("free liquidity at exit is 499.999999 USDG", reason)


# --------------------------------------------------------------------------
# The tripwires validate.py runs over every row
# --------------------------------------------------------------------------

class TestSettleBudget(Case):
    """Cycles 615 and 640 to 642: one `settle` over a due batch with several
    slow venues ran past the 600-second tool limit, was killed, and wrote
    nothing. Settle writes each venue as it finishes and starts no new one
    past its budget."""

    def setUp(self) -> None:
        super().setUp()
        self.baselines(MORPHO_QUOTE)
        self.baselines(V3_QUOTE)
        self.now = ENTRY_TS + (DAY + 5) * 60
        self.exits = quoter(exit_quote(MORPHO_QUOTE, DAY + 2, MORPHO["exit_state"], EXIT_BLOCK),
                            exit_quote(V3_QUOTE, DAY + 2, V3["exit_state"], EXIT_BLOCK))

    def open_due(self) -> list[str]:
        return [r["id"] for r in forecast.due(self.rows(), self.now)]

    def slow(self, quoter, seconds: float):
        """A clock, and `quoter` taking `seconds` of it per venue read."""
        now = [0.0]

        def read(targets):
            now[0] += seconds
            return quoter(targets)
        return read, lambda: now[0]

    def test_no_venue_starts_past_the_budget_and_the_rest_stay_due(self):
        exits, clock = self.slow(self.exits, 300)   # each venue read takes five minutes
        out = forecast.settle_due(self.path, now_ts=self.now, quoter=exits,
                                  rebaseline=False, budget_seconds=240, clock=clock)
        self.assertEqual([r["action"] for r in out["results"]], ["settled"])
        self.assertEqual(out["deferred"], self.open_due())
        self.assertEqual(len(out["deferred"]), 1)

        again = forecast.settle_due(self.path, now_ts=self.now, quoter=self.exits,
                                    rebaseline=False, budget_seconds=240)
        self.assertEqual([r["action"] for r in again["results"]], ["settled"])
        self.assertEqual(again["deferred"], [])
        self.assertEqual(self.open_due(), [])

    def test_a_venue_with_a_long_overdue_row_is_read_after_the_fresh_ones(self):
        """Cycle 1658: the two venues retried on every run were read first,
        used the whole budget, and left the rows that had just come due
        unread. The long-overdue venue now goes last."""
        rows = self.rows()
        for r in rows:
            if r["kind"] == "morpho_market":      # first in the ledger, 5 h overdue
                r["entry_ts"] = int(r["entry_ts"]) - 5 * 3600
        forecast.save(rows, self.path)
        read = []

        def recording(targets):
            read.append(forecast.venue_key(targets[0]))
            return self.exits(targets)

        slow, clock = self.slow(recording, 300)
        out = forecast.settle_due(self.path, now_ts=self.now, quoter=slow,
                                  rebaseline=False, budget_seconds=240, clock=clock)
        self.assertEqual(read, [forecast.venue_key(V3_QUOTE)])
        deferred = {r["id"]: r for r in self.rows() if r["id"] in out["deferred"]}
        self.assertEqual({r["kind"] for r in deferred.values()}, {"morpho_market"})

        again = forecast.settle_due(self.path, now_ts=self.now, quoter=recording,
                                    rebaseline=False, budget_seconds=240)
        self.assertEqual(again["deferred"], [])
        self.assertEqual(read[1:], [forecast.venue_key(MORPHO_QUOTE)])

    def test_each_finished_venue_is_reported_on_stderr_as_it_finishes(self):
        """Cycles 1761, 1767 and 1768: a settle stopped at the tool limit
        printed nothing, so no one could see which venue or phase used the
        time. The order, each finished venue and the budget stop are written
        as they happen."""
        order = list(forecast.settle_order(forecast.due(self.rows(), self.now)))
        exits, clock = self.slow(self.exits, 300)
        err = io.StringIO()
        with redirect_stderr(err):
            out = forecast.settle_due(self.path, now_ts=self.now, quoter=exits,
                                      budget_seconds=240, clock=clock)
        lines = err.getvalue().splitlines()
        settled = out["results"][0]["id"]
        self.assertEqual(lines[0], f"settle: 2 due rows on 2 venues, 240s budget, "
                                   f"in this order: {order[0]}(1) {order[1]}(1)")
        self.assertRegex(lines[1], rf"^settle venue 1/2 {order[0]} read 300\.0s "
                                   rf"elapsed 300\.0s: {settled} settled$")
        self.assertEqual(lines[2], "settle budget: 300.0s used after 1 of 2 venues, "
                                   "1 rows left for the next run")
        self.assertTrue(lines[3].startswith("rpc {"))
        self.assertEqual(lines[4], "settle baselines: 1 rows on 1 venues in 0.0s, elapsed 300.0s")
        self.assertEqual(len(lines), 5)

    def test_the_next_baselines_are_read_once_after_every_venue_has_settled(self):
        """Read venue by venue, the same days of logs took over half the
        budget on the public endpoint, and 13 of 22 venues went unread
        (2026-12-23)."""
        seen = []

        def record(quotes, path, now_ts=None):
            seen.append(({forecast.venue_key(q) for q in quotes}, self.open_due(),
                         rpc._limit.seconds))
            return {"recorded": [], "refused": [], "skipped": [], "already_live": 0}

        with mock.patch.object(forecast, "record_baselines", record):
            forecast.settle_due(self.path, now_ts=self.now, quoter=self.exits)
        both = {forecast.venue_key(MORPHO_QUOTE), forecast.venue_key(V3_QUOTE)}
        self.assertEqual(seen, [(both, [], forecast.BASELINE_READ_SECONDS)])

    def test_a_retried_row_reports_its_reason_and_records_no_baseline(self):
        due = forecast.due(self.rows(), self.now)
        with redirect_stderr(io.StringIO()) as err:
            forecast.settle_due(self.path, now_ts=self.now,
                                quoter=lambda targets: ({}, "endpoint timed out"))
        lines = err.getvalue().splitlines()[1:]
        self.assertEqual(len(lines), 2)
        for line, key in zip(lines, forecast.settle_order(due)):
            ids = forecast.settle_order(due)[key]
            self.assertRegex(line, rf"^settle venue \d/2 {key} read \d+\.\ds "
                                   rf"elapsed \d+\.\ds: {ids[0]} retry \(the exit quote "
                                   rf"failed: endpoint timed out\)$")

    def test_equally_overdue_venues_keep_the_ledger_order(self):
        due = forecast.due(self.rows(), self.now)
        order = list(forecast.settle_order(due))
        self.assertEqual(order, list(dict.fromkeys(forecast.venue_key(r) for r in due)))
        self.assertEqual(len(order), 2)

    def test_a_run_killed_partway_keeps_the_venues_it_finished(self):
        calls = []

        def dies_on_the_second_venue(targets):
            calls.append(targets)
            if len(calls) == 2:
                raise KeyboardInterrupt("the tool limit")
            return self.exits(targets)

        with self.assertRaises(KeyboardInterrupt), redirect_stderr(io.StringIO()) as err:
            forecast.settle_due(self.path, now_ts=self.now, quoter=dies_on_the_second_venue,
                                rebaseline=False)
        settled = [r for r in self.rows() if r["status"] == "settled"]
        self.assertEqual([r["id"] for r in settled], [calls[0][0]["id"]])
        self.assertEqual(self.open_due(), [calls[1][0]["id"]])
        # The killed run still says how far it got, and so which venue it died in.
        lines = err.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].startswith(
            f"settle venue 1/2 {forecast.venue_key(calls[0][0])} read "))
        self.assertTrue(lines[1].endswith(f": {calls[0][0]['id']} settled"))


class TestExitReadLimit(Case):
    """DEEP-2026-12-15: a vault exit read took 280 to 410 s of a 240-second
    run, so every row behind it waited, run after run. The vault reads here
    go through the real holder search and transport, against an endpoint that
    takes 25 s a request and never shows a holder: 325 s a vault, unbounded."""

    MORPHO_KEY = forecast.venue_key(MORPHO_QUOTE)

    def setUp(self) -> None:
        super().setUp()
        self.slow = [dict(q, ts=ENTRY_TS) for q in (VAULT_OK, VAULT_STUCK)]
        self.now = ENTRY_TS + (DAY + 5) * 60
        self.end = SlowEndpoint(25)
        self.read: list[str] = []

    def quoter(self, group: list[dict]):
        key = forecast.venue_key(group[0])
        self.read.append(key)
        if key == self.MORPHO_KEY:
            rpc.block_number()
            return {key: exit_quote(MORPHO_QUOTE, DAY + 2, MORPHO["exit_state"], EXIT_BLOCK)}, None
        q = next(q for q in self.slow if forecast.venue_key(q) == key)
        sim = venues.exit_simulation(key, 500_000_000, int(q["block"]), (),
                                     {"total_assets": 10**12, "total_shares": 10**12})
        return {key: exit_quote(q, DAY + 2, dict(q["settle_state"], exit_simulation=sim))}, None

    def settle(self, quoter=None, **kw) -> dict:
        with self.end.serving():
            return forecast.settle_due(self.path, now_ts=self.now, quoter=quoter or self.quoter,
                                       rebaseline=False, clock=self.end.clock, **kw)

    def overdue(self, kind: str, hours: float) -> None:
        rows = self.rows()
        for r in rows:
            if r["kind"] == kind:
                r["entry_ts"] = int(r["entry_ts"]) - int(hours * 3600)
        forecast.save(rows, self.path)

    def actions(self, out: dict) -> dict[str, str]:
        return {r["venue"]: r["action"] for r in out["results"]}

    def test_a_venue_that_never_finishes_does_not_block_the_next(self):
        self.agent(self.slow[0], [DAY], [0.04])
        self.baselines(MORPHO_QUOTE)
        self.overdue("morpho_market", 1)         # so the slow vault is read first
        out = self.settle()
        self.assertEqual(self.read, [forecast.venue_key(self.slow[0]), self.MORPHO_KEY])
        self.assertEqual(self.actions(out), {self.read[0]: "retry", self.MORPHO_KEY: "settled"})
        self.assertEqual(out["deferred"], [])

    def test_a_due_agent_row_behind_slow_vaults_settles_in_the_same_run(self):
        for q in self.slow:
            self.baselines(q)
        self.agent(MORPHO_QUOTE, [DAY], [0.04])
        self.overdue("morpho_market", 1)         # least fresh, so it used to be read last
        out = self.settle()
        self.assertEqual(self.actions(out).get(self.MORPHO_KEY), "settled")
        self.assertEqual(self.read[0], self.MORPHO_KEY)

    def test_a_cut_off_read_is_retried_and_past_the_grace_void_as_inconclusive(self):
        self.baselines(self.slow[0])
        out = self.settle()
        self.assertEqual([r["action"] for r in out["results"]], ["retry"])
        self.assertIn("inconclusive", out["results"][0]["reason"])
        self.assertEqual(self.end.now, forecast.EXIT_READ_SECONDS)

        self.now += forecast.SETTLE_GRACE_MIN * 60
        out = self.settle()
        self.assertEqual([r["action"] for r in out["results"]], ["void"])
        self.assertIn("inconclusive", out["results"][0]["reason"])
        self.assertNotIn("not exitable", out["results"][0]["reason"])
        self.assertNotIn("realized_gross_apy", out["results"][0])

    def test_a_read_cut_by_the_end_of_the_run_is_deferred_even_past_the_grace(self):
        """The second vault gets 90 s, not its 150. It never had its full
        read, so its place in the queue must not void it."""
        for q in self.slow:
            self.baselines(q)
        self.now += (forecast.SETTLE_GRACE_MIN + 60) * 60
        with redirect_stderr(io.StringIO()) as err:
            out = self.settle()
        first, second = self.read
        self.assertEqual(self.actions(out), {first: "void"})
        left = [r for r in self.rows() if r["id"] in out["deferred"]]
        self.assertEqual([(r["venue"], r["status"]) for r in left], [(second, "open")])
        self.assertLessEqual(self.end.now, forecast.SETTLE_BUDGET_SECONDS + self.end.seconds)
        self.assertIn(f"{left[0]['id']} deferred (the run had 90s left", err.getvalue())
        self.assertIn("after 1 of 2 venues, 1 rows left for the next run", err.getvalue())

    def test_a_single_id_settle_is_limited_too(self):
        self.baselines(self.slow[0])
        out = self.settle(row_id=self.rows()[0]["id"])
        self.assertEqual([r["action"] for r in out["results"]], ["retry"])
        self.assertEqual(self.end.now, forecast.EXIT_READ_SECONDS)

    def test_vaults_with_only_baseline_rows_go_last_and_an_agents_vault_does_not(self):
        self.baselines(self.slow[0])
        self.agent(self.slow[1], [DAY], [0.04])
        self.baselines(MORPHO_QUOTE)
        order = list(forecast.settle_order(forecast.due(self.rows(), self.now)))
        self.assertEqual(order, [forecast.venue_key(self.slow[1]), self.MORPHO_KEY,
                                 forecast.venue_key(self.slow[0])])

    def test_the_live_read_asks_the_ledgers_holders_and_skips_the_rate_scan(self):
        """An agent row is recorded without a simulation, so it has no holder
        of its own; the vault's other rows do, the newest first."""
        vault = self.slow[0]
        self.baselines(vault)
        rows = self.rows()
        sims = [{"ok": True, "holder": "0xOLD"}, {"ok": None, "holder": None},
                {"ok": True, "holder": "0xNEW"}]
        past = [dict(rows[0], entry_ts=ENTRY_TS + n, entry_state={"exit_simulation": s})
                for n, s in enumerate(sims)]
        target = dict(rows[0], entry_state={})
        with mock.patch.object(venues, "load", return_value=[
                {"address": vault["venue"], "kind": "erc4626_usdg_vault"}]), \
                mock.patch.object(venues, "quote", return_value=[]) as quote:
            forecast.exit_quotes([target], past)
        self.assertEqual(quote.call_args.kwargs["exit_holders"],
                         {vault["venue"].lower(): ["0xnew", "0xold"]})
        self.assertIs(quote.call_args.kwargs["vault_rates"], False)

    def test_the_next_baseline_still_carries_the_advertised_rate(self):
        skipped = dict(self.slow[0], advertised_apy=None, rate_error=venues.RATE_SKIPPED)
        event = {"apy": 0.037, "seconds": 500_000, "samples": 9, "from_block": 1, "to_block": 2}
        with mock.patch.object(venues, "_vault_event_prices",
                               return_value={skipped["venue"].lower(): event}):
            self.baselines(skipped)
        self.assertEqual({r["baselines"]["advertised"] for r in self.rows()}, {0.037})


class TestRowProblems(Case):
    def row(self) -> dict:
        return self.agent(MORPHO_QUOTE, [DAY], [0.30])["recorded"][0]

    def test_an_open_row_with_a_realized_field_is_flagged(self):
        row = dict(self.row(), realized_gross_apy=0.2)
        self.assertTrue(any("open but carries realized_gross_apy" in p
                            for p in forecast.row_problems(row)))

    def test_a_forecast_written_long_after_its_entry_is_flagged(self):
        row = dict(self.row(), ts=forecast._now_iso(ENTRY_TS + 3600))
        self.assertTrue(any("after its entry block" in p for p in forecast.row_problems(row)))

    def test_a_baseline_row_carrying_a_forecast_is_flagged(self):
        row = dict(self.row(), forecaster="baseline")
        self.assertTrue(any("baseline row carrying a forecast" in p
                            for p in forecast.row_problems(row)))

    def test_a_baseline_outside_the_forecast_domain_is_flagged(self):
        row = self.row()
        row["baselines"] = dict(row["baselines"], trailing_7d=1535.2)
        self.assertTrue(any("moves with a price" in p for p in forecast.row_problems(row)))

    def test_a_settled_error_that_does_not_follow_is_flagged(self):
        self.row()
        exit_ = exit_quote(MORPHO_QUOTE, DAY + 1, MORPHO["exit_state"], EXIT_BLOCK)
        forecast.settle_due(self.path, now_ts=ENTRY_TS + (DAY + 2) * 60,
                            quoter=quoter(exit_), rebaseline=False)
        row = self.rows()[0]
        self.assertEqual(forecast.row_problems(row), [])
        row["errors"] = dict(row["errors"], agent=0.0)
        self.assertTrue(any("errors.agent" in p for p in forecast.row_problems(row)))
        row = self.rows()[0]
        row["realized_gross_apy"] += 0.01
        self.assertTrue(any("does not follow" in p for p in forecast.row_problems(row)))


if __name__ == "__main__":
    unittest.main()
