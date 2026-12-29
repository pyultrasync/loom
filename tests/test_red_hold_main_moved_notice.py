"""Hermetic tests for red-battery-hold-main-moved-notice: with RED_HOLD_MAIN_MOVED_NOTICE on
(and PROGRAM_BATTERY_RED_HOLD on), each idle pass over a battery-red-held program reads the
target's refs/heads/main through the read_main seam; a commit != the red attempt's sha emits
ONE typed program_red_hold_main_moved per new commit; a failed or empty read emits a typed
program_red_hold_main_read_failed and the pass continues. Knob off: no read, no event.

SIMULATION program-execution matrix: P-EXEC (finished program -> battery -> proof)."""
from __future__ import annotations

import types

import pytest

from loom import switch_registry
from loom.bool_settings import unrecognized_bool_settings
from loom.config import Config, reset_config
from loom.core.events import (
    event_program_battery_red_hold_skipped,
    event_program_red_hold_main_moved,
    event_program_red_hold_main_read_failed,
)
from loom.plan import idle_advance as idle
from loom.workspace.git import GitError, run_git
from tests.test_battery_red_program_hold import _PID, _Harness, _red
from tests.test_completion_battery_on_idle import pin_idle_switches

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pinned_idle_switches(monkeypatch):
    pin_idle_switches(monkeypatch)

# Shape of a real `git ls-remote . refs/heads/main` reply (git 2.x); an absent ref is
# exit 0 with empty stdout.
_REPLY = "{sha}\trefs/heads/main\n"


@pytest.fixture
def notice(monkeypatch):
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    monkeypatch.setenv("PROGRAM_BATTERY_RED_HOLD", "true")
    monkeypatch.setenv("RED_HOLD_MAIN_MOVED_NOTICE", "true")
    reset_config()


class _FakeMain:
    def __init__(self, sha: str):
        self.sha = sha
        self.calls: list[str] = []

    def __call__(self, _engine, source):
        self.calls.append(source.program_id)
        return _REPLY.format(sha=self.sha)


def _advance(h, read_main):
    idle.advance_idle_programs(h.engine, runner=None, plane=object(), ledger=h.ledger,
                               launch_factory=lambda *a, **k: (lambda *a2, **k2: None),
                               completion_step=h.step(), read_main=read_main)


def _kinds(h, kind):
    return [e for e in h.ledger.read() if e["kind"] == kind]


def test_main_moved_announced_once(tmp_path, monkeypatch, notice):
    """P-EXEC: main moved off the red sha -> exactly one typed announcement, read every pass."""
    h = _Harness(tmp_path, monkeypatch)
    _red(h)
    fake = _FakeMain("sha2")
    _advance(h, fake)
    _advance(h, fake)
    moved = _kinds(h, event_program_red_hold_main_moved)
    assert len(moved) == 1
    d = moved[0]["detail"]
    assert (d["red_sha"], d["main_sha"], d["program_id"]) == ("sha1", "sha2", _PID)
    assert len(fake.calls) == 2


def test_second_new_commit_announced_once_more(tmp_path, monkeypatch, notice):
    """P-EXEC: a further new commit on main is announced once more, then deduped."""
    h = _Harness(tmp_path, monkeypatch)
    _red(h)
    fake = _FakeMain("sha2")
    _advance(h, fake)
    _advance(h, fake)
    fake.sha = "sha3"
    _advance(h, fake)
    _advance(h, fake)
    moved = _kinds(h, event_program_red_hold_main_moved)
    assert len(moved) == 2
    assert moved[-1]["detail"]["main_sha"] == "sha3"


def test_unchanged_main_never_announced(tmp_path, monkeypatch, notice):
    """P-EXEC: main still at the red sha -> no announcement and no read failure."""
    h = _Harness(tmp_path, monkeypatch)
    _red(h)
    fake = _FakeMain("sha1")
    for _ in range(3):
        _advance(h, fake)
    assert _kinds(h, event_program_red_hold_main_moved) == []
    assert _kinds(h, event_program_red_hold_main_read_failed) == []


def test_switch_off_no_read_no_event(tmp_path, monkeypatch, notice):
    """P-EXEC regression lock: RED_HOLD_MAIN_MOVED_NOTICE off -> the seam is never called,
    no new event kind is written, and the battery-red skip is unchanged."""
    monkeypatch.setenv("RED_HOLD_MAIN_MOVED_NOTICE", "false")
    reset_config()
    h = _Harness(tmp_path, monkeypatch)
    _red(h)
    fake = _FakeMain("sha2")
    for _ in range(3):
        _advance(h, fake)
    assert fake.calls == []
    assert _kinds(h, event_program_red_hold_main_moved) == []
    assert _kinds(h, event_program_red_hold_main_read_failed) == []
    assert len(_kinds(h, event_program_battery_red_hold_skipped)) == 1


