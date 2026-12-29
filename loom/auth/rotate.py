"""Vault key-rotation CLI (B54): re-encrypt every stored secret under the current
PBKDF2 KDF key, tagging each row with KDF_KEY_ID.

Refuses to run while the loom server is live (a fresh 'server' liveness beat means
the server holds the DB; concurrent writes during re-encryption can corrupt or
silently skip rows) unless --force is given. --dry-run reports the count and changes
nothing. A rerun is a no-op: rows already at KDF_KEY_ID are skipped (idempotent).

Operator-invoked only: ``python -m loom.auth.rotate [--dry-run] [--force]``.
"""
from __future__ import annotations

import argparse
import sys
from collections.abc import Callable

from sqlmodel import Session as DBSession
from sqlmodel import select

from loom import liveness
from loom.auth.vault import KDF_KEY_ID, LEGACY_KEY_ID, _fernet
from loom.config import config, load_env
from loom.storage import UserSecret, init_db, make_engine

SERVER_HOLDS_DB_MSG = (
    "refusing to rotate: the loom server is live (fresh 'server' liveness beat) and "
    "holds the DB; concurrent writes during re-encryption can corrupt or silently "
    "skip rows. Stop the server or rerun with --force."
)


class VaultRowLoss(RuntimeError):
    """The vault migration ended with fewer usersecret rows than it began — a
    destructive rewrite that would silently empty the vault. Raised BEFORE commit so the
    open transaction rolls back; the message carries both counts. Count-based only (row
    LOSS, not in-place corruption — per-row identity is stronger but out of scope); fails
    loud by default with NO silent bypass flag."""


def server_is_live(
    *,
    read_age: Callable[..., float | None] = liveness.read_beat_age,
    stale_sec: float = liveness.STALE_THRESHOLD_SEC,
) -> bool:
    """True when the server's liveness beat is fresh (real captured signal that the
    server process is up and holding the DB). Missing/negative/stale beat -> False."""
    age = read_age("server")
    return age is not None and 0 <= age <= stale_sec


def _count_secrets(db: DBSession) -> int:
    """usersecret row count within an open session (B54 loss guard)."""
    return len(db.exec(select(UserSecret)).all())


def rotate(engine, *, secret_key: str, dry_run: bool = False,
           after_rewrite: Callable[[DBSession], None] | None = None) -> int:
    """Re-encrypt every non-current secret under KDF_KEY_ID. Returns the count of rows
    that need rotation (dry_run) or were rotated. Rows already at KDF_KEY_ID are
    skipped -> a second run returns 0 (idempotent).

    B54 loss guard: count usersecret rows before and after the rewrite and raise
    VaultRowLoss (BEFORE commit, so the raise leaves the transaction uncommitted and it
    rolls back) if the count dropped — a destructive rewrite can never again silently
    empty the vault. Count-based only (row LOSS, not in-place corruption); no silent
    bypass — an intentional-loss migration must add a visible, named escape hatch.
    ``after_rewrite`` is an in-transaction seam (default no-op) for a future migration
    step or hermetic fault injection; runs after the rewrite, before the guard."""
    with DBSession(engine) as db:
        rows = db.exec(select(UserSecret)).all()
        before = len(rows)
        n = 0
        for row in rows:
            if row.key_id == KDF_KEY_ID:
                continue
            plain = _fernet(secret_key, row.key_id or LEGACY_KEY_ID).decrypt(row.ciphertext.encode())
            n += 1
            if dry_run:
                continue
            row.ciphertext = _fernet(secret_key, KDF_KEY_ID).encrypt(plain).decode()
            row.key_id = KDF_KEY_ID
            db.add(row)
        if after_rewrite is not None:
            after_rewrite(db)
        after = _count_secrets(db)
        if after < before:
            raise VaultRowLoss(
                f"vault migration lost rows: {before} before, {after} after — "
                "refusing to commit; the vault is preserved by rollback"
            )
        if not dry_run:
            db.commit()
    return n


def main(
    argv: list[str] | None = None,
    *,
    engine=None,
    live: Callable[[], bool] = server_is_live,
) -> int:
    parser = argparse.ArgumentParser(prog="loom.auth.rotate")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if live() and not args.force:
        print(SERVER_HOLDS_DB_MSG)
        return 1
    if engine is None:
        load_env()
        cfg = config()
        engine = make_engine(cfg.database_url)
        init_db(engine)
        secret_key = cfg.loom_secret_key
    else:
        secret_key = config().loom_secret_key
    n = rotate(engine, secret_key=secret_key, dry_run=args.dry_run)
    verb = "would re-encrypt" if args.dry_run else "re-encrypted"
    print(f"{verb} {n} secret(s)")
    return 0


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    sys.exit(main())
