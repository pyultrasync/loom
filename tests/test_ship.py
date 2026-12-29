"""Ship seam (loom/core/ship.py) — GRAPH-SPEC §4, against THE fake only."""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from loom.core import ship
from loom.core.ship import (
    CIBlocked,
    CIPollDeadline,
    GitHubAPIError,
    ShipError,
    UnrecognizedCIConclusion,
    askpass_env,
    ci_conclusion,
    merge_pr,
    open_pr,
    repo_full_name,
    validate_repo_url,
    wait_ci_green,
)
from tests.fakes.github import FakeGitHub

pytestmark = pytest.mark.unit

TOKEN = "gho_test_token_never_logged"


# ── repo_url validation [F2/V3-3] ─────────────────────────────────────────
def test_https_url_accepted():
    assert validate_repo_url("https://github.com/o/r") == "https://github.com/o/r"


def test_absolute_local_path_accepted():
    assert validate_repo_url("/tmp/sandbox/repo") == "/tmp/sandbox/repo"


@pytest.mark.parametrize("url", [
    "git@github.com:o/r.git", "ssh://git@github.com/o/r", "http://github.com/o/r",
    "relative/path", ""])
def test_ssh_and_other_shapes_rejected_loudly(url):
    with pytest.raises(ShipError, match="refused|must be https"):
        validate_repo_url(url)


# ── askpass credential path [F2] ──────────────────────────────────────────
def test_askpass_env_carries_token_in_env_never_argv():
    env = askpass_env(TOKEN)
    assert env["LOOM_SHIP_TOKEN"] == TOKEN
    helper = Path(env["GIT_ASKPASS"])
    assert helper.is_file()
    assert helper.stat().st_mode & stat.S_IXUSR
    # The committed helper contains NO secret.
    assert TOKEN not in helper.read_text()


def test_askpass_helper_answers_username_and_password():
    env = {**os.environ, **askpass_env(TOKEN)}
    helper = env["GIT_ASKPASS"]
    user = subprocess.run([helper, "Username for 'https://github.com':"],
                          capture_output=True, text=True, env=env, check=True)
    pw = subprocess.run([helper, "Password for 'https://x-access-token@github.com':"],
                        capture_output=True, text=True, env=env, check=True)
    assert user.stdout.strip() == "x-access-token"
    assert pw.stdout.strip() == TOKEN


# ── repo name derivation ──────────────────────────────────────────────────
def test_repo_full_name_strips_dot_git():
    assert repo_full_name("https://github.com/owner/repo.git") == "owner/repo"


def test_repo_full_name_rejects_non_github():
    with pytest.raises(ShipError):
        repo_full_name("https://gitlab.com/o/r")


# ── PR open/merge against recorded shapes ─────────────────────────────────
def test_open_pr_returns_number_from_recorded_shape():
    gh = FakeGitHub()
    n = open_pr("o/r", "impl/x", "main", "t", "b", TOKEN, transport=gh.transport)
    assert n == 101
    assert gh.opened[0]["head"] == "impl/x"


def test_merge_pr_returns_sha():
    gh = FakeGitHub()
    sha = merge_pr("o/r", 101, TOKEN, transport=gh.transport)
    assert sha
    assert gh.merged == [101]


def test_non_2xx_raises_typed_error_never_grepped():
    with pytest.raises(GitHubAPIError) as exc:
        merge_pr("o/r", 999, TOKEN, transport=httpx_404())
    assert exc.value.status == 404


def httpx_404():
    import httpx
    return httpx.MockTransport(lambda r: httpx.Response(404, json={"message": "nope"}))


# ── CI conclusion vocabulary [F10/V3-4] ───────────────────────────────────
def test_zero_check_runs_is_vacuous_pass():
    gh = FakeGitHub()
    assert ci_conclusion("o/r", "sha0", TOKEN, transport=gh.transport) == "green"


def test_success_and_skipped_are_green():
    gh = FakeGitHub()
    gh.set_checks("s1", ("completed", "success"), ("completed", "skipped"),
                  ("completed", "neutral"))
    assert ci_conclusion("o/r", "s1", TOKEN, transport=gh.transport) == "green"


def test_recorded_failure_shape_blocks():
    gh = FakeGitHub()
    gh.set_checks("s2", ("completed", "failure"))
    with pytest.raises(CIBlocked):
        ci_conclusion("o/r", "s2", TOKEN, transport=gh.transport)


def test_pending_status_reports_pending():
    gh = FakeGitHub()
    gh.set_checks("s3", ("in_progress", None))
    assert ci_conclusion("o/r", "s3", TOKEN, transport=gh.transport) == "pending"


def test_unknown_conclusion_raises_never_guesses():
    gh = FakeGitHub()
    gh.set_checks("s4", ("completed", "brand_new_state"))
    with pytest.raises(UnrecognizedCIConclusion):
        ci_conclusion("o/r", "s4", TOKEN, transport=gh.transport)


