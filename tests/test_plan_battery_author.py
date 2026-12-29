"""B60 battery-authoring stage: author per-use-case scenarios + red-verify gate.
Hermetic: fake transport returns typed AuthoredScenario JSON; a fake verifier reports
red/green; scenario files + checkout live under tmp_path. No network, no real model.
SIMULATION nearest matrix row: scenario 5 (the program-planner substrate).
"""
from __future__ import annotations

import json
import subprocess

import pytest

from loom.battery.scenario import ScenarioResult
from loom.config import reset_config
from loom.plan.__main__ import main
from loom.plan.battery_author import (
    BatteryEnvironmentError,
    BatteryIdentityError,
    BatteryStageError,
    BatteryTargetError,
    BatteryVerifyTimeoutError,
    RedGateError,
    RedVerifyInfraError,
    _author_prompt,
    _discover_entrypoints,
    author_battery,
    run_battery_authoring,
)
from loom.plan.contracts import IssueSpec, PlanReviewVerdict, ProgramBrief, ProgramPlan, UseCase

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _declared_commands_gate_off(monkeypatch):
    """BATTERY_DECLARED_COMMANDS_GATE is default-on; these scenarios declare no commands,
    so the gate is pinned off here (its on behaviour: test_battery_declared_commands.py)."""
    monkeypatch.setenv("BATTERY_DECLARED_COMMANDS_GATE", "false")
    reset_config()
    yield
    reset_config()


@pytest.fixture(autouse=True)
def _command_evidence_off(monkeypatch):
    """Pin BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE off: these tests lock exact author event
    lists, and the switch is now default-on. SIMULATION scenario 5."""
    monkeypatch.setenv("BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE", "false")
    reset_config()
    yield
    reset_config()


@pytest.fixture(autouse=True)
def _ff_guard_off(monkeypatch):
    """Pin PLANNING_CHECKOUT_FF_GUARD off: the CLI tests here use a plain (non-git) checkout
    dir, and the guard is now default-on (its on behaviour: test_wire_ff_guard_planning.py).
    SIMULATION scenario 5."""
    monkeypatch.setenv("PLANNING_CHECKOUT_FF_GUARD", "false")
    reset_config()
    yield
    reset_config()


@pytest.fixture(autouse=True)
def _planning_resume_off(monkeypatch):
    """Pin PLANNING_CHECKPOINT_RESUME off: default-on, and the per-worker shared state dir would let identical briefs resume across tests (its on behaviour: test_plan_checkpoint_resume.py). SIMULATION scenario 5."""
    monkeypatch.setenv("PLANNING_CHECKPOINT_RESUME", "false")
    reset_config()
    yield
    reset_config()


def _uc(i):
    return UseCase(id=f"uc{i}", actor="operator", scenario=f"do {i}",
                   expected_outcome=f"observable {i}")


def _authored_json(scenario_id, program_id="prog"):
    src = (
        "from loom.battery.scenario import Scenario\n"
        f"SCENARIO = Scenario(program_id={program_id!r}, scenario_id={scenario_id!r}, "
        "theme='t', check=lambda path: False)\n"
    )
    return json.dumps({"use_case_id": scenario_id, "scenario_id": scenario_id,
                       "theme": "t", "module_source": src})


def _transport(scenario_ids):
    ids = iter(scenario_ids)
    return lambda prompt: _authored_json(next(ids))


def _red(_path, _checkout):
    return ScenarioResult(program_id="p", scenario_id="s", theme="t", status="red",
                          detail="red detail")


def _green(_path, _checkout):
    return ScenarioResult(program_id="p", scenario_id="s", theme="t", status="green")


def test_authors_one_file_per_use_case_and_returns(tmp_path):
    """Criterion 4: valid transport + all-red verifier writes one scenario file per use
    case under battery_root/<program>/ and returns the paths. SIMULATION scenario 5."""
    brief = ProgramBrief(goal="g", use_cases=[_uc(1), _uc(2)])
    paths = author_battery(
        brief, "prog", _transport(["uc1", "uc2"]),
        checkout_path=tmp_path, battery_root=tmp_path / "battery", verify=_red,
    )
    assert [p.name for p in paths] == ["scenario_01_uc1.py", "scenario_02_uc2.py"]
    for p in paths:
        assert p.parent == tmp_path / "battery" / "prog"
        assert "SCENARIO = Scenario(" in p.read_text()


