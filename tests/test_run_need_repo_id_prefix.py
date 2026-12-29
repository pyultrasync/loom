"""Repo-address contract twin (after a 2026-08-31 false-ship
incident): every brief-composed run need opens with the program's registered repo id and
emits a typed event — the ecosystem twin of the predecessor's write-seam repo-name rule. The
run still binds SOLELY through the typed repo url."""
from __future__ import annotations

import pytest

from loom.core.events import event_run_need_repo_id_prefixed
from loom.plan.execute_bindings import (
    prefix_need_with_repo_id,
    repo_id_for,
    runner_launch,
)
from loom.storage import RunStatus


@pytest.mark.unit
def test_event_kind_registered():
    assert event_run_need_repo_id_prefixed == "run_need_repo_id_prefixed"


@pytest.mark.unit
def test_repo_id_for_derives_human_readable_id():
    assert repo_id_for("https://github.com/acme/widget.git") == "widget"
    assert repo_id_for("acme/widget") == "widget"
    assert repo_id_for("/tmp/repo/") == "repo"
    assert repo_id_for("loom") == "loom"


@pytest.mark.unit
def test_prefix_applies_once_and_emits():
    emitted = []
    out = prefix_need_with_repo_id("do X", "acme/widget", emit=emitted.append)
    assert out == "[repo: widget]\ndo X"
    assert out.startswith("[repo: widget]")
    assert emitted == ["widget"]


@pytest.mark.unit
def test_prefix_is_idempotent_no_double_prefix_no_reemit():
    once = prefix_need_with_repo_id("do X", "acme/widget", emit=lambda _r: None)
    emitted = []
    twice = prefix_need_with_repo_id(once, "acme/widget", emit=emitted.append)
    assert twice == once
    assert emitted == []


@pytest.mark.unit
def test_launch_prefixes_need_and_emits_but_binding_url_unchanged(monkeypatch):
    """The executor program-node launch path prefixes the brief-composed need with the
    repo id and emits the typed event, while the typed repo url — the SOLE binding
    address forwarded to create_run — stays byte-identical."""
    monkeypatch.setenv("REFUSE_UNCHANGED_RELAUNCH", "false")
    from loom.config import reset_config
    reset_config()
    captured = {}
    events = []

    def _fake_create_run(engine, runner, *, user_id, repo_url, need, now,
                         program_id=None, plane_issue_id=None, brief=None):
        captured["repo_url"] = repo_url
        captured["need"] = need
        return "r1"

    launch = runner_launch(
        None, None, user_id="u", repo_url="acme/widget", now=lambda: 0.0,
        poll_status=lambda _rid: RunStatus.done, sleep=lambda _s: None,
        program_id="prog1", create_run=_fake_create_run, emit_prefix=events.append,
    )
    out = launch("i1", "name", "<p>html</p>")

    assert out.success is True
    assert captured["need"] == "[repo: widget]\nname\n\nhtml"
    assert captured["need"].startswith("[repo: widget]")
    assert captured["repo_url"] == "acme/widget"
    assert events == ["widget"]
    reset_config()
