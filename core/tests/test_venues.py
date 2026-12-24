"""The pure part of `core/venues.py`: which recorded rows a cycle quotes,
whom a vault exit is simulated from, and what a Morpho quote records.

Offline. The chain-reading half of the module is exercised by the cycle
itself; this covers the ranking that decides where the quote budget goes,
against a fake vault, the order `exit_simulation` asks holders in, and,
against a fake Morpho market, the state a Morpho quote keeps.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core import abi, rpc, venues
from core.tests.fake_endpoint import SlowEndpoint

ROWS = [
    {"address": "0xdeep", "kind": "morpho_market", "depth_usdg": "1000000", "advertised_apy": 0.05},
    {"address": "0xhot", "kind": "morpho_market", "depth_usdg": "360000", "advertised_apy": 0.81},
    {"address": "0xdust", "kind": "morpho_market", "depth_usdg": "900", "advertised_apy": 2.5},
    {"address": "0xvault", "kind": "erc4626_usdg_vault", "total_assets_usdg": "500000", "advertised_apy": 0.12},
    {"address": "0xblank", "kind": "uniswap_v3_pool", "advertised_apy": None},
]


class TestRank(unittest.TestCase):
    def test_depth_is_the_default_and_takes_the_deepest(self):
        picked = [r["address"] for r in venues.rank(ROWS, top=2)]
        self.assertEqual(picked, ["0xdeep", "0xvault"])

    def test_rate_takes_the_highest_advertised_rate(self):
        picked = [r["address"] for r in venues.rank(ROWS, by="rate", top=2)]
        self.assertEqual(picked, ["0xdust", "0xhot"])

    def test_min_depth_is_applied_before_the_pick_not_after(self):
        """The cycle-1 complaint: top-N then filter returns fewer than N and
        misses rows that pass the floor. Filter then top-N does not."""
        picked = [r["address"] for r in venues.rank(ROWS, by="rate", top=2, min_depth=10_000)]
        self.assertEqual(picked, ["0xhot", "0xvault"])

    def test_rows_without_a_recorded_depth_count_as_zero(self):
        picked = [r["address"] for r in venues.rank(ROWS, min_depth=1)]
        self.assertNotIn("0xblank", picked)
        self.assertEqual(len(venues.rank(ROWS)), len(ROWS))

    def test_an_unknown_ranking_is_refused(self):
        with self.assertRaises(ValueError):
            venues.rank(ROWS, by="vibes")


class FakeVault:
    """A vault priced 1 USDG raw per 10 share raw that pays a withdraw only
    from its idle USDG and only to a holder with the shares for it. Its
    revert data is the Flock vault's `InsufficientAssets()` (a00036)."""

    ADDRESS = "0xvault"
    TOTALS = {"total_assets": 1_000_000_000, "total_shares": 10_000_000_000}

    def __init__(self, idle: int, shares: dict[str, int], depositors: list[str],
                 recipients: list[str] | None = None, older: list[list[str]] = (),
                 expired: bool = False, seconds_per_scan: float = 0.0):
        """`recipients` are the addresses its share logs credited in the
        newest window the wide scan reads, and `older` the windows before.
        Each window read takes `seconds_per_scan` on the fake clock."""
        self.idle, self.shares, self.depositors = idle, shares, depositors
        self.windows = [recipients or [], *older]
        self.expired = expired
        self.seconds_per_scan = seconds_per_scan
        self.now = 0.0
        self.scans = 0
        self.wide_scans = 0
        self.callers: list[str] = []

    def eth_call(self, to, data, block="latest", from_=None):
        self.callers.append(from_)
        if self.expired:
            raise rpc.RpcError("eth_call[...]: {'code': -32000, 'message': "
                               "'historical state 6b84 is not available'}")
        assets = abi.decode_uint("0x" + data[10:], 0)
        if self.shares.get(from_, 0) // 10 < assets:
            raise rpc.RpcError("eth_call[...]: {'code': 3, 'message': "
                               "'execution reverted', 'data': '0xe450d38c'}")
        if assets > self.idle:
            raise rpc.RpcError("eth_call[...]: {'code': 3, 'message': "
                               "'execution reverted', 'data': '0x96d80433'}")
        return "0x" + "0" * 64

    def eth_call_batch(self, calls, block="latest", allow_errors=True):
        return ["0x" + abi.encode_uint(self.shares.get("0x" + data[-40:], 0)).hex()
                for _to, data in calls]

    def recent_depositors(self, vault, head, limit=3):
        self.scans += 1
        return self.depositors[:limit]

    def share_recipients(self, vault, lo, hi):
        self.wide_scans += 1
        self.now += self.seconds_per_scan
        return self.windows[self.wide_scans - 1] if self.wide_scans <= len(self.windows) else []

    def simulate(self, assets: int, known: list[str], totals: dict | None = TOTALS) -> dict:
        with mock.patch.object(rpc, "eth_call", self.eth_call), \
                mock.patch.object(rpc, "eth_call_batch", self.eth_call_batch), \
                mock.patch.object(venues, "recent_depositors", self.recent_depositors), \
                mock.patch.object(venues, "share_recipients", self.share_recipients), \
                mock.patch.object(venues, "time", mock.Mock(monotonic=lambda: self.now)):
            return venues.exit_simulation(self.ADDRESS, assets, 100, known, totals)


