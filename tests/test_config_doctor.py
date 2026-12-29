from pathlib import Path

import pytest
from sqlmodel import Session as DBSession

from loom.core.config_doctor import (
    B55_COHERENCE,
    B55_UNDECLARED_READER,
    B55_ZERO_READER,
    VAULT_EMPTY_WARNING,
    coherence_failures,
    config_env_reads,
    deploy_host_port_values,
    registry_knobs,
    run_config_coherence,
    secret_knob_names,
    undeclared_reader_failures,
    undeclared_reader_report,
    vault_emptiness_warnings,
    zero_reader_failures,
)
from loom.storage import AuthSession, UserSecret, init_db, make_engine

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.unit


def test_zero_reader_knob_fails():
    """E13/E14: a knob with no code reader surfaces as a B55_ZERO_READER failure."""
    knobs = {"FOO_BAR": {"default": "x"}, "PRESENT": {"default": "y"}}
    readers = {"PRESENT"}
    assert zero_reader_failures(knobs, readers) == [f"{B55_ZERO_READER}: FOO_BAR"]


def test_all_knobs_have_reader_passes():
    """E13/E14: all knobs present in readers yields no failures."""
    assert zero_reader_failures({"A": {}, "B": {}}, {"A", "B", "C"}) == []


def test_dd_20260807_server_host_disagreement_fails(tmp_path):
    """E13/E14: DD-2026-08-07 captured shape — env-registry 0.0.0.0 vs deploy 127.0.0.1 surfaces a B55_COHERENCE failure."""
    (tmp_path / "env-registry.yaml").write_text(
        "knobs:\n"
        '  SERVER_HOST: {purpose: test, type: str, default: "0.0.0.0", secret: false, restart_scope: server}\n'
        "  SERVER_PORT: {purpose: test, type: int, default: 5757, secret: false, restart_scope: server}\n"
    )
    (tmp_path / "catalog.yaml").write_text(
        "services:\n"
        "  loom-server:\n"
        '    start: "loom serve --host 127.0.0.1 --port 5757"\n'
        "    health: []\n"
    )
    plist_dir = tmp_path / "deploy" / "launchd"
    plist_dir.mkdir(parents=True)
    (plist_dir / "com.loom.server.plist").write_text(
        "ProgramArguments loom serve --host 127.0.0.1 --port 5757\n"
    )
    failures = run_config_coherence(tmp_path)
    assert any(
        B55_COHERENCE in f and "SERVER_HOST" in f and "0.0.0.0" in f and "127.0.0.1" in f
        for f in failures
    )


def test_agreement_passes(tmp_path):
    """E13/E14: when env-registry default matches deployed value, coherence_failures is empty."""
    (tmp_path / "env-registry.yaml").write_text(
        "knobs:\n"
        '  SERVER_HOST: {purpose: test, type: str, default: "127.0.0.1", secret: false, restart_scope: server}\n'
        "  SERVER_PORT: {purpose: test, type: int, default: 5757, secret: false, restart_scope: server}\n"
    )
    (tmp_path / "catalog.yaml").write_text(
        "services:\n"
        "  loom-server:\n"
        '    start: "loom serve --host 127.0.0.1 --port 5757"\n'
        "    health: []\n"
    )
    plist_dir = tmp_path / "deploy" / "launchd"
    plist_dir.mkdir(parents=True)
    (plist_dir / "com.loom.server.plist").write_text(
        "ProgramArguments loom serve --host 127.0.0.1 --port 5757\n"
    )
    assert coherence_failures(
        registry_knobs(tmp_path / "env-registry.yaml"),
        deploy_host_port_values(tmp_path / "catalog.yaml", tmp_path / "deploy" / "launchd"),
    ) == []


def test_degenerate_missing_registry(tmp_path):
    """E13/E14: absent registry is non-crash and returns empty knobs."""
    assert registry_knobs(tmp_path / "nonexistent.yaml") == {}
    assert run_config_coherence(tmp_path) == []


def test_degenerate_empty_knobs():
    """E13/E14: empty knobs dict yields no zero-reader failures."""
    assert zero_reader_failures({}, {"ANYTHING"}) == []


def test_degenerate_no_start_command(tmp_path):
    """E13/E14: catalog service with no start key contributes no deploy values."""
    (tmp_path / "catalog.yaml").write_text(
        "services:\n"
        "  loom-server:\n"
        "    health: []\n"
    )
    assert deploy_host_port_values(tmp_path / "catalog.yaml", tmp_path / "nonexistent_plist_dir") == []


def test_degenerate_missing_plist_dir(tmp_path):
    """E13/E14: missing plist directory is non-crash and contributes nothing."""
    (tmp_path / "catalog.yaml").write_text(
        "services:\n"
        "  loom-server:\n"
        '    start: "serve --host 0.0.0.0"\n'
        "    health: []\n"
    )
    result = deploy_host_port_values(tmp_path / "catalog.yaml", tmp_path / "no_dir")
    assert result is not None
    assert result == [("catalog:loom-server", "SERVER_HOST", "0.0.0.0")]


