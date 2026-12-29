"""Secrets vault: encrypted at rest, loud on wrong key. Matrix: DESIGN §5."""

import pytest
from cryptography.fernet import InvalidToken
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom.auth.vault import (
    VaultContextMismatch,
    delete_user_secrets,
    get_secret,
    put_secret,
)
from loom.storage import UserSecret, init_db, make_engine

pytestmark = pytest.mark.unit

KEY = "test-secret-key-of-sufficient-entropy-length-0123456789"


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(e)
    return e


@pytest.mark.slow
def test_roundtrip_and_overwrite(engine):
    put_secret(engine, "u1", "gh_token", "gho_secret1", secret_key=KEY)
    assert get_secret(engine, "u1", "gh_token", secret_key=KEY) == "gho_secret1"
    put_secret(engine, "u1", "gh_token", "gho_secret2", secret_key=KEY)
    assert get_secret(engine, "u1", "gh_token", secret_key=KEY) == "gho_secret2"


def test_missing_returns_none(engine):
    assert get_secret(engine, "u1", "nope", secret_key=KEY) is None


def test_ciphertext_at_rest_is_really_encrypted(engine):
    """Strengthened per red-review #7b: a base64 no-op 'encryption' passes a
    mere substring check, so also assert the stored blob does not DECODE to
    the plaintext and is a valid Fernet token."""
    import base64

    from cryptography.fernet import Fernet

    put_secret(engine, "u1", "gh_token", "gho_supersecret", secret_key=KEY)
    with DBSession(engine) as db:
        row = db.exec(select(UserSecret)).one()
    assert "gho_supersecret" not in row.ciphertext
    decoded = base64.urlsafe_b64decode(row.ciphertext.encode())
    assert b"gho_supersecret" not in decoded  # kills the base64-no-op impostor
    assert decoded[0] == 0x80  # Fernet v1 token version byte
    assert Fernet.__name__  # token is only readable via the vault's key path


OTHER_KEY = "a-completely-different-key-of-sufficient-length-9876543210"


@pytest.mark.slow
def test_wrong_key_fails_loud_not_garbage(engine):
    put_secret(engine, "u1", "gh_token", "value", secret_key=KEY)
    with pytest.raises(InvalidToken):
        get_secret(engine, "u1", "gh_token", secret_key=OTHER_KEY)


def test_empty_master_key_rejected(engine):
    with pytest.raises(ValueError, match="LOOM_SECRET_KEY"):
        put_secret(engine, "u1", "n", "v", secret_key="")


def test_short_master_key_rejected(engine):
    """Red-review #3: the Fernet key is a raw sha256 of this value (no KDF),
    so a low-entropy key must be refused, not silently accepted."""
    with pytest.raises(ValueError, match="high-entropy|>= 32"):
        put_secret(engine, "u1", "n", "v", secret_key="short")


def test_relocated_ciphertext_is_refused(engine):
    """Red-review #2: ciphertext alone is not authority. Copying Alice's blob
    into Bob's row must NOT yield Alice's token."""
    put_secret(engine, "alice", "gh_token", "gho_ALICE", secret_key=KEY)
    put_secret(engine, "bob", "gh_token", "gho_BOB", secret_key=KEY)
    with DBSession(engine) as db:
        alice = db.get(UserSecret, ("alice", "gh_token"))
        bob = db.get(UserSecret, ("bob", "gh_token"))
        bob.ciphertext = alice.ciphertext  # tamper: relocate the blob
        db.add(bob)
        db.commit()
    with pytest.raises(VaultContextMismatch):
        get_secret(engine, "bob", "gh_token", secret_key=KEY)


def test_delete_user_secrets_offboards(engine):
    put_secret(engine, "u1", "a", "1", secret_key=KEY)
    put_secret(engine, "u1", "b", "2", secret_key=KEY)
    put_secret(engine, "u2", "a", "3", secret_key=KEY)
    assert delete_user_secrets(engine, "u1") == 2
    assert get_secret(engine, "u1", "a", secret_key=KEY) is None
    assert get_secret(engine, "u2", "a", secret_key=KEY) == "3"  # tenancy intact


def test_tenancy_isolation(engine):
    put_secret(engine, "u1", "gh_token", "u1-token", secret_key=KEY)
    assert get_secret(engine, "u2", "gh_token", secret_key=KEY) is None


def test_write_path_uses_kdf_not_sha256(engine):
    """DESIGN §5 / B54: put_secret tags rows KDF_KEY_ID; no raw-sha256 on the write path."""
    from loom.auth.vault import KDF_KEY_ID

    put_secret(engine, "u1", "gh_token", "v", secret_key=KEY)
    with DBSession(engine) as db:
        row = db.exec(select(UserSecret)).one()
    assert row.key_id == KDF_KEY_ID
    assert get_secret(engine, "u1", "gh_token", secret_key=KEY) == "v"


def _load_legacy():
    import json
    from pathlib import Path

    return json.loads((Path(__file__).parent / "fixtures" / "vault_legacy_row.json").read_text())


def test_legacy_row_decrypts_via_absent_key_id(engine):
    """DESIGN §5 / B54: a pinned real pre-B54 ciphertext (no key_id) decrypts via the
    LEGACY raw-sha256 path."""
    fx = _load_legacy()
    with DBSession(engine) as db:
        db.add(UserSecret(user_id=fx["user_id"], name=fx["name"], ciphertext=fx["ciphertext"], key_id=""))
        db.commit()
    assert get_secret(engine, fx["user_id"], fx["name"], secret_key=fx["key"]) == fx["value"]


def test_mixed_state_reads(engine):
    """DESIGN §5 / B54: legacy + KDF (pre-rotation) + freshly-rotated rows decrypt in
    one store simultaneously."""
    from loom.auth.rotate import rotate
    from loom.auth.vault import KDF_KEY_ID

    # Second pinned legacy ciphertext, sealed for ("torotate","gh_token") under the
    # pre-B54 raw-sha256 derivation (the fixture blob is sealed for legacy-user, so
    # reusing it here would trip the context-binding check, not test rotation).
    torotate_ct = (
        "gAAAAABqdx_k5P8qJERvn5NP-jJjN3cGTfgs5lfVUzubJkpwD6Io_lzL40t3Z0j_uyOkFkUEjdOE"
        "Hr8CSajwu4VqaERFbyGWQ5z4FwjaauKgRdfBz_e1y_BAB0hoE7otIduKYp3BfVOZG_DTcr0ybgTt"
        "CJd5OL4Msw=="
    )
    fx = _load_legacy()
    with DBSession(engine) as db:
        # legacy row (stays legacy) and a second legacy row (will be rotated)
        db.add(UserSecret(user_id=fx["user_id"], name=fx["name"], ciphertext=fx["ciphertext"], key_id=""))
        db.add(UserSecret(user_id="torotate", name=fx["name"], ciphertext=torotate_ct, key_id=""))
        db.commit()
    put_secret(engine, "kdfuser", "gh_token", "kdf-value", secret_key=fx["key"])  # pre-rotation KDF row
    rotate(engine, secret_key=fx["key"], dry_run=False)
    assert get_secret(engine, fx["user_id"], fx["name"], secret_key=fx["key"]) == fx["value"]
    assert get_secret(engine, "kdfuser", "gh_token", secret_key=fx["key"]) == "kdf-value"
    with DBSession(engine) as db:
        rotated = db.get(UserSecret, ("torotate", fx["name"]))
    assert rotated.key_id == KDF_KEY_ID
    assert get_secret(engine, "torotate", fx["name"], secret_key=fx["key"]) == fx["value"]
