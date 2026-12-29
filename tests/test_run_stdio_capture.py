"""Run subprocesses must not be able to die silently: the spawn redirects
stdout+stderr to a durable per-run log (2026-08-15: a week of ghost runs whose
crash output — including graph_main's self-identification line — went to a
discarded pipe and defeated four diagnosis cycles)."""

from __future__ import annotations

import sys

import pytest

from loom.runner import runner as runner_mod

pytestmark = pytest.mark.unit


def test_spawn_writes_child_output_to_run_log(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_mod, "RUN_LOGS_DIR", tmp_path / "run_logs")
    proc = runner_mod._spawn_group_leader(
        [sys.executable, "-c", "print('hello-run'); import sys; print('boom', file=sys.stderr)"],
        "r-test",
    )
    proc.wait(timeout=30)
    log = (tmp_path / "run_logs" / "r-test.log").read_bytes()
    assert b"hello-run" in log
    assert b"boom" in log


def test_crashing_child_traceback_lands_in_log(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_mod, "RUN_LOGS_DIR", tmp_path / "run_logs")
    proc = runner_mod._spawn_group_leader(
        [sys.executable, "-c", "raise RuntimeError('startup-death')"], "r-crash",
    )
    proc.wait(timeout=30)
    assert proc.returncode != 0
    assert b"startup-death" in (tmp_path / "run_logs" / "r-crash.log").read_bytes()