RICH = "0x" + "1" * 40      # shares worth 3,000 USDG raw
POOR = "0x" + "2" * 40      # shares worth 100 USDG raw
OTHER = "0x" + "3" * 40     # a depositor only the scan finds, 5,000 USDG raw
GONE = "0x" + "4" * 40      # deposited the most, has since redeemed every share
OLD = "0x" + "5" * 40       # deposited before the seven days, 4,000 USDG raw
SHARES = {RICH: 30_000, POOR: 1_000, OTHER: 50_000, GONE: 0, OLD: 40_000}


class TestExitSimulation(unittest.TestCase):
    def test_a_known_holder_whose_withdraw_passes_settles_it_without_a_scan(self):
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[OTHER])
        sim = vault.simulate(500, [RICH])
        self.assertTrue(sim["ok"])
        self.assertEqual(sim["holder"], RICH)
        self.assertEqual(vault.scans, 0)

    def test_a_revert_from_a_holder_with_enough_shares_is_the_vaults_without_a_scan(self):
        """a00036: the vault holds no idle USDG, and the holder whose withdraw
        passed at entry still holds far more than the withdraw. Its revert
        says the vault cannot pay; a scan would find nothing better."""
        vault = FakeVault(idle=0, shares=SHARES, depositors=[OTHER])
        sim = vault.simulate(500, [RICH])
        self.assertFalse(sim["ok"])
        self.assertIn("0x96d80433", sim["errors"][0])
        self.assertIn("the revert is the vault's", sim["note"])
        self.assertEqual(vault.scans, 0)

    def test_a_holder_without_the_shares_cannot_decide_so_the_scan_runs(self):
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[OTHER])
        sim = vault.simulate(500, [POOR])
        self.assertTrue(sim["ok"])
        self.assertEqual(sim["holder"], OTHER)
        self.assertEqual(vault.scans, 1)

    def test_unpriced_shares_prove_nothing_so_the_scan_is_inconclusive(self):
        vault = FakeVault(idle=0, shares=SHARES, depositors=[OTHER], recipients=[OLD])
        sim = vault.simulate(500, [RICH], totals={"total_assets": None, "total_shares": None})
        self.assertIsNone(sim["ok"])
        self.assertEqual(vault.scans, 1)
        self.assertEqual(vault.wide_scans, 0)
        self.assertIn("totals were not read", sim["note"])

    def test_a_depositor_who_has_redeemed_is_skipped(self):
        """E-2026-11-21-a: the largest recent depositor has since redeemed.
        Asked to withdraw, it reverts on its own balance (Spark
        `insufficient-balance`), which says nothing about the vault. The
        depositor that still holds the shares decides."""
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[GONE, POOR, OTHER])
        sim = vault.simulate(500, [])
        self.assertTrue(sim["ok"])
        self.assertEqual(sim["holder"], OTHER)
        self.assertEqual(vault.callers, [OTHER])

    def test_the_scan_looks_past_the_three_largest_depositors(self):
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[GONE, GONE, POOR, OTHER])
        sim = vault.simulate(500, [])
        self.assertTrue(sim["ok"])
        self.assertEqual(sim["holder"], OTHER)

    def test_a_depositor_who_backs_the_withdraw_spares_the_wide_scan(self):
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[GONE, OTHER], recipients=[OLD])
        sim = vault.simulate(500, [])
        self.assertEqual(sim["holder"], OTHER)
        self.assertEqual(vault.wide_scans, 0)

    def test_when_every_recent_depositor_has_redeemed_an_older_holder_decides(self):
        """The 2026-11-28 deep retro ask: the recent depositors hold no
        shares, but an address credited shares before the seven days still
        does, and its withdraw is as good a test of the vault."""
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[GONE, POOR],
                          recipients=[GONE, OLD])
        sim = vault.simulate(500, [])
        self.assertTrue(sim["ok"])
        self.assertEqual(sim["holder"], OLD)
        self.assertEqual(vault.callers, [OLD])

    def test_the_wide_scan_stops_once_enough_holders_back_the_withdraw(self):
        """A vault whose shares change hands often logs too many transfers
        to read whole before the state at `block` expires, so the scan reads
        back a window at a time and stops when it has enough callers."""
        rich = ["0x" + f"{i:040x}" for i in range(1, 5)]
        shares = {**SHARES, **{h: 40_000 for h in rich}}
        vault = FakeVault(idle=10_000, shares=shares, depositors=[GONE],
                          recipients=[GONE, rich[0]], older=[[rich[1], rich[2]], [rich[3]]])
        with mock.patch.object(venues, "VAULT_RATE_LOOKBACK_BLOCKS", 10):
            sim = vault.simulate(500, [])
        self.assertTrue(sim["ok"])
        self.assertEqual(sim["holder"], rich[0])
        self.assertEqual(vault.wide_scans, 2)

    def test_the_wide_scan_reads_back_to_the_first_block(self):
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[GONE])
        with mock.patch.object(venues, "VAULT_RATE_LOOKBACK_BLOCKS", 10):
            sim = vault.simulate(500, [])
        self.assertIsNone(sim["ok"])
        self.assertEqual(vault.wide_scans, 10)

    def test_a_slow_wide_scan_stops_at_its_time_budget(self):
        """Cycles 1756-1759: a vault with too few covering holders and
        credited addresses never reaches either count, so the scan read
        every week back to block 1 and, with the endpoint throttling, no
        settle run finished.
        It starts no new window past EXIT_WIDE_SECONDS and comes back
        inconclusive, saying how far back it read."""
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[GONE],
                          seconds_per_scan=40)
        with mock.patch.object(venues, "VAULT_RATE_LOOKBACK_BLOCKS", 10), \
                mock.patch.object(venues, "EXIT_WIDE_SECONDS", 90):
            sim = vault.simulate(500, [])
        self.assertIsNone(sim["ok"])
        self.assertEqual(vault.wide_scans, 3)
        self.assertEqual(vault.callers, [])
        self.assertIn("read back only to block 71", sim["note"])

    def test_a_scan_stopped_by_time_does_not_claim_no_address_was_credited(self):
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[], seconds_per_scan=100)
        with mock.patch.object(venues, "VAULT_RATE_LOOKBACK_BLOCKS", 10), \
                mock.patch.object(venues, "EXIT_WIDE_SECONDS", 90):
            sim = vault.simulate(500, [])
        self.assertIsNone(sim["ok"])
        self.assertEqual(vault.wide_scans, 1)
        self.assertNotIn("no address was ever credited", sim["note"])
        self.assertIn("read back only to block 91", sim["note"])

    def test_the_wide_scan_prices_at_most_the_recipient_cap(self):
        many = ["0x" + f"{i:040x}" for i in range(1, 20)]
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[], recipients=many,
                          older=[[OLD]])
        with mock.patch.object(venues, "EXIT_WIDE_RECIPIENTS", 5):
            sim = vault.simulate(500, [])
        self.assertIsNone(sim["ok"])
        self.assertEqual(vault.wide_scans, 1)
        self.assertIn("or the 5 other addresses", sim["note"])

    def test_with_no_recent_depositor_an_older_holder_decides(self):
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[], recipients=[OLD])
        sim = vault.simulate(500, [])
        self.assertTrue(sim["ok"])
        self.assertEqual(sim["holder"], OLD)

    def test_a_revert_from_an_older_holder_who_covers_the_withdraw_is_the_vaults(self):
        vault = FakeVault(idle=0, shares=SHARES, depositors=[GONE], recipients=[POOR, OLD])
        sim = vault.simulate(500, [])
        self.assertIs(sim["ok"], False)
        self.assertEqual(vault.callers, [OLD])
        self.assertIn("the revert is the vault's", sim["note"])

    def test_when_no_address_holds_enough_the_simulation_is_inconclusive(self):
        """Nobody left to ask is not the vault refusing: `ok` is None, no
        withdraw is simulated, and the note says why. A recent depositor the
        wide scan finds again is counted once."""
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[GONE, POOR],
                          recipients=[POOR, GONE, "0x" + "6" * 40])
        sim = vault.simulate(500, [])
        self.assertIsNone(sim["ok"])
        self.assertEqual(vault.callers, [])
        self.assertIn("inconclusive", sim["note"])
        self.assertIn("none of the 2 largest recent depositors or the 1 other", sim["note"])

    def test_no_address_ever_credited_is_inconclusive(self):
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[])
        sim = vault.simulate(500, [])
        self.assertIsNone(sim["ok"])
        self.assertEqual(vault.wide_scans, 1)
        self.assertIn("no address was ever credited", sim["note"])

    def test_an_expired_state_error_is_inconclusive_not_the_vault_refusing(self):
        """A long scan can outlast the ten minutes of state the endpoint
        serves. Every simulated withdraw at `block` then fails with
        "historical state ... is not available", which says nothing about
        the vault, so it must not read as a refusal."""
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[GONE], recipients=[OLD],
                          expired=True)
        sim = vault.simulate(500, [])
        self.assertIsNone(sim["ok"])
        self.assertEqual(vault.callers, [OLD])
        self.assertIn("historical state", sim["errors"][0])
        self.assertNotIn("the revert is the vault's", sim["note"])
        self.assertIn("inconclusive", sim["note"])

    def test_an_expired_state_error_from_a_known_holder_ends_without_a_scan(self):
        vault = FakeVault(idle=10_000, shares=SHARES, depositors=[OTHER], expired=True)
        sim = vault.simulate(500, [RICH])
        self.assertIsNone(sim["ok"])
        self.assertEqual(vault.scans, 0)

    def test_a_revert_from_a_depositor_who_covers_the_withdraw_is_still_not_exitable(self):
        """The rule stays as strict: a depositor whose shares cover the
        withdraw and whose withdraw reverts is the vault refusing."""
        vault = FakeVault(idle=0, shares=SHARES, depositors=[GONE, OTHER, POOR])
        sim = vault.simulate(500, [])
        self.assertIs(sim["ok"], False)
        self.assertEqual(vault.callers, [OTHER])
        self.assertIn("0x96d80433", sim["errors"][0])
        self.assertIn("the revert is the vault's", sim["note"])


