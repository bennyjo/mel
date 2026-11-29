"""Fuzz the journal checks in core/validate.py with Atheris.

PROTECTED ENGINE FILE. The allocating agent may not edit this file.

`core/validate.py` is the tripwire between a journal file and everything that
trusts it: `loop.sh` runs it before every cycle and turns its failures into a
repair prompt, and CI runs it on every operator push. Its contract is that a
broken row becomes a reported failure. An exception that escapes it instead
stops every later check, so one bad row hides the rest of the report.

Each input becomes a `journal/allocations.jsonl` or a
`journal/forecasts.jsonl` in a temporary directory, built one of two ways:

  - raw bytes, so the line reader meets non-UTF-8, non-JSON, and JSON that is
    not an object;
  - real rows from today's journal with fields replaced, deleted, or added by
    the fuzzer, so the row checks meet every JSON type in every field they
    read.

The invariants: `check_ledger` and `check_forecasts` return instead of
raising, a file with a line that is not a JSON object never passes, and no
check raises on rows exactly as core/ wrote them.

Run it (Linux, Python 3.12 to 3.14, `pip install atheris`):
    python3 core/tests/fuzz_journal.py -max_total_time=60
"""

from __future__ import annotations

import json
import math
import sys
import tempfile
from pathlib import Path

import atheris

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

with atheris.instrument_imports(include=["core"]):
    from core import forecast, ledger, rpc, validate

# What a replaced field becomes. Every JSON type, and the values a writer
# could plausibly get wrong: zero, negatives, non-finite floats, numbers as
# strings, empty containers.
SPECIAL_FLOATS = [0.0, -0.0, -1.0, 1e308, -1e308, math.inf, -math.inf, math.nan]
MAX_DEPTH = 2


def seed_rows(path: Path, key: tuple[str, ...]) -> list[dict]:
    """One real row per distinct value of `key`, so each status and kind's
    checks have a well-formed row to start from."""
    seen: dict[tuple, dict] = {}
    for line in path.read_text().splitlines():
        if line.strip():
            row = json.loads(line)
            seen.setdefault(tuple(row.get(k) for k in key), row)
    return list(seen.values())


LEDGER_SEEDS = seed_rows(ledger.LEDGER_PATH, ("status", "kind"))
FORECAST_SEEDS = seed_rows(forecast.FORECASTS_PATH, ("status", "kind", "forecaster"))
CFG = rpc.protected_config()


def fuzz_value(fdp: atheris.FuzzedDataProvider, depth: int = 0) -> object:
    choice = fdp.ConsumeIntInRange(0, 9 if depth < MAX_DEPTH else 7)
    if choice == 0:
        return None
    if choice == 1:
        return fdp.ConsumeBool()
    if choice == 2:
        return fdp.ConsumeInt(9)
    if choice == 3:
        return fdp.ConsumeFloat()
    if choice == 4:
        return fdp.PickValueInList(SPECIAL_FLOATS)
    if choice == 5:
        return fdp.ConsumeUnicodeNoSurrogates(fdp.ConsumeIntInRange(0, 40))
    if choice == 6:
        # A number written as a string, the shape most fields expect.
        return str(fdp.PickValueInList([fdp.ConsumeInt(8), fdp.ConsumeFloat()]))
    if choice == 7:
        return ""
    if choice == 8:
        return [fuzz_value(fdp, depth + 1) for _ in range(fdp.ConsumeIntInRange(0, 3))]
    return {fdp.ConsumeUnicodeNoSurrogates(8): fuzz_value(fdp, depth + 1)
            for _ in range(fdp.ConsumeIntInRange(0, 3))}


def mutate(fdp: atheris.FuzzedDataProvider, row: dict) -> dict:
    """Replace, delete, or add fields at the top level or one level down."""
    row = json.loads(json.dumps(row))
    for _ in range(fdp.ConsumeIntInRange(1, 6)):
        target = row
        nested = [k for k, v in row.items() if isinstance(v, dict) and v]
        if nested and fdp.ConsumeBool():
            target = row[fdp.PickValueInList(nested)]
        keys = sorted(target)
        action = fdp.ConsumeIntInRange(0, 2)
        if action == 0 and keys:
            del target[fdp.PickValueInList(keys)]
        elif action == 1 and keys:
            target[fdp.PickValueInList(keys)] = fuzz_value(fdp)
        else:
            target[fdp.ConsumeUnicodeNoSurrogates(12)] = fuzz_value(fdp)
    return row


def build_file(fdp: atheris.FuzzedDataProvider, seeds: list[dict]) -> tuple[bytes, bool]:
    """The file's bytes, and whether every row in it is a real row as core/
    wrote it."""
    if fdp.ConsumeBool():
        return fdp.ConsumeBytes(fdp.ConsumeIntInRange(0, 4096)), False
    lines, pristine = [], True
    for _ in range(fdp.ConsumeIntInRange(1, 4)):
        row = fdp.PickValueInList(seeds)
        if fdp.ConsumeBool():
            row, pristine = mutate(fdp, row), False
        lines.append(json.dumps(row, sort_keys=True))
    return ("\n".join(lines) + "\n").encode(), pristine


def has_non_object_line(body: bytes) -> bool:
    try:
        text = body.decode()
    except UnicodeDecodeError:
        return True
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            if not isinstance(json.loads(line), dict):
                return True
        except ValueError:
            return True
    return False


def TestOneInput(data: bytes) -> None:
    fdp = atheris.FuzzedDataProvider(data)
    is_ledger = fdp.ConsumeBool()
    body, pristine = build_file(fdp, LEDGER_SEEDS if is_ledger else FORECAST_SEEDS)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / ("allocations.jsonl" if is_ledger else "forecasts.jsonl")
        path.write_bytes(body)
        rep = validate.Report()
        if is_ledger:
            validate.check_ledger(rep, CFG, path)
        else:
            validate.check_forecasts(rep, path)
    if has_non_object_line(body) and not rep.failures:
        raise AssertionError(f"{path.name} with a line that is not a JSON object "
                             f"passed: {body[:200]!r}")
    # The per-row guard reports rows the checks raise on. A row core/ wrote
    # must never need it: that would be a check that cannot read real data.
    raised = [f for f in rep.failures if "cannot be checked" in f]
    if pristine and raised:
        raise AssertionError(f"a check raised on unmutated journal rows: {raised[0]}")


def main() -> None:
    rpc.forbid_network("the fuzz harness is offline, like core/validate.py")
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