def test_green_scenario_raises_naming_file_and_use_case(tmp_path):
    """Criterion 5: a GREEN verdict raises RedGateError naming the file + use-case id;
    never a silent skip. SIMULATION scenario 5."""
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(RedGateError) as exc:
        author_battery(
            brief, "prog", _transport(["uc1"]),
            checkout_path=tmp_path, battery_root=tmp_path / "battery", verify=_green,
        )
    msg = str(exc.value)
    assert "scenario_01_uc1.py" in msg


def test_empty_use_cases_is_noop(tmp_path):
    """Out of scope: zero use cases authors nothing and never blocks. SIMULATION 5."""
    brief = ProgramBrief(goal="g")
    assert run_battery_authoring(brief, _transport([]), battery_root=tmp_path) == []
    assert list(tmp_path.glob("**/scenario_*.py")) == []


def test_missing_checkout_is_environment_block(tmp_path):
    """Risk note 5/6: use cases present but no checkout config is an ENVIRONMENT block,
    never a silent pass. SIMULATION scenario 5."""
    brief = ProgramBrief(goal="g", config_answers={"program": "prog"},
                         use_cases=[_uc(1)])
    with pytest.raises(BatteryEnvironmentError):
        run_battery_authoring(brief, _transport(["a"]), battery_root=tmp_path, verify=_red)


def test_run_battery_authoring_resolves_config(tmp_path):
    """run_battery_authoring resolves program+checkout from config_answers. SIM 5."""
    checkout = tmp_path / "co"
    checkout.mkdir()
    brief = ProgramBrief(goal="g",
                         config_answers={"program": "prog", "checkout": str(checkout)},
                         use_cases=[_uc(1)])
    paths = run_battery_authoring(brief, _transport(["uc1"]),
                                  battery_root=tmp_path / "battery", verify=_red)
    assert paths[0].name == "scenario_01_uc1.py"


def _plan_json():
    # After the B53 stamp the plan's brief is the LOADED brief (_brief_file declares
    # _uc(1)/_uc(2)); the coverage bijection now runs against those use cases, so the
    # issue must advance them. Shape-pinned to _uc, not literal ids (P49).
    return ProgramPlan(
        brief=ProgramBrief(goal="Ship the widget", use_cases=[_uc(1), _uc(2)]),
        issues=[IssueSpec(title="i", need="n", complexity="standard",
                          model_hint="opus", priority="high", labels=[],
                          acceptance=["a"], estimate_pts=1, scope_tag="s",
                          advances=[_uc(1).id, _uc(2).id])],
        edges=[],
    ).model_dump_json()


def _cli_transport(scenario_ids):
    ids = iter(scenario_ids)
    verdict = PlanReviewVerdict(approved=True).model_dump_json()
    plan = _plan_json()

    def _t(prompt):
        if "BATTERY SCENARIO AUTHOR" in prompt["system_brief"]:
            return _authored_json(next(ids))
        if "PLAN_REVIEWER" in prompt["system_brief"]:
            return verdict
        return plan

    return _t


def _brief_file(tmp_path, checkout):
    brief = ProgramBrief(
        goal="Ship the widget",
        config_answers={"program": "prog", "checkout": str(checkout)},
        use_cases=[_uc(1), _uc(2)],
    )
    p = tmp_path / "brief.json"
    p.write_text(brief.model_dump_json())
    return p


@pytest.mark.usefixtures("plane_board")
def test_cli_proceeds_to_planning_after_all_red(tmp_path, capsys):
    """Criterion 4 (CLI): all-red battery stage writes files and the CLI proceeds to
    run_planning (--dry-run prints the plan). SIMULATION scenario 5."""
    checkout = tmp_path / "co"
    checkout.mkdir()
    code = main(["run", "--brief", str(_brief_file(tmp_path, checkout)), "--dry-run"],
                transport=_cli_transport(["uc1", "uc2"]),
                battery_verify=_red, battery_root=tmp_path / "battery")
    assert code == 0
    out = capsys.readouterr().out
    assert "Ship the widget" in out
    assert (tmp_path / "battery" / "prog" / "scenario_01_uc1.py").exists()


@pytest.mark.usefixtures("plane_board")
def test_cli_blocks_on_green_before_planning(tmp_path, capsys):
    """Criterion 5 (CLI): a GREEN scenario returns exit 1, names file+use-case on stderr,
    and run_planning is never invoked. SIMULATION scenario 5."""
    checkout = tmp_path / "co"
    checkout.mkdir()
    called = {"planner": False}

    def _t(prompt):
        if "BATTERY SCENARIO AUTHOR" in prompt["system_brief"]:
            return _authored_json("uc1")
        called["planner"] = True
        return "{}"

    code = main(["run", "--brief", str(_brief_file(tmp_path, checkout))],
                transport=_t, battery_verify=_green, battery_root=tmp_path / "battery")
    assert code == 1
    err = capsys.readouterr().err
    assert "scenario_01_uc1.py" in err
    assert called["planner"] is False


