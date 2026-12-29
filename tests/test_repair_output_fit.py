"""repair-output-fit (DARK, REPAIR_OUTPUT_FIT): the lint gate and prepush full-gate repair
prompts carry the gate output fitted to REPAIR_OUTPUT_FIT_LIMIT (truncation marker, pytest
FAILED/ERROR summary lines, final lines); the gate's returned/recorded output is unchanged;
one typed repair_output_fitted event per cut prompt. Off == byte-identical prompts.

SIMULATION coverage: repair-output-fit. Hermetic: a real sqlite engine, THE shared
run_lint/run_agent fakes, injected clocks, no network.
"""

from __future__ import annotations

import pytest

import loom.core.graph as G
from loom.config import config, reset_config
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger, event_repair_output_fitted
from loom.core.graph import GraphDeps, LintRepairExhausted, _lint_gate, _prepush_gate
from loom.core.output_fit import FIT_MARKER_PREFIX, fit_gate_output
from loom.storage import init_db, make_engine
from loom.workspace.isolation import Workspace
from tests.fakes.prepush_gate import FakeRunLint, RecordingAgent

pytestmark = pytest.mark.unit

LIMIT = 4000
FAILED_LINES = [f"FAILED tests/test_m.py::test_n{i} - AssertionError\n" for i in range(20)]
SUMMARY = "=== 20 failed, 5 passed in 1.23s ===\n"
PYTEST_BIG = ("".join("E   " + "x" * 80 + "\n" for _ in range(600))
              + "=== short test summary info ===\n" + "".join(FAILED_LINES) + SUMMARY)
LINT_BIG = ("".join(f"a.py:{i}:1: F401 `os` imported but unused\n" for i in range(600))
            + "Found 600 errors.\n")
GATE_HEAD = "Gate output:\n"
LINT_HEAD = "Linter output:\n"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.setenv("SHIP_APPROVAL", "auto")
    monkeypatch.delenv("REPAIR_OUTPUT_FIT", raising=False)
    monkeypatch.delenv("REPAIR_OUTPUT_FIT_LIMIT", raising=False)
    monkeypatch.delenv("CHECK_COMMANDS_WITHHELD_ENV", raising=False)
    monkeypatch.delenv("SHIP_PREPUSH_BATTERY_COMMANDS", raising=False)
    monkeypatch.setenv("PREPUSH_EXHAUSTION_OUTPUT_FIT", "false")
    monkeypatch.setattr(G, "_discover_lint_cmd", lambda p: ["ruff", "check", "."])
    monkeypatch.setattr(G, "_discover_full_gate_cmds", lambda w: [["pytest"]])
    reset_config()
    yield monkeypatch
    reset_config()


def _switch(env, on: bool) -> None:
    env.setenv("REPAIR_OUTPUT_FIT", "true" if on else "false")
    env.setenv("REPAIR_OUTPUT_FIT_LIMIT", str(LIMIT))
    reset_config()


def _deps(tmp_path, lint) -> GraphDeps:
    eng = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(eng)
    return GraphDeps(plane=None, engine=eng, run_agent=RecordingAgent(), run_lint=lint,
                     run_gate2=lambda workspace, contract: (0, ""),
                     head_sha=lambda path: "sha",
                     commit_workspace=lambda path, message: True,
                     sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
                     ledger=EventLedger(tmp_path / "run-events.jsonl", now=lambda: 0.0))


def _state() -> dict:
    return {"user_id": "u1", "run_id": "r1"}


def _plan() -> PlanContract:
    return PlanContract(slug="p1", title="t", objective="o", allowed_files=["a.py"])


def _wsobj(tmp_path) -> Workspace:
    wt = tmp_path / "wt"
    wt.mkdir()
    return Workspace(path=wt, branch="impl/x", mode="worktree", lease_id="L1")


def _red(output: str) -> FakeRunLint:
    return FakeRunLint(lambda c, w, k: (1, output))


def _fitted(deps: GraphDeps) -> list[dict]:
    return [e["detail"] for e in deps.ledger.read() if e["kind"] == event_repair_output_fitted]


def part(prompt: str, head: str) -> str:
    return prompt[prompt.index(head) + len(head):prompt.rindex("\n\nPlan contract:\n")]


def test_config_defaults(env):
    """repair-output-fit: default-on (unset and blank read on), limit 60000; explicit off spellings read off."""
    cfg = config()
    assert cfg.repair_output_fit is True
    assert cfg.repair_output_fit_limit == 60000
    env.setenv("REPAIR_OUTPUT_FIT", "")
    reset_config()
    assert config().repair_output_fit is True
    for tok in ("false", "0", "no", "off", " OFF "):
        env.setenv("REPAIR_OUTPUT_FIT", tok)
        reset_config()
        assert config().repair_output_fit is False, tok
    _switch(env, True)
    cfg = config()
    assert cfg.repair_output_fit is True
    assert cfg.repair_output_fit_limit == LIMIT


def test_fit_under_limit_passthrough():
    """repair-output-fit: output at or under the limit passes through unchanged, no marker."""
    assert fit_gate_output("abc", 10) == "abc"
    assert fit_gate_output("", 10) == ""
    assert FIT_MARKER_PREFIX not in fit_gate_output("abc", 10)


def test_fit_pytest_keeps_failures_and_tail():
    """repair-output-fit: pytest output keeps the marker, every FAILED line and the tail."""
    r = fit_gate_output(PYTEST_BIG, LIMIT)
    assert len(r) <= LIMIT
    assert r.startswith(FIT_MARKER_PREFIX)
    assert r.endswith(SUMMARY)
    for line in FAILED_LINES:
        assert line in r


