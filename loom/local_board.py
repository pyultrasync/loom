"""local-board-backend-wired — the work board over loom's OWN database (BOARD_BACKEND=local).

LocalBoard implements the PlaneClientProtocol surface (tests/fakes/plane.py: create_project,
get_project, delete_project, list_states, create_state, create_issue, get_issue,
update_issue, create_comment, list_comments, create_label, list_labels, list_webhooks) with the
loom/plane/schemas.py types, so every board caller keeps one shape. The tables register in
SQLModel.metadata on import; loom.storage.init_db imports this module so create_all builds
them (the loom.plan.edges convention). This module must NOT import loom.storage.

Failures are loud: an unknown id raises PlaneAPIError (404), never returns None; the
duplicate-identifier (409) and validation (400) bodies mirror THE fake's recorded ERR_*
shapes. No network, no sleep, no clock; ids are uuid4 hex."""

from __future__ import annotations

import json
import uuid

from sqlalchemy import JSON, Column, literal_column
from sqlmodel import Field, Session, SQLModel, select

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

LOCAL_DEFAULT_STATES = (
    ("Backlog", "backlog"),
    ("Todo", "unstarted"),
    ("In Progress", "started"),
    ("Done", "completed"),
    ("Cancelled", "cancelled"),
)
# Bodies copied from THE fake's ERR_* constants (the fake is never imported from loom/).
_NOT_FOUND = json.dumps({"error": "The requested resource does not exist."})
_DUPLICATE = json.dumps({"name": "The project name is already taken"})
_STATE_COLOR = json.dumps({"color": ["This field is required."]})
_EMPTY_HTML = json.dumps({"non_field_errors": ["Invalid HTML passed"]})


def _new_id() -> str:
    return uuid.uuid4().hex


class LocalBoardProject(SQLModel, table=True):
    __tablename__ = "local_board_projects"

    id: str = Field(default_factory=_new_id, primary_key=True)
    name: str
    identifier: str = Field(unique=True)


class LocalBoardState(SQLModel, table=True):
    __tablename__ = "local_board_states"

    id: str = Field(default_factory=_new_id, primary_key=True)
    project_id: str = Field(index=True)
    name: str
    group: str
    color: str = ""
    position: int = 0  # insertion ordinal: list_states orders by it, never by row order


class LocalBoardIssue(SQLModel, table=True):
    __tablename__ = "local_board_issues"

    id: str = Field(default_factory=_new_id, primary_key=True)
    project_id: str = Field(index=True)
    name: str
    description_html: str = ""
    state: str
    parent: str | None = None
    labels: list[str] = Field(default_factory=list, sa_column=Column(JSON))


class LocalBoardLabel(SQLModel, table=True):
    __tablename__ = "local_board_labels"

    id: str = Field(default_factory=_new_id, primary_key=True)
    project_id: str = Field(index=True)
    name: str
    color: str = ""


class LocalBoardComment(SQLModel, table=True):
    __tablename__ = "local_board_comments"

    id: str = Field(default_factory=_new_id, primary_key=True)
    project_id: str = Field(index=True)
    issue_id: str = Field(index=True)
    comment_html: str


def _not_found() -> PlaneAPIError:
    return PlaneAPIError(404, _NOT_FOUND)


