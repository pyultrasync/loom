"""BOOT_SWITCH_REPORT (default-on; explicit false/0/no/off = off) — SIMULATION observability lens (B48
no-silent-seams): each start with the knob on records every bool switch's on/off
state and appends ONE typed event naming the switches that changed since the
previous start with the knob on. Hermetic: tmp_path state dir, monkeypatched env."""

import ast
import inspect
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from loom import bool_settings, liveness
from loom.bool_settings import (
    BOOL_READER_RULES,
    changed_switches,
    record_replaced_detail,
    states_changed_detail,
    switch_states,
    valid_switch_record,
)
from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_bool_switch_record_replaced,
    event_bool_switch_record_write_failed,
    event_bool_switch_states_changed,
)
from loom.server import app as app_mod

pytestmark = pytest.mark.unit

CHANGED = event_bool_switch_states_changed
REPLACED = event_bool_switch_record_replaced
WRITE_FAILED = event_bool_switch_record_write_failed


@pytest.fixture
def env(monkeypatch):
    for key in BOOL_READER_RULES:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def _cfg(tmp_path, on=True):
    return SimpleNamespace(boot_switch_report=on, graph_checkpoint_path=tmp_path / "ck.sqlite")


def _start(tmp_path, on=True):
    ledger = EventLedger(tmp_path / "events.jsonl")
    seen = len(ledger.read())
    app_mod._record_boot_switch_states(_cfg(tmp_path, on), ledger)
    return [r for r in ledger.read()[seen:] if r["kind"] in (CHANGED, REPLACED)]


def _record(tmp_path) -> Path:
    return tmp_path / "bool_switch_states.json"


def _only(evs, kind):
    assert [e["kind"] for e in evs] == [kind]
    assert evs[0]["run_id"] == bool_settings.BOOL_SETTINGS_REPORT_RUN_ID
    return evs[0]["detail"]


def test_boot_switch_report_off_writes_nothing(env, tmp_path):
    """B48: knob off = no file created, no event."""
    assert _start(tmp_path, on=False) == []
    assert not _record(tmp_path).exists()
    assert not (tmp_path / "events.jsonl").exists()


@pytest.mark.parametrize("content", [b"{not json", b"", b"\xff\xfe\x00", b'["x"]', b'{"A": 1}'])
def test_knob_off_leaves_existing_record_untouched(env, tmp_path, content):
    """B48: knob off never reads, rewrites or deletes a record, even a corrupt one."""
    rec = _record(tmp_path)
    rec.write_bytes(content)
    before = rec.stat().st_mtime_ns
    assert _start(tmp_path, on=False) == []
    assert rec.read_bytes() == content
    assert rec.stat().st_mtime_ns == before
    assert not (tmp_path / "events.jsonl").exists()


def test_first_start_writes_sorted_record_without_event(env, tmp_path):
    """B48: a missing record is the first start — recorded, no event."""
    assert _start(tmp_path) == []
    text = _record(tmp_path).read_text()
    data = json.loads(text)
    assert set(data) == set(BOOL_READER_RULES)
    assert text == json.dumps(data, sort_keys=True)
    assert data["BOOT_SWITCH_REPORT"] is True
    assert not (tmp_path / "bool_switch_states.json.tmp").exists()


def test_boot_unchanged_switches_silent(env, tmp_path):
    """B48: no flip, no event."""
    _start(tmp_path)
    assert _start(tmp_path) == []


def test_boot_names_flipped_switch(env, tmp_path):
    """B48: exactly one changed event, names only (no values, no counts)."""
    _start(tmp_path)
    env.setenv("PROGRAM_DURABLE_HALT", "false")
    assert _only(_start(tmp_path), CHANGED) == {"changed": ["PROGRAM_DURABLE_HALT"]}
    assert _start(tmp_path) == []  # record was updated


def test_flip_back_is_named_again(env, tmp_path):
    """B48: the reverse flip is named too."""
    env.setenv("PROGRAM_DURABLE_HALT", "false")
    _start(tmp_path)
    env.delenv("PROGRAM_DURABLE_HALT")
    assert _only(_start(tmp_path), CHANGED) == {"changed": ["PROGRAM_DURABLE_HALT"]}


@pytest.mark.parametrize("name", ["LOOM_SELF_DEPLOY", "COOKIE_SECURE", "RECONCILER_SUBSTRATE_REPAUSE",
                                  "BOOT_SWITCH_REPORT"])
