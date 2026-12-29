"""Real Plane API client — httpx-backed implementation of PlaneClientProtocol.

Talks to a live Plane CE v1.4.0 instance. Sync surface, matching the Protocol
in tests/fakes/plane.py exactly. Every non-2xx raises PlaneAPIError(status,
body); status is the HTTP code, never inferred from body text (DESIGN hard
rule: never detect success by grepping output). URLs are built as
/api/v1/workspaces/<slug>/projects/... and auth is the X-API-Key header.
"""

from __future__ import annotations

import httpx

from loom.config import config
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


def _retry_after_seconds(value: str | None) -> int | None:
    """Parse the delta-seconds form of a Retry-After header (RFC 9110 §10.2.3).
    The HTTP-date form and any non-integer value yield None so the TRANSIENT
    disposition falls back to its default backoff. Deterministic: pure str.isdigit()."""
    return int(value) if value is not None and value.isdigit() else None


class PlaneClient:
    """The seam Phase D1 owns. Implements PlaneClientProtocol against live Plane."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_token: str | None = None,
        workspace_slug: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        cfg = config()
        self._workspace = (
            workspace_slug if workspace_slug is not None else cfg.plane_workspace_slug
        )
        self._client = httpx.Client(
            base_url=(base_url if base_url is not None else cfg.plane_base_url).rstrip("/"),
            headers={"X-API-Key": api_token if api_token is not None else cfg.plane_api_token},
            transport=transport,
        )

    # url + transport
    def _projects(self) -> str:
        return f"/api/v1/workspaces/{self._workspace}/projects"

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        resp = self._client.request(method, url, **kwargs)
        if not 200 <= resp.status_code < 300:
            raise PlaneAPIError(
                resp.status_code,
                resp.text,
                _retry_after_seconds(resp.headers.get("Retry-After")),
            )
        return resp

    def _paginate(self, url: str, model: type) -> object:
        """Accumulate a list endpoint across pages. Exhaustion is keyed EXACTLY on
        the captured ``next_page_results`` flag (states-list.json); the returned
        ``next_cursor`` is passed back verbatim as the ``cursor`` query param.
        Sequential; the only I/O seam is self._request (httpx transport)."""
        results = []
        cursor = ""
        while True:
            r = self._request("GET", url, params={"cursor": cursor} if cursor else None)
            page = model.model_validate(r.json())
            results.extend(page.results)
            if not page.next_page_results:
                break
            cursor = page.next_cursor
        return model(count=len(results), results=results)

    # projects
    def create_project(self, payload: ProjectCreate) -> PlaneProject:
        r = self._request("POST", f"{self._projects()}/", json=payload.model_dump())
        return PlaneProject.model_validate(r.json())

    def get_project(self, project_id: str) -> PlaneProject:
        r = self._request("GET", f"{self._projects()}/{project_id}/")
        return PlaneProject.model_validate(r.json())

    def delete_project(self, project_id: str) -> None:
        self._request("DELETE", f"{self._projects()}/{project_id}/")

    # states
    def list_states(self, project_id: str) -> Paginated[PlaneState]:
        return self._paginate(f"{self._projects()}/{project_id}/states/", Paginated[PlaneState])

    def create_state(self, project_id: str, payload: StateCreate) -> PlaneState:
        r = self._request(
            "POST", f"{self._projects()}/{project_id}/states/", json=payload.model_dump()
        )
        return PlaneState.model_validate(r.json())

    # issues
    def create_issue(self, project_id: str, payload: IssueCreate) -> PlaneIssue:
        r = self._request(
            "POST",
            f"{self._projects()}/{project_id}/issues/",
            json=payload.model_dump(exclude_none=True),
        )
        return PlaneIssue.model_validate(r.json())

    def get_issue(self, project_id: str, issue_id: str) -> PlaneIssue:
        r = self._request("GET", f"{self._projects()}/{project_id}/issues/{issue_id}/")
        return PlaneIssue.model_validate(r.json())

    def update_issue(self, project_id: str, issue_id: str, payload: IssueUpdate) -> PlaneIssue:
        r = self._request(
            "PATCH",
            f"{self._projects()}/{project_id}/issues/{issue_id}/",
            json=payload.model_dump(exclude_unset=True),
        )
        return PlaneIssue.model_validate(r.json())

    def create_label(self, project_id: str, payload: LabelCreate) -> PlaneLabel:
        r = self._request("POST", f"{self._projects()}/{project_id}/labels/",
                          json=payload.model_dump())
        return PlaneLabel.model_validate(r.json())

    def list_labels(self, project_id: str) -> Paginated[PlaneLabel]:
        return self._paginate(f"{self._projects()}/{project_id}/labels/", Paginated[PlaneLabel])

    def probe_served(self) -> None:
        """Zero-token reachability probe (planning preflight): GET the workspace project list, an endpoint the self-hosted v1.4.0 public API serves (live capture 2026-10-21: projects/ -> 200, webhooks/ -> 404). Status-only: a 2xx returns None and the body is never parsed; any non-2xx raises PlaneAPIError(status, body) via _request."""
        self._request("GET", f"{self._projects()}/")

    def close(self) -> None:
        """Release the underlying httpx.Client and its connection pool."""
        self._client.close()

    def list_webhooks(self) -> Paginated[WebhookRegistration]:
        """Read-only list of the workspace's webhook registrations (webhook-health
        probe). Workspace-scoped and returned in the paginated envelope like every other
        list endpoint; never mutates Plane."""
        return self._paginate(
            f"/api/v1/workspaces/{self._workspace}/webhooks/",
            Paginated[WebhookRegistration],
        )

    def create_comment(self, project_id: str, issue_id: str, comment_html: str) -> PlaneComment:
        """Write a human-readable comment (escalation question, pause remedy,
        re-block reminder, drift report — GRAPH-SPEC §3.1/§5.2). Recorded
        shape: comment-create.json."""
        r = self._request(
            "POST",
            f"{self._projects()}/{project_id}/issues/{issue_id}/comments/",
            json={"comment_html": comment_html},
        )
        return PlaneComment.model_validate(r.json())
