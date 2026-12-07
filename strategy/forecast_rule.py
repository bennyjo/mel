"""Mel's forecast rule: the gross annual rate, as a fraction, that the agent
forecasts for a lending venue at a given horizon.

Written in cycle 1217 from strategy/playbook.md's forecast rules, the first
cycle after the operator's replay gate (core/replay.py) landed. The contract is
core/replay.py's: one module-level function, forecast(snapshot) -> float|None,
fed only what the row knew at entry. Live forecasts are this number unless the
note names a state change the rule cannot see.

What it encodes (playbook "What the evidence says today"):
- A vault forecast is the trailing 24-hour rate, at every horizon (cycle 525:
  the agent's vault error exceeded the trailing day's outside noise). Without
  one, the trailing week; without that, the advert times the vault haircut.
- An Arcadia tranche is never forecast above its trailing week (a00066).
- On Morpho the agent is level with the advertised rate, and the score's best
  Morpho baseline at 1 and 3 days is the advert. Morpho's advert is read from
  the IRM at entry, so it is the spot rate, not an event-window guess.
- Morpho 0xaa586d26 with utilization already under the 0.90 target: spot
  times 0.93. After a pin the AdaptiveCurveIRM's rate_at_target keeps
  decaying, so spot overstates later blocks (9 rows, all spot-high; the
  x0.90 haircut overshot at 1 d). Keyed on utilization at entry, never on an
  expected unpin (f003428). E-2026-12-07-a.
"""

VAULT_HAIRCUT = 0.85
MORPHO_DECAY_MARKETS = ("0xaa586d26",)
MORPHO_TARGET_UTIL = 0.90
MORPHO_DECAY = 0.93
ARCADIA_TRANCHES = {
    "0xa5e1e1f92a244f192943899eb5810e2bab372ea4",  # Arcadia Senior
}


def _num(x):
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def forecast(snapshot: dict):
    kind = snapshot.get("kind")
    adv = _num(snapshot.get("advertised"))
    t24 = _num(snapshot.get("trailing_24h"))
    t7 = _num(snapshot.get("trailing_7d"))

    if kind == "erc4626_usdg_vault":
        if t24 is not None:
            rate = t24
        elif t7 is not None:
            rate = t7
        elif adv is not None:
            rate = adv * VAULT_HAIRCUT
        else:
            return None
        venue = (snapshot.get("venue") or "").lower()
        if venue in ARCADIA_TRANCHES and t7 is not None:
            horizon = _num(snapshot.get("horizon_min")) or 0
            # A 7 d window always holds one weekly share-price lump, so the
            # trailing day (between-lump drift) understates it (a00082,
            # a00090, a00094): at 7 d use the trailing week itself.
            rate = t7 if horizon >= 10080 else min(rate, t7)
        return max(rate, 0.0)

    if kind == "morpho_market":
        if adv is not None:
            mid = (snapshot.get("market_id") or "").lower()
            if mid.startswith(MORPHO_DECAY_MARKETS):
                st = snapshot.get("entry_state") or {}
                try:
                    util = (float(st["total_borrow_assets"])
                            / float(st["total_supply_assets"]))
                except (KeyError, TypeError, ValueError, ZeroDivisionError):
                    util = None
                if util is not None and util < MORPHO_TARGET_UTIL:
                    return max(adv * MORPHO_DECAY, 0.0)
            return max(adv, 0.0)
        return t24 if t24 is not None else t7

    return None
