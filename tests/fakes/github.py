"""THE fake for the GitHub ship dialogue (one seam, one fake).

Serves the RECORDED shapes in tests/fakes/recorded/github_*.json through an
httpx.MockTransport, so tests exercise loom.core.ship against response bodies
captured from the real API (pull: loom PR #13; check-runs: success from main,
failure from the pre-fix sha of PR #11; merge: provisional until first live
capture). State is minimal and inspectable: opened PRs, merged PRs, and a
mutable check-runs script per sha.
Job logs: GET /repos/{o}/{r}/actions/jobs/{id}/logs answers 302 with a Location on _LOG_HOST, which serves the recorded log bytes unchanged.
Failure check runs are built from github_check_runs_failure.json (id 91508581239 = the recorded job); job_log_status scripts refused/failed/empty log replies; log_reads/blob_auth record the dialogue.
Duplicate-head refusal (422 on a second POST /pulls for one head) is opt-in via refuse_duplicate_head, and loom never parses its body.
Open-PR lookup (GET /pulls?head=owner:ref&base=&state=open) serves an array of the captured github_pull.json object with number/state/html_url/head/base overridden; pulls_list_reply scripts degenerate replies.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

_RECORDED = Path(__file__).parent / "recorded"
# job id -> recorded raw job log (failure run of github_check_runs_failure.json).
_JOB_LOGS = {"91508581239": "github_job_91508581239.log"}
# Host the job-log redirect points at (GitHub redirects to a short-lived blob URL).
_LOG_HOST = "results-receiver.actions.githubusercontent.com"


def _load(name: str) -> dict[str, Any]:
    return json.loads((_RECORDED / name).read_text())


class FakeGitHub:
    def __init__(self) -> None:
        self.opened: list[dict[str, Any]] = []
        self.merged: list[int] = []
        self.next_pr_number = 101
        # every POST /pulls body, refused ones included; `opened` keeps accepted ones only.
        self.create_attempts: list[dict[str, Any]] = []
        # True -> a POST /pulls whose head is already opened answers 422 (GitHub refuses a
        # duplicate PR for one head). Default False keeps every existing test unchanged.
        self.refuse_duplicate_head = False
        # resume scenario: PRs open on GitHub ({number, head, base}); accepted POSTs append,
        # merges remove. Served by GET /pulls built from the captured github_pull.json.
        self.open_pulls: list[dict[str, Any]] = []
        # (status, raw body) override for GET /pulls (degenerate replies); None = live state.
        self.pulls_list_reply: tuple[int, bytes] | None = None
        # every GET /pulls query, and every request as (method, path) in order.
        self.list_queries: list[dict[str, str]] = []
        self.requests: list[tuple[str, str]] = []
        # sha -> list of (status, conclusion) pairs; unset sha -> zero runs.
        self.check_runs: dict[str, list[tuple[str, str | None]]] = {}
        # sha -> total_count override (scripts a truncated page, s2 F3).
        self.total_count_override: dict[str, int] = {}
        # sha -> raw JSON body override for the check-runs route (scripts an unparseable
        # reply, ship-wait-for-checks-to-register). Unset sha -> the recorded-shape reply.
        self.check_runs_body: dict[str, Any] = {}
        # job id -> scripted status for the job-log route (empty body; 200 = empty log).
        self.job_log_status: dict[str, int] = {}
        # every job-log route hit (job id), and whether each blob-host GET carried auth.
        self.log_reads: list[str] = []
        self.blob_auth: list[bool] = []
        self.transport = httpx.MockTransport(self._handle)

    # ── scripting helpers ─────────────────────────────────────────────
    def set_checks(self, sha: str, *pairs: tuple[str, str | None]) -> None:
        self.check_runs[sha] = list(pairs)

    def seed_open_pr(self, number: int, head: str, base: str = "main") -> None:
        """A PR a PRIOR ship attempt already opened (resume-at-ship scenario)."""
        self.opened.append({"head": head, "base": base, "title": f"seeded #{number}", "body": ""})
        self.open_pulls.append({"number": number, "head": head, "base": base})

    # ── request handling over recorded shapes ─────────────────────────
    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if request.method == "POST" and path.endswith("/pulls"):
            body = json.loads(request.content)
            self.create_attempts.append(body)
            if self.refuse_duplicate_head and any(o["head"] == body["head"] for o in self.opened):
                return httpx.Response(422, json={
                    "message": "Validation Failed",
                    "errors": [{"resource": "PullRequest", "code": "custom",
                                "message": f"A pull request already exists for {body['head']}."}]})
            self.opened.append(body)
            data = _load("github_pull.json")
            data["number"] = self.next_pr_number
            self.open_pulls.append({"number": self.next_pr_number, "head": body["head"],
                                    "base": body["base"]})
            return httpx.Response(201, json=data)
        if request.method == "PUT" and "/pulls/" in path and path.endswith("/merge"):
            number = int(path.split("/pulls/")[1].split("/")[0])
            self.merged.append(number)
            self.open_pulls = [p for p in self.open_pulls if p["number"] != number]
            return httpx.Response(200, json=_load("github_merge.json"))
        if request.method == "GET" and path.endswith("/pulls"):
            query = dict(request.url.params)
            self.list_queries.append(query)
            if self.pulls_list_reply is not None:
                status, raw = self.pulls_list_reply
                return httpx.Response(status, content=raw)
            parts = path.strip("/").split("/")
            owner, repo = parts[1], parts[2]
            items = []
            for p in self.open_pulls:
                if (query.get("state") == "open" and query.get("base") == p["base"]
                        and query.get("head") == f"{owner}:{p['head']}"):
                    item = _load("github_pull.json")
                    item["number"] = p["number"]
                    item["state"] = "open"
                    item["html_url"] = f"https://github.com/{owner}/{repo}/pull/{p['number']}"
                    item["head"]["ref"] = p["head"]
                    item["head"]["label"] = f"{owner}:{p['head']}"
                    item["base"]["ref"] = p["base"]
                    items.append(item)
            return httpx.Response(200, json=items)
        if request.method == "GET" and "/check-runs" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            if sha in self.check_runs_body:
                return httpx.Response(200, json=self.check_runs_body[sha])
            template = _load("github_check_runs.json")
            base_run = template["check_runs"][0]
            pairs = self.check_runs.get(sha, [])
            runs = []
            failure_run = _load("github_check_runs_failure.json")["check_runs"][0]
            for i, (status, conclusion) in enumerate(pairs):
                r = dict(failure_run if conclusion == "failure" else base_run)
                r["name"] = f"check-{i}"
                r["status"] = status
                r["conclusion"] = conclusion
                runs.append(r)
            total = self.total_count_override.get(sha, len(runs))
            return httpx.Response(200, json={"total_count": total,
                                             "check_runs": runs})
        parts = path.strip("/").split("/")
        if (request.method == "GET" and len(parts) == 7 and parts[0] == "repos"
                and parts[3:5] == ["actions", "jobs"] and parts[6] == "logs"):
            self.log_reads.append(parts[5])
            if parts[5] in self.job_log_status:
                return httpx.Response(self.job_log_status[parts[5]], content=b"")
            if parts[5] in _JOB_LOGS:
                location = f"https://{_LOG_HOST}/job-logs/{parts[5]}"
                return httpx.Response(302, headers={"Location": location})
        if (request.method == "GET" and request.url.host == _LOG_HOST
                and len(parts) == 2 and parts[0] == "job-logs" and parts[1] in _JOB_LOGS):
            self.blob_auth.append("authorization" in request.headers)
            body =(_RECORDED / _JOB_LOGS[parts[1]]).read_bytes()
            return httpx.Response(200, content=body,
                                  headers={"Content-Type": "text/plain"})
        return httpx.Response(404, json={"message": "Not Found"})
