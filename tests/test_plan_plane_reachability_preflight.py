"""program-plan-plane-reachability-preflight — a SAVING `python -m loom.plan run`
(loom/plan/__main__.py:main) probes Plane once BEFORE any model call and stops with a
typed, §6.1-classified reason when Plane is unreachable; default-on behind
PLAN_PLANE_REACHABILITY_PREFLIGHT (explicit false = off; local board never probes). Hermetic: a recording transport stands in for the
planner AND the battery author (transport never called == no model token spent); THE
one Plane fake (tests.fakes.plane.FakePlane) is made unreachable by monkeypatching its
read-only probe_served; events land on an injected tmp EventLedger. SIMULATION
nearest matrix rows: scenario 5 (program-planner substrate) and E13/E14 (resource /
environment failures carry a meaning, never blamed on the work).
"""

from __future__ import annotations

import httpx
import pytest

from loom.config import Config, config, reset_config
from loom.core import preflight
from loom.core.events import (
    EventLedger,
    event_planning_plane_preflight_skipped,
    event_planning_plane_unreachable_refused,
)
from loom.core.preflight import (
    PLANE_REACH_SKIPPED_DRY_RUN,
    PLANE_REACH_SKIPPED_NO_WORKSPACE,
    PLANE_REACH_SKIPPED_SWITCH_OFF,
    PLANE_REACH_UNREACHABLE,
    check_plane_reachable,
    check_run_credentials,
)
from loom.plan.__main__ import main
from loom.plan.contracts import (
    IssueSpec,
    PlanReviewVerdict,
    ProgramBrief,
    ProgramPlan,
)
from loom.plane.client import PlaneClient
from loom.plane.schemas import PlaneAPIError
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_require_brief_checkout_off(monkeypatch):
    """REQUIRE_BRIEF_CHECKOUT defaults on (2026-11-16 rule); these briefs carry no target
    checkout, so the switch is pinned off per test to keep the checkout-less path."""
    from loom.config import reset_config
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "false")
    reset_config()


class _Recorder:
    """Planner stand-in: records calls (assert invoked / not invoked) and returns a
    canned plan+approval so planning proceeds when reached."""

    def __init__(self):
        self.calls = 0

    def __call__(self, prompt):
        self.calls += 1
        if "PLAN_REVIEWER" in prompt["system_brief"]:
            return PlanReviewVerdict(approved=True).model_dump_json()
        spec = lambda t: IssueSpec(
            title=t, need="need text", complexity="standard", model_hint="opus",
            priority="high", labels=[], acceptance=["a1"], estimate_pts=1, scope_tag="s",
        )
        plan = ProgramPlan(
            brief=ProgramBrief(goal="g", config_answers={"program": "widget-program"}),
            issues=[spec("first issue"), spec("second issue")],
            edges=[(0, 1)],
        )
        return plan.model_dump_json()


