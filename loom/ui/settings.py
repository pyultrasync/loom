"""loom.ui.settings — B47: read-only /ui/settings config inspector.

A single trustworthy view of every configuration knob loom honors, generated
from the SINGLE source of truth env-registry.yaml (P22a) joined with the current
effective value read through loom.config (the one os.environ seam). Non-secret
knobs show their effective value; secret knobs (registry ``secret: true``) render
ONLY the mask set/unset — keyed off the registry flag, never value inspection —
so no secret string ever reaches the page. Read-only: no forms, no POST, no
config mutation, no restart action (restart_scope is displayed only).
Session-gated identically to /ui/ and /ui/gate (anonymous -> 303 to login).
Twin of the predecessor P22.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from loom.config import config
from loom.core.config_doctor import config_env_reads
from loom.server.sessions import SESSION_COOKIE, resolve_session
from loom.ui import render as _render

#: Repo-root registry (loom/ui/settings.py -> parents[2] == repo root).
_REGISTRY_PATH = Path(__file__).parents[2] / "env-registry.yaml"
_LOGIN = "/auth/github"
#: Four U+2022 bullets — the ONLY thing a secret knob ever renders.
_MASK = "••••"
#: loom/ui/settings.py -> parents[1] == loom/; the one module that reads os.environ.
_CONFIG_PATH = Path(__file__).parents[1] / "config.py"
#: Fail-closed name parts: an UNREGISTERED setting (no secret flag) whose upper-cased
#: name contains any of these renders only the mask. Never weakened for a known non-secret.
_SECRET_NAME_PARTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
#: Purpose cell for a read-but-unregistered setting (no template change needed).
_UNREGISTERED = "unregistered (read by loom/config.py, absent from env-registry.yaml)"
#: Value cell for a read setting with NO matching Config attribute (getattr miss): loom
#: cannot read its value. Distinct from a readable-but-unset value (None -> blank cell).
_UNREADABLE = "value not readable"
#: getattr default distinguishing 'no Config attribute' from an attribute whose value is None.
_NO_ATTR = object()

router = APIRouter()


def load_registry(path=None) -> dict | None:
	"""Return the ``knobs`` map from env-registry.yaml, or None when the file is
	absent (the degenerate case the page renders as 'registry missing'). Tolerant
	like the reconciler readers: a missing file never raises."""
	p = Path(path or _REGISTRY_PATH)
	if not p.exists():
		return None
	data = yaml.safe_load(p.read_text()) or {}
	return data.get("knobs") or {}


def read_setting_names(knobs: dict | None, config_path=None) -> set[str]:
	"""Every setting name the configuration reads: the registry knob names joined with
	every name loom/config.py reads through an _env*() helper (static AST read via
	config_doctor.config_env_reads, so read-but-unregistered names are included)."""
	return set(knobs or {}) | config_env_reads(Path(config_path or _CONFIG_PATH))


def _secret_like(name: str) -> bool:
	"""Fail-closed secret test for an unregistered name (case-insensitive containment)."""
	upper = name.upper()
	return any(part in upper for part in _SECRET_NAME_PARTS)


def build_rows(knobs: dict, names=()) -> list[dict]:
	"""Join each registry knob with its effective value from loom.config. The
	effective value is ``getattr(config(), NAME.lower())`` — the exact lowercase
	Config attribute (a frozen dataclass; reads have no side effects). Secret
	knobs NEVER put their raw value in a row: only the set/unset mask, computed
	from the value's truthiness. Then one row per name in ``names`` absent from
	``knobs`` (sorted), marked unregistered; its value is masked when the name is
	secret-like (fail closed — there is no secret flag). A name with no Config attribute
	renders the value cell "value not readable" (identity check against the _NO_ATTR
	sentinel); a present attribute whose value is None still renders blank."""
	rows = []
	for name, meta in knobs.items():
		meta = meta or {}
		secret = bool(meta.get("secret", False))
		raw = getattr(config(), name.lower(), _NO_ATTR)
		if raw is _NO_ATTR:
			value = _UNREADABLE
		elif secret:
			value = f"{_MASK} set" if raw else f"{_MASK} unset"
		else:
			value = "" if raw is None else str(raw)
		default = meta.get("default")
		rows.append({
			"name": name,
			"purpose": meta.get("purpose", ""),
			"type": meta.get("type", ""),
			"default": "" if default is None else str(default),
			"restart_scope": meta.get("restart_scope", ""),
			"value": value,
		})
	for name in sorted(set(names) - set(knobs)):
		raw = getattr(config(), name.lower(), _NO_ATTR)
		if raw is _NO_ATTR:
			value = _UNREADABLE
		elif _secret_like(name):
			value = f"{_MASK} set" if raw else f"{_MASK} unset"
		else:
			value = "" if raw is None else str(raw)
		rows.append({
			"name": name,
			"purpose": _UNREGISTERED,
			"type": "",
			"default": "",
			"restart_scope": "",
			"value": value,
		})
	return rows


def render_settings(knobs, names=None) -> str:
	"""Render the read-only settings page. ``knobs is None`` (registry absent)
	renders the 'registry missing' message; otherwise one autoescaped row per
	knob. Reuses the shared autoescaped Jinja env (loom.ui.render). ``names``
	defaults to read_setting_names(knobs) so read-but-unregistered settings render
	as extra rows."""
	if names is None:
		names = read_setting_names(knobs)
	return _render.render(
		"pages/settings.html",
		{"missing": knobs is None, "rows": build_rows(knobs or {}, names)},
	)


@router.get("/ui/settings", response_class=HTMLResponse)
def settings(request: Request):
	"""GET /ui/settings — the read-only config inspector, session-gated exactly
	like /ui/ and /ui/gate (anonymous -> 303). Read-only: no writes, no Plane,
	no restart action."""
	state = request.app.state
	if resolve_session(state.ui_engine, request.cookies.get(SESSION_COOKIE)) is None:
		return RedirectResponse(_LOGIN, status_code=303)
	return HTMLResponse(render_settings(load_registry()))
