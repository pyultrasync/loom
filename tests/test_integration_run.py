"""B59 post-deploy integration-probe run (SIMULATION: B59 post-deploy
integration-probe scenario — after a VERIFIED self-deploy, the declared probes
tied to the change are selected exactly, run via the injected command seam, and
their pass/fail recorded as typed events; the dark knob off is fully inert).

Hermetic: a fake ``run`` seam (list-recording callable) and a real EventLedger
in tmp_path. No network, no waits.
"""
from __future__ import annotations

import shlex

import pytest

from loom import liveness
from loom.core.events import (
    EventLedger,
    event_integration_probe_failed,
    event_integration_probe_passed,
    event_integration_probe_skipped,
    event_integration_probes_selected,
)
from loom.integration_probe import RUN_END_TO_END_PROBE, IntegrationProbe
from loom.integration_run import (
    INTEGRATION_PROBE_RUN_ID,
    ProbeOutcome,
    _probe_covered_path,
    run_post_deploy_probes,
    run_probe,
    select_probes,
)
from loom.storage import RunStatus

pytestmark = pytest.mark.unit


class FakeRun:
    """List-recording fake for the (returncode, output) command seam: answers
    each command from an exact-keyed table (default answer for anything else)."""

    def __init__(self, answers=None, default=(0, "")):
        self.answers = {tuple(k): v for k, v in (answers or {}).items()}
        self.default = default
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        self.calls.append(list(cmd))
        return self.answers.get(tuple(cmd), self.default)


def test_select_exactly_the_probe_for_the_changed_file():
    assert select_probes(["loom/core/graph_main.py"]) == [RUN_END_TO_END_PROBE]
    assert select_probes(["loom/core/graph_main.py", "README.md"]) == [RUN_END_TO_END_PROBE]


def test_select_none_when_change_untouched():
    assert select_probes(["docs/BACKLOG.md"]) == []


def test_probe_covered_path_from_m_flag():
    assert _probe_covered_path(RUN_END_TO_END_PROBE) == "loom/core/graph_main.py"
    dummy = IntegrationProbe(
        name="no-m-flag",
        feature="dummy feature",
        command="python something.py",
        target="dummy target",
        expected_terminal_state=RunStatus.done,
    )
    assert _probe_covered_path(dummy) is None


def test_run_probe_pass_records_passed_event(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    fake_run = FakeRun(default=(0, ""))
    outcome = run_probe(RUN_END_TO_END_PROBE, run=fake_run, ledger=ledger)
    assert outcome.passed is True
    assert outcome.actual == RunStatus.done
    record = ledger.read()[-1]
    assert record["kind"] == event_integration_probe_passed
    assert record["detail"]["name"] == RUN_END_TO_END_PROBE.name
    assert record["detail"]["feature"] == RUN_END_TO_END_PROBE.feature


def test_run_probe_fail_records_failed_event(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    fake_run = FakeRun(default=(1, "boom"))
    outcome = run_probe(RUN_END_TO_END_PROBE, run=fake_run, ledger=ledger)
    assert outcome.passed is False
    assert outcome.actual == RunStatus.failed
    assert ledger.read()[-1]["kind"] == event_integration_probe_failed


def test_run_probe_fail_records_one_taxonomy_finding(tmp_path):
    """SIMULATION E13/E14: a failing integration probe records exactly one
    finding carrying a §6.1 taxonomy class (not an ad-hoc string)."""
    from loom.core.events import FAILURE_CLASSES
    from loom.findings import FindingsLedger
    findings = FindingsLedger(tmp_path / "findings.jsonl", now=lambda: 0.0)
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0, findings=findings)
    fake_run = FakeRun(default=(1, "boom"))
    run_probe(RUN_END_TO_END_PROBE, run=fake_run, ledger=ledger)
    rows = findings.read()
    assert len(rows) == 1
    assert rows[0].severity == "work"
    assert rows[0].class_slug.split(":")[0] in FAILURE_CLASSES
    assert rows[0].pr_or_run == INTEGRATION_PROBE_RUN_ID


def test_run_probe_pass_records_no_finding(tmp_path):
    """SIMULATION E13/E14: a passing integration probe records zero findings."""
    from loom.findings import FindingsLedger
    findings = FindingsLedger(tmp_path / "findings.jsonl", now=lambda: 0.0)
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0, findings=findings)
    fake_run = FakeRun(default=(0, ""))
    run_probe(RUN_END_TO_END_PROBE, run=fake_run, ledger=ledger)
    assert findings.read() == []