def test_prose_prefixed_response_repairs_before_validation(tmp_path):
    """battery-author-jsonrepair-seam: a prose-prefixed AuthoredScenario response
    (captured live 2026-08-13) routes through jsonrepair before schema validation and
    validates successfully. SIMULATION scenario 5."""
    prose = "Now I have enough context to author the scenario.\n\n" + _authored_json("uc1")
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    paths = author_battery(
        brief, "prog", lambda prompt: prose,
        checkout_path=tmp_path, battery_root=tmp_path / "battery", verify=_red,
    )
    assert paths[0].name == "scenario_01_uc1.py"
    assert "SCENARIO = Scenario(" in paths[0].read_text()


def test_response_with_no_json_fails_loud_with_raw_sample(tmp_path):
    """battery-author-jsonrepair-seam: a response with NO JSON at all is unrepairable and
    raises BatteryStageError carrying the raw sample — never silently swallowed or
    coerced. SIMULATION scenario 5."""
    raw = "I cannot produce a scenario for this use case."
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(BatteryStageError) as exc:
        author_battery(
            brief, "prog", lambda prompt: raw,
            checkout_path=tmp_path, battery_root=tmp_path / "battery", verify=_red,
        )
    assert raw in str(exc.value)


def test_existing_scenario_file_is_reused_without_model_call(tmp_path):
    """Criterion 1: an existing scenario_NN_<use_case_id>.py skips model authoring
    entirely and the existing file is red-verified. SIMULATION scenario 5."""
    battery_dir = tmp_path / "battery" / "prog"
    battery_dir.mkdir(parents=True)
    existing = battery_dir / "scenario_01_uc1.py"
    existing.write_text(
        "from loom.battery.scenario import Scenario\n"
        "# kept-existing-marker\n"
        "SCENARIO = Scenario(program_id='prog', scenario_id='uc1', theme='t', "
        "check=lambda path: False)\n",
        encoding="utf-8",
    )
    calls = []
    verified = []

    def _spy(prompt):
        calls.append(prompt)
        return _authored_json("new")

    def _verify(path, checkout):
        verified.append(path)
        return ScenarioResult(program_id="p", scenario_id="s", theme="t", status="red",
                              detail="red detail")

    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    paths = author_battery(brief, "prog", _spy, checkout_path=tmp_path,
                           battery_root=tmp_path / "battery", verify=_verify)
    assert calls == []                       # ZERO model calls for the reused use case
    assert paths == [existing]
    assert "# kept-existing-marker" in existing.read_text()  # not overwritten by "new"
    assert verified == [existing]             # existing file went through red-verify


def test_invalid_first_response_retries_once_then_succeeds(tmp_path):
    """Criterion 2/4: a first response failing AuthoredScenario validation triggers
    exactly one retry whose prompt carries the validation error; a valid second response
    completes the stage. SIMULATION scenario 5."""
    calls = []
    responses = iter([json.dumps({"use_case_id": "uc1"}), _authored_json("uc1")])

    def _t(prompt):
        calls.append(prompt)
        return next(responses)

    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    paths = author_battery(brief, "prog", _t, checkout_path=tmp_path,
                           battery_root=tmp_path / "battery", verify=_red)
    assert len(calls) == 2                                 # exactly one retry
    assert "SCHEMA REPAIR" in calls[1]["user_payload"]      # error appended to retry prompt
    assert "scenario_id" in calls[1]["user_payload"]        # the validation error text
    assert paths[0].name == "scenario_01_uc1.py"


def test_two_validation_failures_fail_loud_with_two_calls(tmp_path):
    """Criterion 3/4: two consecutive validation failures fail the run loudly with the
    final evidence — exactly two model calls, no third attempt, no silent skip.
    SIMULATION scenario 5."""
    calls = []

    def _t(prompt):
        calls.append(prompt)
        return "still not a scenario"

    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(BatteryStageError) as exc:
        author_battery(brief, "prog", _t, checkout_path=tmp_path,
                       battery_root=tmp_path / "battery", verify=_red)
    assert len(calls) == 2                               # exactly one retry, then fail
    assert "still not a scenario" in str(exc.value)       # final raw evidence
    assert "uc1" in str(exc.value)


