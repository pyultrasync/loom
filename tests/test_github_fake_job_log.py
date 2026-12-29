"""SIMULATION.md S1 step 12 (push + PR + merge, GitHub ship dialogue) — THE GitHub fake's recorded job-log shape."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest

from tests.fakes.github import FakeGitHub

pytestmark = pytest.mark.unit

_LOG = Path(__file__).parent / "fakes" / "recorded" / "github_job_91508581239.log"
_SHA = "5429de9ac63552238edbd91b82fa7490f2a85fd14b5c8452016aa37524bab6c7"
_ROUTE = "/repos/amiramir99/loom/actions/jobs/91508581239/logs"


def _client(**kwargs) -> httpx.Client:
    return httpx.Client(transport=FakeGitHub().transport,
                        base_url="https://api.github.com", **kwargs)


def test_recorded_job_log_sha256():
    """S1 step 12: the recorded job log is byte-pinned (BOM kept)."""
    data = _LOG.read_bytes()
    assert hashlib.sha256(data).hexdigest() == _SHA
    assert data.startswith(b"\xef\xbb\xbf")


def test_job_id_matches_recorded_failing_check_run():
    """S1 step 12: the log's job id is the recorded failing check run."""
    runs = json.loads((_LOG.parent / "github_check_runs_failure.json").read_bytes())
    assert runs["check_runs"][0]["id"] == 91508581239
    assert runs["check_runs"][0]["conclusion"] == "failure"


def test_job_log_route_redirects_then_serves_body():
    """S1 step 12: jobs/{id}/logs answers 302; the Location serves the bytes."""
    client = _client()
    r = client.get(_ROUTE)
    assert r.status_code == 302
    loc = r.headers["Location"]
    assert loc.startswith("https://") and loc != str(r.request.url)
    body = client.get(loc)
    assert body.status_code == 200
    assert body.content == _LOG.read_bytes()


def test_follow_redirect_finds_exit_code_line():
    """S1 step 12: a redirect-following client gets the log with the exit line."""
    client = _client(follow_redirects=True)
    r = client.get(_ROUTE)
    assert r.status_code == 200
    assert [h.status_code for h in r.history] == [302]
    assert r.content == _LOG.read_bytes()
    assert b"##[error]Process completed with exit code 1." in r.content


def test_unknown_job_id_still_404():
    """S1 step 12: an unrecorded job id falls through to the fake's 404."""
    assert _client().get("/repos/o/r/actions/jobs/1/logs").status_code == 404
