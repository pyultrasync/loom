"""The ship seam (GRAPH-SPEC §4) — user-token push, PR open/merge, CI-green check.

ONE seam, ONE fake (tests/fakes/github.py) for the GitHub dialogue. Credentials:
the user's OAuth token reaches exactly one git subprocess env via GIT_ASKPASS
(`extra_env` on run_git/push_branch) — never os.environ, never argv, never an
agent env, never logged. HTTP responses are typed; non-2xx raises
GitHubAPIError(status, body) — response text is never grepped. CI conclusions
are a PINNED vocabulary from recorded shapes (tests/fakes/recorded/
github_check_runs*.json); anything unrecognized raises (external-dialogue
doctrine). All waits/clock reads take sleep=/monotonic= seams.
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from loom.config import config
from loom.core.events import (
    event_ship_zero_checks_grace_checks_appeared,
    event_ship_zero_checks_grace_expired,
)
from loom.workspace.worktrees import Lease, push_branch


class ShipError(RuntimeError):
    """Base for ship-seam failures."""


class GitHubAPIError(ShipError):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body[:500]
        super().__init__(f"github api {status}: {self.body}")


class OpenPRLookupUnrecognized(GitHubAPIError):
    """The open-PR lookup reply is not an adoptable shape (non-JSON/empty body, not a
    list, >1 match, or a match whose number/url/state/head/base disagree with the run's
    own) — fail loud, never adopt (recognized-states doctrine). A GitHubAPIError, so
    the graph classifies it environment (retry once -> pause)."""


class CIBlocked(ShipError):
    """CI concluded in a blocking state — a WORK failure (fix the diff)."""
    # Filled by ci_conclusion (job_id) and, only under SHIP_RED_CHECK_LOG_TAIL,
    # by wait_ci_green (log_tail XOR log_tail_reason).
    job_id: int | None = None
    log_tail: str | None = None
    log_tail_reason: str | None = None


class CIPollDeadline(ShipError):
    """CI stayed pending past ci_poll_deadline_sec — a RESOURCE state; the
    graph maps this to a resource-class pause, never an unbounded loop."""


class UnrecognizedCIConclusion(ShipError):
    """The check-runs dialogue produced a value outside the pinned vocabulary —
    fail loud, never guess (recognized-states doctrine)."""


# Static helper committed next to this module: contains NO secret — it reads
# the token from its own subprocess env (LOOM_SHIP_TOKEN), so nothing sensitive
# ever touches disk or argv.
_ASKPASS = Path(__file__).with_name("ship_askpass.sh")


_SEGMENT_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


def _valid_segment(seg: str) -> bool:
    return bool(seg) and not seg.startswith(".") and set(seg) <= _SEGMENT_CHARS


def validate_repo_url(url: str) -> str:
    """Accept github.com https URLs and absolute local paths (mirrors.py
    supports both); reject everything else LOUDLY. ssh would silently ship as
    the HOST identity (DESIGN §5); a non-github https host would be OFFERED THE
    USER'S GITHUB TOKEN by the askpass helper (red-review s2 F2) — the host is
    pinned exactly, and owner/repo segments are charset-validated (exact set
    membership, no regex) so path tricks like '..' cannot reach the API layer."""
    if url.startswith("/"):
        return url  # local path: hermetic tests + on-host sandboxes; no creds
    prefix = "https://github.com/"
    if url.startswith(prefix):
        parts = url[len(prefix):].split("/")
        if parts and parts[-1] == "":
            parts = parts[:-1]  # tolerate exactly one trailing slash
        # EXACTLY owner/repo — extra segments would let RFC 3986 dot-squashing
        # divert the push target away from what repo_full_name computes [N1].
        if len(parts) == 2 and _valid_segment(parts[0]) and _valid_segment(
                parts[1].removesuffix(".git")):
            return url
        raise ShipError(f"repo_url must be exactly "
                        f"https://github.com/<owner>/<repo>: {url!r}")
    raise ShipError(
        f"repo_url must be https://github.com/<owner>/<repo> or an absolute "
        f"local path, got {url!r} — ssh and non-github hosts are refused "
        f"(the token would be offered to whatever host asks)")


def askpass_env(token: str) -> dict[str, str]:
    """The exact two-variable env the ONE push subprocess receives. An empty
    token fails FAST and typed — otherwise git would attempt real network auth
    with an empty password and surface an undistinguishable generic failure
    (degenerate-case doctrine: value empty) [s2 F6]."""
    if not token:
        raise ShipError("empty ship token — user has no stored GitHub OAuth token")
    return {"GIT_ASKPASS": str(_ASKPASS), "LOOM_SHIP_TOKEN": token}


def push(
    lease: Lease,
    repo_url: str,
    token: str,
    *,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> None:
    """Push the lease's branch as the USER to the VALIDATED explicit URL —
    never the symbolic 'origin', which resolves through agent-writable
    repo-local config (pushurl/insteadOf diversion; planted credential
    helpers are also neutralized per-invocation) [s2 F1]. Holds NO lock of
    its own — push_branch's internal mirror flock is the only one."""
    url = validate_repo_url(repo_url)
    if url.startswith("/"):
        push_branch(lease, sleep=sleep, monotonic=monotonic, push_url=url)
        return  # local path: no credentials involved
    push_branch(lease, sleep=sleep, monotonic=monotonic,
                extra_env=askpass_env(token), push_url=url)


