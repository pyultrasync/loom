"""Wiring census (wiring-census-module): AST reachability classifies new
symbols wired|orphan — the evidence engine for the built-but-unwired failure
class (5/6 loom ledger instances; DESIGN §15 / SIMULATION E13-E14 failure
classification). Hermetic: real files in tmp_path, stdlib only, no network.
"""
from __future__ import annotations

import pytest

from loom.wiring_census import (
    WiringCensus,
    WiringCensusError,
    added_lines_by_file,
    wiring_census,
)

pytestmark = pytest.mark.unit


def _write(root, rel, src):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(src, encoding="utf-8")
    return rel


def test_orphan_symbol_classified_orphan(tmp_path):
    """New symbol with no importer — unreachable → orphan."""
    rel = _write(tmp_path, "pkg/new_mod.py", "def do_work():\n    return 1\n")
    _write(tmp_path, "pkg/entry.py", "x = 1\n")
    census = wiring_census([rel], tmp_path, entrypoints=["pkg/entry.py"])
    assert [(v.symbol, v.wired) for v in census.verdicts] == [("do_work", False)]
    assert census.orphans and census.orphans[0].symbol == "do_work"


def test_wired_symbol_with_production_import_site(tmp_path):
    """New symbol + a production import site in the same diff → wired."""
    new = _write(tmp_path, "pkg/new_mod.py", "def do_work():\n    return 1\n")
    _write(tmp_path, "pkg/entry.py", "from pkg.new_mod import do_work\n")
    census = wiring_census([new], tmp_path, entrypoints=["pkg/entry.py"])
    assert [(v.symbol, v.wired) for v in census.verdicts] == [("do_work", True)]
    assert census.orphans == ()


def test_no_new_symbols_returns_empty_census(tmp_path):
    """Empty diff → empty census (still a typed WiringCensus)."""
    census = wiring_census([], tmp_path, entrypoints=["pkg/entry.py"])
    assert census.verdicts == ()
    assert isinstance(census, WiringCensus)


def test_test_files_and_private_symbols_excluded(tmp_path):
    """Test files and underscore-prefixed symbols are never census subjects."""
    priv = _write(tmp_path, "pkg/helpers.py", "def _hidden():\n    return 1\n")
    tst = _write(tmp_path, "tests/test_x.py", "def test_a():\n    assert True\n")
    census = wiring_census([priv, tst], tmp_path, entrypoints=["pkg/entry.py"])
    assert census.verdicts == ()


def test_dunder_all_restricts_public_symbols(tmp_path):
    """A literal __all__ pins the public set."""
    rel = _write(
        tmp_path,
        "pkg/mod.py",
        "__all__ = ['keep']\n\ndef keep():\n    return 1\n\ndef also():\n    return 2\n",
    )
    _write(tmp_path, "pkg/entry.py", "x = 1\n")
    census = wiring_census([rel], tmp_path, entrypoints=["pkg/entry.py"])
    assert [v.symbol for v in census.verdicts] == ["keep"]


def test_unparseable_diff_file_raises_loud(tmp_path):
    """A syntactically broken diff file raises WiringCensusError, never passes."""
    bad = _write(tmp_path, "pkg/broken.py", "def oops(:\n")
    with pytest.raises(WiringCensusError):
        wiring_census([bad], tmp_path, entrypoints=["pkg/entry.py"])


def test_deleted_diff_file_raises_loud(tmp_path):
    """A diff file absent on disk (deleted) raises WiringCensusError."""
    with pytest.raises(WiringCensusError):
        wiring_census(["pkg/gone.py"], tmp_path, entrypoints=["pkg/entry.py"])


# ── diff-added candidates + by-name references (run 75cd5e59, PR #378) ─────

_CLI_BASE = (
    "import click\n\n\n"
    "@click.group()\n"
    "def cli():\n    pass\n\n\n"
    "@cli.command()\n"
    "def daily_summary_cmd():\n    return 1\n"
)
_CLI_HEAD = (
    "import click\n\n"
    "from ai_sema.commands.contract import contract\n\n\n"
    "@click.group()\n"
    "def cli():\n    pass\n\n\n"
    "@cli.command()\n"
    "def daily_summary_cmd():\n    return 1\n\n\n"
    "cli.add_command(contract)\n"
)
_CONTRACT = "def contract():\n    return 2\n"
_DIFF = (
    "diff --git a/ai_sema/cli.py b/ai_sema/cli.py\n"
    "--- a/ai_sema/cli.py\n+++ b/ai_sema/cli.py\n"
    "@@ -1,4 +1,6 @@\n import click\n \n+from ai_sema.commands.contract import contract\n"
    "+\n \n @click.group()\n"
    "@@ -9,3 +11,6 @@\n @cli.command()\n def daily_summary_cmd():\n     return 1\n"
    "+\n+\n+cli.add_command(contract)\n"
    "diff --git a/ai_sema/commands/contract.py b/ai_sema/commands/contract.py\n"
    "new file mode 100644\n--- /dev/null\n+++ b/ai_sema/commands/contract.py\n"
    "@@ -0,0 +1,2 @@\n+def contract():\n+    return 2\n"
)


