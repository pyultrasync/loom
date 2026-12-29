"""Lay the evaluation sandbox seed (eval-seed/) into an empty git checkout.

Usage: uv run python -m loom.eval_seed CHECKOUT ROUND_NAME   (round r10 -> project loom-eval-r10)
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

from loom.core.dep_guard import normalize

_SEED_DIR = Path(__file__).resolve().parents[1] / "eval-seed"
_NAME_PLACEHOLDER = "@PROJECT_NAME@"
# Seed file -> path in the checkout. Stored under other names so that no tool working on
# loom itself (ruff, uv, the dependency guard) takes them for loom's own manifests.
_SEED_FILES = {
    "pyproject.toml.tmpl": "pyproject.toml",
    "uv.lock.tmpl": "uv.lock",
    "ci.yml": ".github/workflows/ci.yml",
}


def _render_seed(round_name: str) -> tuple[str, dict[str, str]]:
    """Return the project name and {checkout path: text} of the seed for `round_name`.
    Raises ValueError for a bad round name."""
    project = normalize(f"loom-eval-{round_name}", "pypi")
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", project):
        raise ValueError(f"round name {round_name!r} cannot form a valid project name")
    laid = {
        target: (_SEED_DIR / source).read_text(encoding="utf-8").replace(
            _NAME_PLACEHOLDER, project)
        for source, target in _SEED_FILES.items()
    }
    return project, laid


def lay_seed(checkout: Path, round_name: str) -> str:
    """Write the seed into `checkout` and return its project name. Raises ValueError,
    with nothing written, for a bad round name or a checkout that is not empty."""
    project, laid = _render_seed(round_name)
    if not (checkout / ".git").exists():
        raise ValueError(f"{checkout} is not a git checkout")
    extra = sorted(p.name for p in checkout.iterdir() if p.name != ".git")
    if extra:
        raise ValueError(f"{checkout} is not empty: {', '.join(extra)}")
    for target, text in laid.items():
        path = checkout / target
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return project


def seed_problems(checkout: Path, round_name: str) -> list[str]:
    """Return the sorted seed paths that are missing from `checkout` or differ byte for
    byte from the seed for `round_name`. Empty means the seed is there. Writes nothing."""
    _, laid = _render_seed(round_name)
    return sorted(
        target for target, text in laid.items()
        if not (checkout / target).is_file()
        or (checkout / target).read_bytes() != text.encode("utf-8")
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m loom.eval_seed")
    parser.add_argument("checkout", type=Path, help="path of an empty git checkout")
    parser.add_argument("round_name", help="round name, e.g. r10 (project loom-eval-r10)")
    args = parser.parse_args(argv)
    try:
        project = lay_seed(args.checkout, args.round_name)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"laid seed {project} into {args.checkout}")
    return 0


if __name__ == "__main__":  # pragma: no cover - module execution wrapper
    raise SystemExit(main())