def repo_full_name(https_url: str) -> str:
    """'https://github.com/owner/repo(.git)' -> 'owner/repo' (exact parsing,
    no regex): host-prefix strip + first two path segments."""
    prefix = "https://github.com/"
    if not https_url.startswith(prefix):
        raise ShipError(f"not a github https url: {https_url!r}")
    parts = https_url[len(prefix):].split("/")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise ShipError(f"cannot derive owner/repo from {https_url!r}")
    repo = parts[1].removesuffix(".git")
    return f"{parts[0]}/{repo}"


def _client(token: str, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(
        base_url=config().github_api_base,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=30.0,
        transport=transport,
    )


def _checked(resp: httpx.Response) -> dict[str, Any]:
    if resp.status_code < 200 or resp.status_code >= 300:
        raise GitHubAPIError(resp.status_code, resp.text)
    return resp.json()


def open_pr(repo: str, head: str, base: str, title: str, body: str, token: str,
            *, transport: httpx.BaseTransport | None = None) -> int:
    """POST /repos/{repo}/pulls -> PR number (recorded shape: github_pull.json)."""
    with _client(token, transport) as c:
        data = _checked(c.post(f"/repos/{repo}/pulls",
                               json={"head": head, "base": base,
                                     "title": title, "body": body}))
    number = data.get("number")
    if not isinstance(number, int):
        raise GitHubAPIError(200, f"pull response missing integer number: {data!r}")
    return number


def merge_pr(repo: str, number: int, token: str, *, method: str = "squash",
             transport: httpx.BaseTransport | None = None) -> str:
    """PUT /repos/{repo}/pulls/{n}/merge -> merged sha. Shape provisional until
    the first live ship captures it (github_merge.json placeholder recorded
    from the documented response; swap on capture)."""
    with _client(token, transport) as c:
        data = _checked(c.put(f"/repos/{repo}/pulls/{number}/merge",
                              json={"merge_method": method}))
    if data.get("merged") is not True:
        raise GitHubAPIError(200, f"merge not confirmed: {data!r}")
    sha = data.get("sha")
    if not isinstance(sha, str) or not sha:
        raise GitHubAPIError(200, f"merge response missing sha: {data!r}")
    return sha


def find_open_pr(repo: str, head: str, base: str, token: str,
                 *, transport: httpx.BaseTransport | None = None) -> tuple[int, str] | None:
    """GET /repos/{repo}/pulls?head={owner}:{head}&base={base}&state=open -> (number,
    html_url) of the ONE open PR for the run's branch, or None for the exact reply [].
    Fields read (number, html_url, state, head.ref, head.label, base.ref) are pinned to
    the captured pull object tests/fakes/recorded/github_pull.json (loom PR #13); the
    list endpoint returns an array of that object. Anything else raises."""
    owner = repo.split("/")[0]
    with _client(token, transport) as c:
        resp = c.get(f"/repos/{repo}/pulls",
                     params={"head": f"{owner}:{head}", "base": base, "state": "open"})
    if resp.status_code < 200 or resp.status_code >= 300:
        raise GitHubAPIError(resp.status_code, resp.text)
    try:
        data = resp.json()
    except ValueError:
        raise OpenPRLookupUnrecognized(
            resp.status_code, f"open-pr lookup reply is not JSON: {resp.text!r}") from None
    if not isinstance(data, list):
        raise OpenPRLookupUnrecognized(200, f"open-pr lookup reply is not a list: {data!r}")
    if data == []:
        return None
    if len(data) != 1:
        raise OpenPRLookupUnrecognized(200, f"open-pr lookup matched {len(data)} PRs for {head!r}")
    pr = data[0] if isinstance(data[0], dict) else {}
    pr_head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    pr_base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    number, url = pr.get("number"), pr.get("html_url")
    if not (isinstance(number, int) and isinstance(url, str) and url
            and pr.get("state") == "open" and pr_head.get("ref") == head
            and pr_head.get("label") == f"{owner}:{head}" and pr_base.get("ref") == base):
        raise OpenPRLookupUnrecognized(
            200, f"open-pr lookup reply not adoptable for head {head!r} base {base!r}: "
                 f"number={number!r} state={pr.get('state')!r} head={pr_head.get('label')!r} "
                 f"base={pr_base.get('ref')!r}")
    return number, url


# Pinned conclusion vocabulary (GRAPH-SPEC §4 [F10]) — captured samples:
# github_check_runs.json (success), github_check_runs_failure.json (failure).
# The remaining members come from the same dialogue's documented enum; each has
# an EXPLICIT disposition and anything else raises.
_BLOCKING = frozenset({"failure", "timed_out", "action_required",
                       "startup_failure", "cancelled"})
_NON_BLOCKING = frozenset({"success", "neutral", "skipped"})
_REPOLL = frozenset({"stale"})
_PENDING_STATUS = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})

