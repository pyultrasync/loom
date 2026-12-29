"""B7 red-review: the watchdog survives a broken loom.liveness import chain.

SIMULATION R1 (watchdog tick resilience): a commit that breaks loom.liveness's
import chain must NOT brick the watchdog tick. The `decide` command substitution
is guarded (|| verdict=unknown) so a non-zero exit under `set -eu` degrades to an
explicit 'unknown' verdict - loud log, no kickstart - and the self-deploy
fix-forward step still runs in the same tick. The one seam is the `uv`/`launchctl`
binaries on PATH: a stub `uv` fails `decide` and records `self-deploy`; a stub
`launchctl` records any kickstart. Hermetic - real files in a tmp ROOT, no network.
"""
import os
import pathlib
import subprocess

import pytest

pytestmark = pytest.mark.unit

WATCHDOG = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "loom-watchdog.sh"


def _make_tree(tmp_path, uv_body):
    """Copy the real watchdog into tmp/scripts (so ROOT=tmp, no real loom.db/logs)
    and lay down stub `uv`/`launchctl` on a bin dir. Returns (script, bin, markers)."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "loom-watchdog.sh"
    script.write_text(WATCHDOG.read_text())

    bindir = tmp_path / "bin"
    bindir.mkdir()
    kickstart_marker = tmp_path / "kickstart.called"
    selfdeploy_marker = tmp_path / "selfdeploy.called"

    uv = bindir / "uv"
    uv.write_text(uv_body)
    uv.chmod(0o755)

    launchctl = bindir / "launchctl"
    launchctl.write_text('#!/bin/bash\ntouch "$KICKSTART_MARKER"\n')
    launchctl.chmod(0o755)

    return script, bindir, kickstart_marker, selfdeploy_marker


def _run(script, bindir, kickstart_marker, selfdeploy_marker):
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["KICKSTART_MARKER"] = str(kickstart_marker)
    env["SELFDEPLOY_MARKER"] = str(selfdeploy_marker)
    return subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, env=env, timeout=30, check=False)


# The stub now also handles the `deploy-lock` wrap the watchdog puts around its
# check+kickstart section: when `deploy-lock` appears in the args, exec everything
# after the first `--` (no real fcntl lock is taken in this stub — the lock itself
# is unit-tested hermetically in test_deploy_flock.py). Otherwise it behaves as
# before, answering `decide`/`self-deploy`.
_DEPLOY_LOCK_PREAMBLE = (
    "for a in \"$@\"; do\n"
    "  if [ \"$a\" = deploy-lock ]; then\n"
    "    while [ \"$#\" -gt 0 ] && [ \"$1\" != -- ]; do shift; done\n"
    "    shift || true\n"
    "    exec \"$@\"\n"
    "  fi\n"
    "done\n"
)

UV_DECIDE_FAILS = (
    "#!/bin/bash\n"
    + _DEPLOY_LOCK_PREAMBLE +
    "for a in \"$@\"; do\n"
    "  case \"$a\" in\n"
    "    decide) echo 'ModuleNotFoundError: loom.liveness' >&2; exit 1;;\n"
    "    self-deploy) touch \"$SELFDEPLOY_MARKER\"; echo up-to-date; exit 0;;\n"
    "  esac\n"
    "done\n"
    "exit 0\n"
)

UV_DECIDE_GARBAGE = (
    "#!/bin/bash\n"
    + _DEPLOY_LOCK_PREAMBLE +
    "for a in \"$@\"; do\n"
    "  case \"$a\" in\n"
    "    decide) echo banana; exit 0;;\n"
    "    self-deploy) touch \"$SELFDEPLOY_MARKER\"; echo up-to-date; exit 0;;\n"
    "  esac\n"
    "done\n"
    "exit 0\n"
)


def test_broken_decide_degrades_to_unknown_and_reaches_self_deploy(tmp_path):
    """R1: `decide` exits non-zero (broken import chain). The guard sets
    verdict=unknown: no kickstart, a loud 'unknown' log, and the self-deploy step
    is provably reached in the same tick (script exits 0, does not abort)."""
    script, bindir, ks, sd = _make_tree(tmp_path, UV_DECIDE_FAILS)
    r = _run(script, bindir, ks, sd)
    assert r.returncode == 0, r.stderr
    assert not ks.exists(), "must NOT kickstart on unknown"
    assert sd.exists(), "self-deploy step must still be reached in the same tick"
    assert "unknown" in r.stdout


def test_unrecognized_verdict_is_not_treated_as_fresh(tmp_path):
    """R1: an unrecognized verdict string ('banana') is fail-loud, not fail-fresh -
    no kickstart, self-deploy still reached, script survives."""
    script, bindir, ks, sd = _make_tree(tmp_path, UV_DECIDE_GARBAGE)
    r = _run(script, bindir, ks, sd)
    assert r.returncode == 0, r.stderr
    assert not ks.exists()
    assert sd.exists()


def test_watchdog_bash_syntax_is_clean():
    """R1 criterion: `bash -n scripts/loom-watchdog.sh` parses clean."""
    r = subprocess.run(["bash", "-n", str(WATCHDOG)], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
