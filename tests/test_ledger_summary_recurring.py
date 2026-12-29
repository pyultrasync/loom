"""Opt-in recurring failure signatures on `python -m loom.plan ledger-summary
--recurring-signatures`. Hermetic: tmp sqlite, tmp event ledgers, explicit period
bounds (no clock).

SIMULATION E13/E14 (failure disposition — stage + §6.1 class + classifying rule)
read BACK through the production CLI: a signature seen 2+ times in the period is
listed once with its count; no repeat renders an explicit none; absent or
incomplete signature data renders as unavailable, never as none recurred; the
no-flag output is byte-identical to the pre-change summary.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from sqlmodel import Session

from loom.ledger_summary_report import (
    NO_RECURRING_LINE,
    RECURRING_HEADER,
    RECURRING_UNAVAILABLE,
)
from loom.plan import __main__ as plan_main
from loom.storage import QuotaLedger, init_db, make_engine

pytestmark = pytest.mark.unit

_FIX = Path(__file__).parent / "fixtures"
_FLAG = "--recurring-signatures"


def _engine(tmp_path: Path):
    (tmp_path / "db").mkdir()
    engine = make_engine(f"sqlite:///{tmp_path / 'db' / 'q.db'}")
    init_db(engine)
    return engine


def _seed_spend(engine) -> None:
    lines = (_FIX / "ledger_summary_spend.jsonl").read_text(encoding="utf-8").splitlines()
    with Session(engine) as s:
        for line in lines:
            if line.strip():
                s.add(QuotaLedger(**json.loads(line)))
        s.commit()


def _failure(ts: float, failure_class: str, stage: str, rule: str | None,
             run_id: str = "loom-r") -> dict:
    detail = {
        "failure_class": failure_class,
        "stage": stage,
        "classifying_rule": rule,
        "error_tail": "boom",
        "error_truncated": False,
        "provisioning": {},
        "run_id": run_id,
    }
    if rule is None:
        del detail["classifying_rule"]
    return {
        "schema_version": 1,
        "ts": ts,
        "kind": "run_failure",
        "run_id": run_id,
        "plan_slug": None,
        "detail": detail,
    }


def _write_events(tmp_path: Path, rows: list[dict]) -> Path:
    dest = tmp_path / "ledger" / "events.jsonl"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return dest


def _run(engine, path: Path, capsys, *, flag: bool = True) -> str:
    args = ["ledger-summary", "--ledger", str(path), "--since", "1000", "--until", "2000"]
    if flag:
        args.append(_FLAG)
    rc = plan_main.main(args, engine=engine)
    out = capsys.readouterr().out
    assert rc == 0
    return out


def _section(out: str) -> list[str]:
    lines = out.splitlines()
    return lines[lines.index(RECURRING_HEADER) + 1:]


def test_recurring_signatures_listed_once_ordered_by_count(tmp_path, capsys) -> None:
    """E13/E14: each signature seen 2+ times in the period is listed once with its
    count, ordered count desc then signature fields asc; a one-off is not listed."""
    rows = (
        [_failure(1100.0 + i, "work", "vp", "default:unrecognized") for i in range(3)]
        + [_failure(1200.0 + i, "environment", "wave_ship",
                    "provisioning-stage:environment") for i in range(2)]
        + [_failure(1300.0 + i, "resource", "vp", "substrate-limit-marker")
           for i in range(2)]
        + [_failure(1400.0, "work", "ship", "rule-x")]
    )
    out = _run(_engine(tmp_path), _write_events(tmp_path, rows), capsys)
    section = _section(out)
    expected = [
        "  3x class=work stage=vp rule=default:unrecognized",
        "  2x class=environment stage=wave_ship rule=provisioning-stage:environment",
        "  2x class=resource stage=vp rule=substrate-limit-marker",
    ]
    assert section == expected
    assert "rule-x" not in "\n".join(section)
    for line in expected:
        assert out.splitlines().count(line) == 1


def test_no_repeat_renders_explicit_none(tmp_path, capsys) -> None:
    """E13/E14 degenerate: one-offs only, or an existing empty ledger, render the
    explicit none-recurred line, never a blank section."""
    engine = _engine(tmp_path)
    rows = [_failure(1100.0, "work", "vp", "rule-a"), _failure(1200.0, "work", "vp", "rule-b")]
    out = _run(engine, _write_events(tmp_path, rows), capsys)
    assert _section(out) == [NO_RECURRING_LINE]

    empty = _write_events(tmp_path, [])
    assert empty.read_bytes() == b""
    out = _run(engine, empty, capsys)
    assert "failures: 0" in out
    assert _section(out) == [NO_RECURRING_LINE]


def test_absent_ledger_renders_unavailable_not_none(tmp_path, capsys) -> None:
    """E13/E14 degenerate: an absent event ledger renders as unavailable, never as
    none recurred."""
    missing = tmp_path / "absent" / "events.jsonl"
    out = _run(_engine(tmp_path), missing, capsys)
    assert _section(out) == [RECURRING_UNAVAILABLE + "event ledger absent"]
    assert NO_RECURRING_LINE not in out


def test_missing_signature_field_renders_unavailable(tmp_path, capsys) -> None:
    """E13/E14 degenerate: an in-window run_failure lacking classifying_rule renders
    the named missing field as unavailable, never as none recurred."""
    rows = [_failure(1100.0, "work", "vp", None)]
    out = _run(_engine(tmp_path), _write_events(tmp_path, rows), capsys)
    assert "  signature data unavailable: run_failure record missing classifying_rule" in (
        out.splitlines()
    )
    assert NO_RECURRING_LINE not in out


def test_period_boundary_excludes_outside_repeats(tmp_path, capsys) -> None:
    """E13/E14: the window is half-open [since, until); repeats outside it do not
    count toward recurrence, repeats on the inclusive start edge do."""
    engine = _engine(tmp_path)
    sig = ("work", "vp", "default:unrecognized")
    rows = [_failure(999.0, *sig), _failure(999.0, *sig),
            _failure(2000.0, *sig), _failure(2000.0, *sig),
            _failure(1500.0, *sig)]
    out = _run(engine, _write_events(tmp_path, rows), capsys)
    assert _section(out) == [NO_RECURRING_LINE]

    inside = tmp_path / "inside"
    inside.mkdir()
    path = _write_events(inside, [_failure(1000.0, *sig), _failure(1999.0, *sig)])
    out = _run(engine, path, capsys)
    assert _section(out) == ["  2x class=work stage=vp rule=default:unrecognized"]


def test_no_flag_output_byte_identical_golden(tmp_path, capsys) -> None:
    """E13/E14 + E10 regression lock: without the flag the summary is byte-identical
    to the pre-change rendering; with it the section is appended after it."""
    engine = _engine(tmp_path)
    _seed_spend(engine)
    path = tmp_path / "ledger" / "events.jsonl"
    path.parent.mkdir(parents=True)
    shutil.copyfile(_FIX / "ledger_summary_events.jsonl", path)
    golden = "\n".join([
        "ledger summary [1970-01-01T00:16:40+00:00, 1970-01-01T00:33:20+00:00)",
        f"event ledger: {path}",
        "failures: 3",
        "failures by stage:",
        "  vp: 2",
        "  wave_ship: 1",
        "failures by class:",
        "  environment: 1",
        "  work: 2",
        "token spend: input=300 output=2700 total=3000",
    ])
    assert _run(engine, path, capsys, flag=False) == golden + "\n"

    out = _run(engine, path, capsys)
    assert out.startswith(golden + "\n" + RECURRING_HEADER)
    assert "  2x class=work stage=vp rule=default:unrecognized" in out.splitlines()


def test_flag_read_is_read_only(tmp_path, capsys) -> None:
    """E13/E14: a flagged read appends nothing to the event ledger nor creates
    siblings beside it."""
    rows = [_failure(1100.0, "work", "vp", "default:unrecognized") for _ in range(2)]
    path = _write_events(tmp_path, rows)
    before_bytes = path.read_bytes()
    before_listing = sorted(os.listdir(path.parent))
    _run(_engine(tmp_path), path, capsys)
    assert path.read_bytes() == before_bytes
    assert sorted(os.listdir(path.parent)) == before_listing