def test_default_on_setting_flips(env, tmp_path, name):
    """B48: unset reads on for a default-on setting, so unset->'false' is named,
    'false'->unset is named, and unset->'true' is not."""
    _start(tmp_path)
    assert json.loads(_record(tmp_path).read_text())[name] is True
    env.setenv(name, "true")
    assert _start(tmp_path) == []
    env.delenv(name)
    assert _start(tmp_path) == []
    env.setenv(name, "false")
    assert _only(_start(tmp_path), CHANGED) == {"changed": [name]}
    env.delenv(name)
    assert _only(_start(tmp_path), CHANGED) == {"changed": [name]}


def test_unset_defaults_use_the_real_readers(env):
    """B48: the unset mapping agrees with every real reader / Config default."""
    d = app_mod._unset_switch_defaults()
    assert set(d) == set(BOOL_READER_RULES)
    assert d["LOOM_SELF_DEPLOY"] is True
    assert d["LOOM_INTEGRATION_PROBES"] is False
    assert d["DRAIN_RESTART_EXECUTOR"] is False
    assert d["COOKIE_SECURE"] is True and d["RECONCILER_SUBSTRATE_REPAUSE"] is True
    assert d["BOOT_SWITCH_REPORT"] is True
    assert liveness._self_deploy_enabled() is True


@pytest.mark.parametrize("content", [b"{not json", b"", b"\xff\xfe\x00\xc3("])
def test_unreadable_record_is_replaced_with_one_event(env, tmp_path, content):
    """B48: invalid JSON, empty and non-UTF-8 files = one replaced event, record rewritten."""
    _record(tmp_path).write_bytes(content)
    assert _only(_start(tmp_path), REPLACED) == {"reason": "unreadable"}
    assert set(json.loads(_record(tmp_path).read_text())) == set(BOOL_READER_RULES)
    assert _start(tmp_path) == []


@pytest.mark.parametrize("content", [b'["a"]', b'{"A": 1}', b'{"A": "true"}', b'{"A": null}',
                                     b'{"A": 0}', b"3", b"null"])
def test_malformed_record_is_replaced_with_one_event(env, tmp_path, content):
    """B48: valid JSON of the wrong shape = one replaced event (malformed), never also changed."""
    _record(tmp_path).write_bytes(content)
    assert _only(_start(tmp_path), REPLACED) == {"reason": "malformed"}
    assert _start(tmp_path) == []


def test_record_that_is_a_directory_is_unreadable(env, tmp_path):
    """B48: a record path that cannot be opened is unreadable; the failed rewrite does not crash."""
    _record(tmp_path).mkdir()
    assert _only(_start(tmp_path), REPLACED) == {"reason": "unreadable"}
    assert _record(tmp_path).is_dir()
    assert not (tmp_path / "bool_switch_states.json.tmp").exists()


def test_stale_record_semantics(env, tmp_path):
    """B48: flips made while the knob was off are named by the next on-start."""
    _start(tmp_path)
    env.setenv("PROGRAM_DURABLE_HALT", "false")
    env.setenv("SHIP_RETRY_REUSE_PR", "false")
    env.setenv("LOOM_SELF_DEPLOY", "off")
    before = _record(tmp_path).read_bytes()
    assert _start(tmp_path, on=False) == []
    assert _record(tmp_path).read_bytes() == before
    assert _only(_start(tmp_path), CHANGED) == {
        "changed": ["LOOM_SELF_DEPLOY", "PROGRAM_DURABLE_HALT", "SHIP_RETRY_REUSE_PR"]}


def test_ledger_append_failure_propagates_and_keeps_old_record(env, tmp_path):
    """B48: an append that raises propagates and the record is NOT rewritten."""
    _start(tmp_path)
    old = _record(tmp_path).read_bytes()
    env.setenv("PROGRAM_DURABLE_HALT", "false")

    class Boom(EventLedger):
        def append(self, **kw):
            raise RuntimeError("ledger down")

    with pytest.raises(RuntimeError):
        app_mod._record_boot_switch_states(_cfg(tmp_path), Boom(tmp_path / "events.jsonl"))
    assert _record(tmp_path).read_bytes() == old
    assert not (tmp_path / "bool_switch_states.json.tmp").exists()


def test_record_write_failure_is_swallowed_and_event_stays(env, tmp_path):
    """B48: an OSError while writing the record is swallowed, leaves no .tmp, keeps the event."""
    _start(tmp_path)
    env.setenv("PROGRAM_DURABLE_HALT", "false")
    ledger = EventLedger(tmp_path / "events.jsonl")

    def boom(*_a, **_k):
        raise OSError("disk full")

    with env.context() as m:
        m.setattr(os, "replace", boom)
        app_mod._record_boot_switch_states(_cfg(tmp_path), ledger)
    assert not (tmp_path / "bool_switch_states.json.tmp").exists()
    assert [r["detail"] for r in ledger.read() if r["kind"] == CHANGED] == [
        {"changed": ["PROGRAM_DURABLE_HALT"]}]


