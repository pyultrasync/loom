"""CI job time-limit guard (ci-job-time-limit-guard). SIM: test-infra.

Every job under `jobs:` in every .github/workflows/*.yml|*.yaml declares a job-level
`timeout-minutes` that is a positive int, so no job falls back to the 6-hour default.
Walks only `jobs:` (PyYAML parses `on:` as True; never read). Reusable-workflow jobs
(job-level `uses:`) cannot take timeout-minutes; none exist at HEAD, so EXEMPT is empty.
"""

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOWS = _ROOT / ".github" / "workflows"
_EXPECTED_MINUTES = 10
# job name -> reason; reusable-workflow jobs only. Empty: no `uses:` job exists today.
_EXEMPT: dict[str, str] = {}


def _workflow_files() -> list[Path]:
    return sorted([*_WORKFLOWS.glob("*.yml"), *_WORKFLOWS.glob("*.yaml")])


def _jobs(text: str) -> dict:
    doc = yaml.safe_load(text)
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    return jobs if isinstance(jobs, dict) else {}


def _limit_violations(jobs: dict) -> list[str]:
    bad: list[str] = []
    for name, job in jobs.items():
        if name in _EXEMPT:
            continue
        value = job.get("timeout-minutes") if isinstance(job, dict) else None
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            bad.append(name)
    return bad


def test_workflow_files_define_jobs():
    """SIM test-infra: a parse miss / missing file / empty jobs is a failure, never a pass."""
    files = _workflow_files()
    assert files, f"no workflow files under {_WORKFLOWS}"
    for path in files:
        assert _jobs(path.read_text(encoding="utf-8")), f"{path.name}: no jobs under `jobs:`"


def test_every_job_declares_positive_time_limit():
    """SIM test-infra: every CI job has a positive-int job-level timeout-minutes."""
    for path in _workflow_files():
        bad = _limit_violations(_jobs(path.read_text(encoding="utf-8")))
        assert bad == [], f"{path.name}: jobs without a positive timeout-minutes: {bad}"


def test_every_job_time_limit_is_ten_minutes():
    """SIM test-infra: the committed limit is the fixed 10-minute literal."""
    for path in _workflow_files():
        for name, job in _jobs(path.read_text(encoding="utf-8")).items():
            if name not in _EXEMPT:
                assert job["timeout-minutes"] == _EXPECTED_MINUTES, f"{path.name}:{name}"


def test_guard_fails_when_a_job_limit_is_removed():
    """SIM test-infra: removing one job's timeout-minutes line makes the guard name that job."""
    text = (_WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    line = "    timeout-minutes: 10\n"
    assert text.count(line) == 1
    assert _limit_violations(_jobs(text.replace(line, ""))) == ["unit"]


@pytest.mark.parametrize("value", [0, -5, "10", True, None, 2.5])
def test_guard_rejects_non_positive_int_limits(value):
    """SIM test-infra: zero, negative, string, bool, null and float limits are violations."""
    assert _limit_violations({"j": {"timeout-minutes": value}}) == ["j"]


def test_guard_reports_empty_jobs_as_empty():
    """SIM test-infra: a doc with no jobs yields no jobs, so the define-jobs test catches it."""
    assert _jobs("name: x\non: push\njobs: {}\n") == {}
    assert _jobs("") == {}
