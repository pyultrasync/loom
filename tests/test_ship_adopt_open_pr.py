"""Ship adopts the run branch's already-open PR on resume (SHIP_ADOPT_OPEN_PR, default-on).

SIMULATION coverage: E14 (environment class: repair → retry once → pause, never
blamed on the work), S1 step 12 (ship dialogue). With the knob on, the ship step
looks up the branch's OPEN pull request before creating one and adopts it, so a
resumed ship whose PR a prior attempt already opened reaches merge instead of
422-looping. An unrecognized lookup reply fails loud (environment → pause).
Unset or blank = on; an explicit off word keeps the earlier behaviour byte-identical.

Hermetic: the graph_gates harness (FakePlane/FakeGitHub with opt-in
duplicate-head refusal and a seeded open PR).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.bool_settings import unrecognized_bool_settings
from loom.config import config, reset_config
from loom.core import ship
from loom.core.events import event_ship_open_pr_adopted
from loom.core.graph_main import main
from loom.storage import RunStatus
from tests.fakes.github import FakeGitHub
from tests.test_graph_gates import (
    FakeAgent,
    _auto,
    _make_deps,
    _plan,
    _roadmap_json,
    _run_row,
    _seed_run,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_unchanged_workspace_decision_off(monkeypatch):
    """Pin UNCHANGED_WORKSPACE_DECISION off (it defaults on): these tests drive fake
    implementers that leave the workspace unchanged and assert the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("UNCHANGED_WORKSPACE_DECISION", "false")
    reset_config()

PULLS = "/repos/acme/demo/pulls"


@pytest.fixture
def ship_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.delenv("SHIP_APPROVAL", raising=False)
    monkeypatch.delenv("CI_POLL_DEADLINE_SEC", raising=False)
    monkeypatch.delenv("SHIP_RETRY_REUSE_PR", raising=False)
    monkeypatch.delenv("SHIP_ADOPT_OPEN_PR", raising=False)
    reset_config()
    yield monkeypatch
    reset_config()


def _rows(deps, kind: str) -> list[dict]:
    return [r for r in deps.ledger.read() if r["kind"] == kind]


def _drive(tmp_path: Path, env, *, knob: bool, seed: int | None = None,
           list_reply: tuple[int, bytes] | None = None):
    """Drive one auto-approved plan through ship against a FakeGitHub that refuses
    a duplicate head; optionally seed a PR a prior attempt already opened.
    knob=True leaves SHIP_ADOPT_OPEN_PR unset (default-on); knob=False sets it explicitly off."""
    _auto(env)
    if knob:
        env.delenv("SHIP_ADOPT_OPEN_PR", raising=False)
    else:
        env.setenv("SHIP_ADOPT_OPEN_PR", "false")
    reset_config()
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, _plane, gh, engine = _make_deps(tmp_path, agent)
    gh.refuse_duplicate_head = True
    if seed:
        gh.seed_open_pr(seed, "loom/p1")
    if list_reply:
        gh.pulls_list_reply = list_reply
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    return deps, gh, engine


def test_knob_default_on(ship_env):
    """E14: SHIP_ADOPT_OPEN_PR unset or blank reads on; only an explicit off word reads off."""
    from loom import switch_registry
    assert config().ship_adopt_open_pr is True
    ship_env.setenv("SHIP_ADOPT_OPEN_PR", "")
    reset_config()
    assert config().ship_adopt_open_pr is True
    for word in ("false", "0", "no", "off", " OFF "):
        ship_env.setenv("SHIP_ADOPT_OPEN_PR", word)
        reset_config()
        assert config().ship_adopt_open_pr is False, word
    assert unrecognized_bool_settings({"SHIP_ADOPT_OPEN_PR": "off"}) == []
    assert "SHIP_ADOPT_OPEN_PR" not in switch_registry.SWITCH_REGISTRY


@pytest.mark.slow
def test_on_resume_with_open_pr_adopts_and_merges(tmp_path, ship_env):
    """E14/S1 step 12: SHIP_ADOPT_OPEN_PR unset; the branch's PR 77 is already open; the lookup adopts it (no
    create) and the run merges it."""
    deps, gh, engine = _drive(tmp_path, ship_env, knob=True, seed=77)
    assert len(gh.create_attempts) == 0
    assert ("POST", PULLS) not in gh.requests
    assert gh.merged == [77]
    assert gh.requests[0] == ("GET", PULLS)
    assert gh.requests[-1] == ("PUT", PULLS + "/77/merge")
    assert gh.list_queries[0] == {"head": "acme:loom/p1", "base": "main", "state": "open"}
    assert _run_row(engine).status == RunStatus.done
    assert _run_row(engine).delivery_ref == "acme/demo#77"
    (row,) = _rows(deps, event_ship_open_pr_adopted)
    assert row["detail"] == {"repo": "acme/demo", "pr_number": 77,
                             "pr_url": "https://github.com/acme/demo/pull/77",
                             "branch": "loom/p1", "base": "main"}