def test_record_dir_creation_failure_is_swallowed(env, tmp_path):
    """B48: an unwritable state dir does not crash the start."""
    blocker = tmp_path / "blocked"
    blocker.write_text("file, not dir")
    cfg = SimpleNamespace(boot_switch_report=True, graph_checkpoint_path=blocker / "sub" / "ck.sqlite")
    app_mod._record_boot_switch_states(cfg, EventLedger(tmp_path / "events.jsonl"))


def _write_failed(ledger):
    return [r for r in ledger.read() if r["kind"] == WRITE_FAILED]


def test_record_write_failure_emits_one_typed_event(env, tmp_path):
    """B48: a raising os.replace is reported by exactly one typed event; the start does not raise."""
    ledger = EventLedger(tmp_path / "events.jsonl")

    def boom(*_a, **_k):
        raise PermissionError("denied")

    with env.context() as m:
        m.setattr(os, "replace", boom)
        app_mod._record_boot_switch_states(_cfg(tmp_path), ledger)
    evs = _write_failed(ledger)
    assert len(evs) == 1
    assert evs[0]["run_id"] == bool_settings.BOOL_SETTINGS_REPORT_RUN_ID
    assert evs[0]["detail"]["reason"]
    assert evs[0]["detail"]["path"] == str(_record(tmp_path))
    assert not _record(tmp_path).exists()
    assert not (tmp_path / "bool_switch_states.json.tmp").exists()


def test_record_dir_creation_failure_emits_one_typed_event(env, tmp_path):
    """B48: a real unwritable state dir (parent is a file) yields exactly one event, no raise."""
    blocker = tmp_path / "blocked"
    blocker.write_text("file, not dir")
    cfg = SimpleNamespace(boot_switch_report=True, graph_checkpoint_path=blocker / "sub" / "ck.sqlite")
    ledger = EventLedger(tmp_path / "events.jsonl")
    app_mod._record_boot_switch_states(cfg, ledger)
    evs = _write_failed(ledger)
    assert len(evs) == 1
    assert evs[0]["detail"]["reason"]