def test_post_deploy_runs_exactly_selected_and_records(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    fake_run = FakeRun(
        answers={("git", "diff", "--name-only", "old", "new"): (0, "loom/core/graph_main.py\n")},
        default=(0, "ok"),
    )
    outcomes = run_post_deploy_probes(
        run=fake_run, ledger=ledger, old_sha="old", new_sha="new", enabled=True)
    assert len(outcomes) == 1
    assert isinstance(outcomes[0], ProbeOutcome)
    assert outcomes[0].passed is True
    probe_cmd = shlex.split(RUN_END_TO_END_PROBE.command)
    assert fake_run.calls.count(probe_cmd) == 1
    records = ledger.read()
    assert [r["kind"] for r in records] == [
        event_integration_probes_selected, event_integration_probe_passed]
    assert records[0]["detail"]["selected"] == ["run-end-to-end"]
    assert records[0]["run_id"] == INTEGRATION_PROBE_RUN_ID


def test_post_deploy_change_untouched_runs_no_probe(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    fake_run = FakeRun(
        answers={("git", "diff", "--name-only", "old", "new"): (0, "docs/BACKLOG.md\n")},
        default=(0, "ok"),
    )
    outcomes = run_post_deploy_probes(
        run=fake_run, ledger=ledger, old_sha="old", new_sha="new", enabled=True)
    assert outcomes == []
    probe_cmd = shlex.split(RUN_END_TO_END_PROBE.command)
    assert probe_cmd not in fake_run.calls
    records = ledger.read()
    assert [r["kind"] for r in records] == [event_integration_probes_selected]
    assert records[0]["detail"]["selected"] == []


def test_post_deploy_no_baseline_sha_skips(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    fake_run = FakeRun()
    outcomes = run_post_deploy_probes(
        run=fake_run, ledger=ledger, old_sha=None, new_sha="new", enabled=True)
    assert outcomes == []
    record = ledger.read()[-1]
    assert record["kind"] == event_integration_probe_skipped
    assert record["detail"]["reason"] == "no-baseline-sha"


def test_disabled_is_fully_inert(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    fake_run = FakeRun()
    outcomes = run_post_deploy_probes(
        run=fake_run, ledger=ledger, old_sha="old", new_sha="new", enabled=False)
    assert outcomes == []
    assert ledger.read() == []
    assert fake_run.calls == []


def test_self_deploy_deployed_path_inert_when_knob_off(tmp_path, monkeypatch):
    """Wiring/regression lock against loom.liveness.self_deploy_check: with the
    LOOM_INTEGRATION_PROBES knob unset (default off/dark), the deployed path
    verdict is unchanged and no integration_probe_* event reaches the ledger."""
    monkeypatch.delenv("LOOM_INTEGRATION_PROBES", raising=False)
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    fake_run = FakeRun(answers={
        ("git", "fetch", "origin"): (0, ""),
        ("git", "fetch", "origin", "main"): (0, ""),
        ("git", "rev-list", "--count", "HEAD..origin/main"): (0, "1\n"),
        ("git", "rev-parse", "HEAD"): (0, "old\n"),
        ("git", "rev-parse", "origin/main"): (0, "new\n"),
        ("git", "pull", "--ff-only", "origin", "main"): (0, ""),
        ("make", "deploy-restart"): (0, ""),
    })
    liveness.write_running_sha(tmp_path, "old")
    verdict = liveness.self_deploy_check(
        run=fake_run, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger,
        enabled=True, sleep=lambda _: None, monotonic=lambda: 0.0,
        state_dir=tmp_path)
    assert verdict == liveness.SELF_DEPLOY_DEPLOYED
    assert not any(
        r["kind"].startswith("integration_probe") for r in ledger.read())
