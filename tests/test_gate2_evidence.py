"""B1 phase 1 — machine-readable evidence bundle emitted by the gate2 path.

Drives the REAL loom.gate2.checks.run (production choke point; the bundle is
assembled by production code, never hand-built here — TRAPS production-assembly
rule) over real git in a tmpdir, and asserts evidence.json lands in the run
workspace with the pinned schema. Volatile fields (clock, tool versions) are
injected; real git shas are normalized before the golden compare.
SIMULATION: B1 (evidence bundle emitted by the existing gate2 path).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from loom.gate2 import EXIT_BOUNDARY, EXIT_PASS, checks
from loom.gate2.evidence import EVIDENCE_FILENAME

pytestmark = [pytest.mark.unit, pytest.mark.slow]

GOLDEN = Path(__file__).parent / "fixtures" / "evidence_bundle_golden.json"
CLOCK = "2026-01-01T00:00:00Z"
TOOLS = {"git": "git 2.0.0-test", "python": "3.13.0-test"}
FACTS = {
    "run_id": "r-golden",
    "repo": "loom",
    "targeted_tests": {"command": "pytest tests/test_x.py", "passed": 3, "failed": 0},
    "lint": {"command": "ruff check .", "status": "pass"},
}


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args],
                          capture_output=True, text=True, check=True)


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")


def _commit(path, msg):
    _git(path, "add", "-A")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", msg)
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _contract(tmp_path, **fields):
    body = {"allowed_files": [], "forbidden_files": [], "promised_tests": []}
    body.update(fields)
    p = tmp_path / "contract.json"
    p.write_text(json.dumps(body))
    return str(p)


def _clean_edit_repo(tmp_path):
    """a.py one-line modify -> numstat 1/1 -> 2 changed lines (stable count)."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    base = _commit(wt, "base")
    (wt / "a.py").write_text("x = 2\n")
    _commit(wt, "edit")
    return wt, base


def _normalize(bundle):
    b = dict(bundle)
    for k in ("base_sha", "head_sha"):
        assert isinstance(b[k], str) and len(b[k]) == 40, b[k]
        b[k] = "<sha>"
    return b


def test_production_gate_path_emits_bundle_matching_golden(tmp_path):
    """B1: the REAL runner (checks.run) emits evidence.json in the workspace; its
    normalized content equals the checked-in golden fixture (schema drift fails)."""
    wt, base = _clean_edit_repo(tmp_path)
    c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"], forbidden_files=["cfg.py"])
    code, _ = checks.run(str(wt), c, {}, facts=FACTS, clock=lambda: CLOCK, tool_versions=TOOLS)
    assert code == EXIT_PASS
    bundle = json.loads((wt / EVIDENCE_FILENAME).read_text())
    assert _normalize(bundle) == json.loads(GOLDEN.read_text())


def test_bundle_is_stable_pretty_json(tmp_path):
    """B1 criterion 5: evidence.json round-trips through json.dumps(indent=2,
    sort_keys) — self-contained, stable key ordering."""
    wt, base = _clean_edit_repo(tmp_path)
    c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"], forbidden_files=[])
    checks.run(str(wt), c, {}, facts=FACTS, clock=lambda: CLOCK, tool_versions=TOOLS)
    text = (wt / EVIDENCE_FILENAME).read_text()
    assert text == json.dumps(json.loads(text), indent=2, sort_keys=True,
                              ensure_ascii=False) + "\n"


def test_bundle_emitted_on_boundary_fail_with_null_facts(tmp_path):
    """B1: a FAILING gate (boundary) still emits the bundle (pass AND fail); with no
    facts the adjacent-stage fields are null and the verbatim report is captured."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    base = _commit(wt, "base")
    (wt / "cfg.py").write_text("y = 1\n")  # untracked out-of-scope -> boundary
    c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"], forbidden_files=[])
    code, report = checks.run(str(wt), c, {}, clock=lambda: CLOCK, tool_versions=TOOLS)
    assert code == EXIT_BOUNDARY
    bundle = json.loads((wt / EVIDENCE_FILENAME).read_text())
    assert bundle["gate2"]["passed"] is False
    assert bundle["gate2"]["report"] == report.splitlines()
    assert bundle["gate2"]["checks"][0] == {"id": "boundary", "status": "failed"}
    for k in ("run_id", "repo", "targeted_tests", "lint"):
        assert bundle[k] is None
