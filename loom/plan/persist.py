"""§6.5 persistence: persist an approved ProgramPlan into Plane + issue_edges.

Build slice b49b-s3-persist. ``persist_plan`` is the ONLY new surface: it drives the
EXISTING PlaneClient (create_project + create_issue + update_issue) and the shipped
edges CRUD (``add_edge``) — no new client methods, no schema changes. Issues are
created project-scoped (name=title, description_html = need + acceptance list); the
RETURNED Plane issue ids key the dependency edges inserted into ``issue_edges``; each
blocked issue gets a best-effort "Blocked by: …" description echo (§6.1) that, on
PlaneAPIError, is recorded through the injectable ``ledger=`` seam (mirroring
pipeline.py's ledger convention) and NEVER blocks persistence. No live-call fallback
exists — tests replay recorded PlaneClient fixtures through httpx.MockTransport (the
B49a orchestrator-side-capture lesson). The created project's id is the ``program_id``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Iterator
from html import escape
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlmodel import Session, select

from loom.config import config
from loom.core.events import (
    REQUEUE_ELIGIBLE_CLASSES,
    event_approved_plan_checkpoint_resume,
    event_approved_plan_durable_write,
    event_planning_escalated,
    event_program_project_adopted,
    event_program_project_adoption_skipped,
    event_program_project_identifier_unique_chosen,
    event_program_project_identifier_unique_conflict,
    event_program_project_identifier_unique_exhausted,
    event_program_project_identity_disambiguated,
    event_program_save_record_write_failed,
    event_program_save_record_written,
    event_program_save_retry_adopt_refused,
    event_program_save_retry_adopt_skipped,
    event_program_save_retry_adopted,
    event_program_single_owner_refused,
    event_program_source_brief_unparseable,
)
from loom.plan.contracts import DeclaredConstraints, ProgramBrief, ProgramPlan
from loom.plan.edges import (
    TERMINAL_NODE_STATUSES,
    Edge,
    add_edge,
    get_halt,
    get_hold,
    get_issue_advances,
    list_edges,
    list_program_issue_ids,
    list_program_nodes,
    list_program_sources,
    set_issue_advances,
    set_issue_declared_constraints,
    set_issue_plan_head,
    set_program_source,
)
from loom.plan.executor import LIVE_RUN_STATUSES
from loom.plane.schemas import (
    IssueCreate,
    IssueUpdate,
    PlaneAPIError,
    ProjectCreate,
)
from loom.storage import Run, RunStatus

_NAME_KEEP = re.compile(r"[^A-Za-z0-9_ ]+")
_IDENT_DROP = re.compile(r"[^A-Z0-9]+")


class PersistResult(BaseModel):
    """Typed outcome of persist_plan — never a prose marker (hard rule)."""

    model_config = ConfigDict(extra="forbid")

    program_id: str
    issue_ids: list[str] = Field(default_factory=list)
    edges_created: int = 0
    declared_constraints: dict[str, DeclaredConstraints] = Field(default_factory=dict)


def _noop_ledger(record: dict[str, Any]) -> None:
    """Default ledger seam — no-op (mirrors loom/plan/pipeline.py). Tests inject a
    recording seam so the best-effort echo warning is observable (§6.1: ledgered on
    failure, never blocking)."""


def _project_name(slug: str, goal: str) -> str:
    """Salt the project name with the program slug so identical goals under distinct
    programs never collide (captured Plane 409 'The project name is already taken').
    Sanitize slug+goal to Plane's alnum/space/underscore rule (_PROJECT_NAME_RE), cap
    at 60, and never trim into the slug prefix. Pure (slug+goal only) -> re-persist is
    byte-identical (idempotent)."""
    prefix = " ".join(_NAME_KEEP.sub(" ", slug).split())
    body = " ".join(_NAME_KEEP.sub(" ", goal).split())
    tail = body[: max(0, 60 - len(prefix) - 1)]
    return " ".join(f"{prefix} {tail}".split()) or "loom program"


def _identifier(goal: str) -> str:
    """Plane identifiers: 1-12 uppercase alnum (schemas: _identifier_rules)."""
    ident = _IDENT_DROP.sub("", goal.upper())[:12]
    return ident or "LOOM"


# Captured Plane CE v1.4.0 duplicate-project refusal: HTTP 409 with EXACTLY this JSON
# body, for a taken identifier AND a taken name (tests/fakes/recorded/
# err-400-duplicate-identifier.json, tests/fixtures/plane_409_name_taken.json). Matched
# by status + parsed-body equality only. An empty or unintelligible body is NOT a collision.
_IDENTITY_TAKEN_STATUS = 409
_IDENTITY_TAKEN_BODY = {"name": "The project name is already taken"}
_IDENTITY_MAX_ATTEMPTS = 5  # fixed bound: first attempt + 4 suffixed retries


def _is_identity_collision(exc: PlaneAPIError) -> bool:
    """True iff ``exc`` is the captured name/identifier-taken refusal. Any other status,
    an empty body, non-JSON or a different JSON body -> False (the caller re-raises)."""
    if exc.status != _IDENTITY_TAKEN_STATUS:
        return False
    try:
        body = json.loads(exc.body)
    except (TypeError, ValueError):
        return False
    return body == _IDENTITY_TAKEN_BODY


def _candidate_identity(name: str, identifier: str, attempt: int) -> tuple[str, str]:
    """Pure, deterministic project identity for ``attempt`` (1-based). Attempt 1 is the
    unchanged base (today's request). Attempt N>1 appends the decimal suffix N: the name
    stays within 60 chars and Plane's alnum/space rule, and the identifier is truncated to
    12-len(N) chars + N so it stays a valid 1-12 uppercase-alnum identifier."""
    if attempt == 1:
        return name, identifier
    suffix = str(attempt)
    return (f"{name[: 60 - len(suffix) - 1].rstrip()} {suffix}",
            f"{identifier[: 12 - len(suffix)]}{suffix}")


def _unique_identifier(base_ident: str, slug: str, attempt: int) -> str:
    """plane-program-identifier-unique: pure, deterministic identifier for ``attempt``
    (1-based): the first 7 chars of the goal-derived base + 5 base32 chars of
    sha256(slug NUL attempt). Base32 is A-Z2-7, so the result always satisfies
    _identifier_rules ([A-Z0-9]{1,12}); distinct program slugs whose goals share a
    twelve-letter prefix get distinct identifiers."""
    digest = hashlib.sha256(f"{slug}\0{attempt}".encode()).digest()
    return f"{base_ident[:7]}{base64.b32encode(digest).decode()[:5]}"


def _create_with_unique_identifier(plane_client: Any, *, slug: str, name: str,
                                   base_ident: str,
                                   ledger: Callable[[dict[str, Any]], None]) -> Any:
    """PROGRAM_IDENTIFIER_UNIQUE create step: name stays ``name``; identifier is
    _unique_identifier per attempt. Only the captured 409 (_is_identity_collision) moves to
    the next attempt (typed conflict event); any other PlaneAPIError re-raises as today.
    Bounded by _IDENTITY_MAX_ATTEMPTS; exhaustion emits a typed event and re-raises with a
    note. Success emits one typed chosen event."""
    for attempt in range(1, _IDENTITY_MAX_ATTEMPTS + 1):
        ident = _unique_identifier(base_ident, slug, attempt)
        note = {"stage": "persist", "op": "create_project", "slug": slug, "name": name,
                "identifier": ident, "base_identifier": base_ident, "attempt": attempt}
        try:
            project = plane_client.create_project(ProjectCreate(name=name, identifier=ident))
        except PlaneAPIError as exc:
            if not _is_identity_collision(exc):
                raise
            if attempt == _IDENTITY_MAX_ATTEMPTS:
                ledger({"kind": event_program_project_identifier_unique_exhausted, **note,
                        "reason": "identity_taken_every_attempt"})
                exc.add_note(
                    f"unique identifier selection exhausted after {attempt} attempts "
                    f"(name {name!r}, base identifier {base_ident!r})")
                raise
            ledger({"kind": event_program_project_identifier_unique_conflict, **note,
                    "reason": "identity_taken_409"})
            continue
        ledger({"kind": event_program_project_identifier_unique_chosen, **note,
                "program_id": project.id, "reason": "slug_digest_identifier"})
        return project
    raise RuntimeError("unreachable: bounded identifier loop always returns or raises")


def _description_html(need: str, acceptance: list[str]) -> str:
    """Issue body = need + acceptance list, HTML-escaped, matching the recorded create shape
    (plane_persist_create_issue.json response: <div><p>need</p><p>acceptance: a</p></div>)."""
    lines = [need, *(f"acceptance: {a}" for a in acceptance)]
    parts = [f"<p>{escape(line, quote=False)}</p>" for line in lines]
    return "<div>" + "".join(parts) + "</div>"


def _echo(description_html: str, blockers: list[str]) -> str:
    """Append the §6.1 'Blocked by: …' line, matching the recorded echoed shape
    (plane_persist_get_issue.json / plane_persist_update_description.json:
    <div>{prior}<p>Blocked by: …</p></div>)."""
    return f"<div>{description_html}<p>Blocked by: {', '.join(blockers)}</p></div>"


class RecordedSaveRefused(ValueError):
    """PROGRAM_SAVE_RETRY_ADOPT refusal: the creation record names a project/issue the board
    no longer holds, or disagrees with the plan. Typed fields; never a replacement project."""

    def __init__(self, *, slug: str, program_id: str, reason: str) -> None:
        self.slug, self.program_id, self.reason = slug, program_id, reason
        super().__init__(f"retried save of {slug!r} refused ({reason}): recorded board project "
                         f"{program_id!r} cannot be adopted")


class SingleOwnerConflict(ValueError):
    """program-single-owner refusal (PROGRAM_SINGLE_OWNER): the plan's deliverables
    or slug collide with an ACTIVE program on the same repo. Typed fields name the
    owners so the operator can hold/resume them; raised BEFORE any Plane write."""

    def __init__(self, *, repo: str, slug: str, owners: list[dict[str, Any]]) -> None:
        names = ", ".join(
            f"{o['program_id']} (slug {o['slug']!r}, overlap {o['overlap']})" for o in owners)
        super().__init__(
            f"program {slug!r} refused: repo {repo!r} already has an active owner for "
            f"its deliverables — {names}; hold the owner (python -m loom.plan hold) or "
            "let it finish before persisting a successor (a program owns while it has "
            "launchable work; dead-blocked work holds nothing)")
        self.repo = repo
        self.slug = slug
        self.owners = owners


_TERMINAL_NODE = TERMINAL_NODE_STATUSES  # ONE definition, in loom.plan.edges
_TERMINAL_RUN = frozenset({RunStatus.done, RunStatus.failed, RunStatus.cancelled})
# "Will anything still act on this failure?" — the reconciler's REQUEUE-eligible
# classes, not every class it nominally owns: a row stored `failed` with class
# `resource` is requeued by nobody (the resource path acts on the resource_paused
# status), so treating it as owned would keep a dead issue "unfinished" forever.
_RECONCILER_OWNED = REQUEUE_ELIGIBLE_CLASSES


_SSH_URL = re.compile(r"^git@([^:]+):(.+?)(?:\.git)?/?$", re.IGNORECASE)
_HTTP_URL = re.compile(r"^https?://([^/]+)/(.+?)(?:\.git)?/?$", re.IGNORECASE)
_USERINFO = re.compile(r"^[^/@]*@")  # credentials in an https remote: user[:token]@host


def repo_key(url: str) -> str:
    """The ownership key of a repo address — ``host/owner/repo`` for the ssh
    (``git@host:owner/repo.git``) and https shapes alike (the same three shapes
    loom.workspace.mirrors.mirror_path accepts), a local path as itself. Trailing
    slashes and a ``.git`` suffix are dropped, and embedded credentials
    (``https://user:token@host/o/r``) are stripped, so a credentialed and a bare
    https remote are ONE owner key. Host/owner/repo is lower-cased (git hosting is
    case-insensitive); a LOCAL PATH keeps its case, because on the production Linux
    box ``/srv/git/Loom`` and ``/srv/git/loom`` are two different repositories."""
    text = url.strip()
    m = _SSH_URL.match(text) or _HTTP_URL.match(text)
    if m:
        host = _USERINFO.sub("", m.group(1))
        return f"{host}/{m.group(2)}".rstrip("/").lower()
    return text.rstrip("/").removesuffix(".git")


def program_issue_universe(session: Session, program_id: str) -> set[str]:
    """Every issue the program is known to have: issue_advances rows UNION edge
    endpoints UNION program_nodes rows — the ONE universe ownership and the
    dead-blocked detector both read."""
    universe = set(list_program_issue_ids(session, program_id))
    universe |= {n for e in list_edges(session, program_id)
                 for n in (e.from_issue_id, e.to_issue_id)}
    universe |= {n.issue_id for n in list_program_nodes(session, program_id)}
    return universe


def _runs_by_issue(session: Session, program_id: str) -> dict[str, list[Run]]:
    """Every run row of the program, ONE query, grouped by plane_issue_id in
    created_ts order. The ownership predicates below are called once per persisted
    program on the persist/resume path, so a per-issue query would be an N+1 over
    the whole programs table."""
    rows = session.exec(
        select(Run).where(Run.program_id == program_id).order_by(Run.created_ts)
    ).all()
    grouped: dict[str, list[Run]] = {}
    for row in rows:
        grouped.setdefault(row.plane_issue_id or "", []).append(row)
    return grouped


def unfinished_issue_ids(session: Session, program_id: str,
                         *, runs: dict[str, list[Run]] | None = None) -> set[str]:
    """The issues of the universe that are not finished (_issue_finished: terminal
    node row, or a run history with nothing live and a terminal latest run)."""
    status_of = {n.issue_id: n.status for n in list_program_nodes(session, program_id)}
    by_issue = _runs_by_issue(session, program_id) if runs is None else runs
    return {i for i in program_issue_universe(session, program_id)
            if not _issue_finished(by_issue.get(i, []), status_of.get(i))}


def dead_blocked_issue_ids(session: Session, program_id: str, *,
                           unfinished: set[str] | None = None,
                           runs: dict[str, list[Run]] | None = None,
                           ) -> dict[str, list[str]]:
    """Issues that can never launch — UNFINISHED issues transitively blocked
    (``blocks`` edges) by a node whose program_nodes row is ``failed`` (the
    scheduler never re-admits a failed node: its Plane issue is Cancelled, and
    nothing requeues a work-class failure) — mapped to the failed blockers that
    dead them."""
    from loom.plan.executor import _transitive_dependents

    edges = list_edges(session, program_id)
    status_of = {n.issue_id: n.status for n in list_program_nodes(session, program_id)}
    by_issue = _runs_by_issue(session, program_id) if runs is None else runs
    succ: dict[str, list[str]] = {}
    for e in edges:
        if e.kind == "blocks":
            succ.setdefault(e.from_issue_id, []).append(e.to_issue_id)
    universe = {n for e in edges for n in (e.from_issue_id, e.to_issue_id)}
    if unfinished is None:
        unfinished = unfinished_issue_ids(session, program_id, runs=by_issue)
    dead: dict[str, list[str]] = {}
    for failed_id in sorted(i for i, st in status_of.items()
                            if st == RunStatus.failed.value):
        if _issue_finished(by_issue.get(failed_id, []), status_of.get(failed_id)) is False:
            continue  # a reconciler-owned failure will be requeued: not a dead blocker
        for dep in _transitive_dependents(failed_id, universe, succ):
            if dep in unfinished and not _has_live_run(by_issue.get(dep, [])):
                dead.setdefault(dep, []).append(failed_id)
    return dead


def _has_live_run(runs: list[Run]) -> bool:
    """True iff any of the issue's runs is LIVE (executor.LIVE_RUN_STATUSES — the
    same durable ownership fact the tick consults before launching)."""
    return any(r.status in LIVE_RUN_STATUSES for r in runs)


def _issue_finished(runs: list[Run], node_status: str | None) -> bool:
    """An issue is finished when its program_nodes row is terminal (done / failed /
    cancelled) OR — the node mirror excludes cancelled runs, so a run cancelled
    mid-launch leaves the row `running` forever — when it has run rows, none of
    them LIVE, and the latest is terminal. Never launched (no row, no run) is
    unfinished. ``runs`` are the issue's run rows in created_ts order."""
    if _has_live_run(runs):
        return False  # a live run owns it — never finished, whatever the row says
    if runs and runs[-1].status == RunStatus.failed and (
            runs[-1].failure_class in _RECONCILER_OWNED) and (
            (runs[-1].attempts or 0) < config().requeue_max_attempts):
        return False  # the reconciler will still requeue / resume it — not over
    if node_status in _TERMINAL_NODE:
        return True
    if not runs:
        return False
    return runs[-1].status in _TERMINAL_RUN


def _program_active(session: Session, program_id: str) -> bool:
    """An ACTIVE program still owns its deliverables: approved (caller guarantees a
    ProgramSource row), not held, and at least one issue of its persisted universe
    (issue_advances rows UNION edge endpoints UNION program_nodes rows) is
    unfinished (_issue_finished) AND not dead-blocked (dead_blocked_issue_ids: a
    dependent of a failed node can never launch, so it holds nothing). A durably
    HALTED program still owns — a halt is an escalation the operator resolves by
    `hold` (release) or `resume`; once resumed, only its launchable work owns. An
    empty universe (nothing launchable) is not active."""
    if get_hold(session, program_id) is not None:
        return False
    return would_own(session, program_id)


def would_own(session: Session, program_id: str) -> bool:
    """True iff the program has launchable work — the ownership predicate without
    the hold check (what `resume` asks before re-activating a held program)."""
    if not program_issue_universe(session, program_id):
        return False
    runs = _runs_by_issue(session, program_id)
    unfinished = unfinished_issue_ids(session, program_id, runs=runs)
    return bool(unfinished - set(dead_blocked_issue_ids(
        session, program_id, unfinished=unfinished, runs=runs)))


# A use-case id that is purely POSITIONAL (uc-1, uc2, UC-07) is brief-local
# NUMBERING, not a global identity — brief_shape accepts a bare `uc1` as a valid
# namespace id and never renumbers, so two unrelated programs may both number from
# 1. Such an id is therefore QUALIFIED with its program slug (`<slug>:uc-1`) rather
# than compared bare: a genuine re-plan of the same program still overlaps (same
# slug), while two unrelated programs never collide on `uc-1`. A descriptive id
# (`uc-durable-halt`) carries identity across programs and is compared as itself.
_POSITIONAL_ID = re.compile(r"^uc[-_]?\d+$", re.IGNORECASE)


def deliverable_keys(ids: Iterable[str], slug: str) -> dict[str, str]:
    """The deliverables as OWNERSHIP KEYS mapped back to their bare ids: an
    identity-bearing id keys as itself; a positional id keys as ``<slug>:<id>`` so two
    unrelated programs never collide on ``uc-1`` while a re-plan of the SAME program
    still does. A program with NO slug names no target, so its positional ids key
    nothing at all — two slug-less programs must never own each other's ``uc-1``
    (single_owner_conflicts' empty-slug invariant). The bare id is what the operator is
    shown: the qualified key exists only inside the comparison."""
    keys: dict[str, str] = {}
    for raw in ids:
        ident = (raw or "").strip()
        if not ident:
            continue
        if not _POSITIONAL_ID.match(ident):
            keys[ident] = ident
        elif slug:
            keys[f"{slug}:{ident}"] = ident
    return keys


def source_brief(source: Any, *, ledger: Any = None) -> ProgramBrief:
    """The stored ProgramBrief of a ProgramSource row, or an EMPTY brief when the
    row carries none or an unparseable one (ProgramBrief is extra='forbid', so a
    rolled-back or newer-loom field makes a stored brief invalid). A stored shape
    defect is normalized at the boundary with a typed
    program_source_brief_unparseable note — never a traceback out of an operator
    command, and never a silent substitution (shape-defect doctrine)."""
    if getattr(source, "brief_json", None) in (None, ""):
        return ProgramBrief(goal="")  # never persisted: not a shape defect
    try:
        return ProgramBrief.model_validate_json(source.brief_json)
    except ValidationError as exc:
        if ledger is not None:
            ledger({"kind": event_program_source_brief_unparseable,
                    "program_id": source.program_id,
                    "reason": str(exc)[:400],
                    "fallback": "empty brief: this program contributes no deliverables"})
        return ProgramBrief(goal="")


def program_deliverables(session: Session, program_id: str, brief: ProgramBrief) -> set[str]:
    """A persisted program's deliverables: its brief use-case ids UNION every
    issue_advances row it wrote (symmetric with a new plan's use cases + advances)."""
    ids = {uc.id for uc in brief.use_cases}
    for issue_id in list_program_issue_ids(session, program_id):
        ids.update(get_issue_advances(session, program_id, issue_id))
    return ids


def single_owner_conflicts(session: Session, *, repo: str, slug: str,
                           deliverables: set[str],
                           exclude_program_id: str | None = None,
                           ledger: Any = None) -> list[dict[str, Any]]:
    """program-single-owner: the ACTIVE programs on ``repo`` (other than
    ``exclude_program_id``) whose slug equals ``slug`` (a re-plan of the same
    program — the #384 shape) or whose IDENTIFYING deliverables intersect
    ``deliverables``. Deterministic (program_id order). Shared by persist_plan (a
    new plan) and `python -m loom.plan resume` (re-activating a held program). An
    EMPTY slug never matches an empty slug: a program whose brief carries no
    `program` answer names no target, so it can never be the slug-owner of another."""
    owners: list[dict[str, Any]] = []
    key = repo_key(repo)
    identifying = deliverable_keys(deliverables, slug)
    for source in list_program_sources(session):
        if source.program_id == exclude_program_id:
            continue
        if repo_key(source.repo or "") != key:
            continue
        if not _program_active(session, source.program_id):
            continue
        other = source_brief(source, ledger=ledger)
        other_slug = str(other.config_answers.get("program") or "").strip()
        other_keys = deliverable_keys(
            program_deliverables(session, source.program_id, other), other_slug)
        overlap = sorted(identifying[k] for k in identifying.keys() & other_keys.keys())
        if (slug and other_slug == slug) or overlap:
            owners.append({"program_id": source.program_id, "slug": other_slug,
                           "overlap": overlap})
    return owners


_PLANE_NOT_FOUND_STATUS = 404


def own_program_sources(session: Session, *, repo: str, slug: str,
                        ledger: Callable[[dict[str, Any]], None]) -> Iterator[Any]:
    """The ProgramSource rows loom ITSELF persisted for ``repo`` + ``slug`` (repo_key
    equality + the stored brief's `program` slug), program_id order. Lazy, so
    _adopt_own_project still stops reading briefs at its first adoption. The ONE match rule
    shared by save-time adoption and the halted-name pre-plan refusal."""
    key = repo_key(repo)
    if not key:
        return
    for source in list_program_sources(session):
        if repo_key(source.repo or "") != key:
            continue
        stored = source_brief(source, ledger=ledger)
        if str(stored.config_answers.get("program") or "").strip() != slug:
            continue
        yield source


HALT_REASON_MISSING = "(no halt reason recorded)"


def halted_name_matches(session: Session, *, repo: str, slug: str,
                        ledger: Callable[[dict[str, Any]], None]) -> list[dict[str, Any]]:
    """halted-program-name-preplan-refusal: every own_program_sources match that is
    DURABLY HALTED (edges.get_halt, the earliest halted row), as {program_id, halt_issue,
    reason, halted_at}; an empty stored reason renders as HALT_REASON_MISSING. An empty
    slug matches nothing (persist_plan refuses an empty slug loudly itself)."""
    if not slug:
        return []
    matches: list[dict[str, Any]] = []
    for source in own_program_sources(session, repo=repo, slug=slug, ledger=ledger):
        row = get_halt(session, source.program_id)
        if row is None:
            continue
        matches.append({"program_id": source.program_id, "halt_issue": row.halt_issue,
                        "reason": row.reason or HALT_REASON_MISSING,
                        "halted_at": row.halted_at})
    return matches


def _adopt_own_project(plane_client: Any, engine: Any, *, repo: str, slug: str,
                       ledger: Callable[[dict[str, Any]], None]) -> PersistResult | None:
    """program-persist-adopt-own-project: the PersistResult of a program loom ITSELF
    already persisted for this repo + slug (its durable ProgramSource row), verified
    present in Plane (get_project) and holding persisted work items, or None, meaning
    today's create/disambiguate path. Matches ONLY loom's own record (repo_key + the
    stored brief's `program` slug), never a Plane name/identifier. A matching record
    whose project Plane no longer holds (404), or that holds no persisted items, is
    passed over with one typed program_project_adoption_skipped note. Writes nothing."""
    if not repo_key(repo):
        return None
    with Session(engine) as session:
        for source in own_program_sources(session, repo=repo, slug=slug, ledger=ledger):
            skip = {"kind": event_program_project_adoption_skipped, "stage": "persist",
                    "op": "adopt_project", "repo": repo, "slug": slug,
                    "program_id": source.program_id}
            try:
                project = plane_client.get_project(source.program_id)
            except PlaneAPIError as exc:
                if exc.status != _PLANE_NOT_FOUND_STATUS:
                    raise
                ledger({**skip, "reason": "project_absent_in_plane"})
                continue
            issue_ids = sorted(program_issue_universe(session, source.program_id))
            if not issue_ids:
                ledger({**skip, "reason": "no_persisted_items"})
                continue
            ledger({"kind": event_program_project_adopted, "stage": "persist",
                    "op": "adopt_project", "repo": repo, "slug": slug,
                    "program_id": source.program_id, "name": project.name,
                    "identifier": project.identifier, "issues": len(issue_ids)})
            return PersistResult(program_id=source.program_id, issue_ids=issue_ids)
    return None


def _recorded_save(plane_client: Any, engine: Any, plan: ProgramPlan, slug: str, *,
                   ledger: Callable[[dict[str, Any]], None]
                   ) -> tuple[dict[str, Any], dict[int, Any]] | None:
    """PROGRAM_SAVE_RETRY_ADOPT: (record, {index: board issue}) of a prior save of ``slug`` that
    failed part way, keyed ONLY on persist-record-<slug>.json ids, each verified on the board.
    None (one typed skipped event) when there is no record or the recorded project already has
    its ProgramSource row (the save completed). Raises RecordedSaveRefused (one typed refused
    event) on an unreadable record, a plan mismatch, or a recorded id the board 404s."""
    path = creation_record_path(slug)
    if not path.exists():
        ledger({"kind": event_program_save_retry_adopt_skipped, "slug": slug, "reason": "no_record"})
        return None
    refused = {"kind": event_program_save_retry_adopt_refused, "slug": slug, "artifact": str(path),
               "index": None, "issue_id": None}
    try:
        record = json.loads(path.read_text())
        program_id = str(record["program_id"])
        entries = {int(k): v for k, v in record["issues"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        ledger({**refused, "program_id": "", "reason": "record_unreadable"})
        raise RecordedSaveRefused(slug=slug, program_id="", reason="record_unreadable") from None
    refused["program_id"] = program_id
    with Session(engine) as session:
        done = any(s.program_id == program_id for s in list_program_sources(session))
    if done:
        ledger({"kind": event_program_save_retry_adopt_skipped, "slug": slug,
                "program_id": program_id, "reason": "save_completed"})
        return None
    if (record.get("slug") != slug or record.get("planned_issues") != len(plan.issues)
            or any(not 0 <= i < len(plan.issues) or e.get("title") != plan.issues[i].title
                   for i, e in entries.items())):
        ledger({**refused, "reason": "record_plan_mismatch"})
        raise RecordedSaveRefused(slug=slug, program_id=program_id, reason="record_plan_mismatch")
    try:
        plane_client.get_project(program_id)
    except PlaneAPIError as exc:
        if exc.status != _PLANE_NOT_FOUND_STATUS:
            raise
        ledger({**refused, "reason": "project_absent"})
        raise RecordedSaveRefused(slug=slug, program_id=program_id, reason="project_absent") from exc
    issues: dict[int, Any] = {}
    for idx in sorted(entries):
        issue_id = str(entries[idx]["issue_id"])
        try:
            issues[idx] = plane_client.get_issue(program_id, issue_id)
        except PlaneAPIError as exc:
            if exc.status != _PLANE_NOT_FOUND_STATUS:
                raise
            ledger({**refused, "index": idx, "issue_id": issue_id, "reason": "issue_absent"})
            raise RecordedSaveRefused(slug=slug, program_id=program_id, reason="issue_absent") from exc
    ledger({"kind": event_program_save_retry_adopted, "slug": slug, "program_id": program_id,
            "adopted_issues": {str(i): issues[i].id for i in sorted(issues)},
            "missing_indexes": [i for i in range(len(plan.issues)) if i not in issues],
            "reason": "creation_record", "artifact": str(path)})
    return record, issues


def persist_plan(
    plan: ProgramPlan,
    plane_client: Any,
    engine: Any,
    *,
    ledger: Callable[[dict[str, Any]], None] | None = None,
) -> PersistResult:
    """§6.5 — persist an APPROVED ProgramPlan. Create a Plane project (its id is the
    program_id), one issue per IssueSpec (name=title, description_html = need +
    acceptance), insert the plan's edges into ``issue_edges`` keyed by the RETURNED
    Plane issue ids, then echo a best-effort 'Blocked by: …' line onto each blocked
    issue's description. An echo PlaneAPIError is ledgered (``ledger=`` seam, no-op
    default) and never blocks persistence. ``plane_client`` is the existing PlaneClient
    surface; ``engine`` is a loom DB engine whose issue_edges table already exists
    (loom.storage.init_db). Assumes an approved (validated, acyclic) plan — edge
    indices resolve and add_edge will not raise CycleError."""
    _ledger = ledger or _noop_ledger

    slug = str(plan.brief.config_answers.get("program") or "").strip()
    if not slug:
        raise ValueError(
            "persist_plan requires a non-empty program slug in "
            "brief.config_answers['program']; a missing/empty 'program' field is a "
            "loud error, never a silent unsalted fallback (captured Plane 409 "
            "'The project name is already taken')"
        )

    repo = str(plan.brief.config_answers.get("repo") or "").strip()
    if config().program_single_owner and repo_key(repo):
        # program-single-owner: one ACTIVE owner per deliverable per repo. Checked
        # BEFORE the first Plane write so a refusal leaves no half-created project.
        # A plan with no repo address binds no owner (the repo-address contract
        # refuses it elsewhere); the no-repo note below stays the loud seam.
        deliverables = {uc.id for uc in plan.brief.use_cases}
        for spec in plan.issues:
            deliverables.update(spec.advances)
        with Session(engine) as session:
            owners = single_owner_conflicts(
                session, repo=repo, slug=slug, deliverables=deliverables, ledger=_ledger)
        if owners:
            _ledger({"kind": event_program_single_owner_refused, "stage": "persist",
                     "op": "single_owner", "repo": repo, "slug": slug, "owners": owners})
            raise SingleOwnerConflict(repo=repo, slug=slug, owners=owners)

    adopted = _adopt_own_project(plane_client, engine, repo=repo, slug=slug, ledger=_ledger)
    if adopted is not None:
        return adopted

    base_name = _project_name(slug, plan.brief.goal)
    base_ident = _identifier(plan.brief.goal)
    retry_adopt = config().program_save_retry_adopt
    prior = (_recorded_save(plane_client, engine, plan, slug, ledger=_ledger)
             if retry_adopt else None)
    adopted_issues: dict[int, Any] = prior[1] if prior is not None else {}
    if prior is not None:
        program_id = str(prior[0]["program_id"])
    elif config().program_identifier_unique:
        project = _create_with_unique_identifier(
            plane_client, slug=slug, name=base_name, base_ident=base_ident, ledger=_ledger)
        program_id = project.id
    else:
        for attempt in range(1, _IDENTITY_MAX_ATTEMPTS + 1):
            name, ident = _candidate_identity(base_name, base_ident, attempt)
            try:
                project = plane_client.create_project(
                    ProjectCreate(name=name, identifier=ident))
                break
            except PlaneAPIError as exc:
                if not _is_identity_collision(exc):
                    raise
                if attempt == _IDENTITY_MAX_ATTEMPTS:
                    exc.add_note(
                        f"project identity disambiguation exhausted after {attempt} attempts "
                        f"(base name {base_name!r}, base identifier {base_ident!r})")
                    raise
        program_id = project.id
        if attempt > 1:
            _ledger({"kind": event_program_project_identity_disambiguated, "stage": "persist",
                     "op": "create_project", "slug": slug, "program_id": program_id,
                     "attempts": attempt, "name": name, "identifier": ident,
                     "base_name": base_name, "base_identifier": base_ident})

    record: dict[str, Any] = prior[0] if prior is not None else {
        "slug": slug, "program_id": program_id,
        "planned_issues": len(plan.issues), "issues": {}}
    if prior is None:
        _write_creation_record(record, slug, stage="project", index=None, issue_id=None,
                               ledger=_ledger)
    issue_ids: list[str] = []
    descriptions: list[str] = []
    declared: dict[str, DeclaredConstraints] = {}
    advances_of: dict[str, list[str]] = {}
    for idx, spec in enumerate(plan.issues):
        created = adopted_issues.get(idx)
        if created is None:
            created = plane_client.create_issue(
                program_id,
                IssueCreate(
                    name=spec.title,
                    description_html=_description_html(spec.need, spec.acceptance),
                ),
            )
        issue_ids.append(created.id)
        if idx not in adopted_issues:
            record["issues"][str(idx)] = {"issue_id": created.id, "title": spec.title}
            _write_creation_record(record, slug, stage="issue", index=idx,
                                   issue_id=created.id, ledger=_ledger)
        descriptions.append(created.description_html)
        if spec.declared_constraints != DeclaredConstraints():
            declared[created.id] = spec.declared_constraints
        if spec.advances:
            advances_of[created.id] = list(spec.advances)

    edges_created = 0
    blockers_of: dict[int, list[str]] = {}
    with Session(engine) as session:
        existing = {(e.from_issue_id, e.to_issue_id) for e in list_edges(session, program_id)}
        for frm, to in plan.edges:
            if (issue_ids[frm], issue_ids[to]) not in existing:
                add_edge(
                    session,
                    Edge(
                        program_id=program_id,
                        from_issue_id=issue_ids[frm],
                        to_issue_id=issue_ids[to],
                    ),
                )
            edges_created += 1
            blockers_of.setdefault(to, []).append(plan.issues[frm].title)

        for issue_id, advances in advances_of.items():
            set_issue_advances(
                session, program_id=program_id, issue_id=issue_id, advances=advances
            )
        for issue_id, constraints in declared.items():
            set_issue_declared_constraints(
                session, program_id=program_id, issue_id=issue_id, constraints=constraints
            )
        plan_head = plan.planned_against_commit or None  # "" (no recorded head) -> explicit none
        for issue_id in issue_ids:
            set_issue_plan_head(
                session, program_id=program_id, issue_id=issue_id, plan_head=plan_head
            )

        source_repo = str(plan.brief.config_answers.get("repo") or "").strip()
        set_program_source(
            session, program_id=program_id, repo=source_repo,
            brief_json=plan.brief.model_dump_json(),
        )
        if not source_repo:
            _ledger({
                "stage": "persist", "op": "source", "reason": "no-repo",
                "program_id": program_id,
            })

    for idx, blockers in blockers_of.items():
        try:
            plane_client.update_issue(
                program_id,
                issue_ids[idx],
                IssueUpdate(description_html=_echo(descriptions[idx], blockers)),
            )
        except PlaneAPIError as exc:
            _ledger(
                {
                    "stage": "persist",
                    "op": "echo",
                    "issue": issue_ids[idx],
                    "error": str(exc),
                }
            )

    return PersistResult(
        program_id=program_id, issue_ids=issue_ids, edges_created=edges_created,
        declared_constraints=declared,
    )


_ARTIFACT_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _artifact_state_dir(state_dir: Path | None) -> Path:
    """Durable state dir for the approved-plan artifact — the SAME dir loom already
    writes events.jsonl into (loom/plan/__main__.py ledger convention:
    Path(config().graph_checkpoint_path).parent). Prod default is the gitignored
    work/state/ (.gitignore `state/`), so the artifact is diff-invisible without a
    per-workspace exclude; tests override GRAPH_CHECKPOINT_PATH for hermeticity."""
    if state_dir is not None:
        return state_dir
    return Path(config().graph_checkpoint_path).parent


def approved_plan_path(slug: str, *, state_dir: Path | None = None) -> Path:
    """Durable artifact path keyed to the program slug: approved-plan-<slug>.json under
    the loom state dir. Pure given (slug, state_dir) — write and persist-only read
    resolve the SAME path deterministically. Filename-sanitizes the slug (never a path
    escape)."""
    safe = _ARTIFACT_SLUG_RE.sub("-", slug).strip("-") or "program"
    return _artifact_state_dir(state_dir) / f"approved-plan-{safe}.json"


def creation_record_path(slug: str, *, state_dir: Path | None = None) -> Path:
    """Durable creation-record path keyed to the program slug: persist-record-<slug>.json in
    the SAME state dir as the approved-plan artifact. Sanitizes like approved_plan_path."""
    safe = _ARTIFACT_SLUG_RE.sub("-", slug).strip("-") or "program"
    return _artifact_state_dir(state_dir) / f"persist-record-{safe}.json"


def _write_creation_record(record: dict[str, Any], slug: str, *, stage: str,
                           index: int | None, issue_id: str | None,
                           ledger: Callable[[dict[str, Any]], None]) -> None:
    """Atomically rewrite the creation record
    (tmp + os.replace) so a crash part way leaves the last complete record. Exactly one
    typed event per call: written, or write_failed carrying the OSError (never raised,
    never swallowed silently -- the save continues)."""
    path = creation_record_path(slug)
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(record, sort_keys=True))
        os.replace(tmp, path)
    except OSError as exc:
        ledger({"kind": event_program_save_record_write_failed, "slug": slug, "stage": stage,
                "index": index, "artifact": str(path), "error": f"{type(exc).__name__}: {exc}"})
        return
    ledger({"kind": event_program_save_record_written, "slug": slug, "stage": stage,
            "index": index, "program_id": record["program_id"], "issue_id": issue_id,
            "artifact": str(path)})


def write_approved_plan(
    plan: ProgramPlan,
    *,
    state_dir: Path | None = None,
    ledger: Callable[[dict[str, Any]], None] | None = None,
) -> Path:
    """Write-ahead: serialize an APPROVED ProgramPlan to its durable artifact path
    BEFORE any persist side effect, so a persist failure costs a cheap persist-only
    retry, not a full planning re-run. Serialization is plan.model_dump_json() — the
    exact routine read_approved_plan reverses (round-trip == identity). Returns the
    written path."""
    slug = str(plan.brief.config_answers.get("program") or "").strip()
    path = approved_plan_path(slug, state_dir=state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(plan.model_dump_json())
    (ledger or _noop_ledger)({
        "kind": event_approved_plan_durable_write,
        "slug": slug,
        "artifact": str(path),
    })
    return path


def read_approved_plan(
    path: Path,
    *,
    ledger: Callable[[dict[str, Any]], None] | None = None,
) -> ProgramPlan:
    """Deserialize a durable approved-plan artifact back into a ProgramPlan via the
    shared pydantic model — the exact inverse of write_approved_plan (round-trip ==
    identity). A malformed artifact fails loud (pydantic ValidationError) BEFORE any
    emit, never repaired silently. On a successful load, emit exactly one typed
    checkpoint-resume event through the injectable ``ledger=`` seam (no-op default)
    carrying the program slug + artifact path, so resume-from-last-good is never a
    silent seam — the symmetric partner of write_approved_plan's durable-write event."""
    plan = ProgramPlan.model_validate_json(path.read_text())
    (ledger or _noop_ledger)({
        "kind": event_approved_plan_checkpoint_resume,
        "slug": str(plan.brief.config_answers.get("program") or ""),
        "artifact": str(path),
    })
    return plan


def escalation_artifact_path(slug: str, *, state_dir: Path | None = None) -> Path:
    """Durable artifact path for a planning ESCALATION, keyed to the program slug:
    planning-escalation-<slug>.json under the SAME loom state dir the approved-plan
    artifact + events.jsonl use. Pure given (slug, state_dir); filename-sanitizes the
    slug (never a path escape) — mirrors approved_plan_path."""
    safe = _ARTIFACT_SLUG_RE.sub("-", slug).strip("-") or "program"
    return _artifact_state_dir(state_dir) / f"planning-escalation-{safe}.json"


def write_planning_escalation(
    escalation: BaseModel,
    slug: str,
    *,
    state_dir: Path | None = None,
    ledger: Callable[[dict[str, Any]], None] | None = None,
) -> Path:
    """Persist a PlanEscalation to its durable artifact BEFORE the escalating run exits,
    so an operator investigating afterward has the FULL rejected plan (escalation.last_plan
    rides inside model_dump_json()) — not just the reason/findings printed to stderr, then
    discarded. Emits exactly one typed durable-write note (event_planning_escalated) through
    the injectable ledger= seam (no-op default), mirroring write_approved_plan. Returns the
    written path."""
    path = escalation_artifact_path(slug, state_dir=state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(escalation.model_dump_json())
    (ledger or _noop_ledger)({
        "kind": event_planning_escalated,
        "slug": slug,
        "artifact": str(path),
    })
    return path
