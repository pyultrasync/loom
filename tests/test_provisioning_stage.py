"""Provisioning-stage deaths classify ENVIRONMENT, never work (SIMULATION E14).

Regression run f7ff6f26: died before any implementation work (no mirror, no
workspace) yet classified 'work'. A death in provisioning is the ENVIRONMENT's
fault by STAGE, independent of the underlying exception type. Hermetic:
build_failure_record + graph._provision_ws with an injected seam that raises —
no network, no real subprocess, no clock.
"""
from __future__ import annotations

import pytest

from loom.core.failures import PROVISIONING_STAGES, build_failure_record
from loom.core.graph import GraphDeps, ProvisioningStageError, _provision_ws
from loom.workspace.git import GitError

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("stage", sorted(PROVISIONING_STAGES))
def test_provisioning_stage_record_is_environment_with_rule(stage):
    """success_criteria #2/#3: a provisioning-stage record is ENVIRONMENT, names the
    provisioning-stage rule, carries the stage + error evidence — never work."""
    exc = GitError(["clone"], 128, "fatal: repository not found")
    rec = build_failure_record(run_id="r1", stage=stage, traceback_text=str(exc),
                               provisioning={}, exc=exc)
    assert rec.stage == stage
    assert rec.failure_class == "environment"
    assert rec.classifying_rule == "provisioning-stage:environment"
    assert "repository not found" in rec.error_tail


def test_non_provisioning_stage_keeps_by_exception_class():
    """Regression guard: the override is provisioning-scoped — a non-provisioning
    stage still classifies by exception (a conflict GitError → work)."""
    exc = GitError(["cherry-pick"], 1, "error: could not apply abc123")
    rec = build_failure_record(run_id="r1", stage="wave_gate", traceback_text=str(exc),
                               provisioning={}, exc=exc)
    assert rec.failure_class == "work"
    assert rec.classifying_rule == "git-error:conflict-or-nonff"


def test_provision_ws_tags_any_failure_with_provision_stage():
    """success_criteria #1: the provisioning code path reports a provisioning stage
    on failure — even a NON-GitError death (f7ff6f26's real case) is tagged, so the
    terminal handler classifies it environment instead of work."""
    def boom(**kw):
        raise RuntimeError("mirror store unreachable")

    deps = GraphDeps(plane=None, engine=None,
                     run_agent=lambda *a, **k: None, provision=boom)
    state = {"repo_url": "https://github.com/acme/demo",
             "user_id": "u1", "run_id": "r1"}
    with pytest.raises(ProvisioningStageError) as ei:
        _provision_ws(deps, state, "p1")
    assert ei.value.stage == "provision"
    assert isinstance(ei.value.__cause__, RuntimeError)