class TestExitReadCutOff(unittest.TestCase):
    """An exit read stopped by the caller's time limit shows nothing about
    the vault: it is inconclusive, never a pass and never a refusal."""

    TOTALS = FakeVault.TOTALS
    REVERT = {"code": 3, "message": "execution reverted", "data": "0x96d80433"}

    def simulate(self, end: SlowEndpoint, limit: float, known: list[str]) -> tuple[dict, bool]:
        with end.serving(), rpc.time_limit(limit, end.clock) as window:
            sim = venues.exit_simulation(FakeVault.ADDRESS, 500, 60_000_000, known, self.TOTALS)
        return sim, window.cut

    def test_a_holder_search_cut_off_is_inconclusive(self):
        end = SlowEndpoint(25)
        sim, cut = self.simulate(end, 150, [])
        self.assertTrue(cut)
        self.assertIsNone(sim["ok"])
        self.assertIsNone(sim["holder"])
        self.assertIn("inconclusive: the exit read was stopped at its 150 s time limit",
                      sim["note"])
        self.assertEqual(end.now, 150)

    def test_a_revert_before_the_cut_is_not_read_as_the_vault_refusing(self):
        """The first holder reverts and the limit passes before the second is
        asked. The second might have been paid."""
        sim, cut = self.simulate(SlowEndpoint(25, lambda params: self.REVERT), 20, [RICH, OTHER])
        self.assertTrue(cut)
        self.assertIsNone(sim["ok"])
        self.assertNotIn("the revert is the vault's", sim["note"])

    def test_a_read_that_finishes_in_time_decides_as_before(self):
        sim, cut = self.simulate(SlowEndpoint(25), 150, [RICH])
        self.assertFalse(cut)
        self.assertIs(sim["ok"], True)
        self.assertEqual(sim["holder"], RICH)


