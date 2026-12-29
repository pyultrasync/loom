"""battery-binding-from-brief — pure resolver. SIMULATION B60 (battery gate on
program completion): config that can silently be absent is the disease; absence
must be a first-class, evidenced value, never a default binding."""
import pytest

from loom.battery_binding import BatteryBinding, MissingConfig, resolve_battery_binding

pytestmark = pytest.mark.unit


def test_brief_resolves_clean_bound():
    r = resolve_battery_binding(brief_program="loom-obs", brief_repo="/repos/loom")
    assert r == BatteryBinding(
        status="bound",
        program_id="loom-obs",
        repo_path="/repos/loom",
        sources_consulted=["brief"],
    )


def test_brief_absent_env_unset_unbound_with_evidence():
    r = resolve_battery_binding(brief_program=None, brief_repo=None)
    assert r.status == "unbound"
    assert r.program_id == "" and r.repo_path == ""
    assert r.sources_consulted == ["brief", "env_fallback"]
    assert r.missing == [
        MissingConfig(source="brief", field="program"),
        MissingConfig(source="env_fallback", field="program"),
        MissingConfig(source="brief", field="repo"),
        MissingConfig(source="env_fallback", field="repo"),
    ]


def test_env_fallback_recorded_and_bound():
    r = resolve_battery_binding(
        brief_program=None, brief_repo=None,
        env_program="env-prog", env_repo="/env/repo",
    )
    assert r == BatteryBinding(
        status="bound",
        program_id="env-prog",
        repo_path="/env/repo",
        sources_consulted=["brief", "env_fallback"],
    )


def test_degenerate_empty_slug_unbound_no_exception():
    r = resolve_battery_binding(brief_program="", brief_repo="/repos/loom")
    assert r.status == "unbound"
    assert MissingConfig(source="brief", field="program") in r.missing
    assert MissingConfig(source="env_fallback", field="program") in r.missing


def test_degenerate_whitespace_repo_unbound_no_exception():
    r = resolve_battery_binding(brief_program="loom-obs", brief_repo="   ")
    assert r.status == "unbound"
    assert r.missing == [
        MissingConfig(source="brief", field="repo"),
        MissingConfig(source="env_fallback", field="repo"),
    ]
    assert r.sources_consulted == ["brief", "env_fallback"]


def test_brief_wins_over_env_when_both_present():
    r = resolve_battery_binding(
        brief_program="brief-prog", brief_repo="/brief/repo",
        env_program="env-prog", env_repo="/env/repo",
    )
    assert r.program_id == "brief-prog" and r.repo_path == "/brief/repo"
    assert r.sources_consulted == ["brief"] and r.missing == []