def test_fit_failures_alone_exceed_limit():
    """repair-output-fit: when FAILED lines alone exceed the limit the result is still
    bounded and ends with the summary line."""
    output = ("=== short test summary info ===\n"
              + "".join(f"FAILED tests/test_m.py::test_n{i} - AssertionError\n"
                        for i in range(2000))
              + SUMMARY)
    r = fit_gate_output(output, LIMIT)
    assert len(r) <= LIMIT
    assert r.endswith(SUMMARY)


def test_fit_lint_is_tail_only():
    """repair-output-fit: non-pytest output keeps the marker plus the final lines only."""
    r = fit_gate_output(LINT_BIG, LIMIT)
    assert len(r) <= LIMIT
    assert r.startswith(FIT_MARKER_PREFIX)
    assert r.endswith("Found 600 errors.\n")
    assert r.splitlines()[1].startswith("a.py:")


def test_prepush_on_fits_prompt_and_keeps_raw_output(env, tmp_path):
    """repair-output-fit: switch on -> each prepush repair prompt is fitted (marker, summary,
    every FAILED line) while the returned and ledgered output stay raw; one event per cut."""
    _switch(env, True)
    deps = _deps(tmp_path, _red(PYTEST_BIG))
    result = _prepush_gate(deps, _state(), _wsobj(tmp_path), _plan(), "p1",
                           {"project_id": "P", "issue_id": "I"})
    assert result[0] is False
    assert result[2] == PYTEST_BIG
    exhausted = [e["detail"] for e in deps.ledger.read() if e["kind"] == "prepush_gate_exhausted"]
    assert exhausted == [{"output": PYTEST_BIG}]
    prompts = deps.run_agent.prompts
    assert len(prompts) == 3
    for prompt in prompts:
        p = part(prompt, GATE_HEAD)
        assert len(p) <= LIMIT
        assert FIT_MARKER_PREFIX in p
        assert SUMMARY in p
        for line in FAILED_LINES:
            assert line in p
    events = _fitted(deps)
    assert len(events) == 3
    for e in events:
        assert e["gate"] == "prepush"
        assert e["original_chars"] == len(PYTEST_BIG)
        assert e["limit"] == LIMIT


def test_prepush_unset_fits_prompt_default_on(env, tmp_path):
    """repair-output-fit (default-on): REPAIR_OUTPUT_FIT unset -> each prepush repair prompt is fitted and one repair_output_fitted event fires per prompt; the returned output stays raw."""
    env.setenv("REPAIR_OUTPUT_FIT_LIMIT", str(LIMIT))
    reset_config()
    deps = _deps(tmp_path, _red(PYTEST_BIG))
    result = _prepush_gate(deps, _state(), _wsobj(tmp_path), _plan(), "p1",
                           {"project_id": "P", "issue_id": "I"})
    assert result[2] == PYTEST_BIG
    prompts = deps.run_agent.prompts
    assert prompts
    for prompt in prompts:
        p = part(prompt, GATE_HEAD)
        assert len(p) <= LIMIT and FIT_MARKER_PREFIX in p
    assert len(_fitted(deps)) == len(prompts)


def test_prepush_off_verbatim(env, tmp_path):
    """repair-output-fit: switch off -> every prepush prompt carries the raw output
    byte-for-byte and no repair_output_fitted event fires."""
    _switch(env, False)
    deps = _deps(tmp_path, _red(PYTEST_BIG))
    _prepush_gate(deps, _state(), _wsobj(tmp_path), _plan(), "p1",
                  {"project_id": "P", "issue_id": "I"})
    prompts = deps.run_agent.prompts
    assert prompts
    for prompt in prompts:
        assert part(prompt, GATE_HEAD) == PYTEST_BIG
    assert _fitted(deps) == []


def test_lint_on_fits_prompt_and_keeps_raw_output(env, tmp_path):
    """repair-output-fit: switch on -> each lint repair prompt is fitted while
    LintRepairExhausted still carries the raw output; events carry gate lint."""
    _switch(env, True)
    deps = _deps(tmp_path, _red(LINT_BIG))
    with pytest.raises(LintRepairExhausted) as e:
        _lint_gate(deps, _state(), _wsobj(tmp_path), _plan(), "p1")
    assert e.value.output == LINT_BIG
    prompts = deps.run_agent.prompts
    assert prompts
    for prompt in prompts:
        p = part(prompt, LINT_HEAD)
        assert len(p) <= LIMIT
        assert FIT_MARKER_PREFIX in p
        assert "Found 600 errors." in p
    events = _fitted(deps)
    assert len(events) == len(prompts)
    assert all(ev["gate"] == "lint" for ev in events)


def test_lint_on_pytest_shaped_keeps_failures(env, tmp_path):
    """repair-output-fit: pytest-shaped output through the lint gate keeps every FAILED
    line in each fitted prompt."""
    _switch(env, True)
    deps = _deps(tmp_path, _red(PYTEST_BIG))
    with pytest.raises(LintRepairExhausted):
        _lint_gate(deps, _state(), _wsobj(tmp_path), _plan(), "p1")
    prompts = deps.run_agent.prompts
    assert prompts
    for prompt in prompts:
        p = part(prompt, LINT_HEAD)
        for line in FAILED_LINES:
            assert line in p


def test_lint_off_verbatim(env, tmp_path):
    """repair-output-fit: switch off -> every lint prompt carries the raw output
    byte-for-byte and no repair_output_fitted event fires."""
    _switch(env, False)
    deps = _deps(tmp_path, _red(LINT_BIG))
    with pytest.raises(LintRepairExhausted):
        _lint_gate(deps, _state(), _wsobj(tmp_path), _plan(), "p1")
    prompts = deps.run_agent.prompts
    assert prompts
    for prompt in prompts:
        assert part(prompt, LINT_HEAD) == LINT_BIG
    assert _fitted(deps) == []