class TestAddVaultRates(unittest.TestCase):
    ROW = {"address": FakeVault.ADDRESS, "share_decimals": 18}
    EVENTS = {"apy": 0.04, "seconds": 500_000, "samples": 7, "from_block": 5, "to_block": 90}

    def quote(self, events: dict | None) -> dict:
        return venues._quote_vault(self.ROW, {}, {}, 100, 1_000, 0, events)

    def test_a_skipped_rate_read_later_gives_the_quote_a_full_one_carries(self):
        key = FakeVault.ADDRESS.lower()
        for events in ({key: self.EVENTS}, {}):
            late = dict(self.quote({}), rate_error=venues.RATE_SKIPPED)
            with mock.patch.object(venues, "_vault_event_prices", return_value=events) as scan:
                venues.add_vault_rates([late])
            self.assertEqual(late, self.quote(events))
            self.assertEqual(scan.call_args.args[1], 100)

    def test_one_scan_prices_each_vault_as_of_its_own_block(self):
        """Quotes read at different blocks share a scan. An event after a
        quote's block had not happened when the quote was made."""
        early, late = "0x" + "1" * 40, "0x" + "2" * 40

        def log(vault: str, block: int, assets: int) -> dict:
            return {"address": vault, "blockNumber": hex(block),
                    "data": "0x" + f"{assets:064x}" + f"{10**12:064x}"}
        logs = [log(v, b, a) for v in (early, late)
                for b, a in ((10, 10**12), (100_000, 11 * 10**11), (200_000, 12 * 10**11))]
        quotes = [dict(self.quote({}), venue=v, block=b, rate_error=venues.RATE_SKIPPED)
                  for v, b in ((early, 150_000), (late, 250_000))]
        with mock.patch.object(venues.rpc, "scan_logs", return_value=logs) as scan, \
                mock.patch.object(venues.rpc, "batch", side_effect=lambda calls: [
                    {"timestamp": p[0]} for _, p in calls]):
            venues.add_vault_rates(quotes)
        scan.assert_called_once()
        self.assertEqual(scan.call_args.args[1], 250_000)
        self.assertIn("blocks 10..100000", quotes[0]["rate_source"])
        self.assertIn("blocks 10..200000", quotes[1]["rate_source"])

    def test_a_quote_that_already_has_its_rate_is_not_scanned_again(self):
        done = self.quote({FakeVault.ADDRESS.lower(): self.EVENTS})
        with mock.patch.object(venues, "_vault_event_prices") as scan:
            venues.add_vault_rates([done, self.quote({})])
        scan.assert_not_called()


