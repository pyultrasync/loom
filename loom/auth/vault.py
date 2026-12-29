"""Per-user secrets vault — Fernet-encrypted, context-bound at rest (DESIGN §5).

Hardening from the Phase-C red-review:
- **Context binding (#2).** Ciphertext alone is not authority: the plaintext is
  wrapped with its ``(user_id, name)`` and re-checked on decrypt, so copying
  Alice's ciphertext cell into Bob's row yields ``VaultContextMismatch``, not
  Alice's token. Fernet has no AAD parameter, so the binding is carried inside
  the authenticated plaintext.
- **Entropy floor (#3).** The Fernet key is a raw sha256 of LOOM_SECRET_KEY
  (no KDF), which is only safe if the input is itself high-entropy; short keys
  are rejected outright rather than silently accepted.

Decryption failures stay loud (InvalidToken propagates) — a wrong key must
never yield garbage.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import time

from cryptography.fernet import Fernet
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom.storage import UserSecret

MIN_SECRET_KEY_LEN = 32  # e.g. `openssl rand -hex 32` → 64 chars


class VaultContextMismatch(RuntimeError):
    """Ciphertext decrypted, but it was sealed for a different (user, name).
    Indicates row tampering/relocation — always fatal, never a fallback."""


def validate_secret_key(secret_key: str) -> None:
    """Fail at composition time, not mid-OAuth (#6)."""
    if not secret_key:
        raise ValueError("LOOM_SECRET_KEY is required for the secrets vault")
    if len(secret_key) < MIN_SECRET_KEY_LEN:
        raise ValueError(
            f"LOOM_SECRET_KEY must be >= {MIN_SECRET_KEY_LEN} chars of high-entropy "
            "random (openssl rand -hex 32); it is sha256'd directly into the Fernet key"
        )


# ── key derivation (B54) ────────────────────────────────────────────
# PBKDF2-HMAC-SHA256 stretches LOOM_SECRET_KEY into the Fernet key. 600_000 is the
# OWASP-2023 floor for PBKDF2-SHA256; the salt is a fixed app constant (entropy comes
# from LOOM_SECRET_KEY, which validate_secret_key floors at 32 chars).
PBKDF2_ITERATIONS = 600_000
PBKDF2_SALT = b"loom.auth.vault.pbkdf2.v1"
LEGACY_KEY_ID = ""  # rows written before B54 carry no key_id -> raw-sha256 read path
KDF_KEY_ID = f"pbkdf2-sha256/{PBKDF2_ITERATIONS}"  # deterministic; rotation idempotence keys on equality


@functools.lru_cache(maxsize=16)
def _derive_fernet_key(secret_key: str, key_id: str) -> bytes:
    """Fernet key for a key_id. Cached at process scope so the PBKDF2 stretch runs
    once per (key, key_id), never per operation (hot-path guard)."""
    if key_id == LEGACY_KEY_ID:
        digest = hashlib.sha256(secret_key.encode()).digest()  # legacy read path only
    else:
        digest = hashlib.pbkdf2_hmac("sha256", secret_key.encode(), PBKDF2_SALT, PBKDF2_ITERATIONS)
    return base64.urlsafe_b64encode(digest)


def _fernet(secret_key: str, key_id: str = KDF_KEY_ID) -> Fernet:
    validate_secret_key(secret_key)
    return Fernet(_derive_fernet_key(secret_key, key_id))


def put_secret(engine, user_id: str, name: str, value: str, *, secret_key: str,
               now: float | None = None) -> None:
    sealed = json.dumps({"u": user_id, "n": name, "v": value})
    ciphertext = _fernet(secret_key, KDF_KEY_ID).encrypt(sealed.encode()).decode()
    with DBSession(engine) as db:
        row = db.get(UserSecret, (user_id, name))
        if row is None:
            row = UserSecret(user_id=user_id, name=name, ciphertext=ciphertext, key_id=KDF_KEY_ID)
        else:
            row.ciphertext = ciphertext
            row.key_id = KDF_KEY_ID
        row.updated_ts = now if now is not None else time.time()
        db.add(row)
        db.commit()


def get_secret(engine, user_id: str, name: str, *, secret_key: str) -> str | None:
    with DBSession(engine) as db:
        row = db.exec(
            select(UserSecret).where(UserSecret.user_id == user_id, UserSecret.name == name)
        ).first()
    if row is None:
        return None
    payload = json.loads(
        _fernet(secret_key, row.key_id or LEGACY_KEY_ID).decrypt(row.ciphertext.encode()).decode()
    )
    if payload.get("u") != user_id or payload.get("n") != name:
        raise VaultContextMismatch(
            f"secret sealed for ({payload.get('u')!r},{payload.get('n')!r}), "
            f"read as ({user_id!r},{name!r}) — refusing"
        )
    return payload["v"]


def delete_user_secrets(engine, user_id: str) -> int:
    """Offboarding path (#5): drop every secret a user owns. Returns the count."""
    with DBSession(engine) as db:
        rows = db.exec(select(UserSecret).where(UserSecret.user_id == user_id)).all()
        for row in rows:
            db.delete(row)
        db.commit()
        return len(rows)
