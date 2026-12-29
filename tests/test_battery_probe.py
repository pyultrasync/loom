"""B60 satisfied-verdict scenario probe: mapping resolution,
green/red evidence capture, and the UNMAPPED tri-state — all hermetic via the
injectable run seam; no real scenario, network, or checkout. SIMULATION: B60 battery.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from loom.battery.probe import (
    IssueRef,
    ScenarioEvidence,
    probe_issue,
    probe_satisfied_issue,
    resolve_battery_dir,
    resolve_scenario,
)
from loom.battery.scenario import Scenario, ScenarioResult


def _scn(scenario_id: str, *, program_id: str = "loom") -> Scenario:
    return Scenario(
        program_id=program_id, scenario_id=scenario_id, theme="t", check=lambda _p: True
    )


def _fake_run(status: str):
    def run(scenario: Scenario, *, checkout_path: Path) -> ScenarioResult:
        return ScenarioResult(
            program_id=scenario.program_id,
            scenario_id=scenario.scenario_id,
            theme=scenario.theme,
            status=status,
            detail=("red detail" if status == "red" else ""),
        )

    return run


@pytest.mark.unit
def test_advances_linkage_resolves_to_scenario() -> None:
    """B60: an issue advancing a use-case id maps to the scenario whose scenario_id
    equals it (linkage path)."""
    scenarios = [_scn("uc-cli-twin"), _scn("uc-completion-proof")]
    issue = IssueRef(id="anything", advances=["uc-completion-proof"])
    assert resolve_scenario(issue, scenarios) is scenarios[1]


@pytest.mark.unit
def test_containment_match_when_no_advances() -> None:
    """B60: absent linkage, the issue id maps by scenario_id containment."""
    scenarios = [_scn("uc-program-glance"), _scn("uc-cli-twin")]
    assert resolve_scenario(IssueRef(id="glance"), scenarios) is scenarios[0]


@pytest.mark.unit
def test_no_match_returns_unmapped() -> None:
    """B60: no linkage and no containment -> UNMAPPED, no evidence."""
    result = probe_issue(
        IssueRef(id="missing", advances=["uc-nope"]),
        [_scn("uc-cli-twin")],
        checkout_path=Path("/does/not/matter"),
        run=_fake_run("green"),
    )
    assert result.verdict == "unmapped"
    assert result.evidence is None


@pytest.mark.unit
def test_green_carries_evidence() -> None:
    """B60: a mapped GREEN scenario carries scenario id, entry, and output excerpt."""
    result = probe_issue(
        IssueRef(id="x", advances=["uc-cli-twin"]),
        [_scn("uc-cli-twin")],
        checkout_path=Path("/checkout"),
        run=_fake_run("green"),
    )
    assert result.verdict == "green"
    assert result.evidence == ScenarioEvidence(
        scenario_id="uc-cli-twin",
        entry="loom/uc-cli-twin.check",
        output_excerpt="status=green",
    )


@pytest.mark.unit
def test_red_carries_evidence() -> None:
    """B60 red-green identity: a mapped RED scenario still carries captured evidence."""
    result = probe_issue(
        IssueRef(id="x", advances=["uc-cli-twin"]),
        [_scn("uc-cli-twin")],
        checkout_path=Path("/checkout"),
        run=_fake_run("red"),
    )
    assert result.verdict == "red"
    assert result.evidence is not None
    assert result.evidence.output_excerpt == "status=red"


@pytest.mark.unit
def test_run_seam_is_injectable() -> None:
    """One-fake doctrine: execution goes through the injected seam; the real scenario
    check is never invoked (it would raise if it were)."""

    def boom(_p: Path) -> bool:
        raise AssertionError("real scenario check must not run")

    scenario = Scenario(program_id="loom", scenario_id="uc-cli-twin", theme="t", check=boom)
    result = probe_issue(
        IssueRef(id="x", advances=["uc-cli-twin"]),
        [scenario],
        checkout_path=Path("/checkout"),
        run=_fake_run("green"),
    )
    assert result.verdict == "green"


# ── dual battery resolution + refusal (loom-probe-dual-resolution-refusal) ──

def _write_scenario(dir_path: Path, filename: str, scenario_id: str, *, program_id="p"):
    dir_path.mkdir(parents=True, exist_ok=True)
    (dir_path / filename).write_text(
        "from loom.battery.scenario import Scenario\n"
        f"SCENARIO = Scenario(program_id={program_id!r}, scenario_id={scenario_id!r}, "
        "theme='t', check=lambda _p: True)\n",
        encoding="utf-8",
    )


@pytest.mark.unit
def test_slug_resolution_finds_scenario_when_uuid_dir_absent(tmp_path: Path) -> None:
    """Criterion #1: a scenario placed only under battery/<slug>/ (no UUID dir) is found
    via the config_answers program-slug resolution."""
    root = tmp_path / "battery"
    _write_scenario(root / "my-slug", "scenario_01_uc-foo.py", "uc-foo")
    result = probe_satisfied_issue(
        IssueRef(id="i", advances=["uc-foo"]), battery_root=root,
        program_uuid="uuid-absent", program_slug="my-slug", has_use_cases=True,
        checkout_path=tmp_path, run=_fake_run("green"))
    assert result.verdict == "green"
    assert result.evidence is not None and result.evidence.scenario_id == "uc-foo"


@pytest.mark.unit
def test_uuid_resolution_preferred_over_slug(tmp_path: Path) -> None:
    """Criterion #1: UUID dir is tried before the slug dir."""
    root = tmp_path / "battery"
    _write_scenario(root / "uuid-x", "scenario_01_uc-foo.py", "uc-foo", program_id="byuuid")
    _write_scenario(root / "my-slug", "scenario_01_uc-foo.py", "uc-foo", program_id="byslug")
    result = probe_satisfied_issue(
        IssueRef(id="i", advances=["uc-foo"]), battery_root=root,
        program_uuid="uuid-x", program_slug="my-slug", has_use_cases=True,
        checkout_path=tmp_path, run=_fake_run("green"))
    assert result.evidence is not None and result.evidence.entry == "byuuid/uc-foo.check"