ADAPTIVE = "0x" + "a" * 40     # an IRM that answers rateAtTarget
FIXED = "0x" + "f" * 40        # an IRM without it, which reverts


def morpho_row(market_id: str, irm: str) -> dict:
    return {"address": "0xmorpho", "kind": "morpho_market", "market_id": market_id,
            "collateral_token": "0x" + "c" * 40, "oracle": "0x" + "d" * 40,
            "irm": irm, "lltv": "0.86"}


class FakeMorpho:
    """One Morpho Blue contract and two IRMs. Every market holds 1,000 USDG of
    supply against 900 of borrow. The adaptive IRM's rate at target is the
    curve's floor, 0.1% APR, read on 4663 on 2026-11-30."""

    STATE = [1_000_000_000, 1_000_000_000_000_000, 900_000_000, 900_000_000_000_000,
             1_796_000_000, 0]
    BORROW_RATE = 15_835_006_943
    RATE_AT_TARGET = 31_709_791

    def __init__(self):
        self.batches: list[list[tuple[str, str]]] = []

    def eth_call_batch(self, calls, block="latest", allow_errors=True):
        self.batches.append(list(calls))
        out = []
        for to, data in calls:
            sel = data[:10]
            if sel == abi.SELECTORS["market(bytes32)"]:
                out.append("0x" + b"".join(abi.encode_uint(x) for x in self.STATE).hex())
            elif sel == abi.SELECTORS[venues.BORROW_RATE_VIEW]:
                out.append("0x" + abi.encode_uint(self.BORROW_RATE).hex())
            elif sel == abi.SELECTORS[venues.RATE_AT_TARGET] and to == ADAPTIVE:
                out.append("0x" + abi.encode_int(self.RATE_AT_TARGET).hex())
            else:
                out.append(rpc.RpcError("eth_call[...]: {'code': 3, 'data': '0x'}"))
        return out

    def quote(self, rows: list[dict]) -> list[dict]:
        with mock.patch.object(rpc, "eth_call_batch", self.eth_call_batch):
            return venues._quote_morpho(rows, 100, 1_796_000_100)


