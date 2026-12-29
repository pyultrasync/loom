"""Production deps wiring — ship_token reads the vault (never the '' default).

The vault machinery and the b10 preflight both existed, but _build_default_deps
left GraphDeps' empty-token default in place: every remote ship would fail at
push with a stored, valid token. Pinned here so the seam can't silently unwire."""

from pathlib import Path

import pytest

from loom.auth.vault import put_secret
from loom.config import reset_config
from loom.core.preflight import SHIP_TOKEN_SECRET_NAME
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit


def test_production_ship_token_reads_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'loom.db'}")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.setenv("LOOM_SECRET_KEY", "0" * 64)
    reset_config()
    try:
        engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
        init_db(engine)
        put_secret(engine, "u1", SHIP_TOKEN_SECRET_NAME, "tok-123",
                   secret_key="0" * 64)
        from loom.core.graph_main import _build_default_deps

        deps = _build_default_deps()
        assert deps.ship_token("u1") == "tok-123"
        assert deps.ship_token("nobody") == ""  # absent -> empty, never None
    finally:
        reset_config()


def test_run_ledger_state_dir_absolute_off_clone_cwd(tmp_path, monkeypatch):
    """SIMULATION E14: a run subprocess whose CWD is the discarded run clone must
    resolve events.jsonl to the orchestrator-side state dir, not the clone (run
    97f9411b left zero durable rows — pre-fix graph_main.py:55 resolved
    config().graph_checkpoint_path.parent relative to CWD; config default is the
    relative 'work/state/...')."""
    import loom.core.graph_main as gm
    from loom.core.graph_main import _durable_state_dir

    clone = tmp_path / "clone"
    clone.mkdir()
    monkeypatch.chdir(clone)
    monkeypatch.delenv("GRAPH_CHECKPOINT_PATH", raising=False)  # default is relative
    reset_config()
    try:
        state_dir = _durable_state_dir()
        assert state_dir.is_absolute()
        assert str(clone) not in str(state_dir)  # would NOT land in the clone
        root = Path(gm.__file__).resolve().parents[2]
        assert state_dir == root / "work" / "state"
    finally:
        reset_config()


def test_run_ledger_write_lands_in_orchestrator_dir_not_clone(tmp_path, monkeypatch):
    """SIMULATION E14: an actual ledger append from a clone CWD lands under the
    configured orchestrator state dir (absolute GRAPH_CHECKPOINT_PATH passes
    through), never in the clone."""
    from loom.core.events import EventLedger
    from loom.core.graph_main import _durable_state_dir

    orch = tmp_path / "orch" / "state"
    clone = tmp_path / "clone"
    clone.mkdir(parents=True)
    monkeypatch.chdir(clone)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(orch / "checkpoints.sqlite"))
    reset_config()
    try:
        EventLedger(_durable_state_dir() / "events.jsonl").append(kind="k", run_id="r1")
        assert (orch / "events.jsonl").exists()
        assert not (clone / "work").exists()  # nothing landed in the clone
    finally:
        reset_config()
