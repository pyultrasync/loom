"""Vault key-rotation CLI (B54). Matrix: DESIGN §5 (secrets vault at rest)."""

import json
from pathlib import Path

import pytest
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom.auth.rotate import SERVER_HOLDS_DB_MSG, VaultRowLoss, main, rotate, server_is_live
from loom.auth.vault import KDF_KEY_ID, get_secret, put_secret
from loom.storage import UserSecret, init_db, make_engine

pytestmark = pytest.mark.unit

KEY = "test-secret-key-of-sufficient-entropy-length-0123456789"


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(e)
    return e


def _legacy():
    return json.loads((Path(__file__).parent / "fixtures" / "vault_legacy_row.json").read_text())


def _seed_legacy(engine, fx):
    with DBSession(engine) as db:
        db.add(UserSecret(user_id=fx["user_id"], name=fx["name"], ciphertext=fx["ciphertext"], key_id=""))
        db.commit()


def _all_bytes(engine):
    with DBSession(engine) as db:
        return sorted((r.user_id, r.name, r.ciphertext, r.key_id) for r in db.exec(select(UserSecret)).all())


def test_dry_run_changes_nothing(engine):
    fx = _legacy()
    _seed_legacy(engine, fx)
    before = _all_bytes(engine)
    n = rotate(engine, secret_key=fx["key"], dry_run=True)
    assert n == 1
    assert _all_bytes(engine) == before  # store bytes identical


def test_real_rotation_reencrypts_under_kdf(engine):
    fx = _legacy()
    _seed_legacy(engine, fx)
    n = rotate(engine, secret_key=fx["key"], dry_run=False)
    assert n == 1
    with DBSession(engine) as db:
        row = db.get(UserSecret, (fx["user_id"], fx["name"]))
    assert row.key_id == KDF_KEY_ID
    assert row.ciphertext != fx["ciphertext"]  # re-encrypted


def test_second_run_is_noop(engine):
    fx = _legacy()
    _seed_legacy(engine, fx)
    assert rotate(engine, secret_key=fx["key"], dry_run=False) == 1
    assert rotate(engine, secret_key=fx["key"], dry_run=False) == 0  # idempotent


def test_kdf_rows_untouched_by_rotation(engine):
    put_secret(engine, "u1", "gh_token", "v", secret_key=KEY)
    assert rotate(engine, secret_key=KEY, dry_run=False) == 0  # already at KDF_KEY_ID


def test_refuses_when_server_live(engine, capsys):
    code = main(["--dry-run"], engine=engine, live=lambda: True)
    out = capsys.readouterr().out
    assert code == 1
    assert SERVER_HOLDS_DB_MSG in out  # pinned message, not a regex


def test_force_overrides_refusal(engine, capsys, monkeypatch):
    # main() with an injected engine still sources the key from config(); pin it to
    # the fixture key for this test (reset_config so the cached Config re-reads env).
    from loom.config import reset_config

    fx = _legacy()
    _seed_legacy(engine, fx)
    monkeypatch.setenv("LOOM_SECRET_KEY", fx["key"])
    reset_config()
    try:
        code = main(["--force"], engine=engine, live=lambda: True)
    finally:
        monkeypatch.undo()
        reset_config()
    out = capsys.readouterr().out
    assert code == 0
    assert SERVER_HOLDS_DB_MSG not in out
    with DBSession(engine) as db:
        assert db.get(UserSecret, (fx["user_id"], fx["name"])).key_id == KDF_KEY_ID


def test_runs_when_server_idle(engine, capsys):
    code = main(["--dry-run"], engine=engine, live=lambda: False)
    assert code == 0
    assert SERVER_HOLDS_DB_MSG not in capsys.readouterr().out


def test_server_is_live_signal():
    assert server_is_live(read_age=lambda name: 5.0, stale_sec=90.0) is True
    assert server_is_live(read_age=lambda name: None, stale_sec=90.0) is False
    assert server_is_live(read_age=lambda name: 999.0, stale_sec=90.0) is False
    assert server_is_live(read_age=lambda name: -1.0, stale_sec=90.0) is False


def test_rotation_preserves_row_count_and_decryptable(engine):
    """B54 (DESIGN §5): real migration path preserves rows and keeps secrets decryptable."""
    fx = _legacy()  # fixture key == KEY
    _seed_legacy(engine, fx)
    put_secret(engine, "u1", "gh_token", "v", secret_key=KEY)
    before = len(_all_bytes(engine))
    n = rotate(engine, secret_key=KEY, dry_run=False)
    assert n == 1  # only the legacy row needed rotation
    assert len(_all_bytes(engine)) == before  # count preserved
    assert get_secret(engine, fx["user_id"], fx["name"], secret_key=KEY) == fx["value"]
    assert get_secret(engine, "u1", "gh_token", secret_key=KEY) == "v"


def test_rotation_refuses_loud_on_row_loss(engine):
    """B54 (DESIGN §5): a destructive step mid-migration -> loud VaultRowLoss + rollback."""
    fx = _legacy()
    _seed_legacy(engine, fx)
    put_secret(engine, "u1", "gh_token", "v", secret_key=KEY)

    def _drop_one(db):
        db.delete(db.get(UserSecret, ("u1", "gh_token")))

    with pytest.raises(VaultRowLoss) as exc:
        rotate(engine, secret_key=KEY, dry_run=False, after_rewrite=_drop_one)
    assert "2 before, 1 after" in str(exc.value)  # both counts named
    with DBSession(engine) as db:  # rollback preserved every row
        assert db.get(UserSecret, ("u1", "gh_token")) is not None
        legacy = db.get(UserSecret, (fx["user_id"], fx["name"]))
    assert legacy.ciphertext == fx["ciphertext"]  # rewrite rolled back
    assert legacy.key_id == ""  # legacy key_id unchanged
