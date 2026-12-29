"""scripts/noarg_main_check.py — CI-only no-arg main() check.

Cites SIMULATION S1-7 (start-up check family; CI-side twin of the B28 import
smoke). Only tmp_path fixture modules are exercised: every call passes a
tmp_path root, so the real tree's main() is never called. Children are real
stdlib-only python subprocesses; subprocess is never monkeypatched.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "noarg_main_check.py"
_spec = importlib.util.spec_from_file_location("noarg_main_check", _SCRIPT)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

_CI = {"GITHUB_ACTIONS": "true"}

_NEEDS_ARG = "def main(arg):\n    return 0\n"
_ARGP = (
    "import argparse\n"
    "def main():\n"
    "    parser = argparse.ArgumentParser()\n"
    "    parser.add_argument('target')\n"
    "    parser.parse_args()\n"
)


def _pkg(tmp_path: Path, files: dict[str, str]) -> Path:
    pkg = tmp_path / "fixpkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("")
    for name, source in files.items():
        (pkg / name).write_text(source)
    return pkg


def _args(root: Path) -> list[str]:
    return ["--root", str(root), "--package", "fixpkg"]


def test_missing_positional_main_fails(tmp_path):
    """S1-7: a main() that cannot be called with no args fails, naming the TypeError."""
    _pkg(tmp_path, {"needs_arg.py": _NEEDS_ARG})
    reason = M.check_module(tmp_path, "fixpkg.needs_arg")
    assert reason is not None and reason.startswith("TypeError")


def test_argparse_required_arg_systemexit_passes(tmp_path):
    """S1-7: argparse's SystemExit on a missing required arg counts as a pass."""
    _pkg(tmp_path, {"argp.py": _ARGP})
    assert M.check_module(tmp_path, "fixpkg.argp") is None


def test_child_argv_isolated(tmp_path):
    """S1-7: the child runs main() with sys.argv == [module name] only."""
    _pkg(
        tmp_path,
        {
            "argv_probe.py": (
                "import sys\ndef main():\n    assert sys.argv == ['fixpkg.argv_probe']\n"
            )
        },
    )
    assert M.check_module(tmp_path, "fixpkg.argv_probe") is None


def test_timeout_is_failure(tmp_path):
    """S1-7: a main() that outlives the timeout is a failure, not a hang."""
    _pkg(tmp_path, {"slow.py": "import time\ndef main():\n    time.sleep(5)\n"})
    reason = M.check_module(tmp_path, "fixpkg.slow", timeout=0.5)
    assert reason is not None and reason.startswith("timed out")


def test_discover_selects_top_level_main_only(tmp_path):
    """S1-7: selection is AST-only — top-level def main, identifier paths only."""
    _pkg(
        tmp_path,
        {
            "has_main.py": "def main():\n    return 0\n",
            "no_main.py": "def helper():\n    return 0\n",
            "nested.py": "class C:\n    def main(self):\n        return 0\n",
            "my-mod.py": "def main():\n    return 0\n",
        },
    )
    assert M.discover(tmp_path, "fixpkg") == ["fixpkg.has_main"]


def test_refuses_outside_ci_without_importing(tmp_path, monkeypatch, capsys):
    """S1-7: without GITHUB_ACTIONS=true (CI=true is not enough) nothing is imported."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("CI", "true")
    sentinel = tmp_path / "sentinel"
    _pkg(
        tmp_path,
        {
            "touchy.py": (
                "from pathlib import Path\n"
                f"Path({str(sentinel)!r}).write_text('import')\n"
                "def main():\n"
                f"    Path({str(sentinel)!r}).write_text('main')\n"
            )
        },
    )
    rc = M.main(_args(tmp_path))
    assert rc == 2
    assert "refusing" in capsys.readouterr().err
    assert not sentinel.exists()


def test_ci_mode_names_failures_and_exits_nonzero(tmp_path, capsys):
    """S1-7: CI mode prints one named line per module and exits 1 on a failure."""
    _pkg(tmp_path, {"needs_arg.py": _NEEDS_ARG, "argp.py": _ARGP})
    rc = M.main(_args(tmp_path), known_failures={}, environ=_CI)
    out = capsys.readouterr().out
    assert "FAIL fixpkg.needs_arg: TypeError" in out
    assert "PASS fixpkg.argp" in out
    assert rc == 1


def test_known_failure_exact_line_passes_and_stale_is_red(tmp_path, capsys):
    """S1-7: an exact known line is KNOWN-FAIL (green); an unused entry is STALE (red)."""
    known_root = tmp_path / "known"
    _pkg(known_root, {"needs_arg.py": _NEEDS_ARG})
    line = M.check_module(known_root, "fixpkg.needs_arg")
    assert line is not None
    rc = M.main(_args(known_root), known_failures={"fixpkg.needs_arg": line}, environ=_CI)
    assert rc == 0
    assert "KNOWN-FAIL fixpkg.needs_arg" in capsys.readouterr().out

    stale_root = tmp_path / "stale"
    _pkg(stale_root, {"argp.py": _ARGP})
    rc = M.main(_args(stale_root), known_failures={"fixpkg.argp": "x"}, environ=_CI)
    assert rc == 1
    assert "STALE-KNOWN fixpkg.argp" in capsys.readouterr().out


def test_shipped_known_failures_shape():
    """S1-7: shipped known failures name loom modules with a non-empty line (static)."""
    for module, line in M.KNOWN_FAILURES.items():
        assert module.startswith("loom.")
        assert line
