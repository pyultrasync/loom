"""Credential preflight (b10) — probe a run's required credentials at admission
before a single model token is burned (DESIGN §15 failure-meaning taxonomy: an
ENVIRONMENT/provisioning gap is caught and remediated, never blamed on the work
mid-run — the admission-time analog of SIMULATION E14/E8).

READ-ONLY over the loom.auth vault seam (loom.auth.vault.get_secret): presence
and non-emptiness only, NEVER validity/liveness (no network to GitHub/Plane).
It reports a typed result; the caller (loom/server/runs.py create_run raises
PreflightError, mapped to a 422 in the POST /api/runs handler) dispositions it.

#111 dotenv lesson: under python-dotenv, ``KEY=  # comment`` parses with the
inline comment AS the value (``"# comment"``) and ``KEY=`` yields the empty
string — so "the env var exists" does not mean "a real credential is set". A
blank / whitespace-only value is therefore treated as ABSENT here (stripped-empty
== missing); the operator who left a placeholder gets the same actionable 422 as
one who set nothing. Detecting a non-blank-but-bogus value (e.g. a stray
``# comment``) is deliberately out of scope — that is a validity probe, and this
module is presence-only.
"""
from __future__ import annotations

from collections.abc import Callable

import httpx
from pydantic import BaseModel

from loom.auth.vault import get_secret as _vault_get_secret
from loom.board_backend import (
    BOARD_BACKEND_LOCAL,
    PREFLIGHT_SKIP_REASON_LOCAL,
    local_board_selected,
)
from loom.config import config
from loom.core.failures import classify_failure_with_rule
from loom.plane.schemas import PlaneAPIError

# The user's GitHub push token is stored in the vault under this name at OAuth
# callback (loom/server/app.py: put_secret(..., "oauth_access_token", ...)); the
# ship seam (loom/core/ship.py askpass_env) fails FAST on an empty one — preflight
# catches that at admission instead of mid-run.
SHIP_TOKEN_SECRET_NAME = "oauth_access_token"

SHIP_TOKEN_HINT = (
    "no stored GitHub push token — sign in at /auth/github to authorize pushes "
    "before starting an https run"
)
PLANE_TOKEN_HINT = (
    "PLANE_API_TOKEN is empty but PLANE_WORKSPACE_SLUG is set — set PLANE_API_TOKEN "
    "in the server environment, or clear PLANE_WORKSPACE_SLUG if this deployment "
    "does not write to Plane"
)
PLANE_PREFLIGHT_RUN_CREDENTIALS = "run_credentials_plane_token"


class MissingCredential(BaseModel):
    name: str
    hint: str


class PreflightResult(BaseModel):
    ok: bool
    missing: list[MissingCredential] = []
    plane_check_skipped: str = ""


class PreflightError(RuntimeError):
    """Raised by admission when a run is missing a credential it will inevitably
    need. Carries the typed result so the endpoint renders actionable hints."""

    def __init__(self, result: PreflightResult) -> None:
        self.result = result
        names = ", ".join(m.name for m in result.missing)
        super().__init__(f"missing required credentials: {names}")


def _present(value: str | None) -> bool:
    """A credential is present only if non-empty after stripping — a blank or
    placeholder (#111 dotenv ``KEY=``/``KEY=  # comment``) counts as absent."""
    return bool(value and value.strip())


def plane_writes_configured(cfg) -> bool:
    """The ONE Plane-applicability rule shared by admission credential preflight and the program-planning reachability preflight: Plane writes are configured when PLANE_WORKSPACE_SLUG is set (stripped-non-empty)."""
    return _present(cfg.plane_workspace_slug)


