"""B40 honest failure classification — pins loom.core.failures.classify_failure's
exception→class mapping (SIMULATION E13/E14, §6.1 failure taxonomy). Each GitError
branch is pinned to a captured stderr sample (soak run 30f9504); the degenerate
unknown-exception case pins the documented ``work`` default."""

from __future__ import annotations

import httpx
import pytest

from loom.core.events import FAILURE_CLASSES
from loom.core.failures import REMEDY_HINTS, classify_failure, classify_failure_with_rule
from loom.core.graph import ResourceUnavailableError
from loom.core.import_smoke import ImportSmokeError
from loom.plane.schemas import PlaneAPIError
from loom.workspace.git import GitError


def _git_error(stderr: str) -> GitError:
    return GitError(["push", "origin", "HEAD"], 1, stderr)


@pytest.mark.unit
@pytest.mark.parametrize("exc, expected", [
    (FileNotFoundError("ruff"), "environment"),
    (PermissionError("denied"), "environment"),
    (ImportSmokeError("module x failed to import"), "work"),
    (PlaneAPIError(400, "bad request"), "work"),
    (httpx.ConnectError("connection refused"), "resource"),
    (httpx.ReadTimeout("slow"), "resource"),
    (ResourceUnavailableError("plane", "down"), "resource"),
])
def test_classify_by_exception_type(exc, expected):
    assert classify_failure(exc) == expected


@pytest.mark.unit
@pytest.mark.parametrize("stderr, expected", [
    ("error: could not apply 3f9c0d1... Implement x", "work"),
    (" ! [rejected]        main -> main (fetch first)", "work"),
    ("fatal: could not read Username for 'https://github.com': No such device", "environment"),
    ("fatal: could not read Username ... terminal prompts disabled", "environment"),
    ("fatal: 'wt' already exists", "environment"),
    ("fatal: some unrecognized git failure", "environment"),
])
def test_classify_git_error_shapes(stderr, expected):
    assert classify_failure(_git_error(stderr)) == expected


# run f2283cea (2026-08-13) captured 429 body — verbatim, not paraphrased. Doctrine
# kinship with the predecessor 'text shapes are captured, never assumed'.
_RATE_LIMIT_BODY = '{"error_code":5900,"error_message":"RATE_LIMIT_EXCEEDED"}'


@pytest.mark.unit
@pytest.mark.parametrize("exc, expected", [
    (PlaneAPIError(429, _RATE_LIMIT_BODY), "transient"),   # captured rate-limit
    (PlaneAPIError(429, ""), "transient"),                 # degenerate: no body, keys on status
    (PlaneAPIError(503, "upstream down"), "transient"),    # 5xx
    (PlaneAPIError(401, "unauthorized"), "environment"),
    (PlaneAPIError(403, "forbidden"), "environment"),
    (PlaneAPIError(400, "bad request"), "work"),           # payload rejection
    (PlaneAPIError(409, "duplicate identifier"), "work"),
    (PlaneAPIError(404, "missing"), "work"),
    (PlaneAPIError(422, "unprocessable"), "work"),         # unlisted 4xx -> conservative work
])
def test_classify_plane_api_by_status(exc, expected):
    assert classify_failure(exc) == expected


@pytest.mark.unit
def test_plane_429_transient_rule_and_retry_after_surface():
    exc = PlaneAPIError(429, _RATE_LIMIT_BODY, retry_after=30)
    cls, rule = classify_failure_with_rule(exc)
    assert cls == "transient"
    assert rule == "isinstance:plane-api:429-5xx-transient"
    assert exc.retry_after == 30  # honored by the TRANSIENT backoff disposition


@pytest.mark.unit
def test_plane_401_environment_rule():
    assert classify_failure_with_rule(PlaneAPIError(401, "no key")) == (
        "environment", "isinstance:plane-api:401-403-environment")


@pytest.mark.unit
def test_unknown_exception_defaults_to_work():
    class Weird(Exception):
        pass

    assert classify_failure(Weird("???")) == "work"
    assert classify_failure(ValueError("nope")) == "work"


@pytest.mark.unit
def test_remedy_hints_cover_all_failure_classes():
    assert set(REMEDY_HINTS) == set(FAILURE_CLASSES)
    assert all(REMEDY_HINTS[cls] for cls in FAILURE_CLASSES)