def test_real_repo_is_coherent():
    """E13/E14: live CI gate — the real repo must have no B55 failures (zero-reader and host/port coherence)."""
    assert run_config_coherence(ROOT) == []


_SECRET_KNOBS = {
    "LOOM_SECRET_KEY": {"secret": True},
    "PLANE_API_TOKEN": {"secret": True},
    "SERVER_HOST": {"secret": False},
}


def _vault_engine(tmp_path, sessions, secrets):
    """sessions: [(user_id, expires_ts)]; secrets: [(user_id, name)]."""
    eng = make_engine(f"sqlite:///{tmp_path}/vault.db")
    init_db(eng)
    with DBSession(eng) as db:
        for uid, exp in sessions:
            db.add(AuthSession(token_hash=f"h-{uid}-{exp}", user_id=uid, expires_ts=exp))
        for uid, name in secrets:
            db.add(UserSecret(user_id=uid, name=name, ciphertext="x"))
        db.commit()
    return eng


def test_secret_knob_names_filters_on_secret_flag():
    """E13/E14: only knobs with secret: true are secrets-class; degenerate {} -> []."""
    assert secret_knob_names(_SECRET_KNOBS) == ["LOOM_SECRET_KEY", "PLANE_API_TOKEN"]
    assert secret_knob_names({}) == []


def test_active_user_zero_vaulted_rows_warns(tmp_path):
    """E13/E14: active user (live session) with zero UserSecret rows while secrets-class knobs declared -> one WARN naming the user and knobs."""
    eng = _vault_engine(tmp_path, [("a1775a5c", 2000.0)], [])
    out = vault_emptiness_warnings(_SECRET_KNOBS, eng, now=1000.0)
    assert len(out) == 1
    assert VAULT_EMPTY_WARNING in out[0]
    assert "a1775a5c" in out[0]
    assert "LOOM_SECRET_KEY" in out[0] and "PLANE_API_TOKEN" in out[0]


def test_active_user_with_vaulted_row_no_warn(tmp_path):
    """E13/E14: active user owning a UserSecret row -> no warning."""
    eng = _vault_engine(tmp_path, [("a1775a5c", 2000.0)], [("a1775a5c", "github_token")])
    assert vault_emptiness_warnings(_SECRET_KNOBS, eng, now=1000.0) == []


def test_no_secret_class_knobs_no_warn(tmp_path):
    """E13/E14: degenerate — registry declares no secrets-class knob -> [] even with an empty-vault active user."""
    eng = _vault_engine(tmp_path, [("a1775a5c", 2000.0)], [])
    assert vault_emptiness_warnings({"SERVER_HOST": {"secret": False}}, eng, now=1000.0) == []


def test_offboarded_or_expired_user_no_warn(tmp_path):
    """E13/E14: degenerate — a user whose only session is expired (offboarded: sessions revoked) is not active -> no warning."""
    eng = _vault_engine(tmp_path, [("gone", 500.0)], [])
    assert vault_emptiness_warnings(_SECRET_KNOBS, eng, now=1000.0) == []


def test_absent_tables_no_crash(tmp_path):
    """E13/E14: degenerate — DB with no schema (tables absent) -> [] and no crash."""
    eng = make_engine(f"sqlite:///{tmp_path}/empty.db")
    assert vault_emptiness_warnings(_SECRET_KNOBS, eng, now=1000.0) == []


def test_undeclared_reader_named():
    """E13/E14: a knob config.py reads but the registry does not declare is named."""
    assert undeclared_reader_failures({"KNOWN", "SILENT_KNOB"}, {"KNOWN": {"default": "x"}}) == [
        f"{B55_UNDECLARED_READER}: SILENT_KNOB"
    ]


def test_declared_reader_is_silent():
    """E13/E14: a knob both read and declared is never named."""
    assert undeclared_reader_failures({"A", "B"}, {"A": {}, "B": {}}) == []


def test_config_env_reads_extracts_only_env_calls(tmp_path):
    """E13/E14: AST walk collects only _env*() literal knob names; non-reader calls excluded; missing file -> set()."""
    cfg = tmp_path / "config.py"
    cfg.write_text(
        "def _env(n, d): ...\n"
        "def _env_int(n, d): ...\n"
        "X = _env('ALPHA', 'a')\n"
        "Y = _env_int('BETA', 1)\n"
        "Z = other('GAMMA')\n"
    )
    assert config_env_reads(cfg) == {"ALPHA", "BETA"}
    assert config_env_reads(tmp_path / "missing.py") == set()


def test_undeclared_reader_report_names_gap(tmp_path):
    """E13/E14: end-to-end doctor report names a read-but-undeclared knob, stays silent on a declared one."""
    (tmp_path / "loom").mkdir()
    (tmp_path / "loom" / "config.py").write_text(
        "def _env(n, d): ...\nA = _env('DECLARED', 'x')\nB = _env('MISSING', 'y')\n"
    )
    (tmp_path / "env-registry.yaml").write_text("knobs:\n  DECLARED: {default: x}\n")
    assert undeclared_reader_report(tmp_path) == [f"{B55_UNDECLARED_READER}: MISSING"]