# ship-red-check-job-log-tail (SHIP_RED_CHECK_LOG_TAIL, dark): declared tail bounds
# and the typed reasons a tail can be missing (exact-equality tokens).
LOG_TAIL_MAX_LINES = 40
LOG_TAIL_MAX_BYTES = 4000
LOG_TAIL_NO_JOB_ID = "no_job_id"
LOG_TAIL_NOT_READ = "log_not_read"
LOG_TAIL_REFUSED = "log_read_refused"
LOG_TAIL_READ_FAILED = "log_read_failed"
LOG_TAIL_EMPTY = "log_empty"
_LOG_REFUSED_STATUS = frozenset({401, 403, 404, 410})
# Terminal escapes in raw runner output (genuinely unstructured text): CSI + 2-char ESC.
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]")


def sanitize_log_tail(raw: bytes, *, max_lines: int = LOG_TAIL_MAX_LINES,
                      max_bytes: int = LOG_TAIL_MAX_BYTES) -> str:
    """Bounded, escape-sanitised tail of a raw job log: BOM dropped, ANSI/terminal
    escapes and every non-printable char except \\n/\\t removed, backticks
    neutralised to ' (no markdown fence can open in the board comment; HTML is
    escaped by the comment writer), then the last max_lines lines, then the last
    max_bytes UTF-8 bytes cut back to a line boundary."""
    text = raw.decode("utf-8-sig", errors="replace")
    text = _ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text if ch in "\n\t" or ch.isprintable())
    text = text.replace("`", "'")
    tail = "\n".join(text.rstrip("\n").split("\n")[-max_lines:])
    data = tail.encode("utf-8")
    if len(data) > max_bytes:
        tail = data[-max_bytes:].decode("utf-8", errors="ignore")
        tail = tail.split("\n", 1)[1] if "\n" in tail else tail
    return tail


def job_log_tail(repo: str, job_id: int | None, token: str, *,
                 transport: httpx.BaseTransport | None = None
                 ) -> tuple[str | None, str | None]:
    """GET /repos/{repo}/actions/jobs/{id}/logs — 302 to a blob host serving plain
    text (recorded: github_job_91508581239.log); httpx drops Authorization on the
    cross-host redirect. -> (tail, None) or (None, typed reason). Never raises: a
    missing tail must not change the red-check failure itself."""
    if job_id is None:
        return None, LOG_TAIL_NO_JOB_ID
    try:
        with _client(token, transport) as c:
            resp = c.get(f"/repos/{repo}/actions/jobs/{job_id}/logs",
                         follow_redirects=True)
    except httpx.HTTPError:
        return None, LOG_TAIL_READ_FAILED
    if resp.status_code in _LOG_REFUSED_STATUS:
        return None, LOG_TAIL_REFUSED
    if resp.status_code != 200:
        return None, LOG_TAIL_READ_FAILED
    tail = sanitize_log_tail(resp.content)
    if not tail.strip():
        return None, LOG_TAIL_EMPTY
    return tail, None


CI_NO_CHECKS = "no_checks"  # ship-wait-for-checks-to-register: zero runs, grace caller only


