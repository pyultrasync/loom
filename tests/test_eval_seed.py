"""Evaluation sandbox seed command (loom.eval_seed). SIM: test-infra."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from loom.eval_seed import main

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_SEED = _ROOT / "eval-seed"


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    path = tmp_path / "sandbox"
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def _files(checkout: Path) -> dict[str, str]:
    return {
        p.relative_to(checkout).as_posix(): p.read_text(encoding="utf-8")
        for p in checkout.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(checkout).parts
    }


def test_lays_seed_with_round_project_name(checkout: Path) -> None:
    """SIM test-infra: workflow laid; one normalized round name in project and lock file."""
    assert main([str(checkout), "X_99"]) == 0
    files = _files(checkout)
    assert set(files) == {"pyproject.toml", "uv.lock", ".github/workflows/ci.yml"}
    assert files[".github/workflows/ci.yml"] == (_SEED / "ci.yml").read_text(encoding="utf-8")
    project = tomllib.loads(files["pyproject.toml"])
    assert project["project"]["name"] == "loom-eval-x-99"
    assert project["tool"]["pytest"]["ini_options"] == {"pythonpath": ["."]}
    packages = tomllib.loads(files["uv.lock"])["package"]
    own = [p["name"] for p in packages if p["source"] == {"virtual": "."}]
    assert own == ["loom-eval-x-99"]
    assert {"pytest", "ruff"} <= {p["name"] for p in packages}
    for text in files.values():
        assert "loom-eval-" not in text.replace("loom-eval-x-99", "")
        assert "@PROJECT_NAME@" not in text


def test_refuses_checkout_with_files(checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """SIM test-infra: a checkout holding a file is refused by name and left unchanged."""
    (checkout / "README.md").write_text("mine\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main([str(checkout), "r99"])
    assert exc.value.code == 2
    assert "is not empty: README.md" in capsys.readouterr().err
    assert _files(checkout) == {"README.md": "mine\n"}


def test_refuses_path_that_is_not_a_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """SIM test-infra: a mistyped path is refused and not created."""
    with pytest.raises(SystemExit) as exc:
        main([str(tmp_path / "typo"), "r99"])
    assert exc.value.code == 2
    assert "is not a git checkout" in capsys.readouterr().err
    assert not (tmp_path / "typo").exists()


@pytest.mark.parametrize("name", ["", "r 9", "r9-", "r/9", "é"])
def test_refuses_bad_round_name(
    checkout: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """SIM test-infra: a name that cannot form a project name is refused before any write."""
    with pytest.raises(SystemExit) as exc:
        main([str(checkout), name])
    assert exc.value.code == 2
    assert "cannot form a valid project name" in capsys.readouterr().err
    assert _files(checkout) == {}


def test_loom_lint_and_collection_skip_the_seed() -> None:
    """SIM test-infra: loom's ruff lists no seed file; pytest collects nothing there (exit 5)."""
    listed = subprocess.run(
        [sys.executable, "-m", "ruff", "check", ".", "--show-files"],
        cwd=_ROOT, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    assert str(_ROOT / "loom" / "eval_seed.py") in listed
    assert [f for f in listed if Path(f).is_relative_to(_SEED)] == []
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-n", "0", str(_SEED)],
        cwd=_ROOT, capture_output=True, text=True, check=False,
    )
    assert collected.returncode == 5, collected.stdout + collected.stderr