def check_run_credentials(
    engine,
    user_id: str,
    repo_url: str,
    *,
    get_secret: Callable[..., str | None] = _vault_get_secret,
) -> PreflightResult:
    """Presence-only probe of the credentials a run needs. NEVER raises on a
    missing credential (absence -> a missing-list entry, not an exception).

    - A local-path repo_url (starts with '/') pushes with NO credentials
      (loom/core/ship.py push()), so no vault read and no ship token required.
    - Any other (https / unrecognized) repo_url needs the user's stored push
      token; absent (None) or present-but-empty both count as missing.
    - Plane writes are 'configured' when PLANE_WORKSPACE_SLUG is set (the
      operator has pointed loom at a Plane workspace); then PLANE_API_TOKEN must
      be present, else Plane writes inevitably 401.
    """
    cfg = config()
    missing: list[MissingCredential] = []

    if not repo_url.startswith("/"):
        token = get_secret(engine, user_id, SHIP_TOKEN_SECRET_NAME,
                           secret_key=cfg.loom_secret_key)
        if not _present(token):
            missing.append(MissingCredential(name=SHIP_TOKEN_SECRET_NAME,
                                             hint=SHIP_TOKEN_HINT))

    plane_skip = ""
    if local_board_selected(cfg.board_backend):  # no Plane to write: caller emits the typed skip
        plane_skip = PREFLIGHT_SKIP_REASON_LOCAL
    elif plane_writes_configured(cfg) and not _present(cfg.plane_api_token):
        missing.append(MissingCredential(name="plane_api_token", hint=PLANE_TOKEN_HINT))

    return PreflightResult(ok=not missing, missing=missing, plane_check_skipped=plane_skip)


# program-plan-plane-reachability-preflight verdict tokens (exact-string equality).
PLANE_REACH_SKIPPED_SWITCH_OFF = "skipped_switch_off"
PLANE_REACH_SKIPPED_DRY_RUN = "skipped_dry_run"
PLANE_REACH_SKIPPED_NO_WORKSPACE = "skipped_no_workspace"
PLANE_REACH_REACHABLE = "reachable"
PLANE_REACH_UNREACHABLE = "unreachable"
PLANE_REACH_SKIPPED_LOCAL_BOARD = "skipped_local_board"


class PlaneReachability(BaseModel):
    verdict: str
    failure_class: str = ""
    classifying_rule: str = ""
    error: str = ""
    board_backend: str = ""
    http_status: int = 0  # set when the probe got an HTTP error reply (PlaneAPIError.status)


def check_plane_reachable(*, dry_run: bool, probe: Callable[[], object], cfg=None) -> PlaneReachability:
    """Zero-token Plane reachability preflight for a saving program-planning run (dark,
    PLAN_PLANE_REACHABILITY_PREFLIGHT). Order: BOARD_BACKEND=local -> skipped_local_board (no probe); switch off -> skipped_switch_off (no
    probe); dry_run -> skipped_dry_run; not plane_writes_configured -> skipped_no_workspace;
    else probe() once. httpx.TransportError or PlaneAPIError (any non-2xx reply, http_status set) -> unreachable, classified by the ONE §6.1 classifier (classify_failure_with_rule). A clean return -> reachable. The probe's
    timeout is the httpx client's own bound; no retry, no wait."""
    cfg = cfg or config()
    if local_board_selected(cfg.board_backend):  # no Plane deployment: never probe
        return PlaneReachability(verdict=PLANE_REACH_SKIPPED_LOCAL_BOARD,
                                 board_backend=BOARD_BACKEND_LOCAL)
    if not cfg.plan_plane_reachability_preflight:
        return PlaneReachability(verdict=PLANE_REACH_SKIPPED_SWITCH_OFF)
    if dry_run:
        return PlaneReachability(verdict=PLANE_REACH_SKIPPED_DRY_RUN)
    if not plane_writes_configured(cfg):
        return PlaneReachability(verdict=PLANE_REACH_SKIPPED_NO_WORKSPACE)
    try:
        probe()
    except httpx.TransportError as exc:
        cls, rule = classify_failure_with_rule(exc)
        return PlaneReachability(verdict=PLANE_REACH_UNREACHABLE, failure_class=cls,
                                 classifying_rule=rule, error=str(exc)[:400])
    except PlaneAPIError as exc:  # an HTTP error reply is NEVER reachable
        cls, rule = classify_failure_with_rule(exc)
        return PlaneReachability(verdict=PLANE_REACH_UNREACHABLE, failure_class=cls,
                                 classifying_rule=rule, error=str(exc)[:400],
                                 http_status=exc.status)
    return PlaneReachability(verdict=PLANE_REACH_REACHABLE)
