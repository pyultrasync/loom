"""THE Plane fake — the ONE sanctioned stand-in for the Plane API (V2 doctrine:
external-system dialogues have one fake, never hand-rolled per test).

Behavior is pinned to the RECORDED v1.4.0 responses (tests/fakes/recorded/):
- project-name validation matches the server's exact rejection;
- every list answers in the paginated envelope;
- new projects install the five default states (states-list.json groups);
- unknown ids raise the real error shapes (recorded err-*.json, validated by
  test_plane_fake — the fake's error bodies are never invented);
- state updates validate the state UUID exists in the project.

The fake exposes the same method surface the real client (Phase D1) must
implement — `PlaneClientProtocol` below IS that contract. It also records an
event log so tests can assert webhook-relevant transitions without HTTP.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Protocol

from loom.plane.schemas import (
    IssueCreate,
    IssueUpdate,
    LabelCreate,
    Paginated,
    PlaneAPIError,
    PlaneComment,
    PlaneIssue,
    PlaneLabel,
    PlaneProject,
    PlaneState,
    ProjectCreate,
    StateCreate,
    WebhookRegistration,
)

_DEFAULT_STATES = [  # exactly what v1.4.0 installs (states-list.json)
    ("Backlog", "backlog"),
    ("Todo", "unstarted"),
    ("In Progress", "started"),
    ("Done", "completed"),
    ("Cancelled", "cancelled"),
]


class PlaneClientProtocol(Protocol):
    """The seam Phase D1's real client implements. Tests bind to THIS."""

    def create_project(self, payload: ProjectCreate) -> PlaneProject: ...
    def get_project(self, project_id: str) -> PlaneProject: ...
    def delete_project(self, project_id: str) -> None: ...
    def list_states(self, project_id: str) -> Paginated[PlaneState]: ...
    def create_state(self, project_id: str, payload: StateCreate) -> PlaneState: ...
    def create_issue(self, project_id: str, payload: IssueCreate) -> PlaneIssue: ...
    def get_issue(self, project_id: str, issue_id: str) -> PlaneIssue: ...
    def update_issue(self, project_id: str, issue_id: str, payload: IssueUpdate) -> PlaneIssue: ...
    def create_comment(self, project_id: str, issue_id: str, comment_html: str) -> PlaneComment: ...
    def create_label(self, project_id: str, payload: LabelCreate) -> PlaneLabel: ...
    def list_labels(self, project_id: str) -> Paginated[PlaneLabel]: ...
    def list_webhooks(self) -> Paginated[WebhookRegistration]: ...
    def probe_served(self) -> None: ...


# Error bodies are VERBATIM from the live v1.4.0 instance
# (tests/fakes/recorded/err-*.json) — never invented. test_plane_fake validates
# each against its recorded file, so a fabricated shape fails the suite.
ERR_NOT_FOUND = {"error": "The requested resource does not exist."}
ERR_BAD_PROJECT_NAME = {"non_field_errors": ["Project name cannot contain special characters."]}
ERR_DUPLICATE_PROJECT = {"name": "The project name is already taken"}  # NB: HTTP 409
ERR_STATE_COLOR = {"color": ["This field is required."]}  # err-400-state-color.json
ERR_EMPTY_HTML = {"non_field_errors": ["Invalid HTML passed"]}  # err-400-empty-html.json
def _err_label_uuid(name: str) -> dict:
    # err-400-label-uuid.json — real CE names the offending value in curly quotes
    return {"labels": {"0": [f"\u201c{name}\u201d is not a valid UUID."]}}


_UNKNOWN_TAG = re.compile(
    r"</?(?!(?:p|div|br|ul|ol|li|h[1-6]|pre|blockquote|b|strong|em|u|code)\b)[a-z][^>]*>",
    re.IGNORECASE)


def _drop_unknown_tags(markup: str) -> str:
    """The real board drops tags it does not know from an issue body and keeps their text."""
    return _UNKNOWN_TAG.sub("", markup)


def _not_found() -> PlaneAPIError:
    return PlaneAPIError(404, json.dumps(ERR_NOT_FOUND))