def _scenario_src(program_id, scenario_id, body="check=lambda path: False"):
    return ("from loom.battery.scenario import Scenario\n"
            f"SCENARIO = Scenario(program_id={program_id!r}, scenario_id={scenario_id!r}, "
            f"theme='t', {body})\n")


def _json_for(scenario_id, src):
    return json.dumps({"use_case_id": scenario_id, "scenario_id": scenario_id,
                       "theme": "t", "module_source": src})


def _target_pyproject(checkout):
    (checkout / "pyproject.toml").write_text(
        '[project]\nname = "targetpkg"\n[project.scripts]\n'
        'targetpkg = "targetpkg.cli:main"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["targetpkg"]\n',
        encoding="utf-8")


def test_program_id_must_equal_program_slug(tmp_path):
    """Criterion 2: authored SCENARIO.program_id != program slug -> block. SIMULATION 5."""
    src = _scenario_src("wrongpkg", "uc1")
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(BatteryIdentityError):
        author_battery(brief, "prog", lambda p: _json_for("uc1", src),
                       checkout_path=tmp_path, battery_root=tmp_path / "battery",
                       verify=_red)


def test_scenario_id_must_equal_use_case_id(tmp_path):
    """Criterion 3: authored SCENARIO.scenario_id != use_case.id -> block (satisfied-probe
    key equality). SIMULATION scenario 5."""
    src = _scenario_src("prog", "not-uc1")
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(BatteryIdentityError):
        author_battery(brief, "prog", lambda p: _json_for("not-uc1", src),
                       checkout_path=tmp_path, battery_root=tmp_path / "battery",
                       verify=_red)


def test_discovers_entrypoints_from_checkout_pyproject(tmp_path):
    """Criterion 1: entry points read from the target checkout's pyproject. SIMULATION 5."""
    _target_pyproject(tmp_path)
    assert "targetpkg" in _discover_entrypoints(tmp_path)


def test_scenario_invoking_absent_package_is_rejected(tmp_path):
    """Criterion 1: `python -m <ghost>` for a package absent from discovered entry points
    is rejected (guessed package). SIMULATION scenario 5."""
    _target_pyproject(tmp_path)
    body = "check=lambda path: subprocess.run(['python','-m','ghostpkg']).returncode==0"
    src = "import subprocess\n" + _scenario_src("prog", "uc1", body)
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(BatteryTargetError):
        author_battery(brief, "prog", lambda p: _json_for("uc1", src),
                       checkout_path=tmp_path, battery_root=tmp_path / "battery",
                       verify=_red)


def test_scenario_invoking_discovered_entrypoint_passes_target_gate(tmp_path):
    """Criterion 1: `python -m targetpkg` (a discovered entry point) passes the target
    gate and is red-verified. SIMULATION scenario 5."""
    _target_pyproject(tmp_path)
    body = "check=lambda path: subprocess.run(['python','-m','targetpkg']).returncode==0"
    src = "import subprocess\n" + _scenario_src("prog", "uc1", body)
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    paths = author_battery(brief, "prog", lambda p: _json_for("uc1", src),
                           checkout_path=tmp_path, battery_root=tmp_path / "battery",
                           verify=_red)
    assert paths[0].name == "scenario_01_uc1.py"


def test_pytest_marker_selection_not_read_as_module(tmp_path):
    """Criterion 1 (grounding-gate-interpreter-adjacent-m): a pytest `-m <marker>`
    subprocess argv is NOT misread as `python -m <module>`, so it is not falsely refused
    by the target gate. SIMULATION scenario 5."""
    _target_pyproject(tmp_path)
    body = ("check=lambda path: subprocess.run("
            "['uv','run','pytest','-m','battery'],cwd=str(path)).returncode==0")
    src = "import subprocess\n" + _scenario_src("prog", "uc1", body)
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    paths = author_battery(brief, "prog", lambda p: _json_for("uc1", src),
                           checkout_path=tmp_path, battery_root=tmp_path / "battery",
                           verify=_red)
    assert paths[0].name == "scenario_01_uc1.py"


def test_sys_executable_dash_m_absent_module_still_refused(tmp_path):
    """Criterion 2: a genuine `sys.executable -m <ghost>` (interpreter-adjacent) for a
    module absent from entry points IS still refused, proving the narrowing did not
    disable the real check on the captured interpreter-token shape. SIMULATION scenario 5."""
    _target_pyproject(tmp_path)
    body = ("check=lambda path: subprocess.run("
            "[sys.executable,'-m','ghostpkg'],cwd=str(path)).returncode==0")
    src = "import subprocess\nimport sys\n" + _scenario_src("prog", "uc1", body)
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(BatteryTargetError):
        author_battery(brief, "prog", lambda p: _json_for("uc1", src),
                       checkout_path=tmp_path, battery_root=tmp_path / "battery",
                       verify=_red)