def test_added_lines_by_file_parses_hunks():
    """Unified-diff hunk headers map ADDED lines to head-side line numbers per file;
    a created file starts at 1; '-' lines never advance the head counter."""
    added = added_lines_by_file(_DIFF)
    assert added == {"ai_sema/cli.py": {3, 4, 14, 15, 16},
                     "ai_sema/commands/contract.py": {1, 2}}


def test_preexisting_symbols_are_not_candidates(tmp_path):
    """run 75cd5e59: a file that gained one import + one registration line must NOT
    be censused on its pre-existing ``cli``/``daily_summary_cmd``. With
    base_sources, only the diff-ADDED symbol is a candidate."""
    cli = _write(tmp_path, "ai_sema/cli.py", _CLI_HEAD)
    new = _write(tmp_path, "ai_sema/commands/contract.py", _CONTRACT)
    census = wiring_census(
        [cli, new], tmp_path, entrypoints=["nope/entry.py"],
        base_sources={cli: _CLI_BASE, new: None},
    )
    assert [(v.module, v.symbol) for v in census.verdicts] == [(new, "contract")]


def test_registration_call_in_diff_wires_new_command(tmp_path):
    """run 75cd5e59: ``cli.add_command(contract)`` (and the import of ``contract``)
    on ADDED production lines wire the new command — zero orphans, even though no
    pinned entrypoint exists in this (foreign) repo."""
    cli = _write(tmp_path, "ai_sema/cli.py", _CLI_HEAD)
    new = _write(tmp_path, "ai_sema/commands/contract.py", _CONTRACT)
    census = wiring_census(
        [cli, new], tmp_path, entrypoints=["nope/entry.py"],
        base_sources={cli: _CLI_BASE, new: None}, diff_text=_DIFF,
    )
    assert [(v.symbol, v.wired) for v in census.verdicts] == [("contract", True)]
    assert census.orphans == ()


def test_decorator_registration_wires_new_command(tmp_path):
    """A NEW function registered by an attribute-style decorator (``@cli.command()``)
    in an existing file is wired by the decorator itself; a plain-name decorator
    (``@staticmethod``-style) is not a registration."""
    base = "import click\n\n\n@click.group()\ndef cli():\n    pass\n"
    head = base + (
        "\n\n@cli.command()\ndef contract():\n    return 2\n"
        "\n\n@functools_cache\ndef plain():\n    return 3\n"
    )
    cli = _write(tmp_path, "pkg/cli.py", head)
    diff = (
        "diff --git a/pkg/cli.py b/pkg/cli.py\n--- a/pkg/cli.py\n+++ b/pkg/cli.py\n"
        "@@ -4,3 +4,13 @@\n @click.group()\n def cli():\n     pass\n"
        "+\n+\n+@cli.command()\n+def contract():\n+    return 2\n"
        "+\n+\n+@functools_cache\n+def plain():\n+    return 3\n"
    )
    census = wiring_census(
        [cli], tmp_path, entrypoints=["nope/entry.py"],
        base_sources={cli: base}, diff_text=diff,
    )
    assert [(v.symbol, v.wired) for v in census.verdicts] == [
        ("contract", True), ("plain", False)]


def test_test_callers_never_wire_production_symbol(tmp_path):
    """PR #378 recurrence: a new ``loom/`` symbol whose only callers are under
    ``tests/`` (four of them there, none in production) is an ORPHAN."""
    new = _write(tmp_path, "loom/util.py", "def helper():\n    return 1\n")
    tst = _write(tmp_path, "tests/test_util.py",
                 "from loom.util import helper\n\n\ndef test_a():\n    assert helper()\n")
    diff = (
        "diff --git a/loom/util.py b/loom/util.py\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/loom/util.py\n@@ -0,0 +1,2 @@\n+def helper():\n+    return 1\n"
        "diff --git a/tests/test_util.py b/tests/test_util.py\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/tests/test_util.py\n@@ -0,0 +1,5 @@\n"
        "+from loom.util import helper\n+\n+\n+def test_a():\n+    assert helper()\n"
    )
    census = wiring_census(
        [new, tst], tmp_path, entrypoints=["loom/server/app.py"],
        base_sources={new: None, tst: None}, diff_text=diff,
    )
    assert [(v.symbol, v.wired) for v in census.verdicts] == [("helper", False)]


def test_self_reference_inside_definition_is_not_wiring(tmp_path):
    """A recursive call inside the new symbol's own body is not a consumer."""
    new = _write(tmp_path, "pkg/rec.py", "def walk(n):\n    return walk(n - 1)\n")
    diff = (
        "diff --git a/pkg/rec.py b/pkg/rec.py\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/pkg/rec.py\n@@ -0,0 +1,2 @@\n"
        "+def walk(n):\n+    return walk(n - 1)\n"
    )
    census = wiring_census([new], tmp_path, entrypoints=["nope/entry.py"],
                           base_sources={new: None}, diff_text=diff)
    assert [(v.symbol, v.wired) for v in census.verdicts] == [("walk", False)]


def test_without_base_sources_whole_file_census_is_unchanged(tmp_path):
    """Legacy mode (no base_sources/diff_text): every public symbol of a changed
    file is a candidate — the pre-existing gate tests keep their meaning."""
    cli = _write(tmp_path, "ai_sema/cli.py", _CLI_HEAD)
    census = wiring_census([cli], tmp_path, entrypoints=["nope/entry.py"])
    assert [v.symbol for v in census.verdicts] == ["cli", "daily_summary_cmd"]
