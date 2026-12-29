"""B22 Layer 2 — loom.gate2 independent second gate (docs/SECOND-GATE-SPEC.md §2).

Hermetic: real git in tmpdirs (test doctrine), os.environ injected as a plain
dict, and the CLI exercised end-to-end via a subprocess so the typed exit codes
are observable exactly as _wave_ship will see them. An import-walk guard pins the
zero-shared-code independence: no module under loom.gate2 may import loom.core or
loom.config.
SIMULATION: B22 (independent second gate; §2 Layer 2 / §3 zero-shared-code guard).
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import loom.gate2
from loom.gate2 import (
    EXIT_BOUNDARY,
    EXIT_PASS,
    EXIT_PROMISED_TEST_MISSING,
    EXIT_RUNAWAY,
    checks,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(path: Path, *args: str):
    return subprocess.run(["git", "-C", str(path), *args],
                          capture_output=True, text=True, check=True)


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")


def _commit(path: Path, message: str) -> str:
    _git(path, "add", "-A")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", message)
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _contract(tmp_path: Path, **fields) -> str:
    body = {"allowed_files": [], "forbidden_files": [], "promised_tests": []}
    body.update(fields)
    path = tmp_path / "contract.json"
    path.write_text(json.dumps(body))
    return str(path)


def _run_cli(workspace: Path, contract_path: str, env=None):
    e = dict(os.environ)
    if env:
        e.update(env)
    return subprocess.run(
        [sys.executable, "-m", "loom.gate2", str(workspace), str(contract_path)],
        capture_output=True, text=True, cwd=str(REPO_ROOT), env=e, check=False)


# -- exit codes over real git --


@pytest.mark.slow
def test_clean_diff_passes(tmp_path):
    """B22: a diff touching only an allowed file passes (exit 0)."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    base = _commit(wt, "base")
    (wt / "a.py").write_text("x = 2\n")
    _commit(wt, "edit")
    c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"], forbidden_files=["cfg.py"])
    code, report = checks.run(str(wt), c, {})
    assert code == EXIT_PASS
    assert "pass" in report


@pytest.mark.slow
def test_forbidden_edit_is_boundary(tmp_path):
    """B22: a changed forbidden file is a boundary violation (exit 3)."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    (wt / "cfg.py").write_text("y = 1\n")
    base = _commit(wt, "base")
    (wt / "cfg.py").write_text("y = 2\n")
    _commit(wt, "touch forbidden")
    c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"], forbidden_files=["cfg.py"])
    code, report = checks.run(str(wt), c, {})
    assert code == EXIT_BOUNDARY
    assert "cfg.py" in report and "forbidden" in report


@pytest.mark.slow
def test_out_of_scope_untracked_is_boundary(tmp_path):
    """B22 (F-B28-1): an untracked file outside allowed_files blocks at the ship
    boundary (exit 3) — unlike Layer 1, out-of-scope is not a mere warn here."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    base = _commit(wt, "base")
    (wt / "stray.py").write_text("z = 1\n")  # untracked, never in allowed
    c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"], forbidden_files=[])
    code, report = checks.run(str(wt), c, {})
    assert code == EXIT_BOUNDARY
    assert "stray.py" in report and "out-of-scope" in report


@pytest.mark.slow
def test_missing_promised_test_is_exit_4(tmp_path):
    """B22: an absent promised-test path is exit 4, distinct from a boundary block."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    base = _commit(wt, "base")
    (wt / "a.py").write_text("x = 2\n")
    _commit(wt, "edit")
    c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"], forbidden_files=[],
                  promised_tests=["tests/test_absent.py"])
    code, report = checks.run(str(wt), c, {})
    assert code == EXIT_PROMISED_TEST_MISSING
    assert "test_absent.py" in report


@pytest.mark.slow
def test_empty_promised_test_is_exit_4(tmp_path):
    """B22: a committed-but-empty promised test is exit 4 (present is not enough)."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    (wt / "tests").mkdir()
    (wt / "tests" / "test_e.py").write_text("")  # empty, committed in base
    base = _commit(wt, "base")
    (wt / "a.py").write_text("x = 2\n")
    _commit(wt, "edit")
    c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"], forbidden_files=[],
                  promised_tests=["tests/test_e.py"])
    code, _ = checks.run(str(wt), c, {})
    assert code == EXIT_PROMISED_TEST_MISSING