def test_author_prompt_carries_binding_identity_and_entrypoints(tmp_path):
    """Criterion 1/2/3: the author prompt states the exact program_id, use_case.id, and
    discovered entry points so the model does not guess. SIMULATION scenario 5."""
    prompt = _author_prompt(_uc(1), program_id="prog",
                            entrypoints=frozenset({"targetpkg"}))
    payload = prompt["user_payload"]
    assert "prog" in payload and "uc1" in payload and "targetpkg" in payload


def _raise_import(_path, _checkout):
    raise ModuleNotFoundError("No module named 'loom.plan.status_cmd'")


def _raise_cmd_not_found(_path, _checkout):
    raise FileNotFoundError(2, "No such file or directory: 'loom-nonexistent-cli'")


def _raise_permission(_path, _checkout):
    raise PermissionError(13, "Permission denied: 'loom-cli'")


def _raise_unclassified(_path, _checkout):
    raise RuntimeError("some other, non-infra failure")


def test_red_verify_refuses_import_error_scenario(tmp_path):
    """Criterion 1: a scenario whose RED is a ModuleNotFoundError is REFUSED as an
    invalid never-can-turn-green scenario, naming file + use case. SIMULATION scenario 5."""
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(RedVerifyInfraError) as exc:
        author_battery(brief, "prog", _transport(["uc1"]), checkout_path=tmp_path,
                       battery_root=tmp_path / "battery", verify=_raise_import)
    assert "scenario_01_uc1.py" in str(exc.value)
    assert "imported" in str(exc.value)


def test_red_verify_refuses_command_not_found_scenario(tmp_path):
    """Criterion 2: a scenario whose RED is a command-not-found (FileNotFoundError) is
    REFUSED, not accepted as a passing red-verify. SIMULATION scenario 5."""
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(RedVerifyInfraError) as exc:
        author_battery(brief, "prog", _transport(["uc1"]), checkout_path=tmp_path,
                       battery_root=tmp_path / "battery", verify=_raise_cmd_not_found)
    assert "scenario_01_uc1.py" in str(exc.value)


def test_red_verify_refuses_permission_denied_scenario(tmp_path):
    """Risk-note degenerate case: a PermissionError RED (command not executable) is REFUSED
    as infra, not a passing red-verify. SIMULATION scenario 5."""
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(RedVerifyInfraError):
        author_battery(brief, "prog", _transport(["uc1"]), checkout_path=tmp_path,
                       battery_root=tmp_path / "battery", verify=_raise_permission)


def test_red_verify_passes_behavioural_red(tmp_path):
    """Criterion 3: a scenario RED on a genuine behaviour assertion (clean red
    ScenarioResult, no infra exception) still PASSES the gate — no false refusal.
    SIMULATION scenario 5."""
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    paths = author_battery(brief, "prog", _transport(["uc1"]), checkout_path=tmp_path,
                           battery_root=tmp_path / "battery", verify=_red)
    assert paths[0].name == "scenario_01_uc1.py"


def test_red_verify_reraises_unclassified_exception(tmp_path):
    """Degenerate: an exception whose text matches no infra shape is NOT laundered into a
    refusal — it fails loud unchanged (unintelligible replies fail loud). SIMULATION 5."""
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(RuntimeError):
        author_battery(brief, "prog", _transport(["uc1"]), checkout_path=tmp_path,
                       battery_root=tmp_path / "battery", verify=_raise_unclassified)


def test_stale_mismatched_scenario_is_reauthored_not_halted(tmp_path):
    """battery-author-reauthor-stale-scenario: a pre-existing scenario file whose program
    identity mismatches the program being planned is RE-AUTHORED in place (the run does not
    halt) and a typed event fires carrying reason='mismatch'. SIMULATION scenario 5."""
    from loom.core.events import event_battery_scenario_reauthored

    battery_dir = tmp_path / "battery" / "prog"
    battery_dir.mkdir(parents=True)
    stale = battery_dir / "scenario_01_uc1.py"
    stale.write_text(_scenario_src("OTHERPROG", "uc1"), encoding="utf-8")
    events = []

    def _capture(kind, detail):
        events.append((kind, detail))

    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    paths = author_battery(brief, "prog", _transport(["uc1"]), checkout_path=tmp_path,
                           battery_root=tmp_path / "battery", verify=_red, emit=_capture)
    assert paths[0].name == "scenario_01_uc1.py"          # run completed, no halt
    assert "program_id='prog'" in stale.read_text()        # re-authored to correct identity
    assert "OTHERPROG" not in stale.read_text()            # stale identity overwritten
    assert events == [(event_battery_scenario_reauthored, {
        "program_id": "prog", "scenario_file": "scenario_01_uc1.py",
        "use_case_id": "uc1", "reason": "mismatch"})]