@pytest.mark.unit
def test_resolve_battery_dir_none_when_neither_exists(tmp_path: Path) -> None:
    """Degenerate: neither UUID nor slug directory exists -> None."""
    assert resolve_battery_dir(
        tmp_path / "battery", program_uuid="u", program_slug="s") is None


@pytest.mark.unit
def test_advances_exact_match_maps_nonmatch_unmapped(tmp_path: Path) -> None:
    """Criterion #2: an advances id exact-matching the scenario file maps; a non-matching
    id does not (isolated from refusal via has_use_cases=False)."""
    root = tmp_path / "battery"
    _write_scenario(root / "prog", "scenario_02_uc-cli-twin.py", "uc-cli-twin")
    kw = {"battery_root": root, "program_uuid": "prog", "program_slug": "prog",
          "has_use_cases": False, "checkout_path": tmp_path, "run": _fake_run("green")}
    assert probe_satisfied_issue(
        IssueRef(id="i", advances=["uc-cli-twin"]), **kw).verdict == "green"
    assert probe_satisfied_issue(
        IssueRef(id="i", advances=["uc-nope"]), **kw).verdict == "unmapped"


@pytest.mark.unit
def test_unmapped_with_use_cases_and_dir_is_refusal(tmp_path: Path) -> None:
    """Criterion #3: use_cases declared + battery dir present + UNMAPPED -> REFUSAL."""
    root = tmp_path / "battery"
    _write_scenario(root / "prog", "scenario_01_uc-foo.py", "uc-foo")
    result = probe_satisfied_issue(
        IssueRef(id="i", advances=["uc-missing"]), battery_root=root,
        program_uuid="prog", program_slug="prog", has_use_cases=True,
        checkout_path=tmp_path, run=_fake_run("green"))
    assert result.verdict == "refusal"
    assert result.evidence is None


@pytest.mark.unit
def test_no_use_cases_yields_unmapped_allowed(tmp_path: Path) -> None:
    """Criterion #4: a program with NO declared use cases still yields UNMAPPED."""
    root = tmp_path / "battery"
    _write_scenario(root / "prog", "scenario_01_uc-foo.py", "uc-foo")
    result = probe_satisfied_issue(
        IssueRef(id="i", advances=["uc-missing"]), battery_root=root,
        program_uuid="prog", program_slug="prog", has_use_cases=False,
        checkout_path=tmp_path, run=_fake_run("green"))
    assert result.verdict == "unmapped"


@pytest.mark.unit
def test_use_cases_but_no_battery_dir_is_unmapped(tmp_path: Path) -> None:
    """Refusal requires a resolved dir: use_cases declared but NO battery dir -> UNMAPPED
    (mapping absent, not broken)."""
    result = probe_satisfied_issue(
        IssueRef(id="i", advances=["uc-foo"]), battery_root=tmp_path / "battery",
        program_uuid="none", program_slug="none", has_use_cases=True,
        checkout_path=tmp_path, run=_fake_run("green"))
    assert result.verdict == "unmapped"


@pytest.mark.unit
def test_slug_id_not_contained_in_scenario_falls_to_none() -> None:
    """loom-issue-advances-typed-mapping: CHARACTERIZATION of the confirmed direction
    bug. resolve_scenario's no-advances branch tests `issue.id in scenario.scenario_id`,
    so a VP plan slug id ('cli-twin-status') is NOT a substring of the scenario id it
    serves ('uc-cli-twin') and maps to None (real captured identifiers, run 97f9411b).
    Permanent regression pin: this plan does NOT change resolution behavior, so this
    stays green until loom-issue-advances-carry-thread replaces slug containment.
    SIMULATION: B60 battery."""
    assert resolve_scenario(IssueRef(id="cli-twin-status"), [_scn("uc-cli-twin")]) is None