def ci_conclusion(repo: str, sha: str, token: str, *,
                  transport: httpx.BaseTransport | None = None,
                  distinguish_empty: bool = False) -> str:
    """One check-runs read -> 'green' | 'blocked' | 'pending'.

    Zero check runs is a VACUOUS PASS, stated deliberately (fail-soft gate
    doctrine: a repo that declares no CI is not invented one) [V3-4].
    distinguish_empty=True (SHIP_ZERO_CHECKS_GRACE caller only): zero runs -> CI_NO_CHECKS, and a body whose check_runs is not a list raises UnrecognizedCIConclusion (never read as zero)."""
    with _client(token, transport) as c:
        data = _checked(c.get(f"/repos/{repo}/commits/{sha}/check-runs",
                              params={"per_page": 100}))
    if distinguish_empty and not isinstance(data.get("check_runs"), list):
        raise UnrecognizedCIConclusion(
            f"check-runs body has no check_runs list for {sha} — refusing to read it as "
            f"zero checks")
    runs = data.get("check_runs") or []
    total = data.get("total_count")
    if isinstance(total, int) and total != len(runs):
        raise ShipError(
            f"check-runs truncated: total_count={total} but page carried "
            f"{len(runs)} — refusing to judge a partial view [s2 F3]")
    if not runs:
        return CI_NO_CHECKS if distinguish_empty else "green"
    pending = False
    for r in runs:
        status = r.get("status")
        conclusion = r.get("conclusion")
        if conclusion is None:
            if status in _PENDING_STATUS:
                pending = True
                continue
            raise UnrecognizedCIConclusion(
                f"check-run {r.get('name')!r}: null conclusion with status {status!r}")
        if conclusion in _BLOCKING:
            blocked = CIBlocked(f"check-run {r.get('name')!r} concluded {conclusion!r}")
            run_id = r.get("id")
            blocked.job_id = run_id if isinstance(run_id, int) else None
            raise blocked
        if conclusion in _REPOLL:
            pending = True
            continue
        if conclusion not in _NON_BLOCKING:
            raise UnrecognizedCIConclusion(
                f"check-run {r.get('name')!r} concluded {conclusion!r} — "
                f"outside the pinned vocabulary")
    return "pending" if pending else "green"


def wait_ci_green(repo: str, sha: str, token: str, *,
                  poll_sec: float = 30.0,
                  sleep: Callable[[float], None] | None = None,
                  monotonic: Callable[[], float] | None = None,
                  transport: httpx.BaseTransport | None = None,
                  emit: Callable[[str, dict[str, Any]], None] | None = None) -> None:
    """Poll ci_conclusion until green, CIBlocked, or the deadline.

    Deadline = config().ci_poll_deadline_sec; exceeding it raises
    CIPollDeadline (resource-class — the graph pauses, never loops) [V3-4].
    SHIP_ZERO_CHECKS_GRACE on: zero check runs opens a bounded grace window (ship_zero_checks_grace_sec) polled at poll_sec; checks appearing -> emit checks_appeared once then today's logic; window expiry -> emit expired and return (no-CI pass)."""
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    deadline = monotonic() + config().ci_poll_deadline_sec
    grace_until = (monotonic() + config().ship_zero_checks_grace_sec
                   if config().ship_zero_checks_grace else None)
    empty_polls = 0

    def _appeared() -> None:
        if emit is not None:
            emit(event_ship_zero_checks_grace_checks_appeared,
                 {"sha": sha, "empty_polls": empty_polls,
                  "reason": "check_runs_registered"})

    while True:
        try:
            state = ci_conclusion(repo, sha, token, transport=transport,
                                  distinguish_empty=grace_until is not None)
        except CIBlocked as blocked:
            if empty_polls and grace_until is not None:
                _appeared()
            if config().ship_red_check_log_tail:
                blocked.log_tail, blocked.log_tail_reason = job_log_tail(
                    repo, blocked.job_id, token, transport=transport)
            raise
        if state == CI_NO_CHECKS:
            empty_polls += 1
            if monotonic() >= grace_until:
                if emit is not None:
                    emit(event_ship_zero_checks_grace_expired,
                         {"sha": sha, "empty_polls": empty_polls,
                          "grace_sec": config().ship_zero_checks_grace_sec,
                          "reason": "no_check_runs_registered"})
                return
            sleep(poll_sec)
            continue
        if empty_polls and grace_until is not None:
            _appeared()
            grace_until = None  # window closed: later polls use today's vocabulary
        if state == "green":
            return
        if monotonic() >= deadline:
            raise CIPollDeadline(
                f"CI still pending after {config().ci_poll_deadline_sec}s for {sha}")
        sleep(poll_sec)