def test_stale_malformed_scenario_is_reauthored_not_halted(tmp_path):
    """battery-author-reauthor-stale-scenario: a pre-existing UNPARSEABLE scenario file
    (identity cannot be read) routes through the SAME non-halting re-author path and fires
    the typed event with reason='malformed'. SIMULATION scenario 5."""
    from loom.core.events import event_battery_scenario_reauthored

    battery_dir = tmp_path / "battery" / "prog"
    battery_dir.mkdir(parents=True)
    stale = battery_dir / "scenario_01_uc1.py"
    stale.write_text("this is not valid python :::\n", encoding="utf-8")
    events = []
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    paths = author_battery(brief, "prog", _transport(["uc1"]), checkout_path=tmp_path,
                           battery_root=tmp_path / "battery", verify=_red,
                           emit=lambda kind, detail: events.append((kind, detail)))
    assert paths[0].name == "scenario_01_uc1.py"          # run completed, no halt
    assert "SCENARIO = Scenario(" in stale.read_text()     # re-authored to valid source
    assert events[0][0] == event_battery_scenario_reauthored
    assert events[0][1]["reason"] == "malformed"


def _grounding_offender_json(uc_id, program_id="prog"):
    src = (
        "from pathlib import Path\n"
        "from loom.battery.scenario import Scenario\n"
        "def _check(path):\n"
        "    for f in path.rglob('*.py'):\n"
        "        if 'x' in f.read_text(errors='ignore'):\n"
        "            return True\n"
        "    return False\n"
        f"SCENARIO = Scenario(program_id={program_id!r}, scenario_id={uc_id!r}, "
        "theme='t', check=_check)\n"
    )
    return json.dumps({"use_case_id": uc_id, "scenario_id": uc_id, "theme": "t",
                       "module_source": src})


def _grounding_compliant_json(uc_id, program_id="prog"):
    src = (
        "import subprocess\n"
        "from loom.battery.scenario import Scenario\n"
        f"SCENARIO = Scenario(program_id={program_id!r}, scenario_id={uc_id!r}, "
        "theme='t', check=lambda path: subprocess.run(['true']).returncode != 0)\n"
    )
    return json.dumps({"use_case_id": uc_id, "scenario_id": uc_id, "theme": "t",
                       "module_source": src})


def test_grounding_refusal_reauthored_within_bound_completes(tmp_path):
    """grounding-gate-bounded-reauthor-round crit (a): a refusal FIXED within the bound
    completes the run — the offender is re-authored to a compliant scenario, exactly one
    typed re-author event fires, and there is no halt. SIMULATION scenario 5."""
    from loom.core.events import event_grounding_gate_reauthor

    responses = iter([_grounding_offender_json("uc1"),
                      _grounding_compliant_json("uc1")])
    events = []
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    paths = author_battery(
        brief, "prog", lambda p: next(responses),
        checkout_path=tmp_path, battery_root=tmp_path / "battery",
        verify=_red, emit=lambda k, d: events.append((k, d)))
    assert paths[0].name == "scenario_01_uc1.py"            # run completed, no halt
    assert "subprocess" in paths[0].read_text()             # re-authored to compliant
    assert [k for k, _ in events] == [event_grounding_gate_reauthor]  # one round only
    assert events[0][1]["round"] == 1 and events[0][1]["finding"]


def test_grounding_reauthor_event_shape_per_round(tmp_path):
    """grounding-gate-bounded-reauthor-round crit (c): the per-round typed event carries
    the exact program_id / scenario_file / use_case_id / round / finding. SIMULATION 5."""
    from loom.core.events import event_grounding_gate_reauthor

    responses = iter([_grounding_offender_json("uc1"),
                      _grounding_compliant_json("uc1")])
    events = []
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    author_battery(brief, "prog", lambda p: next(responses), checkout_path=tmp_path,
                   battery_root=tmp_path / "battery", verify=_red,
                   emit=lambda k, d: events.append((k, d)))
    assert events == [(event_grounding_gate_reauthor, {
        "program_id": "prog", "scenario_file": "scenario_01_uc1.py",
        "use_case_id": "uc1", "round": 1, "finding": events[0][1]["finding"]})]
    assert "without executing a target entrypoint" in events[0][1]["finding"]