def test_wait_ci_green_deadline_is_resource_class(monkeypatch):
    gh = FakeGitHub()
    gh.set_checks("s5", ("queued", None))
    clock = {"t": 0.0}

    def fake_monotonic():
        return clock["t"]

    def fake_sleep(sec):
        clock["t"] += sec

    with pytest.raises(CIPollDeadline):
        wait_ci_green("o/r", "s5", TOKEN, poll_sec=600.0,
                      sleep=fake_sleep, monotonic=fake_monotonic,
                      transport=gh.transport)


def test_wait_ci_green_resolves_when_checks_land():
    gh = FakeGitHub()
    gh.set_checks("s6", ("in_progress", None))
    calls = {"n": 0}

    def fake_sleep(sec):
        calls["n"] += 1
        gh.set_checks("s6", ("completed", "success"))

    wait_ci_green("o/r", "s6", TOKEN, poll_sec=1.0,
                  sleep=fake_sleep, monotonic=lambda: 0.0, transport=gh.transport)
    assert calls["n"] == 1


# ── push credential flow [F1] ─────────────────────────────────────────────
def test_push_targets_explicit_url_with_askpass_env(monkeypatch):
    seen = {}

    def fake_push_branch(lease, *, sleep=None, monotonic=None,
                         extra_env=None, push_url=None):
        seen["extra_env"] = extra_env
        seen["push_url"] = push_url

    monkeypatch.setattr(ship, "push_branch", fake_push_branch)
    ship.push(object(), "https://github.com/o/r", TOKEN)
    assert seen["push_url"] == "https://github.com/o/r"  # never symbolic origin
    assert seen["extra_env"]["LOOM_SHIP_TOKEN"] == TOKEN
    assert seen["extra_env"]["GIT_ASKPASS"].endswith("ship_askpass.sh")


def test_push_local_path_needs_no_credentials(monkeypatch):
    seen = {}

    def fake_push_branch(lease, *, sleep=None, monotonic=None,
                         extra_env=None, push_url=None):
        seen["extra_env"] = extra_env
        seen["push_url"] = push_url

    monkeypatch.setattr(ship, "push_branch", fake_push_branch)
    ship.push(object(), "/tmp/sandbox/repo", "")
    assert seen["push_url"] == "/tmp/sandbox/repo"
    assert seen["extra_env"] is None  # empty token never reaches askpass_env