@pytest.mark.slow
def test_promised_file_and_test_name_is_judged_by_file_part(tmp_path):
    """B22: a `path::test` promised name is judged by its file part."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    (wt / "tests").mkdir()
    (wt / "tests" / "test_present.py").write_text("def test_ok():\n    assert True\n")
    (wt / "tests" / "test_e.py").write_text("")
    base = _commit(wt, "base")
    (wt / "a.py").write_text("x = 2\n")
    _commit(wt, "edit")

    for name, expected in [
        ("tests/test_present.py::test_ok", EXIT_PASS),
        ("tests/test_present.py::TestX::test_y[a::b]", EXIT_PASS),
        ("tests/test_absent.py::test_ok", EXIT_PROMISED_TEST_MISSING),
        ("tests/test_e.py::test_ok", EXIT_PROMISED_TEST_MISSING),
    ]:
        c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"],
                      forbidden_files=[], promised_tests=[name])
        code, report = checks.run(str(wt), c, {}, emit_evidence=False)
        assert code == expected, name
        if expected == EXIT_PROMISED_TEST_MISSING:
            assert name in report


@pytest.mark.slow
def test_runaway_over_ceiling_is_exit_5(tmp_path):
    """B22: numstat total over GATE2_CEILING_LINES is a runaway block (exit 5)."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 0\n")
    base = _commit(wt, "base")
    (wt / "a.py").write_text("\n".join(f"x = {i}" for i in range(20)) + "\n")
    _commit(wt, "big")
    c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"], forbidden_files=[])
    code, report = checks.run(str(wt), c, {"GATE2_CEILING_LINES": "5"})
    assert code == EXIT_RUNAWAY
    assert "RUNAWAY" in report


@pytest.mark.slow
def test_warn_band_is_non_blocking(tmp_path):
    """B22: a total above GATE2_WARN_LINES but below the ceiling still passes (exit
    0) with a warn note — size alone is not drift."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 0\n")
    base = _commit(wt, "base")
    (wt / "a.py").write_text("\n".join(f"x = {i}" for i in range(20)) + "\n")
    _commit(wt, "big")
    c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"], forbidden_files=[])
    code, report = checks.run(str(wt), c,
                              {"GATE2_WARN_LINES": "5", "GATE2_CEILING_LINES": "1000"})
    assert code == EXIT_PASS
    assert "warn" in report


# -- fail-closed paths all exit 3, never 0 --


def test_unreadable_contract_fails_closed(tmp_path):
    """B22 fail-closed: a missing contract path exits 3, never 0."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    code, report = checks.run(str(wt), str(tmp_path / "nope.json"), {})
    assert code == EXIT_BOUNDARY
    assert "FAIL-CLOSED" in report


def test_invalid_json_fails_closed(tmp_path):
    """B22 fail-closed: an unparseable contract exits 3."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    bad = tmp_path / "bad.json"
    bad.write_text("{ not json")
    code, _ = checks.run(str(wt), str(bad), {})
    assert code == EXIT_BOUNDARY


def test_missing_base_sha_fails_closed(tmp_path):
    """B22 fail-closed: a contract missing a required key exits 3."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    c = tmp_path / "c.json"
    c.write_text(json.dumps({"allowed_files": [], "forbidden_files": []}))
    code, report = checks.run(str(wt), str(c), {})
    assert code == EXIT_BOUNDARY
    assert "base_sha" in report


@pytest.mark.slow
def test_git_error_fails_closed(tmp_path):
    """B22 fail-closed: a git failure (unknown base sha) exits 3, never 0."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    _commit(wt, "base")
    c = _contract(tmp_path, base_sha="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
                  allowed_files=["a.py"], forbidden_files=[])
    code, report = checks.run(str(wt), c, {})
    assert code == EXIT_BOUNDARY
    assert "FAIL-CLOSED" in report


# -- CLI: typed exit codes observable from a subprocess --


@pytest.mark.slow
def test_cli_exit_codes_observable(tmp_path):
    """B22: `python -m loom.gate2 <ws> <contract>` returns the typed exit code as
    the process status — 0 on a clean diff, 3 once an out-of-scope file appears."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    base = _commit(wt, "base")
    (wt / "a.py").write_text("x = 2\n")
    _commit(wt, "edit")
    c = _contract(tmp_path, base_sha=base, allowed_files=["a.py"], forbidden_files=["cfg.py"])
    ok = _run_cli(wt, c)
    assert ok.returncode == EXIT_PASS, ok.stderr
    (wt / "cfg.py").write_text("y = 1\n")  # untracked forbidden file appears
    bad = _run_cli(wt, c)
    assert bad.returncode == EXIT_BOUNDARY


def test_cli_bad_arg_count_fails_closed(tmp_path):
    """B22: a malformed invocation (wrong arg count) exits 3, never 0."""
    r = subprocess.run([sys.executable, "-m", "loom.gate2", "only-one-arg"],
                       capture_output=True, text=True, cwd=str(REPO_ROOT), check=False)
    assert r.returncode == EXIT_BOUNDARY


# -- §3 zero-shared-code guard --


def test_no_gate2_module_imports_loom_core_or_config():
    """B22 §3: walk every module under loom.gate2 and assert none imports loom.core
    or loom.config. Fails loud on a degenerate/sparse package so a future-added
    importer cannot slip through unwalked."""
    pkg_dir = Path(loom.gate2.__file__).parent
    files = sorted(pkg_dir.rglob("*.py"))
    assert len(files) >= 2, f"gate2 package unexpectedly sparse: {files}"
    banned = ("loom.core", "loom.config")
    offenders = []
    for f in files:
        tree = ast.parse(f.read_text())
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            elif isinstance(node, ast.Import):
                names.extend(a.name for a in node.names)
            for name in names:
                if any(name == b or name.startswith(b + ".") for b in banned):
                    offenders.append((f.name, name))
    assert not offenders, f"loom.gate2 must import nothing from loom.core/config: {offenders}"
