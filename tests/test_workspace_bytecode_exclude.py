"""Provisioned workspaces hide Python bytecode from the untracked census.
Matrix: S1-6/13 (isolation dispatch, both modes), B22 (gate2 boundary).

Exact patterns only: an untracked out-of-scope source file or .env stays
visible to gate2 and is refused."""

import json
from pathlib import Path

import pytest

from loom.gate2 import EXIT_BOUNDARY, EXIT_PASS, checks
from loom.workspace.git import run_git
from loom.workspace.isolation import BYTECODE_EXCLUDE_LINES, exclude_bytecode, provision

pytestmark = [pytest.mark.unit, pytest.mark.slow]

MODES = ["worktree", "clone"]


def _ws(origin, home, mode, slug):
    return provision(str(origin), home=home, user_id="u1", run_id="r1",
                     slug=slug, isolation=mode)


def _gate(tmp_path: Path, ws):
    base = run_git(["-C", str(ws.path), "rev-parse", "HEAD"]).stdout.strip()
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({
        "base_sha": base, "allowed_files": ["README.md"],
        "forbidden_files": [], "promised_tests": [],
    }))
    return checks.run(str(ws.path), str(contract), {}, emit_evidence=False)


def _in_scope_change(ws) -> None:
    (ws.path / "README.md").write_text("edited\n")


def _bytecode(ws) -> None:
    for rel in ("__pycache__/mod.cpython-313.pyc",
                "pkg/__pycache__/x.cpython-313.pyc",
                "legacy.pyo"):
        p = ws.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x00")


@pytest.mark.parametrize("mode", MODES)
def test_bytecode_hidden_boundary_passes(origin, home, tmp_path, mode):
    """S1-6/13 + B22: untracked bytecode is invisible, so an in-scope change passes."""
    ws = _ws(origin, home, mode, "s")
    _in_scope_change(ws)
    _bytecode(ws)
    code, report = _gate(tmp_path, ws)
    assert code == EXIT_PASS, report
    status = run_git(["-C", str(ws.path), "status", "--porcelain",
                      "--untracked-files=all"]).stdout
    for line in status.splitlines():
        assert "__pycache__" not in line
        assert ".pyc" not in line
        assert ".pyo" not in line


@pytest.mark.parametrize("mode", MODES)
def test_untracked_out_of_scope_source_still_refused(origin, home, tmp_path, mode):
    """S1-6/13 + B22: an untracked out-of-scope .py file is still a boundary violation."""
    ws = _ws(origin, home, mode, "s")
    _in_scope_change(ws)
    _bytecode(ws)
    (ws.path / "stray.py").write_text("x = 1\n")
    code, report = _gate(tmp_path, ws)
    assert code == EXIT_BOUNDARY
    assert "stray.py" in report
    assert "out-of-scope" in report


@pytest.mark.parametrize("mode", MODES)
def test_untracked_env_still_refused(origin, home, tmp_path, mode):
    """S1-6/13 + B22: an untracked .env is never hidden by the bytecode patterns."""
    ws = _ws(origin, home, mode, "s")
    _in_scope_change(ws)
    _bytecode(ws)
    (ws.path / ".env").write_text("SECRET=1\n")
    code, report = _gate(tmp_path, ws)
    assert code == EXIT_BOUNDARY
    assert ".env" in report


@pytest.mark.parametrize("mode", MODES)
def test_bytecode_invisible_to_staging(origin, home, mode):
    """S1-6/13 + B22: `git add -A` stages the in-scope change and no bytecode."""
    ws = _ws(origin, home, mode, "s")
    _in_scope_change(ws)
    _bytecode(ws)
    run_git(["-C", str(ws.path), "add", "-A"])
    staged = run_git(["-C", str(ws.path), "diff", "--cached", "--name-only"]).stdout
    assert staged.split() == ["README.md"]


@pytest.mark.parametrize("mode", MODES)
def test_exclude_lines_written_once(origin, home, mode):
    """S1-6/13 + B22: repeated provisions/calls never duplicate exclude lines."""
    ws_a = _ws(origin, home, mode, "a")
    _ws(origin, home, mode, "b")
    exclude_bytecode(ws_a.path)
    resolved = Path(run_git(["-C", str(ws_a.path), "rev-parse", "--path-format=absolute",
                             "--git-path", "info/exclude"]).stdout.strip())
    lines = resolved.read_text().splitlines()
    for line in BYTECODE_EXCLUDE_LINES:
        assert lines.count(line) == 1
    assert ".env" not in lines
