"""planner-target-checkout-view — zero-token target-checkout view for planning.

SIMULATION:planner-target-checkout-view. Hermetic: real files only under tmp_path,
a fake capturing transport returning canned ProgramPlan / PlanReviewVerdict JSON,
the knob toggled via PLANNING_CHECKOUT_VIEW + reset_config(); zero model/network.
Self-contained — no helpers imported from test_plan_pipeline.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.config import Config, reset_config
from loom.core.events import event_planning_checkout_view_skipped
from loom.plan.checkout_view import read_checkout_view, render_checkout_view
from loom.plan.contracts import (
	IssueSpec,
	PlanReviewVerdict,
	ProgramBrief,
	ProgramPlan,
)
from loom.plan.pipeline import run_planning

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _config_reset():
	"""Knob toggles go through the env + reset_config(); always restore after."""
	reset_config()
	yield
	reset_config()


def _brief() -> ProgramBrief:
	return ProgramBrief(goal="implement `src/foo.py`")


def _canned_plan(brief: ProgramBrief) -> ProgramPlan:
	issue = IssueSpec(
		title="do foo",
		need="implement foo",
		complexity="standard",
		model_hint="opus",
		priority="P2",
		acceptance=["ruff clean"],
		estimate_pts=1,
		scope_tag="core",
	)
	return ProgramPlan(brief=brief, issues=[issue])


class _FakeTransport:
	"""Capturing transport: records every prompt, returns an approved ProgramPlan
	JSON on the first call then PlanReviewVerdict(approved=True) JSON."""

	def __init__(self, brief: ProgramBrief) -> None:
		self.captured_prompts: list[dict[str, str]] = []
		self._responses = [
			_canned_plan(brief).model_dump_json(),
			PlanReviewVerdict(approved=True).model_dump_json(),
		]
		self._calls = 0

	def __call__(self, prompt: dict[str, str]) -> str:
		self.captured_prompts.append(prompt)
		raw = self._responses[min(self._calls, len(self._responses) - 1)]
		self._calls += 1
		return raw


def test_read_checkout_view_existing_file(tmp_path: Path) -> None:
	"""SIMULATION:planner-target-checkout-view — a brief-named file that exists is
	read verbatim into a typed FileView."""
	(tmp_path / "src").mkdir()
	(tmp_path / "src" / "foo.py").write_text("MARKER_CONTENT", encoding="utf-8")
	view = read_checkout_view(_brief(), tmp_path)
	assert len(view.files) == 1
	f = view.files[0]
	assert f.path == "src/foo.py"
	assert f.exists is True
	assert f.content is not None and "MARKER_CONTENT" in f.content


def test_render_checkout_view_existing_file(tmp_path: Path) -> None:
	"""SIMULATION:planner-target-checkout-view — the rendered planner block carries
	the real file contents."""
	(tmp_path / "src").mkdir()
	(tmp_path / "src" / "foo.py").write_text("MARKER_CONTENT", encoding="utf-8")
	rendered = render_checkout_view(read_checkout_view(_brief(), tmp_path))
	assert "MARKER_CONTENT" in rendered


def test_read_checkout_view_missing_file(tmp_path: Path) -> None:
	"""SIMULATION:planner-target-checkout-view — a brief-named path missing at HEAD
	is a typed exists=False entry, never a silent drop."""
	view = read_checkout_view(_brief(), tmp_path)
	assert view.files[0].exists is False
	assert view.files[0].content is None


def test_read_checkout_view_no_path_tokens(tmp_path: Path) -> None:
	"""SIMULATION:planner-target-checkout-view — a brief naming no backtick path
	tokens yields an empty view and an empty render."""
	brief = ProgramBrief(goal="no paths here")
	view = read_checkout_view(brief, tmp_path)
	assert view.files == []
	assert render_checkout_view(view) == ""


def test_run_planning_knob_on_with_ws_path(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	"""SIMULATION:planner-target-checkout-view — knob ON + checkout path: the
	planner prompt embeds the real file contents."""
	(tmp_path / "src").mkdir()
	(tmp_path / "src" / "foo.py").write_text("MARKER_CONTENT", encoding="utf-8")
	monkeypatch.setenv("PLANNING_CHECKOUT_VIEW", "true")
	reset_config()
	brief = _brief()
	transport = _FakeTransport(brief)
	result = run_planning(brief, transport, ws_path=str(tmp_path))
	assert isinstance(result, ProgramPlan)
	assert "MARKER_CONTENT" in transport.captured_prompts[0]["user_payload"]


def test_planning_checkout_view_reader_default_on(monkeypatch: pytest.MonkeyPatch) -> None:
	"""SIMULATION:planner-target-checkout-view — unset or blank -> on; an explicit
	off word (false/0/no/off, any case/whitespace) -> off."""
	monkeypatch.delenv("PLANNING_CHECKOUT_VIEW", raising=False)
	assert Config().planning_checkout_view is True
	for raw, expected in (("", True), ("true", True), ("false", False), ("0", False),
	                      ("no", False), ("off", False), (" OFF ", False)):
		monkeypatch.setenv("PLANNING_CHECKOUT_VIEW", raw)
		assert Config().planning_checkout_view is expected


def test_run_planning_knob_unset_embeds_view(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	"""SIMULATION:planner-target-checkout-view — knob UNSET (default-on) + checkout
	path: the planner prompt carries the TARGET CHECKOUT VIEW with the file contents."""
	monkeypatch.delenv("PLANNING_CHECKOUT_VIEW", raising=False)
	reset_config()
	(tmp_path / "src").mkdir()
	(tmp_path / "src" / "foo.py").write_text("MARKER_CONTENT", encoding="utf-8")
	brief = _brief()
	transport = _FakeTransport(brief)
	result = run_planning(brief, transport, ws_path=str(tmp_path))
	assert isinstance(result, ProgramPlan)
	payload = transport.captured_prompts[0]["user_payload"]
	assert "TARGET CHECKOUT VIEW" in payload
	assert "MARKER_CONTENT" in payload


def test_run_planning_knob_on_no_ws_path(monkeypatch: pytest.MonkeyPatch) -> None:
	"""SIMULATION:planner-target-checkout-view — knob ON without a checkout path
	emits the typed skip event through the ledger seam and still returns the
	approved plan (no bare return, no escalation)."""
	monkeypatch.setenv("PLANNING_CHECKOUT_VIEW", "true")
	reset_config()
	brief = _brief()
	transport = _FakeTransport(brief)
	records: list[dict] = []
	result = run_planning(brief, transport, ledger=records.append)
	assert any(
		r.get("kind") == event_planning_checkout_view_skipped for r in records
	)
	assert isinstance(result, ProgramPlan)


def test_run_planning_knob_off_inert(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	"""SIMULATION:planner-target-checkout-view — regression lock: with the knob
	explicitly off, no view is read, no skip event fires, and the planner prompt
	is byte-inert to the checkout contents (identical across differing checkouts)."""
	monkeypatch.setenv("PLANNING_CHECKOUT_VIEW", "false")
	reset_config()
	(tmp_path / "src").mkdir()
	payloads: list[str] = []
	for content in ("MARKER_CONTENT", "OTHER_CONTENT"):
		(tmp_path / "src" / "foo.py").write_text(content, encoding="utf-8")
		brief = _brief()
		transport = _FakeTransport(brief)
		records: list[dict] = []
		result = run_planning(
			brief, transport, ws_path=str(tmp_path), ledger=records.append
		)
		assert isinstance(result, ProgramPlan)
		assert not any(
			r.get("kind") == event_planning_checkout_view_skipped for r in records
		)
		payloads.append(transport.captured_prompts[0]["user_payload"])
	assert "MARKER_CONTENT" not in payloads[0]
	assert "TARGET CHECKOUT VIEW" not in payloads[0]
	assert payloads[0] == payloads[1]