class TestMorphoQuote(unittest.TestCase):
    def test_the_rate_at_target_is_recorded_with_the_borrow_rate(self):
        """The forecast replay sees `entry_state` and nothing else the chain
        held, so a rule on the IRM's decay toward its target needs the target
        in the recorded state (2026-11-29 loop check)."""
        q, = FakeMorpho().quote([morpho_row("0x" + "1" * 64, ADAPTIVE)])
        self.assertEqual(q["settle_state"]["rate_at_target_wad"], "31709791")
        self.assertEqual(q["settle_state"]["borrow_rate_wad"], "15835006943")
        self.assertGreater(q["advertised_apy"], 0)

    def test_an_irm_without_a_target_leaves_the_field_out_and_still_quotes(self):
        q, = FakeMorpho().quote([morpho_row("0x" + "2" * 64, FIXED)])
        self.assertNotIn("rate_at_target_wad", q["settle_state"])
        self.assertEqual(q["settle_state"]["borrow_rate_wad"], "15835006943")
        self.assertNotIn("rate_error", q)

    def test_each_target_is_read_from_its_own_market_in_the_rate_batch(self):
        """No extra request: the targets ride in the borrow-rate batch, one
        call per market to that market's IRM, keyed by its id."""
        fake = FakeMorpho()
        ids = ["0x" + "1" * 64, "0x" + "2" * 64]
        quotes = fake.quote([morpho_row(ids[0], ADAPTIVE), morpho_row(ids[1], FIXED)])
        self.assertEqual(len(fake.batches), 2)
        targets = [(to, data) for to, data in fake.batches[1]
                   if data.startswith(abi.SELECTORS[venues.RATE_AT_TARGET])]
        self.assertEqual(targets, [(ADAPTIVE, abi.encode_call(venues.RATE_AT_TARGET, ids[0])),
                                   (FIXED, abi.encode_call(venues.RATE_AT_TARGET, ids[1]))])
        self.assertEqual([("rate_at_target_wad" in q["settle_state"]) for q in quotes],
                         [True, False])


if __name__ == "__main__":
    unittest.main()
