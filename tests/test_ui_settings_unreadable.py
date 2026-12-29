"""Hermetic: /ui/settings labels a read setting whose value cannot be read (no Config
attribute) as 'value not readable', distinct from a readable-but-unset (None) value,
which still renders blank. SIMULATION: config-inspection read path (B47).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from loom.ui import settings as S
from loom.ui.settings import build_rows, render_settings

pytestmark = pytest.mark.unit

_KNOBS = {
	"LOOM_HOME": {"purpose": "p", "type": "path", "default": "", "secret": False,
	              "restart_scope": "server"},
	"RUN_BUDGET_TOKENS": {"purpose": "p", "type": "int", "default": "", "secret": False,
	                      "restart_scope": "server"},
	"LOOM_GONE_KNOB": {"purpose": "p", "type": "str", "default": "", "secret": False,
	                   "restart_scope": "server"},
	"PLANE_API_TOKEN": {"purpose": "p", "type": "str", "default": "", "secret": True,
	                    "restart_scope": "server"},
}
_NAMES = set(_KNOBS) | {"WATCHDOG_STALE_SEC"}


def _fake():
	# LOOM_GONE_KNOB and WATCHDOG_STALE_SEC deliberately have NO attribute (unreadable).
	return SimpleNamespace(loom_home="/tmp/loom", run_budget_tokens=None, plane_api_token="")


def _value_cell(html: str, name: str) -> str:
	row = html[html.find(f'data-knob="{name}"'):]
	row = row[:row.find("</tr>")]
	open_tag = '<td class="settings__value">'
	start = row.find(open_tag) + len(open_tag)
	return row[start:row.find("</td>", start)]


def test_unreadable_setting_rendered_with_label(monkeypatch):
	"""A registered and an unregistered read setting with no Config attribute both
	render 'value not readable' in their value cell. SIMULATION: config-inspection (B47)."""
	monkeypatch.setattr(S, "config", _fake)
	html = render_settings(_KNOBS, names=_NAMES)
	assert _value_cell(html, "LOOM_GONE_KNOB") == "value not readable"
	assert _value_cell(html, "WATCHDOG_STALE_SEC") == "value not readable"


def test_readable_unset_and_set_settings_not_labelled(monkeypatch):
	"""A readable-but-unset (None) setting stays blank, a set one shows its value, and a
	readable unset secret keeps its mask: none carries the unreadable label.
	SIMULATION: config-inspection (B47)."""
	monkeypatch.setattr(S, "config", _fake)
	html = render_settings(_KNOBS, names=_NAMES)
	assert _value_cell(html, "RUN_BUDGET_TOKENS") == ""
	assert _value_cell(html, "LOOM_HOME") == "/tmp/loom"
	assert _value_cell(html, "PLANE_API_TOKEN") == "•••• unset"
	assert html.count("value not readable") == 2


def test_build_rows_value_distinguishes_unreadable_from_unset(monkeypatch):
	"""View-model level: build_rows keys the label on the missing attribute, never on
	an empty value. SIMULATION: config-inspection (B47)."""
	monkeypatch.setattr(S, "config", _fake)
	rows = {r["name"]: r["value"] for r in build_rows(_KNOBS, _NAMES)}
	assert rows["LOOM_GONE_KNOB"] == "value not readable"
	assert rows["WATCHDOG_STALE_SEC"] == "value not readable"
	assert rows["RUN_BUDGET_TOKENS"] == ""