def test_grounding_refusal_persists_exhausts_and_escalates_once(tmp_path, monkeypatch):
    """grounding-gate-bounded-reauthor-round crit (b): a PERSISTENT refusal exhausts the
    bound and escalates exactly once (loud AuthoringGateError carrying the final finding);
    exactly one typed event per round, no more. SIMULATION scenario 5."""
    from loom.core.events import event_grounding_gate_reauthor
    from loom.plan.battery_author import AuthoringGateError

    monkeypatch.setenv("BATTERY_GROUNDING_REAUTHOR_MAX", "2")
    reset_config()
    events = []
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    try:
        with pytest.raises(AuthoringGateError) as exc:
            author_battery(
                brief, "prog", lambda p: _grounding_offender_json("uc1"),
                checkout_path=tmp_path, battery_root=tmp_path / "battery",
                verify=_red, emit=lambda k, d: events.append((k, d)))
    finally:
        reset_config()
    msg = str(exc.value)
    assert "scenario_01_uc1.py" in msg and "uc1" in msg
    assert "2 grounding re-author round" in msg              # exhaustion named
    assert [(k, d["round"]) for k, d in events] == [
        (event_grounding_gate_reauthor, 1), (event_grounding_gate_reauthor, 2)]


# ---------------------------------------------------------------------------
# battery-verify-timeout-typed-knob
# ---------------------------------------------------------------------------


def test_verify_timeout_raises_typed_stage_failure_not_crash(tmp_path):
    """A run_verify seam that raises subprocess.TimeoutExpired must be caught and
    re-raised as BatteryVerifyTimeoutError (a BatteryStageError subclass), never
    propagated as a raw TimeoutExpired crash.

    SIMULATION: scenario 5 / battery-verify-timeout-typed-knob.
    """
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])

    def _timeout_run_verify(verify, scenario_file, checkout_path, timeout_sec):
        raise subprocess.TimeoutExpired(cmd=str(scenario_file), timeout=timeout_sec)

    with pytest.raises(BatteryVerifyTimeoutError) as exc_info:
        author_battery(
            brief,
            "prog",
            _transport(["uc1"]),
            checkout_path=tmp_path,
            battery_root=tmp_path / "battery",
            verify=_red,
            run_verify=_timeout_run_verify,
            verify_timeout_sec=0.001,
        )

    err = exc_info.value
    assert err.scenario_file == "scenario_01_uc1.py"
    assert err.use_case_id == "uc1"
    assert err.limit_sec == 0.001
    assert isinstance(err, BatteryStageError)


# ---------------------------------------------------------------------------
# green-before-build-reauthor-loop
# ---------------------------------------------------------------------------


def _green_then_red_verifier():
    """Stateful verifier: GREEN on the first call, RED thereafter — a green-before-build
    scenario that ONE re-author round fixes."""
    calls = {"n": 0}

    def _v(_path, _checkout):
        calls["n"] += 1
        status = "green" if calls["n"] == 1 else "red"
        return ScenarioResult(program_id="p", scenario_id="s", theme="t",
                              status=status, detail="d")

    return _v


def test_red_gate_green_reauthored_within_bound_completes(tmp_path, monkeypatch):
    """green-before-build-reauthor-loop crit 1/3: with the knob on, a GREEN-before-build
    scenario is fed back to the author for a bounded re-author round; when the re-author
    makes it RED the run proceeds normally. Exactly one typed event, no halt. SIM 5."""
    from loom.core.events import event_red_gate_reauthor

    monkeypatch.setenv("BATTERY_RED_REAUTHOR_MAX", "2")
    reset_config()
    calls = []
    events = []
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    try:
        paths = author_battery(
            brief, "prog",
            lambda p: (calls.append(p) or _authored_json("uc1")),
            checkout_path=tmp_path, battery_root=tmp_path / "battery",
            verify=_green_then_red_verifier(),
            emit=lambda k, d: events.append((k, d)))
    finally:
        reset_config()
    assert paths[0].name == "scenario_01_uc1.py"                 # run completed, no halt
    assert [k for k, _ in events] == [event_red_gate_reauthor]   # exactly one round
    assert events[0][1]["round"] == 1 and events[0][1]["finding"]
    assert "RED-GREEN REPAIR" in calls[-1]["user_payload"]        # finding fed to re-author