class LocalBoard:
    """PlaneClientProtocol over loom's database. Holds only the engine; every call opens
    its own session, so a fresh instance on the same engine URL reads prior writes."""

    def __init__(self, engine) -> None:
        self._engine = engine

    # ── projects ────────────────────────────────────────────────────

    def create_project(self, payload: ProjectCreate) -> PlaneProject:
        with Session(self._engine) as session:
            taken = session.exec(select(LocalBoardProject).where(
                LocalBoardProject.identifier == payload.identifier)).first()
            if taken is not None:
                raise PlaneAPIError(409, _DUPLICATE)
            row = LocalBoardProject(name=payload.name, identifier=payload.identifier)
            session.add(row)
            for position, (name, group) in enumerate(LOCAL_DEFAULT_STATES):
                session.add(LocalBoardState(project_id=row.id, name=name, group=group,
                                            position=position))
            project = PlaneProject(id=row.id, name=row.name, identifier=row.identifier)
            session.commit()
        return project

    def get_project(self, project_id: str) -> PlaneProject:
        with Session(self._engine) as session:
            row = self._project(session, project_id)
            return PlaneProject(id=row.id, name=row.name, identifier=row.identifier)

    def delete_project(self, project_id: str) -> None:
        with Session(self._engine) as session:
            row = self._project(session, project_id)
            for model in (LocalBoardState, LocalBoardIssue, LocalBoardLabel,
                          LocalBoardComment):
                for child in session.exec(select(model).where(
                        model.project_id == project_id)).all():
                    session.delete(child)
            session.delete(row)
            session.commit()

    # ── states ──────────────────────────────────────────────────────

    def list_states(self, project_id: str) -> Paginated[PlaneState]:
        with Session(self._engine) as session:
            self._project(session, project_id)
            rows = session.exec(select(LocalBoardState).where(
                LocalBoardState.project_id == project_id).order_by(
                LocalBoardState.position)).all()
            states = [PlaneState(id=r.id, name=r.name, group=r.group) for r in rows]
        return Paginated[PlaneState](count=len(states), results=states)

    def create_state(self, project_id: str, payload: StateCreate) -> PlaneState:
        with Session(self._engine) as session:
            self._project(session, project_id)
            if not payload.color:
                raise PlaneAPIError(400, _STATE_COLOR)
            count = len(session.exec(select(LocalBoardState).where(
                LocalBoardState.project_id == project_id)).all())
            row = LocalBoardState(project_id=project_id, name=payload.name,
                                  group=payload.group, color=payload.color, position=count)
            session.add(row)
            state = PlaneState(id=row.id, name=row.name, group=row.group)
            session.commit()
        return state

    # ── issues ──────────────────────────────────────────────────────

    def create_issue(self, project_id: str, payload: IssueCreate) -> PlaneIssue:
        with Session(self._engine) as session:
            self._project(session, project_id)
            state_id = payload.state or session.exec(select(LocalBoardState.id).where(
                LocalBoardState.project_id == project_id,
                LocalBoardState.group == "backlog").order_by(
                LocalBoardState.position)).first()
            self._require_state(session, project_id, state_id)
            if payload.description_html == "":
                raise PlaneAPIError(400, _EMPTY_HTML)  # omit the field or send <p></p>
            if payload.parent is not None:
                self._issue_row(session, project_id, payload.parent)
            for label in payload.labels or []:
                known = session.get(LocalBoardLabel, label)
                if known is None or known.project_id != project_id:
                    raise PlaneAPIError(400, json.dumps(
                        {"labels": {"0": [f"“{label}” is not a valid UUID."]}}))
            row = LocalBoardIssue(project_id=project_id, name=payload.name,
                                  description_html=payload.description_html or "",
                                  state=state_id, parent=payload.parent,
                                  labels=list(payload.labels))
            session.add(row)
            issue = self._to_issue(row)
            session.commit()
        return issue

    def get_issue(self, project_id: str, issue_id: str) -> PlaneIssue:
        with Session(self._engine) as session:
            return self._to_issue(self._issue_row(session, project_id, issue_id))

    def update_issue(self, project_id: str, issue_id: str, payload: IssueUpdate) -> PlaneIssue:
        with Session(self._engine) as session:
            self._project(session, project_id)
            row = self._issue_row(session, project_id, issue_id)
            if payload.state is not None:  # validated before any field is applied
                self._require_state(session, project_id, payload.state)
            for field, value in payload.model_dump(exclude_none=True).items():
                setattr(row, field, value)
            session.add(row)
            issue = self._to_issue(row)
            session.commit()
        return issue

    # ── labels / comments / webhooks ────────────────────────────────

    def create_label(self, project_id: str, payload: LabelCreate) -> PlaneLabel:
        with Session(self._engine) as session:
            self._project(session, project_id)
            row = LocalBoardLabel(project_id=project_id, name=payload.name,
                                  color=payload.color)
            session.add(row)
            label = PlaneLabel(id=row.id, name=row.name, color=row.color)
            session.commit()
        return label

    def list_labels(self, project_id: str) -> Paginated[PlaneLabel]:
        with Session(self._engine) as session:
            self._project(session, project_id)
            rows = session.exec(select(LocalBoardLabel).where(
                LocalBoardLabel.project_id == project_id)).all()
            labels = [PlaneLabel(id=r.id, name=r.name, color=r.color) for r in rows]
        return Paginated[PlaneLabel](count=len(labels), results=labels)

    def probe_served(self) -> None:
        return  # no Plane to probe; check_plane_reachable skips local board first

    def list_webhooks(self) -> Paginated[WebhookRegistration]:
        return Paginated[WebhookRegistration](count=0, results=[])  # no Plane to call back

    def create_comment(self, project_id: str, issue_id: str, comment_html: str) -> PlaneComment:
        with Session(self._engine) as session:
            self._issue_row(session, project_id, issue_id)
            row = LocalBoardComment(project_id=project_id, issue_id=issue_id,
                                    comment_html=comment_html)
            session.add(row)
            comment = PlaneComment(id=row.id, comment_html=comment_html, issue=issue_id,
                                   project=project_id)
            session.commit()
        return comment

    def list_comments(self, project_id: str, issue_id: str) -> Paginated[PlaneComment]:
        with Session(self._engine) as session:
            self._issue_row(session, project_id, issue_id)
            rows = session.exec(select(LocalBoardComment).where(
                LocalBoardComment.project_id == project_id,
                LocalBoardComment.issue_id == issue_id).order_by(
                literal_column("rowid"))).all()
            comments = [PlaneComment(id=r.id, comment_html=r.comment_html, issue=r.issue_id,
                                     project=r.project_id) for r in rows]
        return Paginated[PlaneComment](count=len(comments), results=comments)

    # ── internals ───────────────────────────────────────────────────

    @staticmethod
    def _project(session: Session, project_id: str) -> LocalBoardProject:
        row = session.get(LocalBoardProject, project_id)
        if row is None:
            raise _not_found()
        return row

    @staticmethod
    def _issue_row(session: Session, project_id: str, issue_id: str) -> LocalBoardIssue:
        row = session.get(LocalBoardIssue, issue_id)
        if row is None or row.project_id != project_id:
            raise _not_found()
        return row

    @staticmethod
    def _require_state(session: Session, project_id: str, state_id: str | None) -> None:
        row = session.get(LocalBoardState, state_id) if state_id else None
        if row is None or row.project_id != project_id:
            raise PlaneAPIError(400, json.dumps(
                {"state": [f"“{state_id}” is not a valid UUID."]}))

    @staticmethod
    def _to_issue(row: LocalBoardIssue) -> PlaneIssue:
        return PlaneIssue(id=row.id, name=row.name, description_html=row.description_html,
                          state=row.state, parent=row.parent, labels=list(row.labels or []),
                          project=row.project_id)
