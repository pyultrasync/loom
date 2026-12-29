"""Hermetic /ui/settings config-inspector tests (B47; twin of the predecessor P22).

The settings page renders every knob from env-registry.yaml joined with the
effective value from loom.config: non-secret knobs show the value, secret knobs
show ONLY the set/unset mask and the raw secret string never appears in the
HTML. Missing registry degrades to a plain 'registry missing' message; the page
is session-gated exactly like /ui/. Pure test-client render — no network, no
live Plane. SIMULATION: config-inspection read path (B47).
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from loom.storage import init_db, make_engine
from loom.ui import settings as S
from loom.ui.bus import EventBus
from loom.ui.routes import configure_ui
from loom.ui.settings import load_registry, read_setting_names, render_settings

pytestmark = pytest.mark.unit


def test_registry_roundtrip_lists_every_declared_knob():
	"""B47: the real env-registry.yaml renders — every declared knob name appears
	and the type/restart_scope column cells render."""
	knobs = load_registry()
	assert knobs  # the real registry is present at repo root
	html = render_settings(knobs)
	for name in knobs:
		assert name in html
	assert "workspace mode: worktree | clone" in html  # ISOLATION purpose
	assert ">enum<" in html  # a type cell renders
	assert ">child<" in html  # a restart_scope cell renders


def test_secret_value_never_appears_and_masks_set_unset(monkeypatch):
	"""B47 core invariant: a set secret's real value is nowhere in the HTML; set
	vs unset secrets show the mask; a non-secret effective value IS shown."""
	fake = SimpleNamespace(
		plane_api_token="SUPER-SECRET-TOKEN-XYZ",  # secret + set
		github_client_secret="",                    # secret + unset
		loom_home="/tmp/loom",                       # non-secret + shown
	)
	monkeypatch.setattr(S, "config", lambda: fake)
	knobs = {
		"PLANE_API_TOKEN": {"purpose": "p", "type": "str", "default": "",
		                    "secret": True, "restart_scope": "server"},
		"GITHUB_CLIENT_SECRET": {"purpose": "p", "type": "str", "default": "",
		                         "secret": True, "restart_scope": "server"},
		"LOOM_HOME": {"purpose": "p", "type": "path", "default": "~/loom",
		              "secret": False, "restart_scope": "server"},
	}
	html = render_settings(knobs)
	assert "SUPER-SECRET-TOKEN-XYZ" not in html
	assert "•••• set" in html
	assert "•••• unset" in html
	assert "/tmp/loom" in html


_ROOT = Path(__file__).resolve().parents[1]


def _scan_config_reads() -> set[str]:
	text = (_ROOT / "loom" / "config.py").read_text()
	return set(re.findall(r'\b_env(?:_int|_int_or_none|_float)?\(\s*"([A-Z][A-Z0-9_]*)"', text))


def _yaml_knobs() -> set[str]:
	return set(yaml.safe_load((_ROOT / "env-registry.yaml").read_text())["knobs"])


def test_read_setting_names_covers_registered_and_unregistered():
	"""The read-name set is every registry knob plus every name loom/config.py
	reads, checked against an independent regex scan + direct yaml load, and a
	read name pruned from the registry surfaces as unregistered. SIMULATION: config-inspection read path (B47)."""
	expected = _scan_config_reads() | _yaml_knobs()
	assert read_setting_names(load_registry()) == expected
	assert _scan_config_reads() <= _yaml_knobs()
	dropped = min(_scan_config_reads())
	pruned = {k: v for k, v in load_registry().items() if k != dropped}
	assert read_setting_names(pruned) - set(pruned) == {dropped}


def test_page_lists_every_read_setting(tmp_path, monkeypatch):
	"""The production-assembled /ui/settings page renders one row per read
	setting, registered or not, and marks the unregistered ones.
	SIMULATION: config-inspection read path (B47)."""
	dropped = min(_scan_config_reads())
	reg = tmp_path / "env-registry.yaml"
	reg.write_text(yaml.safe_dump({"knobs": {k: v for k, v in load_registry().items() if k != dropped}}))
	monkeypatch.setattr(S, "_REGISTRY_PATH", reg)
	client = _client(tmp_path, monkeypatch)
	html = client.get("/ui/settings").text
	for name in _scan_config_reads() | _yaml_knobs():
		assert f'data-knob="{name}"' in html
	assert f'data-knob="{dropped}"' in html
	assert "unregistered" in html


@pytest.mark.parametrize("name", [
	"LOOM_EXTRA_API_KEY", "LOOM_X_TOKEN", "LOOM_X_SECRET",
	"LOOM_X_PASSWORD", "LOOM_X_CREDENTIAL", "loom_x_token",
])
def test_unregistered_secret_like_value_masked(monkeypatch, name):
	"""An unregistered secret-like name renders only the mask (fail closed), a
	registered secret stays masked, and a plain unregistered value is shown.
	SIMULATION: config-inspection read path (B47)."""
	fake = SimpleNamespace(plane_api_token="REG-SECRET-111",
	                       loom_plain_knob="plain-visible-333")
	setattr(fake, name.lower(), "UNREG-SECRET-222")
	monkeypatch.setattr(S, "config", lambda: fake)
	knobs = {
		"PLANE_API_TOKEN": {"purpose": "p", "type": "str", "default": "",
		                    "secret": True, "restart_scope": "server"},
	}
	html = render_settings(knobs, names={"PLANE_API_TOKEN", name, "LOOM_PLAIN_KNOB"})
	assert "REG-SECRET-111" not in html
	assert "UNREG-SECRET-222" not in html
	assert html.count("•••• set") == 2
	assert "plain-visible-333" in html


def test_missing_registry_renders_message_not_error(tmp_path):
	"""B47 degenerate case: no env-registry.yaml -> 'registry missing', no raise."""
	assert load_registry(path=tmp_path / "nope.yaml") is None
	html = render_settings(None)
	assert "registry missing" in html


def _client(tmp_path, monkeypatch, *, authed=True):
	if authed:
		monkeypatch.setattr(S, "resolve_session", lambda *a, **k: object())
	engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
	init_db(engine)
	app = FastAPI()
	configure_ui(app, bus=EventBus(), engine=engine)
	return TestClient(app)


def test_settings_requires_session(tmp_path, monkeypatch):
	"""B47: anonymous GET /ui/settings 303s to login, exactly like /ui/."""
	client = _client(tmp_path, monkeypatch, authed=False)
	resp = client.get("/ui/settings", follow_redirects=False)
	assert resp.status_code == 303
	assert resp.headers["location"] == "/auth/github"


def test_settings_renders_for_session(tmp_path, monkeypatch):
	"""B47: an authed GET /ui/settings renders the real registry — a known knob
	name and the secret mask are present."""
	client = _client(tmp_path, monkeypatch)
	html = client.get("/ui/settings").text
	assert "PLANE_API_TOKEN" in html
	assert "••••" in html
