"""Owner-facing ledger summary read (`python -m loom.plan ledger-summary`). Hermetic:
tmp sqlite, copied committed fixture ledgers, explicit period bounds (no clock).

SIMULATION E13/E14 (failure disposition — stage + §6.1 class) read BACK through the
production CLI, plus E10 (quota_ledger token spend) totalled over the same window;
the empty period renders explicitly and the read writes nothing.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from sqlmodel import Session

from loom.ledger_summary_report import EMPTY_PERIOD_LINE, NO_ROWS
from loom.plan import __main__ as plan_main
from loom.storage import QuotaLedger, init_db, make_engine

pytestmark = pytest.mark.unit

_FIX = Path(__file__).parent / "fixtures"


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


def _copy_events(tmp_path: Path) -> Path:
    dest = tmp_path / "ledger" / "events.jsonl"
    dest.parent.mkdir(parents=True)
    shutil.copyfile(_FIX / "ledger_summary_events.jsonl", dest)
    return dest


def _args(path: Path) -> list[str]:
    return ["ledger-summary", "--ledger", str(path), "--since", "1000", "--until", "2000"]


def test_cli_ledger_summary_renders_stage_class_and_spend(tmp_path, capsys) -> None:
    """E13/E14 + E10: in-window run_failure rows grouped by stage and class; the
    out-of-window preflight failure and non-run_failure kinds are excluded."""
    engine = _engine(tmp_path)
    _seed_spend(engine)
    path = _copy_events(tmp_path)
    rc = plan_main.main(_args(path), engine=engine)
    out = capsys.readouterr().out
    assert rc == 0
    lines = out.splitlines()
    for expected in ("failures: 3", "  vp: 2", "  wave_ship: 1", "  environment: 1",
                     "  work: 2", "token spend: input=300 output=2700 total=3000"):
        assert expected in lines
    assert "preflight" not in out
    assert EMPTY_PERIOD_LINE not in out


def test_cli_ledger_summary_empty_period_is_explicit(tmp_path, capsys) -> None:
    """E13/E14 + E10 degenerate: absent ledger and empty db render explicitly,
    never blank."""
    engine = _engine(tmp_path)
    missing = tmp_path / "absent" / "events.jsonl"
    rc = plan_main.main(
        ["ledger-summary", "--ledger", str(missing), "--since", "0", "--until", "1"],
        engine=engine,
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "(absent: no events read)" in out
    assert "failures: 0" in out
    assert out.count(NO_ROWS) == 2
    assert "token spend: input=0 output=0 total=0" in out
    assert EMPTY_PERIOD_LINE in out


def test_cli_ledger_summary_is_read_only(tmp_path, capsys) -> None:
    """E13/E14: the read appends nothing to the event ledger nor creates siblings
    (e.g. findings.jsonl) beside it."""
    engine = _engine(tmp_path)
    _seed_spend(engine)
    path = _copy_events(tmp_path)
    ledger_dir = path.parent
    before_bytes = path.read_bytes()
    before_listing = sorted(os.listdir(ledger_dir))
    rc = plan_main.main(_args(path), engine=engine)
    capsys.readouterr()
    assert rc == 0
    assert path.read_bytes() == before_bytes
    assert sorted(os.listdir(ledger_dir)) == before_listing