@pytest.fixture(autouse=True)
def _clean_config(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    reset_config()
    yield
    reset_config()


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/preflight.db")
    init_db(e)
    yield e
    e.dispose()


@pytest.fixture
def ledger(tmp_path):
    return EventLedger(tmp_path / "events.jsonl")


def _brief_file(tmp_path):
    p = tmp_path / "brief.json"
    p.write_text(ProgramBrief(
        goal="Ship the widget",
        config_answers={"program": "widget-program"},
    ).model_dump_json())
    return p


def _env(monkeypatch, *, switch: bool, workspace: str) -> None:
    if switch:
        monkeypatch.setenv("PLAN_PLANE_REACHABILITY_PREFLIGHT", "true")
    else:
        monkeypatch.setenv("PLAN_PLANE_REACHABILITY_PREFLIGHT", "false")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", workspace)
    reset_config()


def _unreachable_plane(monkeypatch):
    plane = FakePlane()
    probes = {"n": 0}

    def raiser(*_a, **_k):
        probes["n"] += 1
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(plane, "probe_served", raiser)
    return plane, probes


def _counting_plane(monkeypatch):
    plane = FakePlane()
    probes = {"n": 0}
    real = plane.probe_served

    def counting(*a, **k):
        probes["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(plane, "probe_served", counting)
    return plane, probes


def _plane_events(ledger):
    return [r for r in ledger.read() if r["kind"] in (
        event_planning_plane_unreachable_refused, event_planning_plane_preflight_skipped)]


@pytest.mark.usefixtures("plane_board")
def test_switch_on_unreachable_stops_before_any_model_call(
    tmp_path, engine, ledger, monkeypatch, capsys
):
    """Switch ON + workspace set + Plane unreachable on a saving run: STOPPED before any
    model call (exit 1, transport never called), probed exactly once, and a typed
    planning_plane_unreachable_refused event carries the §6.1 'resource' class — never
    'work'. SIMULATION scenario 5, E13/E14."""
    _env(monkeypatch, switch=True, workspace="ws")
    plane, probes = _unreachable_plane(monkeypatch)
    rec = _Recorder()
    code = main(["run", "--brief", str(_brief_file(tmp_path))],
                transport=rec, plane_client=plane, engine=engine, ledger=ledger)
    assert code == 1
    assert rec.calls == 0
    assert probes["n"] == 1
    assert "Plane unreachable" in capsys.readouterr().err
    refused = [r for r in ledger.read() if r["kind"] == event_planning_plane_unreachable_refused]
    assert len(refused) == 1
    detail = refused[0]["detail"]
    assert detail["failure_class"] == "resource"
    assert detail["classifying_rule"] == "isinstance:transport-resource-network-budget"
    assert detail["failure_class"] != "work"


@pytest.mark.usefixtures("plane_board")
def test_switch_on_dry_run_skips_probe(tmp_path, engine, ledger, monkeypatch):
    """Switch ON + --dry-run (nothing will be saved): no probe, planning proceeds, and
    exactly one typed skip event names the reason. SIMULATION scenario 5, E13/E14."""
    _env(monkeypatch, switch=True, workspace="ws")
    plane, probes = _unreachable_plane(monkeypatch)
    rec = _Recorder()
    code = main(["run", "--brief", str(_brief_file(tmp_path)), "--dry-run"],
                transport=rec, plane_client=plane, engine=engine, ledger=ledger)
    assert code == 0
    assert probes["n"] == 0
    assert rec.calls >= 1
    skipped = [r for r in ledger.read() if r["kind"] == event_planning_plane_preflight_skipped]
    assert len(skipped) == 1
    assert skipped[0]["detail"]["reason"] == PLANE_REACH_SKIPPED_DRY_RUN == "skipped_dry_run"


@pytest.mark.usefixtures("plane_board")
def test_switch_on_no_workspace_skips_probe(tmp_path, engine, ledger, monkeypatch):
    """Switch ON + PLANE_WORKSPACE_SLUG empty (Plane writes not configured) on a saving
    run: no probe even with an unreachable fake injected, planning proceeds, and the skip
    event reason is skipped_no_workspace. SIMULATION scenario 5, E13/E14."""
    _env(monkeypatch, switch=True, workspace="")
    plane, probes = _unreachable_plane(monkeypatch)
    rec = _Recorder()
    main(["run", "--brief", str(_brief_file(tmp_path))],
         transport=rec, plane_client=plane, engine=engine, ledger=ledger)
    assert probes["n"] == 0
    assert rec.calls >= 1
    skipped = [r for r in ledger.read() if r["kind"] == event_planning_plane_preflight_skipped]
    assert len(skipped) == 1
    assert skipped[0]["detail"]["reason"] == PLANE_REACH_SKIPPED_NO_WORKSPACE


@pytest.mark.usefixtures("plane_board")
def test_applicability_rule_is_shared(engine, monkeypatch):
    """The ONE Plane-applicability rule (plane_writes_configured) is consulted by BOTH
    the admission credential preflight and the planning reachability preflight — never
    re-implemented inline. SIMULATION scenario 5, E13/E14."""
    _env(monkeypatch, switch=True, workspace="ws")
    consulted = []

    def stub(cfg):
        consulted.append(cfg)
        return False

    monkeypatch.setattr(preflight, "plane_writes_configured", stub)
    reach = check_plane_reachable(dry_run=False, probe=lambda: None, cfg=Config())
    assert reach.verdict == PLANE_REACH_SKIPPED_NO_WORKSPACE
    assert len(consulted) == 1
    check_run_credentials(engine, "u", "/local", get_secret=lambda *_a, **_k: None)
    assert len(consulted) == 2


@pytest.mark.usefixtures("plane_board")
def test_switch_on_reachable_plans_normally(tmp_path, engine, ledger, monkeypatch):
    """Switch ON + Plane reachable (default FakePlane) on a saving run: probed once,
    planning proceeds and saves (exit 0), and no planning_plane_* event fires.
    SIMULATION scenario 5, E13/E14."""
    _env(monkeypatch, switch=True, workspace="ws")
    plane, probes = _counting_plane(monkeypatch)
    rec = _Recorder()
    code = main(["run", "--brief", str(_brief_file(tmp_path))],
                transport=rec, plane_client=plane, engine=engine, ledger=ledger)
    assert code == 0
    assert probes["n"] == 1
    assert rec.calls >= 1
    assert _plane_events(ledger) == []


@pytest.mark.usefixtures("plane_board")
def test_inertness_switch_off_unreachable_unchanged(tmp_path, engine, ledger, monkeypatch):
    """Regression-lock inertness: switch explicitly OFF (false) + an unreachable fake — byte-
    identical prior behavior: no probe, planning runs, no planning_plane_* event, and the
    function itself returns skipped_switch_off without evaluating the probe.
    SIMULATION scenario 5, E13/E14."""
    _env(monkeypatch, switch=False, workspace="ws")
    plane, probes = _unreachable_plane(monkeypatch)
    rec = _Recorder()
    main(["run", "--brief", str(_brief_file(tmp_path))],
         transport=rec, plane_client=plane, engine=engine, ledger=ledger)
    assert probes["n"] == 0
    assert rec.calls >= 1
    assert _plane_events(ledger) == []

    booms = []

    def boom():
        booms.append(1)
        raise AssertionError("probe must not run with the switch off")

    reach = check_plane_reachable(dry_run=False, probe=boom)
    assert reach.verdict == PLANE_REACH_SKIPPED_SWITCH_OFF == "skipped_switch_off"
    assert booms == []


def test_knob_defaults_on(monkeypatch):
    """PLAN_PLANE_REACHABILITY_PREFLIGHT defaults on (unset/blank), explicit off words read off.
    SIMULATION scenario 5, E13/E14."""
    monkeypatch.delenv("PLAN_PLANE_REACHABILITY_PREFLIGHT", raising=False)
    reset_config()
    assert Config().plan_plane_reachability_preflight is True
    monkeypatch.setenv("PLAN_PLANE_REACHABILITY_PREFLIGHT", "")
    reset_config()
    assert Config().plan_plane_reachability_preflight is True
    for raw in ("false", "0", "no", "off", " False "):
        monkeypatch.setenv("PLAN_PLANE_REACHABILITY_PREFLIGHT", raw)
        reset_config()
        assert Config().plan_plane_reachability_preflight is False
    monkeypatch.setenv("PLAN_PLANE_REACHABILITY_PREFLIGHT", "true")
    reset_config()
    assert Config().plan_plane_reachability_preflight is True


def _error_plane(monkeypatch, status):
    plane = FakePlane()
    probes = {"n": 0}

    def raiser(*_a, **_k):
        probes["n"] += 1
        raise PlaneAPIError(status, '{"error": "x"}')

    monkeypatch.setattr(plane, "probe_served", raiser)
    return plane, probes


@pytest.mark.usefixtures("plane_board")
def test_served_probe_success_proceeds(tmp_path, engine, ledger, monkeypatch):
    """Switch ON + the served projects-list probe answers 2xx: probed once, the webhooks
    endpoint is never touched, planning proceeds and saves (exit 0), no planning_plane_*
    event. SIMULATION scenario 5, E13/E14."""
    _env(monkeypatch, switch=True, workspace="ws")
    plane, probes = _counting_plane(monkeypatch)

    def no_webhooks(*_a, **_k):
        raise AssertionError("the probe must not call list_webhooks")

    monkeypatch.setattr(plane, "list_webhooks", no_webhooks)
    rec = _Recorder()
    code = main(["run", "--brief", str(_brief_file(tmp_path))],
                transport=rec, plane_client=plane, engine=engine, ledger=ledger)
    assert code == 0
    assert probes["n"] == 1
    assert rec.calls >= 1
    assert _plane_events(ledger) == []


def _assert_http_refusal(tmp_path, engine, ledger, monkeypatch, capsys, status):
    _env(monkeypatch, switch=True, workspace="ws")
    plane, probes = _error_plane(monkeypatch, status)
    rec = _Recorder()
    code = main(["run", "--brief", str(_brief_file(tmp_path))],
                transport=rec, plane_client=plane, engine=engine, ledger=ledger)
    assert code == 1
    assert rec.calls == 0
    assert probes["n"] == 1
    assert str(status) in capsys.readouterr().err
    refused = [r for r in ledger.read() if r["kind"] == event_planning_plane_unreachable_refused]
    assert len(refused) == 1
    detail = refused[0]["detail"]
    assert detail["http_status"] == status
    return detail


@pytest.mark.usefixtures("plane_board")
def test_http_401_refuses_typed(tmp_path, engine, ledger, monkeypatch, capsys):
    """Switch ON + the probe gets HTTP 401: STOPPED before any model call with the typed
    refusal, classified environment by the ONE §6.1 classifier. SIMULATION scenario 5,
    E13/E14."""
    detail = _assert_http_refusal(tmp_path, engine, ledger, monkeypatch, capsys, 401)
    assert detail["failure_class"] == "environment"
    assert detail["classifying_rule"] == "isinstance:plane-api:401-403-environment"


@pytest.mark.usefixtures("plane_board")
def test_http_404_refuses_typed(tmp_path, engine, ledger, monkeypatch, capsys):
    """Switch ON + the probe gets HTTP 404: STOPPED before any model call with the typed
    refusal, classified by the existing §6.1 classifier output (4xx -> work).
    SIMULATION scenario 5, E13/E14."""
    detail = _assert_http_refusal(tmp_path, engine, ledger, monkeypatch, capsys, 404)
    assert detail["failure_class"] == "work"
    assert detail["classifying_rule"] == "isinstance:plane-api:4xx-work"


@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
def test_error_reply_never_reachable(monkeypatch, status):
    """Any HTTP error reply from the probe is NEVER reachable: verdict unreachable,
    http_status carried, a §6.1 class set, no exception escapes. SIMULATION scenario 5,
    E13/E14."""
    _env(monkeypatch, switch=True, workspace="ws")

    def raiser():
        raise PlaneAPIError(status, '{"error": "x"}')

    reach = check_plane_reachable(dry_run=False, probe=raiser, cfg=config())
    assert reach.verdict == PLANE_REACH_UNREACHABLE
    assert reach.verdict != "reachable"
    assert reach.http_status == status
    assert reach.failure_class in {"transient", "resource", "environment", "work"}


def test_real_client_probe_served_hits_projects_list():
    """The real PlaneClient.probe_served GETs the served workspace projects list (never
    webhooks), returns None on 2xx, and maps a 404 to PlaneAPIError. MockTransport only.
    SIMULATION scenario 5, E13/E14."""
    seen = []

    def ok(request):
        seen.append(request)
        return httpx.Response(200, json={"count": 0, "results": [],
                                         "next_page_results": False, "next_cursor": ""})

    client = PlaneClient(base_url="http://plane.test", api_token="k",
                         workspace_slug="acme", transport=httpx.MockTransport(ok))
    try:
        assert client.probe_served() is None
    finally:
        client.close()
    assert len(seen) == 1
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/api/v1/workspaces/acme/projects/"
    assert "webhooks" not in seen[0].url.path

    def missing(_request):
        return httpx.Response(404, json={"error": "x"})

    client = PlaneClient(base_url="http://plane.test", api_token="k",
                         workspace_slug="acme", transport=httpx.MockTransport(missing))
    try:
        with pytest.raises(PlaneAPIError) as err:
            client.probe_served()
        assert err.value.status == 404
    finally:
        client.close()


@pytest.mark.usefixtures("plane_board")
def test_default_unset_probes_plane_board(tmp_path, engine, ledger, monkeypatch):
    """Switch UNSET (default-on) on the Plane board: a saving run probes Plane once, then
    plans and saves (exit 0) with no planning_plane_* event. The stubbed FakePlane means
    no network. SIMULATION scenario 5, E13/E14."""
    monkeypatch.delenv("PLAN_PLANE_REACHABILITY_PREFLIGHT", raising=False)
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "ws")
    reset_config()
    plane, probes = _counting_plane(monkeypatch)
    rec = _Recorder()
    code = main(["run", "--brief", str(_brief_file(tmp_path))],
                transport=rec, plane_client=plane, engine=engine, ledger=ledger)
    assert code == 0
    assert probes["n"] == 1
    assert rec.calls >= 1
    assert _plane_events(ledger) == []


def test_default_on_local_board_is_noop(tmp_path, engine, ledger, monkeypatch):
    """Switch UNSET (default-on) under BOARD_BACKEND=local: no Plane client is built and no
    probe runs; the preflight records exactly one skipped_local_board skip and planning
    still runs. SIMULATION E14."""
    monkeypatch.setenv("BOARD_BACKEND", "local")
    monkeypatch.delenv("PLAN_PLANE_REACHABILITY_PREFLIGHT", raising=False)
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "ws")
    reset_config()
    built = []

    def factory(*_a, **_k):
        built.append(1)
        raise AssertionError("no Plane client under the local board")

    monkeypatch.setattr("loom.plan.__main__.PlaneClient", factory)
    reach = check_plane_reachable(dry_run=False, probe=lambda: built.append(1))
    assert reach.verdict == "skipped_local_board"
    rec = _Recorder()
    main(["run", "--brief", str(_brief_file(tmp_path))],
         transport=rec, plane_client=None, engine=engine, ledger=ledger)
    assert built == []
    assert rec.calls >= 1
    skips = [r for r in ledger.read() if r["kind"] == event_planning_plane_preflight_skipped]
    assert len(skips) == 1
    assert skips[0]["detail"]["reason"] == "skipped_local_board"


def test_default_probe_client_is_closed(tmp_path, engine, ledger, monkeypatch):
    """With no injected plane_client the probe builds its own PlaneClient and always
    closes it (no connection leak), even when the probe refuses. MockTransport only.
    SIMULATION scenario 5, E13/E14."""
    monkeypatch.setenv("BOARD_BACKEND", "plane")
    _env(monkeypatch, switch=True, workspace="ws")
    closes = {"n": 0}

    class _CountingClient(PlaneClient):
        def close(self):
            closes["n"] += 1
            super().close()

    def factory(*_a, **_k):
        return _CountingClient(
            base_url="http://plane.test", api_token="k", workspace_slug="ws",
            transport=httpx.MockTransport(lambda _r: httpx.Response(404, json={"error": "x"})))

    monkeypatch.setattr("loom.plan.__main__.PlaneClient", factory)
    rec = _Recorder()
    code = main(["run", "--brief", str(_brief_file(tmp_path))],
                transport=rec, plane_client=None, engine=engine, ledger=ledger)
    assert code == 1
    assert closes["n"] == 1