def test_red_gate_persistent_green_exhausts_and_escalates(tmp_path, monkeypatch):
    """green-before-build-reauthor-loop crit 2: a PERSISTENTLY green scenario exhausts the
    bound and escalates loud to the operator (RedGateError naming file+use-case+rounds);
    exactly one typed event per round, never unbounded. SIM 5."""
    from loom.core.events import event_red_gate_reauthor

    monkeypatch.setenv("BATTERY_RED_REAUTHOR_MAX", "2")
    reset_config()
    events = []
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    try:
        with pytest.raises(RedGateError) as exc:
            author_battery(
                brief, "prog", lambda p: _authored_json("uc1"),
                checkout_path=tmp_path, battery_root=tmp_path / "battery",
                verify=_green, emit=lambda k, d: events.append((k, d)))
    finally:
        reset_config()
    msg = str(exc.value)
    assert "scenario_01_uc1.py" in msg and "uc1" in msg
    assert "2 bounded re-author round" in msg                      # exhaustion named
    assert [(k, d["round"]) for k, d in events] == [
        (event_red_gate_reauthor, 1), (event_red_gate_reauthor, 2)]


def test_red_gate_reauthor_event_shape_per_round(tmp_path, monkeypatch):
    """green-before-build-reauthor-loop crit 4: the per-round typed event carries the exact
    program_id / scenario_file / use_case_id / round / finding. SIM 5."""
    from loom.core.events import event_red_gate_reauthor

    monkeypatch.setenv("BATTERY_RED_REAUTHOR_MAX", "1")
    reset_config()
    events = []
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    try:
        with pytest.raises(RedGateError):
            author_battery(
                brief, "prog", lambda p: _authored_json("uc1"),
                checkout_path=tmp_path, battery_root=tmp_path / "battery",
                verify=_green, emit=lambda k, d: events.append((k, d)))
    finally:
        reset_config()
    assert events == [(event_red_gate_reauthor, {
        "program_id": "prog", "scenario_file": "scenario_01_uc1.py",
        "use_case_id": "uc1", "round": 1, "finding": events[0][1]["finding"]})]
    assert "RED before the work is built" in events[0][1]["finding"]


def test_red_gate_default_off_halts_immediately_no_reauthor(tmp_path):
    """green-before-build-reauthor-loop crit 5 (inertness regression-lock): at the DARK
    default (0) a GREEN-before-build scenario halts IMMEDIATELY with RedGateError — no
    re-author, ZERO events, exactly one author call — byte-identical to prior behavior.
    SIM 5."""

    reset_config()  # read the clean env (no BATTERY_RED_REAUTHOR_MAX override)
    calls = []
    events = []
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(RedGateError):
        author_battery(
            brief, "prog",
            lambda p: (calls.append(p) or _authored_json("uc1")),
            checkout_path=tmp_path, battery_root=tmp_path / "battery",
            verify=_green, emit=lambda k, d: events.append((k, d)))
    assert events == []          # dark: no re-author event emitted
    assert len(calls) == 1       # exactly the initial author, no re-author call


def test_stale_reauthor_still_mismatched_escalates_once_not_looped(tmp_path):
    """refresh-stale-authored-scenarios crit 3: when the ONE-SHOT stale re-author still
    yields a mismatched SCENARIO identity, escalation fires (BatteryIdentityError naming
    the file) with the typed re-author event captured FIRST; the remedy is applied
    exactly once (single author call), never looped. SIMULATION scenario 5."""
    from loom.core.events import event_battery_scenario_reauthored

    battery_dir = tmp_path / "battery" / "prog"
    battery_dir.mkdir(parents=True)
    stale = battery_dir / "scenario_01_uc1.py"
    stale.write_text(_scenario_src("OTHERPROG", "uc1"), encoding="utf-8")
    events = []
    calls = []

    def _still_wrong(prompt):
        calls.append(prompt)
        return _json_for("uc1", _scenario_src("STILLWRONG", "uc1"))

    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(BatteryIdentityError) as exc:
        author_battery(brief, "prog", _still_wrong, checkout_path=tmp_path,
                       battery_root=tmp_path / "battery", verify=_red,
                       emit=lambda k, d: events.append((k, d)))
    assert "scenario_01_uc1.py" in str(exc.value)            # escalation names the artifact
    assert len(calls) == 1                                    # remedy applied exactly once
    assert events == [(event_battery_scenario_reauthored, {
        "program_id": "prog", "scenario_file": "scenario_01_uc1.py",
        "use_case_id": "uc1", "reason": "mismatch"})]           # event captured before escalation
