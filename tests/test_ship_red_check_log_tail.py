"""Red-check job-log tail at ship (SHIP_RED_CHECK_LOG_TAIL, dark, default-off).

SIMULATION coverage: S1 step 12 (push + PR + merge, GitHub ship dialogue) — the
red-check branch: ship names the failing job, reads its log once under the knob,
and carries a bounded, sanitised tail into the work-failure record and board
comment; a missing tail is a typed reason + event; knob off is byte-identical.

Hermetic: THE fake (tests.fakes.github.FakeGitHub) only, and the recorded job log
tests/fakes/recorded/github_job_91508581239.log (read, never written).
"""

from __future__ import annotations

from html import escape
from pathlib import Path

import pytest

from loom.config import config, reset_config
from loom.core import ship
from loom.core.events import event_ship_log_tail_unavailable
from loom.core.graph_main import main
from tests.fakes.github import FakeGitHub
from tests.test_graph_gates import (
    FakeAgent,
    _auto,
    _make_deps,
    _plan,
    _roadmap_json,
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

RAW = (Path(__file__).parent / "fakes" / "recorded"
       / "github_job_91508581239.log").read_bytes()
JOB = 91508581239
MSG = "check-run 'check-0' concluded 'failure'"
TODAY_COMMENT = f"<p><b>work failure at ship</b></p><p>{escape(MSG)}</p>"
REPO = "amiramir99/loom"
SHA = "sha-red"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.delenv("SHIP_APPROVAL", raising=False)
    monkeypatch.delenv("CI_POLL_DEADLINE_SEC", raising=False)
    for name in ("SHIP_RED_CHECK_LOG_TAIL", "SHIP_CI_WAIT_PUSHED_HEAD",
                 "TERMINAL_STATUS_FROM_OUTCOME"):
        monkeypatch.setenv(name, "false")
    monkeypatch.setenv("SHIP_RED_REPAIR_MAX_ROUNDS", "0")
    reset_config()
    yield monkeypatch
    reset_config()


def _on(env) -> None:
    env.setenv("SHIP_RED_CHECK_LOG_TAIL", "true")
    reset_config()


def _full() -> str:
    return ship.sanitize_log_tail(RAW, max_lines=10**6, max_bytes=10**9)


def _red_ship(tmp_path, env, gh_script=None):
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, gh, engine = _make_deps(tmp_path, agent)
    gh.set_checks("sha-p1-3", ("completed", "failure"))
    if gh_script is not None:
        gh_script(gh)
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    return deps, plane, gh


def _ship_comments(plane) -> list[str]:
    return [c.comment_html for cs in plane.comments.values() for c in cs
            if c.comment_html.startswith("<p><b>work failure at ship</b></p>")]


def _work_failures(deps) -> list[dict]:
    return [r for r in deps.ledger.read() if r.get("kind") == "work_failure"]


def _tail_events(deps) -> list[dict]:
    return [r for r in deps.ledger.read()
            if r.get("kind") == event_ship_log_tail_unavailable]


def _red_gh() -> FakeGitHub:
    gh = FakeGitHub()
    gh.set_checks(SHA, ("completed", "failure"))
    return gh


# ── knob + ship-module units ──────────────────────────────────────────


def test_knob_defaults_on(env):
    """S1 step 12: SHIP_RED_CHECK_LOG_TAIL unset -> the knob is on (default-on)."""
    env.delenv("SHIP_RED_CHECK_LOG_TAIL", raising=False)
    reset_config()
    assert config().ship_red_check_log_tail is True


def test_ci_conclusion_names_failing_job(env):
    """S1 step 12: CIBlocked keeps today's message and names the recorded job id."""
    gh = _red_gh()
    with pytest.raises(ship.CIBlocked) as info:
        ship.ci_conclusion(REPO, SHA, "tok", transport=gh.transport)
    exc = info.value
    assert str(exc) == MSG
    assert exc.job_id == JOB
    assert exc.log_tail is None
    assert exc.log_tail_reason is None


def test_job_log_tail_reads_recorded_log(env):
    """S1 step 12: the recorded log is read via the 302 blob hop, token not forwarded."""
    gh = FakeGitHub()
    tail, reason = ship.job_log_tail(REPO, JOB, "tok", transport=gh.transport)
    assert reason is None
    assert "##[error]Process completed with exit code 1." in tail
    assert tail == ship.sanitize_log_tail(RAW)
    assert gh.log_reads == [str(JOB)]
    assert gh.blob_auth == [False]


def test_tail_bounded_by_lines(env):
    """S1 step 12: the tail is the last LOG_TAIL_MAX_LINES lines of the full log."""
    full = _full()
    assert full.count("\n") + 1 > ship.LOG_TAIL_MAX_LINES  # oversized precondition
    tail = ship.sanitize_log_tail(RAW)
    assert len(tail.split("\n")) <= ship.LOG_TAIL_MAX_LINES
    assert full.endswith(tail)


def test_tail_bounded_by_bytes(env):
    """S1 step 12: the byte bound holds and cuts back to a line boundary."""
    full = _full()
    t = ship.sanitize_log_tail(RAW, max_lines=10**6)
    assert len(t.encode()) <= ship.LOG_TAIL_MAX_BYTES
    assert full.endswith(t)
    assert full[: len(full) - len(t)].endswith("\n")


def test_sanitise_on_captured_sample(env):
    """S1 step 12: BOM, ANSI escapes, backticks and non-printables are removed."""
    assert b"\x1b[" in RAW
    assert b"`" in RAW
    assert RAW.startswith(b"\xef\xbb\xbf")
    full = _full()
    assert "\x1b" not in full
    assert "`" not in full
    assert "﻿" not in full
    assert all(ch in "\n\t" or ch.isprintable() for ch in full)
    assert "uv sync --frozen" in full


def test_empty_log_is_typed(env):
    """S1 step 12: an empty 200 log is the typed LOG_TAIL_EMPTY reason."""
    assert ship.sanitize_log_tail(b"") == ""
    gh = FakeGitHub()
    gh.job_log_status[str(JOB)] = 200
    assert ship.job_log_tail(REPO, JOB, "tok", transport=gh.transport) == (
        None, ship.LOG_TAIL_EMPTY)


@pytest.mark.parametrize(("status", "reason"), [
    (403, ship.LOG_TAIL_REFUSED),
    (404, ship.LOG_TAIL_REFUSED),
    (410, ship.LOG_TAIL_REFUSED),
    (500, ship.LOG_TAIL_READ_FAILED),
])
def test_refused_and_failed_reads_are_typed(env, status, reason):
    """S1 step 12: refused/failed job-log reads return a typed reason, never raise."""
    gh = FakeGitHub()
    gh.job_log_status[str(JOB)] = status
    assert ship.job_log_tail(REPO, JOB, "tok", transport=gh.transport) == (None, reason)


def test_no_job_id_makes_no_read(env):
    """S1 step 12: no job id -> LOG_TAIL_NO_JOB_ID and zero log requests."""
    gh = FakeGitHub()
    assert ship.job_log_tail(REPO, None, "tok", transport=gh.transport) == (
        None, ship.LOG_TAIL_NO_JOB_ID)
    assert gh.log_reads == []


def test_wait_ci_green_knob_off_makes_no_log_read(env):
    """S1 step 12: knob off -> CIBlocked carries no tail and no log is read."""
    gh = _red_gh()
    with pytest.raises(ship.CIBlocked) as info:
        ship.wait_ci_green(REPO, SHA, "tok", sleep=lambda _s: None,
                           monotonic=lambda: 0.0, transport=gh.transport)
    assert info.value.log_tail is None
    assert info.value.log_tail_reason is None
    assert gh.log_reads == []


def test_wait_ci_green_knob_on_attaches_tail(env):
    """S1 step 12: knob on -> CIBlocked carries the sanitised tail, message unchanged."""
    _on(env)
    gh = _red_gh()
    with pytest.raises(ship.CIBlocked) as info:
        ship.wait_ci_green(REPO, SHA, "tok", sleep=lambda _s: None,
                           monotonic=lambda: 0.0, transport=gh.transport)
    assert info.value.log_tail == ship.sanitize_log_tail(RAW)
    assert str(info.value) == MSG


# ── graph-level: _wave_ship carries the tail to record + comment ──────


@pytest.mark.slow
def test_red_ship_knob_on_carries_tail_to_record_and_comment(tmp_path, env):
    """S1 step 12: knob on -> record + board comment carry the escaped tail."""
    _on(env)
    deps, plane, _gh = _red_ship(tmp_path, env)
    tail = ship.sanitize_log_tail(RAW)
    (record,) = _work_failures(deps)
    assert record["detail"]["error"] == MSG
    assert record["detail"]["log_tail"] == tail
    assert _ship_comments(plane) == [TODAY_COMMENT + f"<pre>{escape(tail)}</pre>"]
    assert _tail_events(deps) == []


@pytest.mark.slow
def test_red_ship_knob_on_read_failed_keeps_message(tmp_path, env):
    """S1 step 12: a failed log read keeps today's message + a typed reason/event."""
    _on(env)

    def script(gh):
        gh.job_log_status[str(JOB)] = 500

    deps, plane, _gh = _red_ship(tmp_path, env, script)
    (record,) = _work_failures(deps)
    assert record["detail"] == {"error": MSG, "log_tail_reason": "log_read_failed",
                                "failure_class": "work"}
    assert _ship_comments(plane) == [TODAY_COMMENT]
    (event,) = _tail_events(deps)
    assert event["detail"] == {"reason": "log_read_failed", "job_id": JOB}


@pytest.mark.slow
def test_red_ship_knob_on_refused_keeps_message(tmp_path, env):
    """S1 step 12: a refused log read keeps today's message + a typed reason/event."""
    _on(env)

    def script(gh):
        gh.job_log_status[str(JOB)] = 403

    deps, plane, _gh = _red_ship(tmp_path, env, script)
    (record,) = _work_failures(deps)
    assert record["detail"] == {"error": MSG, "log_tail_reason": "log_read_refused",
                                "failure_class": "work"}
    assert _ship_comments(plane) == [TODAY_COMMENT]
    (event,) = _tail_events(deps)
    assert event["detail"] == {"reason": "log_read_refused", "job_id": JOB}


@pytest.mark.slow
def test_red_ship_knob_off_byte_identical(tmp_path, env):
    """S1 step 12: knob off -> record + comment byte-identical to today, zero log reads."""
    deps, plane, gh = _red_ship(tmp_path, env)
    (record,) = _work_failures(deps)
    assert record["detail"] == {"error": MSG, "failure_class": "work"}
    assert _ship_comments(plane) == [TODAY_COMMENT]
    assert gh.log_reads == []
    assert _tail_events(deps) == []
