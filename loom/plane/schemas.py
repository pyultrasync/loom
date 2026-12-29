"""Plane API schemas — the typed surface loom speaks to its work-state backbone.

Pinned against RECORDED responses from the live Plane CE v1.4.0 instance
(tests/fakes/recorded/*.json, captured 2026-08-02). Models are trimmed to the
fields loom actually reads; `extra="ignore"` tolerates additive upstream
fields, while the recorded-shape tests catch removals/renames (contract-drift
protection — DESIGN §6).

Real-API constraints encoded here, learned by probing:
- project names reject special characters (hyphens included);
- list endpoints are paginated envelopes (count/results/next_cursor/...);
- ``description_html`` is the writable issue body → the contract-fence carrier.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, field_validator

# Matches Plane CE v1.4.0 server-side validation (probe: "Project name cannot
# contain special characters."). Alnum + spaces + underscores only.
_PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9_ ]+$")
# The five fixed state groups Plane recognizes (states-list.json).
STATE_GROUPS = ("backlog", "unstarted", "started", "completed", "cancelled")


class PlaneModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


# ── response objects (subset loom reads) ─────────────────────────────


class PlaneProject(PlaneModel):
    id: str
    name: str
    identifier: str


class PlaneState(PlaneModel):
    id: str
    name: str
    group: str

    @field_validator("group")
    @classmethod
    def _known_group(cls, v: str) -> str:
        if v not in STATE_GROUPS:
            raise ValueError(f"unknown state group {v!r} (expected one of {STATE_GROUPS})")
        return v


class PlaneIssue(PlaneModel):
    id: str
    name: str
    description_html: str = ""
    state: str  # state UUID
    parent: str | None = None
    labels: list[str] = []
    project: str = ""


class PlaneLabel(PlaneModel):
    """Label entity (recorded: label-create.json) — issues reference labels by
    UUID; passing a name-string 400s (err-400-label-uuid.json, soak run
    a7722096)."""

    id: str
    name: str
    color: str = ""


class LabelCreate(PlaneModel):
    name: str
    color: str = "#f87171"


class PlaneComment(PlaneModel):
    """Comment-create response (recorded: comment-create.json). The seam only
    consumes id/comment_html/issue; everything else rides PlaneModel's
    tolerance for extra fields."""

    id: str
    comment_html: str
    issue: str
    project: str = ""


class WebhookRegistration(PlaneModel):
    """A Plane workspace webhook registration — the webhook-health probe READS it,
    never writes. Only the fields the probe compares are pinned; PlaneModel's
    extra='ignore' tolerates every other upstream field (additive-drift tolerance).
    ``is_delivering`` is an optional delivery-health signal: None = not reported by this
    Plane version (treated as not-failing), False = a reported failed/disabled delivery."""

    id: str = ""
    url: str = ""
    is_active: bool = True
    is_delivering: bool | None = None


class Paginated[T: PlaneModel](PlaneModel):
    """The envelope every Plane list endpoint returns (states-list.json)."""

    count: int
    results: list[T]
    next_cursor: str = ""
    next_page_results: bool = False


# ── request payloads ─────────────────────────────────────────────────


class ProjectCreate(PlaneModel):
    name: str
    identifier: str

    @field_validator("name")
    @classmethod
    def _plane_name_rules(cls, v: str) -> str:
        if not _PROJECT_NAME_RE.fullmatch(v):
            raise ValueError(
                f"Plane rejects project names with special characters: {v!r}"
            )
        return v

    @field_validator("identifier")
    @classmethod
    def _identifier_rules(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Z0-9]{1,12}", v):
            raise ValueError(f"identifier must be 1-12 uppercase alnum chars: {v!r}")
        return v


class StateCreate(PlaneModel):
    name: str
    group: str
    # REQUIRED by the real Plane CE v1.4.0 (captured 2026-08-02: creating a state
    # without color -> 400 err-400-state-color.json; the assumed shape passed the
    # fake and detonated on the first LIVE run, soak run 8852c2a6).
    color: str

    @field_validator("group")
    @classmethod
    def _known_group(cls, v: str) -> str:
        if v not in STATE_GROUPS:
            raise ValueError(f"unknown state group {v!r} (expected one of {STATE_GROUPS})")
        return v


class IssueCreate(PlaneModel):
    name: str
    description_html: str | None = None  # None = omit (real CE 400s a bare ""
    # with "Invalid HTML passed" — err-400-empty-html.json; senders wanting an
    # "empty" body must send "<p></p>")
    parent: str | None = None
    labels: list[str] = []
    state: str | None = None


class IssueUpdate(PlaneModel):
    name: str | None = None
    description_html: str | None = None
    state: str | None = None
    parent: str | None = None


class PlaneAPIError(RuntimeError):
    """Non-2xx from Plane. Carries status + the error body verbatim — loud."""

    def __init__(self, status: int, body: str, retry_after: int | None = None):
        self.status = status
        self.body = body
        self.retry_after = retry_after
        super().__init__(f"Plane API {status}: {body[:300]}")
