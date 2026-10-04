"""The engine contract number rises whenever the parity fixture changes.

``ENGINE_CONTRACT`` is what a native provider declares and ``load_backend``
compares. Its meaning is the set of candle-loop rules both engines follow, and
``python_parity.json`` is where those rules are written down. So the record
beside the fixture lists every contract with the SHA-256 of the fixture that
defined it, and a fixture the last entry does not hash is a rule change still
waiting for its number.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from ohlryn.backtest.backends import ENGINE_CONTRACT

CRATE = Path(__file__).parents[1] / "crates" / "ohlryn-engine"
FIXTURE = CRATE / "tests" / "fixtures" / "python_parity.json"
RECORD = CRATE / "tests" / "fixtures" / "engine_contract.json"


def _rust_contract() -> int:
    source = (CRATE / "src" / "lib.rs").read_text(encoding="utf-8")
    (value,) = re.findall(r"^pub const ENGINE_CONTRACT: u32 = (\d+);$", source, re.M)
    return int(value)


def contract_problems(record: dict[str, Any], fixture: bytes, python: int, rust: int) -> list[str]:
    """Why this fixture, record and pair of constants do not name one contract."""

    contracts = record["contracts"]
    numbers = [entry["contract"] for entry in contracts]
    if numbers != list(range(1, len(contracts) + 1)):
        return [f"recorded contracts must be 1, 2, 3, ... in order, not {numbers}"]
    last = contracts[-1]
    problems = []
    if hashlib.sha256(fixture).hexdigest() != last["python_parity_sha256"]:
        problems.append(
            f"python_parity.json is not the fixture of contract {last['contract']}: the "
            "candle-loop rules changed, so append contract "
            f"{last['contract'] + 1} with the new fixture's SHA-256 to engine_contract.json "
            "and raise ENGINE_CONTRACT in ohlryn/backtest/backends.py and "
            "crates/ohlryn-engine/src/lib.rs"
        )
    for side, value in (("Python", python), ("Rust", rust)):
        if value != last["contract"]:
            problems.append(
                f"{side} ENGINE_CONTRACT is {value}, but the recorded contract is "
                f"{last['contract']}"
            )
    return problems


def _current() -> tuple[dict[str, Any], bytes]:
    return json.loads(RECORD.read_text(encoding="utf-8")), FIXTURE.read_bytes()


def test_both_engines_declare_the_contract_of_the_current_fixture():
    record, fixture = _current()
    assert contract_problems(record, fixture, ENGINE_CONTRACT, _rust_contract()) == []


def test_a_rewritten_fixture_fails_until_the_contract_is_raised():
    record, fixture = _current()
    changed = fixture + b"\n"
    number = ENGINE_CONTRACT

    (problem,) = contract_problems(record, changed, number, number)
    assert f"append contract {number + 1}" in problem

    appended = {
        "contracts": [
            *record["contracts"],
            {"contract": number + 1, "python_parity_sha256": hashlib.sha256(changed).hexdigest()},
        ]
    }
    assert len(contract_problems(appended, changed, number, number + 1)) == 1
    assert len(contract_problems(appended, changed, number + 1, number)) == 1
    assert contract_problems(appended, changed, number + 1, number + 1) == []


def test_a_contract_number_cannot_be_skipped_or_reused():
    record, fixture = _current()
    entry = record["contracts"][-1]
    reused = [*record["contracts"], entry]
    skipped = [{**entry, "contract": entry["contract"] + 1}]
    for contracts in (reused, skipped):
        (problem,) = contract_problems({"contracts": contracts}, fixture, 0, 0)
        assert problem.startswith("recorded contracts must be 1, 2, 3")
