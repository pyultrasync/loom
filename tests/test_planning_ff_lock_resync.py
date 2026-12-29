"""planning-ff-lock-resync — when a planning fast-forward crosses a uv.lock change,
the guard re-syncs the checkout's OWN locked env (dark, PLANNING_CHECKOUT_LOCK_RESYNC);
a failed re-sync is a typed ENVIRONMENT event that refuses planning. Off == the prior
guard byte-for-byte. Hermetic: no real git, no real uv, no network, no subprocess
patching — fakes enter via the run_git= / resync= / run= seams.
SIMULATION E14 / scenario 5."""

from __future__ import annotations

import subprocess

import pytest

import loom.plan.__main__ as plan_main
from loom.config import Config, reset_config
from loom.core.events import (
    EventLedger,
    event_checkout_lock_resync_failed,
    event_checkout_lock_resynced,
    event_checkout_sync_ff,
    event_planning_planned_against_commit,
)
from loom.plan.__main__ import main
from loom.plan.checkout_sync import (
    ALREADY_CURRENT,
    REFUSED_LOCK_RESYNC,
    SYNCED,
    CheckoutSyncResult,
    _default_resync,
    sync_checkout_ff,
)
from loom.plan.contracts import ProgramBrief
from loom.storage import init_db, make_engine
from loom.workspace import env_provision
from tests.test_plan_cli import _approved_json, _plan_json, _transport
from tests.test_plan_persist import _client, _handler

pytestmark = pytest.mark.unit

_LOCK_KINDS = {event_checkout_lock_resynced, event_checkout_lock_resync_failed}


class _FakeGit:
    def __init__(self, lock_changed: bool):
        self.lock_changed = lock_changed
        self.merged = False
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, _checkout_path, *args: str) -> str:
        self.calls.append(args)
        if args == ("rev-list", "--count", "HEAD..origin/main"):
            return "1"
        if args == ("rev-list", "--count", "origin/main..HEAD"):
            return "0"
        if args[0] == "merge":
            self.merged = True
            return ""
        if args == ("rev-parse", "HEAD"):
            return "new" if self.merged else "old"
        if args == ("diff", "--name-only", "old", "new", "--", "uv.lock"):
            return "uv.lock" if self.lock_changed else ""
        if args[0] in ("status", "fetch"):
            return ""
        raise AssertionError(f"unexpected git call: {args}")


class _FakeResync:
    def __init__(self, code: int = 0, output: str = "", raises: BaseException | None = None):
        self.code = code
        self.output = output
        self.raises = raises
        self.calls: list = []

    def __call__(self, checkout_path):
        self.calls.append(checkout_path)
        if self.raises is not None:
            raise self.raises
        return self.code, self.output


def _sync(tmp_path, git, resync, **kwargs):
    events: list[tuple[str, dict]] = []
    result = sync_checkout_ff(
        tmp_path, "main", run_git=git, emit=lambda k, d: events.append((k, d)),
        resync=resync, **kwargs,
    )
    return result, events


def test_lock_change_resyncs_once(tmp_path):
    """A fast-forward that crosses a uv.lock change re-syncs the checkout exactly once
    and emits checkout_lock_resynced AFTER checkout_sync_ff. SIMULATION E14 / scenario 5."""
    git, resync = _FakeGit(lock_changed=True), _FakeResync()
    result, events = _sync(tmp_path, git, resync, lock_resync=True)
    assert resync.calls == [tmp_path]
    assert [k for k, _ in events] == [event_checkout_sync_ff, event_checkout_lock_resynced]
    assert events[1][1] == {"old_sha": "old", "new_sha": "new", "lockfile": "uv.lock"}
    assert result.outcome == SYNCED


def test_unchanged_lock_no_sync(tmp_path):
    """An unchanged uv.lock never re-syncs and emits no lock event.
    SIMULATION E14 / scenario 5."""
    git, resync = _FakeGit(lock_changed=False), _FakeResync()
    result, events = _sync(tmp_path, git, resync, lock_resync=True)
    assert resync.calls == []
    assert not _LOCK_KINDS & {k for k, _ in events}
    assert result.outcome == SYNCED