def test_successful_write_emits_no_write_failed_event(env, tmp_path):
    """B48: a good write emits zero write-failure events and records as before."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    app_mod._record_boot_switch_states(_cfg(tmp_path), ledger)
    assert _write_failed(ledger) == []
    assert json.loads(_record(tmp_path).read_text()) == json.loads(
        json.dumps(switch_states(dict(os.environ), app_mod._unset_switch_defaults())))


def test_knob_off_never_writes_or_emits_write_failed(env, tmp_path):
    """B48: knob off = no write attempted (os.replace never called), no event."""
    calls = []
    with env.context() as m:
        m.setattr(os, "replace", lambda *a, **k: calls.append(a))
        assert _start(tmp_path, on=False) == []
    assert calls == []
    assert not _record(tmp_path).exists()
    assert not (tmp_path / "events.jsonl").exists()


def test_switch_states_pure():
    """B48: set names use the rule, unset names the supplied default; keys == rule keys."""
    defaults = {k: False for k in BOOL_READER_RULES}
    defaults["LOOM_SELF_DEPLOY"] = True
    out = switch_states({"PROGRAM_DURABLE_HALT": "true", "LOOM_SELF_DEPLOY": "off",
                         "COOKIE_SECURE": "weird", "NOT_A_SWITCH": "true"}, defaults)
    assert set(out) == set(BOOL_READER_RULES)
    assert out["PROGRAM_DURABLE_HALT"] is True
    assert out["LOOM_SELF_DEPLOY"] is False  # set 'off' beats unset default True
    assert out["COOKIE_SECURE"] is True  # strict-not-false: unrecognized reads on
    assert out["SHIP_RETRY_REUSE_PR"] is False
    assert all(type(v) is bool for v in out.values())


def test_valid_switch_record():
    """B48: only a dict of real bools is valid (0/1 are ints)."""
    assert valid_switch_record({}) and valid_switch_record({"A": True, "B": False})
    for bad in ([], None, "x", 1, {"A": 1}, {"A": 0}, {"A": "true"}, {"A": None}, {"A": True, "B": 1}):
        assert not valid_switch_record(bad), bad


def test_changed_switches():
    """B48: differing values count; new-and-on counts; new-and-off and previous-only do not; sorted."""
    prev = {"B": True, "A": False, "GONE": True, "SAME": True}
    cur = {"B": False, "A": True, "SAME": True, "NEW_ON": True, "NEW_OFF": False}
    assert changed_switches(prev, cur) == ["A", "B", "NEW_ON"]
    assert changed_switches({}, {"X": False}) == []
    assert changed_switches({"X": True}, {}) == []


def test_detail_builders():
    """B48: event details carry names only / a restricted reason."""
    assert states_changed_detail(["B", "A"]) == {"changed": ["A", "B"]}
    assert record_replaced_detail("unreadable") == {"reason": "unreadable"}
    assert record_replaced_detail("malformed") == {"reason": "malformed"}
    with pytest.raises(ValueError):
        record_replaced_detail("other")


def test_compared_names_are_the_reader_rules():
    """B48: the compared names are exactly BOOL_READER_RULES and include the knob."""
    assert "BOOT_SWITCH_REPORT" in BOOL_READER_RULES
    assert set(switch_states({}, {k: False for k in BOOL_READER_RULES})) == set(BOOL_READER_RULES)


def test_bool_settings_stays_pure():
    """B48: bool_settings never reads os.environ."""
    tree = ast.parse(inspect.getsource(bool_settings))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    imports = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert "os" not in names | imports
    assert "environ" not in {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}


def _boot(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/c.db")
    monkeypatch.setenv("LOOM_SECRET_KEY", "0" * 64)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ck.sqlite"))
    monkeypatch.setenv("GITHUB_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr("loom.config.load_dotenv", lambda: None)
    monkeypatch.setattr(liveness, "record_startup_sha", lambda **_: None)
    reset_config()
    try:
        app_mod.app_from_config()
    finally:
        reset_config()
    return [r for r in EventLedger(tmp_path / "events.jsonl").read() if r["kind"] in (CHANGED, REPLACED)]


def test_app_from_config_wiring_end_to_end(env, tmp_path):
    """B48: the production boot path records, then names a flip; knob off does nothing."""
    env.setenv("BOOT_SWITCH_REPORT", "false")  # pin the old off default explicitly
    assert _boot(env, tmp_path) == []
    assert not _record(tmp_path).exists()
    env.setenv("BOOT_SWITCH_REPORT", "true")
    assert _boot(env, tmp_path) == []
    assert json.loads(_record(tmp_path).read_text())["BOOT_SWITCH_REPORT"] is True
    env.setenv("PROGRAM_DURABLE_HALT", "false")
    evs = _boot(env, tmp_path)
    assert _only(evs, CHANGED) == {"changed": ["PROGRAM_DURABLE_HALT"]}


def test_boot_switch_report_reader_default_on(env):
    """B48: unset/blank read on; explicit false/0/no/off (any case, padded) read off."""
    from loom.config import Config
    assert Config().boot_switch_report is True
    for raw in ("", "  ", "true", "1", "yes", "on"):
        env.setenv("BOOT_SWITCH_REPORT", raw)
        assert Config().boot_switch_report is True, raw
    for raw in ("false", "0", "no", "off", " OFF ", "False"):
        env.setenv("BOOT_SWITCH_REPORT", raw)
        assert Config().boot_switch_report is False, raw


def test_boot_switch_report_rule_matches_reader(env):
    """B48: the reader rule agrees with Config for every probe value and recognizes off words."""
    from loom.config import Config
    rule = BOOL_READER_RULES["BOOT_SWITCH_REPORT"]
    for raw in ("", "true", "on", "false", "0", "no", "off", " Off "):
        env.setenv("BOOT_SWITCH_REPORT", raw)
        assert rule.reads_on(raw) is Config().boot_switch_report, raw
        assert rule.recognizes(raw), raw


def test_app_from_config_unset_knob_reports_by_default(env, tmp_path):
    """B48: BOOT_SWITCH_REPORT unset — the production boot records states, then names a flip."""
    assert _boot(env, tmp_path) == []
    assert json.loads(_record(tmp_path).read_text())["BOOT_SWITCH_REPORT"] is True
    env.setenv("PROGRAM_DURABLE_HALT", "false")
    assert _only(_boot(env, tmp_path), CHANGED) == {"changed": ["PROGRAM_DURABLE_HALT"]}


@pytest.mark.parametrize("raw", ["false", "0", "no", "off"])
def test_app_from_config_explicit_off_restores_no_report(env, tmp_path, raw):
    """B48: an explicit off value restores the earlier behaviour — no record, no event."""
    env.setenv("BOOT_SWITCH_REPORT", raw)
    assert _boot(env, tmp_path) == []
    assert not _record(tmp_path).exists()
