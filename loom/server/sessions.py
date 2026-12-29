"""Server-side sessions — DB-backed, httpOnly cookie carries an opaque token
whose sha256 is the stored key (a DB read never yields a live credential)."""

from __future__ import annotations

import hashlib
import secrets
import time
from collections.abc import Callable

from sqlmodel import Session as DBSession
from sqlmodel import select

from loom.storage import AuthSession, User

SESSION_COOKIE = "loom_session"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(engine, user_id: str, *, ttl_hours: int,
                   now: Callable[[], float] | None = None) -> str:
    now_fn = now or time.time
    token = secrets.token_urlsafe(32)
    with DBSession(engine) as db:
        db.add(AuthSession(token_hash=_hash(token), user_id=user_id,
                           expires_ts=now_fn() + ttl_hours * 3600))
        db.commit()
    return token


def resolve_session(engine, token: str | None, *,
                    now: Callable[[], float] | None = None) -> User | None:
    """The session gate: unknown, expired, or absent tokens resolve to None —
    never an exception (auth failure is a normal request outcome)."""
    if not token:
        return None
    now_fn = now or time.time
    with DBSession(engine) as db:
        sess = db.get(AuthSession, _hash(token))
        if sess is None or sess.expires_ts <= now_fn():
            return None
        return db.get(User, sess.user_id)


def revoke_session(engine, token: str | None) -> bool:
    """Logout (red-review #5): invalidate ONE session. Returns whether a live
    session was actually removed."""
    if not token:
        return False
    with DBSession(engine) as db:
        sess = db.get(AuthSession, _hash(token))
        if sess is None:
            return False
        db.delete(sess)
        db.commit()
        return True


def revoke_user_sessions(engine, user_id: str) -> int:
    """Invalidate EVERY session of one user (credential rotation, offboarding).
    Without this a stolen cookie stays valid for the full TTL (#5)."""
    with DBSession(engine) as db:
        rows = db.exec(select(AuthSession).where(AuthSession.user_id == user_id)).all()
        for row in rows:
            db.delete(row)
        db.commit()
        return len(rows)


def purge_expired_sessions(engine, *, now: Callable[[], float] | None = None) -> int:
    """GC expired rows — resolve_session ignores them, but they accumulate
    forever otherwise (#5)."""
    now_fn = now or time.time
    with DBSession(engine) as db:
        rows = db.exec(select(AuthSession).where(AuthSession.expires_ts <= now_fn())).all()
        for row in rows:
            db.delete(row)
        db.commit()
        return len(rows)