@pytest.mark.parametrize(
    ("resync", "reason"),
    [
        (_FakeResync(code=1, output="boom"), env_provision.REASON_INSTALL_NONZERO),
        (_FakeResync(raises=FileNotFoundError("uv")), env_provision.REASON_INSTALLER_ABSENT),
        (_FakeResync(raises=subprocess.TimeoutExpired(["uv"], 1)),
         env_provision.REASON_INSTALL_TIMEOUT),
    ],
    ids=["nonzero", "installer_absent", "timeout"],
)
def test_resync_failure_refuses(tmp_path, resync, reason):
    """A failed re-sync is ONE typed ENVIRONMENT event with the env_provision reason,
    never a resynced event, and refuses with REFUSED_LOCK_RESYNC.
    SIMULATION E14 / scenario 5."""
    resync.calls = []
    result, events = _sync(tmp_path, _FakeGit(lock_changed=True), resync, lock_resync=True)
    failed = [d for k, d in events if k == event_checkout_lock_resync_failed]
    assert len(failed) == 1
    assert failed[0]["failure_class"] == "environment"
    assert failed[0]["reason"] == reason
    if reason == env_provision.REASON_INSTALL_NONZERO:
        assert "boom" in failed[0]["output_tail"]
    assert event_checkout_lock_resynced not in [k for k, _ in events]
    assert result.outcome == REFUSED_LOCK_RESYNC


def test_switch_off_regression_lock(tmp_path):
    """Default kwargs (knob off) == the prior guard exactly: same git call list, same
    events, same result, no re-sync even though uv.lock changed.
    SIMULATION E14 / scenario 5."""
    git, resync = _FakeGit(lock_changed=True), _FakeResync()
    events: list[tuple[str, dict]] = []
    result = sync_checkout_ff(
        tmp_path, "main", run_git=git, emit=lambda k, d: events.append((k, d)))
    assert git.calls == [
        ("status", "--porcelain"),
        ("fetch", "origin", "main"),
        ("rev-list", "--count", "HEAD..origin/main"),
        ("rev-list", "--count", "origin/main..HEAD"),
        ("merge", "--ff-only", "origin/main"),
        ("rev-parse", "HEAD"),
    ]
    assert resync.calls == []
    assert events == [(event_checkout_sync_ff, {"sha": "new"})]
    assert result == CheckoutSyncResult(SYNCED, "new", "")


@pytest.mark.parametrize("raw", [None, "", "  ", "true", "1"])
def test_knob_default_on(monkeypatch, raw):
    """PLANNING_CHECKOUT_LOCK_RESYNC is default-on: unset or blank reads on.
    SIMULATION E14 / scenario 5."""
    if raw is None:
        monkeypatch.delenv("PLANNING_CHECKOUT_LOCK_RESYNC", raising=False)
    else:
        monkeypatch.setenv("PLANNING_CHECKOUT_LOCK_RESYNC", raw)
    assert Config().planning_checkout_lock_resync is True


@pytest.mark.parametrize("raw", ["0", "false", "no", "off", " OFF "])
def test_knob_explicit_off(monkeypatch, raw):
    """An explicit falsy word turns the knob off. SIMULATION E14 / scenario 5."""
    monkeypatch.setenv("PLANNING_CHECKOUT_LOCK_RESYNC", raw)
    assert Config().planning_checkout_lock_resync is False


def test_default_resync_targets_checkout_env(tmp_path):
    """The default re-sync is env_provision's installer aimed at the CHECKOUT's own env
    (uv sync --frozen --project <checkout>, cwd=<checkout>). SIMULATION E14 / scenario 5."""
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen["argv"], seen["cwd"] = argv, kwargs.get("cwd")
        return subprocess.CompletedProcess(argv, 3, stdout="out", stderr="err")

    assert _default_resync(tmp_path, run=fake_run) == (3, "outerr")
    assert seen["argv"] == ["uv", "sync", "--frozen", "--project", str(tmp_path)]
    assert seen["cwd"] == str(tmp_path)