@pytest.mark.slow
def test_off_resume_with_open_pr_is_today(tmp_path, ship_env):
    """E14 regression-lock: SHIP_ADOPT_OPEN_PR=false, no lookup; the create 422s the
    duplicate head, the one environment retry 422s again and the run pauses."""
    deps, gh, engine = _drive(tmp_path, ship_env, knob=False, seed=77)
    assert gh.requests == [("POST", PULLS), ("POST", PULLS)]
    assert len(gh.create_attempts) == 2
    assert gh.merged == []
    assert gh.list_queries == []
    assert _run_row(engine).status == RunStatus.resource_paused
    assert _rows(deps, event_ship_open_pr_adopted) == []


@pytest.mark.slow
def test_on_without_open_pr_opens_as_today(tmp_path, ship_env):
    """S1 step 12: no open PR → the lookup returns [] and the ship opens and merges
    exactly as with the knob off, plus the one lookup GET."""
    off_dir, on_dir = tmp_path / "off", tmp_path / "on"
    off_dir.mkdir()
    on_dir.mkdir()
    ship_env.setenv("GRAPH_CHECKPOINT_PATH", str(off_dir / "ckpt.sqlite"))
    d_off, gh_off, e_off = _drive(off_dir, ship_env, knob=False)
    ship_env.setenv("GRAPH_CHECKPOINT_PATH", str(on_dir / "ckpt.sqlite"))
    d_on, gh_on, e_on = _drive(on_dir, ship_env, knob=True)
    assert gh_on.requests == [("GET", PULLS)] + gh_off.requests
    assert gh_on.create_attempts == gh_off.create_attempts
    assert gh_on.merged == gh_off.merged == [101]
    assert _run_row(e_off).status == RunStatus.done
    assert _run_row(e_on).status == RunStatus.done
    assert _rows(d_off, event_ship_open_pr_adopted) == []
    assert _rows(d_on, event_ship_open_pr_adopted) == []


@pytest.mark.slow
def test_on_unrecognized_lookup_reply_fails_loud(tmp_path, ship_env):
    """E14: an empty-body lookup reply is not adoptable → typed failure, the one
    environment retry looks up again, then the run pauses; never a create."""
    deps, gh, engine = _drive(tmp_path, ship_env, knob=True, seed=77, list_reply=(200, b""))
    assert gh.requests == [("GET", PULLS), ("GET", PULLS)]
    assert gh.create_attempts == []
    assert gh.merged == []
    assert _run_row(engine).status == RunStatus.resource_paused
    assert _rows(deps, event_ship_open_pr_adopted) == []


_CAPTURED = Path(__file__).parent / "fakes" / "recorded" / "github_pull.json"
_REPO, _HEAD = "amiramir99/loom", "s1/state-machine-amendment"


def _cap(*, state: str | None = None) -> dict:
    """The captured pull object (loom PR #13), optionally with its state overridden."""
    cap = json.loads(_CAPTURED.read_text())
    if state is not None:
        cap["state"] = state
    return cap


def _lookup(reply: tuple[int, bytes], head: str = _HEAD):
    gh = FakeGitHub()
    gh.pulls_list_reply = reply
    return gh, ship.find_open_pr(_REPO, head, "main", "tok", transport=gh.transport)


def _served(items) -> tuple[int, bytes]:
    return 200, json.dumps(items).encode()


def test_find_open_pr_adopts_captured_open_object():
    """S1 step 12: an array of the captured pull object (state open) is adopted."""
    gh, found = _lookup(_served([_cap(state="open")]))
    assert found == (13, "https://github.com/amiramir99/loom/pull/13")
    assert gh.list_queries == [
        {"head": "amiramir99:s1/state-machine-amendment", "base": "main", "state": "open"}]


def test_find_open_pr_refuses_closed_captured_object():
    """E14: the captured object verbatim (state closed) is not adoptable."""
    with pytest.raises(ship.OpenPRLookupUnrecognized):
        _lookup(_served([_cap()]))


def test_find_open_pr_refuses_head_mismatch():
    """E14: an open match whose head differs from the run branch is not adoptable."""
    with pytest.raises(ship.OpenPRLookupUnrecognized):
        _lookup(_served([_cap(state="open")]), head="loom/other")


def test_find_open_pr_empty_list_is_none():
    """S1 step 12: the exact reply [] means no open PR → None (open as today)."""
    _gh, found = _lookup((200, b"[]"))
    assert found is None


def test_find_open_pr_http_error_is_plain_api_error():
    """E14: a non-2xx lookup reply is a GitHubAPIError carrying its status, not an
    unrecognized-shape refusal."""
    with pytest.raises(ship.GitHubAPIError) as exc:
        _lookup((403, b'{"message": "Resource not accessible by integration"}'))
    assert exc.value.status == 403
    assert not isinstance(exc.value, ship.OpenPRLookupUnrecognized)


@pytest.mark.parametrize("reply", [
    (200, b'{"message": "x"}'),
    _served([_cap(state="open"), _cap(state="open")]),
], ids=["not-a-list", "two-matches"])
def test_find_open_pr_refuses_non_list_or_ambiguous(reply):
    """E14: a non-list reply or more than one match fails loud, never adopts."""
    with pytest.raises(ship.OpenPRLookupUnrecognized):
        _lookup(reply)