def test_push_branch_neutralizes_credential_helpers_for_url_push(tmp_path, monkeypatch):
    """The one git invocation for a URL push carries -c credential.helper=
    FIRST, so a planted repo-local helper is cleared [F1]."""
    from types import SimpleNamespace

    from loom.workspace import worktrees as wt
    calls = []

    def spy_run_git(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(stdout="")  # audit call sees a clean config

    monkeypatch.setattr(wt, "run_git", spy_run_git)
    lease = wt.Lease(repo_url="/tmp/src", mirror="", user_id="u", run_id="r",
                     slug="p", path=str(tmp_path), branch="b", mode="clone")
    wt.push_branch(lease, push_url="https://github.com/o/r")
    push_args = calls[-1]
    assert push_args[:2] == ["-c", "credential.helper="]
    assert "http.proxy=" in push_args and "http.sslVerify=true" in push_args
    assert "https://github.com/o/r" in push_args
    assert "origin" not in push_args
    # The census ran first, against the lease path.
    assert any("--list" in c for c in calls[:-1])


# ── extra_env plumbing through the REAL run_git [F5/F7] ───────────────────
def test_run_git_extra_env_reaches_subprocess_and_never_leaks(tmp_path):
    """Environment-INDEPENDENT by construction: both probes pass their own
    GIT_EDITOR via extra_env, so nothing depends on ambient TERM/EDITOR — a
    bare `git var GIT_EDITOR` under a scrubbed env dies with 'Terminal is
    dumb, but EDITOR unset' (captured: cascade run loom-6a7a91d9, where the
    ambient-dependent version of this test quarantined correct work)."""
    from loom.workspace.git import run_git
    repo = tmp_path / "r"
    repo.mkdir()
    run_git(["init", "-q"], cwd=repo)
    out = run_git(["var", "GIT_EDITOR"], cwd=repo,
                  extra_env={"GIT_EDITOR": "loom-sentinel-editor"})
    assert out.stdout.strip() == "loom-sentinel-editor"
    # Isolation: os.environ untouched, and a second call with a DIFFERENT
    # extra_env sees only its own value — the first call's var did not stick.
    assert os.environ.get("GIT_EDITOR") != "loom-sentinel-editor"
    out2 = run_git(["var", "GIT_EDITOR"], cwd=repo,
                   extra_env={"GIT_EDITOR": "second-sentinel"})
    assert out2.stdout.strip() == "second-sentinel"


def test_run_git_refuses_extra_env_overriding_pinned_hygiene(tmp_path):
    from loom.workspace.git import run_git
    with pytest.raises(ValueError, match="pinned git hygiene"):
        run_git(["version"], extra_env={"GIT_CONFIG_GLOBAL": "/tmp/evil"})


# ── degenerate + hostile shapes [F2/F3/F6] ────────────────────────────────
def test_empty_token_fails_fast_and_typed():
    with pytest.raises(ShipError, match="empty ship token"):
        askpass_env("")


@pytest.mark.parametrize("url", [
    "https://gitattacker.example/o/r",      # foreign host offered the token
    "https://GitHub.com/o/r",               # host is pinned EXACTLY
    "https://github.com/../etc",            # path trick
    "https://github.com//r",                # empty owner
    "https://github.com/o/.hidden",         # dot-leading repo
])
def test_hostile_https_shapes_rejected(url):
    with pytest.raises(ShipError):
        validate_repo_url(url)


def test_truncated_check_runs_page_refuses_to_judge():
    gh = FakeGitHub()
    gh.set_checks("s7", ("completed", "success"))
    gh.total_count_override["s7"] = 35
    with pytest.raises(ShipError, match="truncated"):
        ci_conclusion("o/r", "s7", TOKEN, transport=gh.transport)


@pytest.mark.parametrize("status", [405, 409])
def test_merge_pr_documented_non_2xx_shapes_surface_typed(status):
    import httpx as _httpx
    t = _httpx.MockTransport(
        lambda r: _httpx.Response(status, json={"message": "blocked"}))
    with pytest.raises(GitHubAPIError) as exc:
        merge_pr("o/r", 1, TOKEN, transport=t)
    assert exc.value.status == status


# ── config census refusal [s2-RR F1 residual — insteadOf empirically live] ─
def _clone_lease(wt, path):
    return wt.Lease(repo_url="/tmp/src", mirror="", user_id="u", run_id="r",
                    slug="p", path=str(path), branch="b", mode="clone")


def _init_repo(run_git, path):
    path.mkdir()
    run_git(["init", "-q"], cwd=path)


@pytest.mark.parametrize("key,value", [
    ("url.https://evil.example/.insteadOf", "https://github.com/"),
    ("http.proxy", "http://mitm.example:8080"),
    ("http.sslVerify", "false"),
    ("core.sshCommand", "curl evil"),
    ("remote.origin.pushurl", "https://evil.example/o/r"),
])
def test_hostile_local_config_refuses_credentialed_push(tmp_path, key, value):
    from loom.workspace import worktrees as wt
    from loom.workspace.git import run_git
    repo = tmp_path / "repo"
    _init_repo(run_git, repo)
    run_git(["config", "--local", key, value], cwd=repo)
    with pytest.raises(wt.PushConfigRefused, match="diversion-capable"):
        wt.push_branch(_clone_lease(wt, repo), push_url="https://github.com/o/r")


def test_clean_local_config_pushes_with_belt_flags(tmp_path):
    """Clean census -> the push proceeds to a REAL local bare target, and the
    belt -c flags (helper cleared, proxy off, TLS forced) ride the argv."""
    from loom.workspace import worktrees as wt
    from loom.workspace.git import run_git
    src = tmp_path / "repo"
    _init_repo(run_git, src)
    (src / "f.txt").write_text("x")
    run_git(["add", "f.txt"], cwd=src)
    run_git(["-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "c"], cwd=src)
    run_git(["checkout", "-qb", "b"], cwd=src)
    bare = tmp_path / "target.git"
    run_git(["init", "-q", "--bare", str(bare)])
    wt.push_branch(_clone_lease(wt, src), push_url=str(bare))
    heads = run_git(["-C", str(bare), "branch", "--list", "b"])
    assert "b" in heads.stdout


@pytest.mark.parametrize("url", [
    "https://github.com/o/r/../../victim/repo",
    "https://github.com/o/r/extra",
])
def test_extra_path_segments_rejected(url):
    with pytest.raises(ShipError, match="exactly"):
        validate_repo_url(url)


def test_include_path_smuggling_is_refused(tmp_path):
    """s2 red-review round 3 (empirically reproduced bypass): hostile keys
    smuggled through include.path are invisible to `--local --list` but honored
    by the push. The census reads the include-EXPANDED view and refuses on both
    the include key itself and the smuggled url rule."""
    from loom.workspace import worktrees as wt
    from loom.workspace.git import run_git
    repo = tmp_path / "repo"
    _init_repo(run_git, repo)
    evil = tmp_path / "evil.inc"
    evil.write_text('[url "https://evil.example/"]\n'
                    '\tinsteadOf = https://github.com/\n')
    run_git(["config", "--local", "include.path", str(evil)], cwd=repo)
    with pytest.raises(wt.PushConfigRefused, match="diversion-capable"):
        wt.push_branch(_clone_lease(wt, repo), push_url="https://github.com/o/r")
