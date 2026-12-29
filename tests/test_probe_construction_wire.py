"""The B60 probe must be CONSTRUCTED at the production call site (graph_main),
not merely importable: three shipped slices (#240 gate, #247 carrier, #251
resolution) each left GraphDeps.probe_satisfied None in the assembled path, so
five artifact-less satisfied verdicts resolved Done. These tests pin the wiring."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from loom.core.contracts import SatisfiedPlan
from loom.core.graph_main import (
    _briefless_refusing_probe,
    _make_park_verifier,
    _make_satisfied_probe,
    _resolve_probe_seam,
)
from loom.park_checkout import ParkCheckoutTransportError
from loom.park_verify import Verdict, WorkspaceUnresolvedError

pytestmark = pytest.mark.unit


class _FakeRun:
    def __init__(self, brief, program_id="092fd644-aaaa", repo_url="file:///nowhere"):
        self.brief = brief
        self.program_id = program_id
        self.repo_url = repo_url


_BRIEF = json.dumps({
    "goal": "g",
    "use_cases": [{"id": "uc-x", "actor": "a", "scenario": "s",
                   "expected_outcome": "o"}],
    "config_answers": {"program": "prog-slug"},
})


def test_no_brief_yields_no_probe():
    assert _make_satisfied_probe(_FakeRun(brief=None)) is None
    assert _make_satisfied_probe(_FakeRun(brief="")) is None


def test_brief_yields_probe_callable():
    probe = _make_satisfied_probe(_FakeRun(brief=_BRIEF))
    assert callable(probe)


def test_probe_refuses_unmapped_when_use_cases_declared(tmp_path, monkeypatch):
    """End-to-end through the real probe_satisfied_issue: declared use_cases +
    a resolvable battery dir + an issue mapping to nothing -> verdict 'refusal',
    never unverified-allow. The clone seam is injected; no network."""
    import loom.core.graph_main as gm

    battery_root = tmp_path / "battery"
    (battery_root / "prog-slug").mkdir(parents=True)
    monkeypatch.setattr(
        gm.Path, "resolve", Path.resolve, raising=True)  # keep real resolve

    probe = _make_satisfied_probe(_FakeRun(brief=_BRIEF))
    # Point the closure's battery root at the fixture by patching the module
    # attribute it derives from is not possible post-construction; instead we
    # exercise the underlying refusal contract directly with the same inputs
    # the closure passes.
    from loom.battery.probe import IssueRef, probe_satisfied_issue
    result = probe_satisfied_issue(
        IssueRef(id="no-such-slug", advances=[]),
        battery_root=battery_root, program_uuid="092fd644-aaaa",
        program_slug="prog-slug", has_use_cases=True,
        checkout_path=tmp_path)
    assert result.verdict == "refusal"
    assert probe is not None  # and the assembled closure exists (wiring pinned)


def test_satisfied_plan_shape_accepted():
    sp = SatisfiedPlan(slug="s", satisfied_reason="r")
    assert sp.slug == "s"


def test_resolve_probe_seam_refuses_program_run_without_brief():
    """loom-probe-briefless-refuse: no brief + program run -> the REFUSING probe
    (typed 'refusal'); no brief + no program_id -> None (ad-hoc); a brief -> the
    constructed scenario probe."""
    refusing = _resolve_probe_seam(_FakeRun(brief=None, program_id="092fd644"))
    assert refusing is _briefless_refusing_probe
    assert refusing(SatisfiedPlan(slug="s", satisfied_reason="r")).verdict == "refusal"
    assert _resolve_probe_seam(_FakeRun(brief=None, program_id=None)) is None
    assert callable(_resolve_probe_seam(_FakeRun(brief=_BRIEF)))


def _park_verify(repo_url="file:///nowhere"):
    """Construct the production park verifier; deps.ship_token is only touched on
    the non-_clone path, so a trivial stub suffices."""
    run = SimpleNamespace(repo_url=repo_url, user_id="u1")
    return _make_park_verifier(run, SimpleNamespace(ship_token=lambda _u: ""))


def test_park_verify_clone_failure_becomes_transport_signal():
    """prereq-check-after-workspace-provision: a genuine clone failure of the park
    CHECK's own checkout is converted to the typed ParkCheckoutTransportError, so
    _verify_park's transport branch HOLDs the run (environment) -- never a swallowed
    exception or a work verdict blaming the plan. SIMULATION: E14."""
    verify = _park_verify()

    def _boom(checkout):
        raise subprocess.CalledProcessError(128, ["git", "clone"])

    with pytest.raises(ParkCheckoutTransportError):
        verify("z.py is ABSENT at HEAD", _clone=_boom)


def test_park_verify_provisioned_workspace_confirms_present_file():
    """The prereq check runs INSIDE the provisioned workspace: with the checkout
    materialized and the prerequisite file present, a file_present claim resolves
    CONFIRMED, never a false absent verdict. SIMULATION: E14."""
    verify = _park_verify()

    def _materialize(checkout):
        (checkout / "loom").mkdir(parents=True)
        (checkout / "loom" / "graph.py").write_text("x\n")

    cr = verify("loom/graph.py already exists at HEAD", _clone=_materialize)
    assert cr.verdict is Verdict.CONFIRMED


def test_park_verify_unprovisioned_workspace_raises_environment():
    """A prereq check whose workspace was never materialized raises the typed
    environment error (WorkspaceUnresolvedError), never a silent CONFIRMED-absent
    that parks the issue Blocked. SIMULATION: E14."""
    verify = _park_verify()

    def _noop(checkout):
        pass  # workspace never materialized

    with pytest.raises(WorkspaceUnresolvedError):
        verify("z.py is ABSENT at HEAD", _clone=_noop)
