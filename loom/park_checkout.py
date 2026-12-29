"""Resolve a filesystem checkout for the park-claim verifier — never an
anonymous HTTPS clone of a (possibly private) repo (park-verify-checkout-resolver).

The park gate's verifier (loom/park_verify.py) inspects files on disk with
``ls``/``grep``; it needs a working tree at the run's repo HEAD. This module
picks that checkout in a preference order and records WHICH source it used in a
typed field, never prose:

  1. MIRROR — the user's local bare mirror (loom/workspace/mirrors.py), already
     fetched with the user's credentials at provisioning. A detached worktree
     materialized off ``origin/main`` — zero network, already authenticated.
     Chosen when the mirror exists on disk.
  2. CLONE — an authenticated ``git clone`` through the SAME askpass credential
     seam every other loom clone uses (ship.askpass_env); the caller supplies
     ``auth_env``. Fallback when no mirror exists yet (an all-park wave never
     provisions one).

A run-owned worktree is deliberately NOT a source: sibling worktrees sit on
``impl/<slug>-<run>`` branches carrying implementer changes, not HEAD.

Any git transport failure during resolution raises ParkCheckoutTransportError
so the caller distinguishes transport-down (ENVIRONMENT) from a claim-refuted
CheckResult (WORK) — the two must never collapse.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from loom.workspace.git import GitError, run_git
from loom.workspace.mirrors import mirror_lock, mirror_path

_BASE_REF = "refs/remotes/origin/main"


class CheckoutSource(str, Enum):
    MIRROR = "mirror"
    CLONE = "clone"


class ParkCheckoutTransportError(RuntimeError):
    """A git transport failure while resolving the park checkout — distinct from
    a claim-refuted CheckResult so the caller classifies transport, never work."""


@dataclass(frozen=True)
class ResolvedCheckout:
    """A materialized working tree plus the typed source seam that produced it."""

    path: Path
    source: CheckoutSource


@contextmanager
def resolved_checkout(
    repo_url: str,
    user_id: str,
    home: Path,
    *,
    auth_env: dict[str, str] | None = None,
    _git: Callable[..., object] = run_git,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> Iterator[ResolvedCheckout]:
    """Yield a ResolvedCheckout at the run's repo HEAD. MIRROR (network-free)
    when the user's bare mirror exists; else an authenticated CLONE. Wraps any
    GitError in ParkCheckoutTransportError."""
    mirror = mirror_path(repo_url, user_id, home)
    with tempfile.TemporaryDirectory(prefix="loom-park-") as td:
        co = Path(td) / "co"
        if (mirror / "HEAD").exists():
            try:
                with mirror_lock(mirror, sleep=sleep, monotonic=monotonic):
                    _git(["-C", str(mirror), "worktree", "add", "--detach",
                          str(co), _BASE_REF])
            except GitError as exc:
                raise ParkCheckoutTransportError(str(exc)) from exc
            try:
                yield ResolvedCheckout(path=co, source=CheckoutSource.MIRROR)
            finally:
                with mirror_lock(mirror, sleep=sleep, monotonic=monotonic):
                    try:
                        _git(["-C", str(mirror), "worktree", "remove",
                              "--force", str(co)])
                    except GitError:
                        pass
                    _git(["-C", str(mirror), "worktree", "prune"])
            return
        try:
            _git(["clone", "--depth", "1", repo_url, str(co)], extra_env=auth_env)
        except GitError as exc:
            raise ParkCheckoutTransportError(str(exc)) from exc
        yield ResolvedCheckout(path=co, source=CheckoutSource.CLONE)
