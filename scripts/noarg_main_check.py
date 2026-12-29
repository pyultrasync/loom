"""CI-only no-arg main() check.

Ported from the predecessor's import_smoke.py (_SMOKE_SRC, smoke_check,
_SMOKE_ENV_ALLOW), not imported. Stdlib only: imports nothing from loom or
the predecessor.
"""

from __future__ import annotations

import argparse
import ast
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

TIMEOUT_SEC = 30

# module -> exact last error line of a known no-arg main() failure. Empty: the
# loom.rerun_watchdog entry was dropped when B67 made it refuse unset probe config.
KNOWN_FAILURES: dict[str, str] = {}

_ENV_ALLOW = (
    "PATH",
    "LANG",
    "LC_ALL",
    "TERM",
    "PYTHONDONTWRITEBYTECODE",
    "VIRTUAL_ENV",
    "TMPDIR",
)

_CHILD_SRC = (
    "import importlib, sys, traceback\n"
    "name = sys.argv[1]\n"
    "try:\n"
    "    mod = importlib.import_module(name)\n"
    "    fn = getattr(mod, 'main', None)\n"
    "    if callable(fn):\n"
    "        sys.argv = [name]\n"
    "        try:\n"
    "            fn()\n"
    "        except SystemExit:\n"
    "            pass\n"
    "except BaseException:\n"
    "    traceback.print_exc()\n"
    "    sys.exit(1)\n"
    "sys.exit(0)\n"
)


def _dotted(rel: Path) -> str | None:
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or not all(part.isidentifier() for part in parts):
        return None
    return ".".join(parts)


def _defines_main(source: str) -> bool:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return True  # fail closed: the child import reports it
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "main"
        for node in tree.body
    )


def discover(root: Path, package: str) -> list[str]:
    found: set[str] = set()
    for path in (root / package).rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        name = _dotted(path.relative_to(root))
        if name is not None and _defines_main(path.read_text()):
            found.add(name)
    return sorted(found)


def check_module(
    root: Path,
    module: str,
    *,
    interpreter: str = sys.executable,
    timeout: float = TIMEOUT_SEC,
) -> str | None:
    with tempfile.TemporaryDirectory() as sandbox:
        env = {k: os.environ[k] for k in _ENV_ALLOW if k in os.environ} | {
            "HOME": sandbox,
            "PYTHONPATH": str(root),
        }
        try:
            proc = subprocess.run(
                [interpreter, "-c", _CHILD_SRC, module],
                cwd=sandbox,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return f"timed out after {timeout}s"
    if proc.returncode == 0:
        return None
    lines = [line.strip() for line in (proc.stderr or proc.stdout).splitlines()]
    lines = [line for line in lines if line]
    return lines[-1] if lines else f"exit {proc.returncode}"


def in_ci(environ: Mapping[str, str]) -> bool:
    return environ.get("GITHUB_ACTIONS") == "true"


def main(
    argv: list[str] | None = None,
    *,
    known_failures: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--package", default="loom")
    args = parser.parse_args(argv)
    environ = os.environ if environ is None else environ
    if not in_ci(environ):
        print(
            "noarg-main: refusing whole-tree walk outside GitHub Actions "
            "(GITHUB_ACTIONS != 'true')",
            file=sys.stderr,
        )
        return 2
    known = KNOWN_FAILURES if known_failures is None else known_failures
    checked: set[str] = set()
    failed: set[str] = set()
    fails = k = 0
    for module in discover(args.root, args.package):
        checked.add(module)
        reason = check_module(args.root, module)
        if reason is None:
            print(f"PASS {module}")
        elif module in known and reason == known[module]:
            failed.add(module)
            k += 1
            print(f"KNOWN-FAIL {module}: {reason}")
        else:
            failed.add(module)
            fails += 1
            print(f"FAIL {module}: {reason}")
    stale = 0
    for module, line in known.items():
        if module not in checked or module not in failed:
            stale += 1
            print(f"STALE-KNOWN {module}: expected {line}")
    print(
        f"noarg-main: {len(checked)} module(s) checked, {fails} failure(s), "
        f"{k} known, {stale} stale"
    )
    return 1 if fails or stale else 0


if __name__ == "__main__":
    sys.exit(main())