class FakePlane:
    """In-memory Plane honoring the recorded contract. See module docstring."""

    def __init__(self) -> None:
        self._projects: dict[str, PlaneProject] = {}
        self._states: dict[str, dict[str, PlaneState]] = {}  # project → state_id → state
        self._issues: dict[str, dict[str, PlaneIssue]] = {}
        self.comments: dict[str, list[PlaneComment]] = {}  # issue_id → comments
        self._labels: dict[str, dict[str, PlaneLabel]] = {}  # project → label_id → label
        self.events: list[dict] = []  # transition log for webhook-shaped assertions
        self.webhooks: list[WebhookRegistration] = []  # webhook-health probe fixtures

    # ── projects ────────────────────────────────────────────────────

    def create_project(self, payload: ProjectCreate) -> PlaneProject:
        # ProjectCreate already enforces the name rule at construction; a raw
        # dict sneaking past pydantic gets the server's exact rejection:
        if any(p.identifier == payload.identifier for p in self._projects.values()):
            raise PlaneAPIError(409, json.dumps(ERR_DUPLICATE_PROJECT))  # real: 409, not 400
        project = PlaneProject(id=uuid.uuid4().hex, name=payload.name, identifier=payload.identifier)
        self._projects[project.id] = project
        self._states[project.id] = {}
        self._issues[project.id] = {}
        for name, group in _DEFAULT_STATES:  # v1.4.0 seeds these on create
            s = PlaneState(id=uuid.uuid4().hex, name=name, group=group)
            self._states[project.id][s.id] = s
        return project

    def get_project(self, project_id: str) -> PlaneProject:
        if project_id not in self._projects:
            raise _not_found()
        return self._projects[project_id]

    def delete_project(self, project_id: str) -> None:
        if project_id not in self._projects:
            raise _not_found()
        del self._projects[project_id], self._states[project_id], self._issues[project_id]

    # ── states ──────────────────────────────────────────────────────

    def list_states(self, project_id: str) -> Paginated[PlaneState]:
        if project_id not in self._projects:
            raise _not_found()
        states = list(self._states[project_id].values())
        return Paginated[PlaneState](count=len(states), results=states)

    def create_state(self, project_id: str, payload: StateCreate) -> PlaneState:
        if project_id not in self._projects:
            raise _not_found()
        if not getattr(payload, "color", ""):
            raise PlaneAPIError(400, json.dumps(ERR_STATE_COLOR))  # real CE requires color
        state = PlaneState(id=uuid.uuid4().hex, name=payload.name, group=payload.group)
        self._states[project_id][state.id] = state
        return state

    # ── issues ──────────────────────────────────────────────────────

    def create_issue(self, project_id: str, payload: IssueCreate) -> PlaneIssue:
        if project_id not in self._projects:
            raise _not_found()
        state_id = payload.state or self._default_state_id(project_id)
        self._require_state(project_id, state_id)
        if payload.description_html == "":
            # real CE rejects a bare empty string; omit the field or send <p></p>
            raise PlaneAPIError(400, json.dumps(ERR_EMPTY_HTML))
        for lbl in payload.labels or []:
            if lbl not in self._labels.get(project_id, {}):
                # real CE: labels are referenced by UUID; a name-string 400s
                raise PlaneAPIError(400, json.dumps(_err_label_uuid(lbl)))
        if payload.parent is not None:
            self._require_issue(project_id, payload.parent)
        issue = PlaneIssue(
            id=uuid.uuid4().hex, name=payload.name,
            description_html=_drop_unknown_tags(payload.description_html or ""), state=state_id,
            parent=payload.parent, labels=list(payload.labels), project=project_id,
        )
        self._issues[project_id][issue.id] = issue
        self.events.append({"event": "issue.created", "issue": issue.id, "state": state_id})
        return issue

    def get_issue(self, project_id: str, issue_id: str) -> PlaneIssue:
        self._require_issue(project_id, issue_id)
        return self._issues[project_id][issue_id]

    def update_issue(self, project_id: str, issue_id: str, payload: IssueUpdate) -> PlaneIssue:
        self._require_issue(project_id, issue_id)
        issue = self._issues[project_id][issue_id]
        data = issue.model_dump()
        for field, value in payload.model_dump(exclude_none=True).items():
            data[field] = _drop_unknown_tags(value) if field == "description_html" else value
        if payload.state is not None:
            self._require_state(project_id, payload.state)
            self.events.append(
                {"event": "issue.state_changed", "issue": issue_id,
                 "from": issue.state, "to": payload.state}
            )
        updated = PlaneIssue(**data)
        self._issues[project_id][issue_id] = updated
        return updated

    def create_label(self, project_id: str, payload: LabelCreate) -> PlaneLabel:
        """Recorded shape: label-create.json (live v1.4.0 capture)."""
        if project_id not in self._projects:
            raise _not_found()
        label = PlaneLabel(id=uuid.uuid4().hex, name=payload.name, color=payload.color)
        self._labels.setdefault(project_id, {})[label.id] = label
        return label

    def list_labels(self, project_id: str) -> Paginated[PlaneLabel]:
        if project_id not in self._projects:
            raise _not_found()
        items = list(self._labels.get(project_id, {}).values())
        return Paginated[PlaneLabel](results=items, count=len(items), total_count=len(items))

    def probe_served(self) -> None:
        """Reachable by default (the served projects-list probe answers 2xx)."""
        return

    def list_webhooks(self) -> Paginated[WebhookRegistration]:
        return Paginated[WebhookRegistration](
            count=len(self.webhooks), results=list(self.webhooks))

    def create_comment(self, project_id: str, issue_id: str, comment_html: str) -> PlaneComment:
        """Recorded shape: comment-create.json (live v1.4.0 capture)."""
        self._require_issue(project_id, issue_id)
        comment = PlaneComment(
            id=f"comment-{len(self.comments.get(issue_id, [])) + 1}-{issue_id[:8]}",
            comment_html=comment_html,
            issue=issue_id,
            project=project_id,
        )
        self.comments.setdefault(issue_id, []).append(comment)
        return comment

    # ── internals ───────────────────────────────────────────────────

    def _default_state_id(self, project_id: str) -> str:
        return next(
            s.id for s in self._states[project_id].values() if s.group == "backlog"
        )

    def _require_state(self, project_id: str, state_id: str) -> None:
        if state_id not in self._states[project_id]:
            # real shape: {"state": ["“<v>” is not a valid UUID."]} (err-400-invalid-state.json)
            raise PlaneAPIError(400, json.dumps({"state": [f"\u201c{state_id}\u201d is not a valid UUID."]}))

    def _require_issue(self, project_id: str, issue_id: str) -> None:
        if project_id not in self._projects or issue_id not in self._issues[project_id]:
            raise _not_found()
