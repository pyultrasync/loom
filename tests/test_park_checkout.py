"""Hermetic tests for loom/park_checkout.py (park-verify-checkout-resolver).

SIMULATION E14: the park verifier must inspect a RESOLVED checkout (local mirror
or authenticated clone), never an anonymous HTTPS clone of a private repo
(exit 128 killed a working gate in runs aed02376/afe4d4ba).
"""
from __future__ import annotations

import pytest

from loom.park_checkout import (
    CheckoutSource,
    ParkCheckoutTransportError,
    resolved_checkout,
)
from loom.workspace.git import GitError

pytestmark = pytest.mark.unit


class _Recorder:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def __call__(self, args, **kw):
        self.calls.append((list(args), kw))
        if self.fail:
            raise GitError(args, 128, "fatal: could not read Username")


def test_mirror_present_chosen_no_clone(tmp_path):
    mirror = tmp_path / "mirrors" / "u1" / "h" / "o" / "r.git"
    mirror.mkdir(parents=True)
    (mirror / "HEAD").write_text("ref: refs/heads/main\n")
    rec = _Recorder()
    with resolved_checkout("https://h/o/r", "u1", tmp_path, _git=rec) as rc:
        assert rc.source is CheckoutSource.MIRROR
    argvs = [c[0] for c in rec.calls]
    assert not any("clone" in a for a in argvs)
    assert any("worktree" in a and "add" in a for a in argvs)


def test_no_mirror_falls_back_to_authenticated_clone(tmp_path):
    rec = _Recorder()
    auth = {"GIT_ASKPASS": "x", "LOOM_SHIP_TOKEN": "tok"}
    with resolved_checkout("https://h/o/r", "u1", tmp_path,
                           auth_env=auth, _git=rec) as rc:
        assert rc.source is CheckoutSource.CLONE
    args, kw = rec.calls[0]
    assert args[0] == "clone"
    assert kw["extra_env"] == auth


def test_transport_failure_raises_typed_error(tmp_path):
    rec = _Recorder(fail=True)
    with pytest.raises(ParkCheckoutTransportError), \
            resolved_checkout("https://h/o/r", "u1", tmp_path, _git=rec):
        pass
