"""Hermetic test: graph_main's first act is a one-line self-identification.

SIMULATION S1-10 / GRAPH-SPEC §1 — the graph subprocess emits, as its first
stdout line, the resolved durable-ledger path, cwd, interpreter, and loom
install, so a captured run log answers WHERE the child resolves in one read.
"""

from __future__ import annotations

import os
import sys

import pytest

import loom
from loom.core import graph_main

pytestmark = pytest.mark.unit


def test_self_id_is_the_first_stdout_line(capsys):
    # main() prints the self-id before argparse; empty argv makes the required
    # --run/--resume group error out (SystemExit) right after, so stdout holds
    # exactly the one self-id line.
    with pytest.raises(SystemExit):
        graph_main.main([])
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    first = lines[0]
    assert str(graph_main._durable_state_dir() / "events.jsonl") in first
    assert os.getcwd() in first
    assert sys.executable in first
    assert loom.__file__ in first