def test_read_error_is_typed_and_pass_continues(tmp_path, monkeypatch, notice):
    """P-EXEC: a raising read is one typed read_failed (read_error), never fatal."""
    h = _Harness(tmp_path, monkeypatch)
    _red(h)

    def _boom(_engine, _source):
        raise GitError(["ls-remote"], 128, "fatal: Could not read from remote repository.")

    _advance(h, _boom)
    failed = _kinds(h, event_program_red_hold_main_read_failed)
    assert len(failed) == 1
    assert failed[0]["detail"]["reason"] == "read_error"
    assert "GitError" in failed[0]["detail"]["error"]
    assert _kinds(h, event_program_red_hold_main_moved) == []
    assert len(_kinds(h, event_program_battery_red_hold_skipped)) == 1


def test_empty_reply_is_typed(tmp_path, monkeypatch, notice):
    """P-EXEC: an empty reply (absent ref) is one typed read_failed (empty_reply)."""
    h = _Harness(tmp_path, monkeypatch)
    _red(h)
    _advance(h, lambda _engine, _source: "")
    failed = _kinds(h, event_program_red_hold_main_read_failed)
    assert len(failed) == 1
    assert failed[0]["detail"]["reason"] == "empty_reply"
    assert _kinds(h, event_program_red_hold_main_moved) == []


def test_unset_switch_announces_main_moved(tmp_path, monkeypatch, notice):
    """P-EXEC: RED_HOLD_MAIN_MOVED_NOTICE unset (default-on) -> main moved off the red sha
    is announced exactly once, read every pass."""
    monkeypatch.delenv("RED_HOLD_MAIN_MOVED_NOTICE", raising=False)
    reset_config()
    h = _Harness(tmp_path, monkeypatch)
    _red(h)
    fake = _FakeMain("sha2")
    _advance(h, fake)
    _advance(h, fake)
    moved = _kinds(h, event_program_red_hold_main_moved)
    assert len(moved) == 1
    assert moved[0]["detail"]["main_sha"] == "sha2"
    assert len(fake.calls) == 2


def test_switch_reader_defaults_on(monkeypatch):
    """P-EXEC: the reader is default-on (unset or blank = on); an explicit off word is off;
    the boot report recognizes the off word and the switch left the default-off registry."""
    monkeypatch.delenv("RED_HOLD_MAIN_MOVED_NOTICE", raising=False)
    assert Config().red_hold_main_moved_notice is True
    monkeypatch.setenv("RED_HOLD_MAIN_MOVED_NOTICE", "")
    assert Config().red_hold_main_moved_notice is True
    for v in ("false", "0", "no", "off", " OFF "):
        monkeypatch.setenv("RED_HOLD_MAIN_MOVED_NOTICE", v)
        assert Config().red_hold_main_moved_notice is False, v
    monkeypatch.setenv("RED_HOLD_MAIN_MOVED_NOTICE", "true")
    assert Config().red_hold_main_moved_notice is True
    assert unrecognized_bool_settings({"RED_HOLD_MAIN_MOVED_NOTICE": "off"}) == []
    assert "RED_HOLD_MAIN_MOVED_NOTICE" not in switch_registry.SWITCH_REGISTRY


def test_parse_ls_remote_main_exact():
    """P-EXEC: exact ref equality — refs/heads/mainline is not main."""
    assert idle._parse_ls_remote_main(_REPLY.format(sha="abc123")) == "abc123"
    assert idle._parse_ls_remote_main("") is None
    assert idle._parse_ls_remote_main("abc\trefs/heads/mainline\n") is None


def test_default_seam_reads_real_local_main(origin, tmp_path):
    """P-EXEC: the default seam runs real `git ls-remote` against a local bare repo (tmpdir)
    and returns main's sha; an absent repo raises GitError."""
    src = types.SimpleNamespace(program_id="p", repo=str(origin), brief_json=None)
    expected = run_git(["-C", str(origin), "rev-parse", "refs/heads/main"]).stdout.strip()
    assert idle._parse_ls_remote_main(idle._default_ls_remote_main(None, src)) == expected
    absent = types.SimpleNamespace(program_id="p", repo=str(tmp_path / "absent.git"),
                                   brief_json=None)
    with pytest.raises(GitError):
        idle._default_ls_remote_main(None, absent)