@pytest.fixture
def guard_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PLANNING_CHECKOUT_FF_GUARD", "true")
    monkeypatch.delenv("PLANNING_CHECKOUT_LOCK_RESYNC", raising=False)
    monkeypatch.setenv(
        "GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    reset_config()
    yield monkeypatch
    reset_config()


def _stub_guard(monkeypatch, result):
    seen: dict = {}

    def stub(_checkout_path, _branch, **kwargs):
        seen.update(kwargs)
        return result

    monkeypatch.setattr(plan_main, "sync_checkout_ff", stub)
    return seen


def _run_main(tmp_path):
    checkout = tmp_path / "plain"
    checkout.mkdir()
    brief = tmp_path / "brief.json"
    brief.write_text(
        ProgramBrief(
            goal="Ship the widget",
            config_answers={"program": "widget-program", "checkout": str(checkout)},
        ).model_dump_json()
    )
    engine = make_engine(f"sqlite:///{tmp_path}/cli.db")
    init_db(engine)
    ledger = EventLedger(tmp_path / "events.jsonl")
    captured: list = []
    code = main(
        ["run", "--brief", str(brief)],
        transport=_transport(_plan_json(), _approved_json()),
        plane_client=_client(_handler(), captured),
        engine=engine,
        ledger=ledger,
    )
    return code, captured, ledger


@pytest.mark.usefixtures("plane_board")
def test_main_refuses_on_resync_failure(guard_env, tmp_path):
    """With the knob on, main passes lock_resync=True and a REFUSED_LOCK_RESYNC
    outcome stops planning on the existing refusal route (exit 1, nothing persisted,
    no planned-against event). SIMULATION E14 / scenario 5."""
    guard_env.setenv("PLANNING_CHECKOUT_LOCK_RESYNC", "true")
    reset_config()
    seen = _stub_guard(guard_env, CheckoutSyncResult(
        REFUSED_LOCK_RESYNC, "new", "locked env re-sync failed: install_nonzero_exit"))
    code, captured, ledger = _run_main(tmp_path)
    assert code == 1
    assert captured == []
    assert seen["lock_resync"] is True
    assert event_planning_planned_against_commit not in [r["kind"] for r in ledger.read()]


@pytest.mark.usefixtures("plane_board")
def test_main_passes_knob_on_by_default(guard_env, tmp_path):
    """With the knob unset, main passes lock_resync=True to the guard.
    SIMULATION E14 / scenario 5."""
    seen = _stub_guard(guard_env, CheckoutSyncResult(ALREADY_CURRENT, "sha", ""))
    _run_main(tmp_path)
    assert seen["lock_resync"] is True


@pytest.mark.usefixtures("plane_board")
def test_main_passes_knob_off(guard_env, tmp_path):
    """An explicit off value makes main pass lock_resync=False to the guard.
    SIMULATION E14 / scenario 5."""
    guard_env.setenv("PLANNING_CHECKOUT_LOCK_RESYNC", "false")
    reset_config()
    seen = _stub_guard(guard_env, CheckoutSyncResult(ALREADY_CURRENT, "sha", ""))
    _run_main(tmp_path)
    assert seen["lock_resync"] is False


@pytest.mark.usefixtures("plane_board")
def test_main_default_on_resyncs_lock_change(guard_env, tmp_path):
    """With the knob UNSET, main's guard re-syncs a uv.lock change crossed by the
    fast-forward: the resync runs once and checkout_lock_resynced reaches the ledger.
    SIMULATION E14 / scenario 5."""
    resync = _FakeResync()

    def guard(checkout_path, branch, **kwargs):
        return sync_checkout_ff(
            checkout_path, branch, run_git=_FakeGit(lock_changed=True), resync=resync,
            **kwargs)

    guard_env.setattr(plan_main, "sync_checkout_ff", guard)
    _code, _captured, ledger = _run_main(tmp_path)
    assert resync.calls == [tmp_path / "plain"]
    assert event_checkout_lock_resynced in [r["kind"] for r in ledger.read()]
