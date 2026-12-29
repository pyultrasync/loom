"""loom.mcp_server — read-only stdio MCP server (two read tools).

SIMULATION.md matrix: scenario 5 (wave/DAG composition) — operator read view over the
programs surface, as an MCP read twin of /ui/ and /ui/programs/{id}. In-tmpdir SQLite,
in-memory MCP client/server session pair, no subprocess, no network.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

import anyio
import pytest
from mcp import Client
from sqlalchemy.exc import OperationalError
from sqlmodel import Session as DBSession

import loom.mcp_server as M
from loom.plan.edges import upsert_program_node
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.ui.programs_router import read_program_view
from loom.ui.routes import read_run_rows

pytestmark = pytest.mark.unit

_FORBIDDEN_NAMES = frozenset({
    "sse", "sse_app", "streamable_http", "streamable_http_app", "http", "https",
    "websocket", "websockets", "socket", "host", "port", "uvicorn", "httpx",
})
_FORBIDDEN_TEXT = ("http", "websocket", "socket", "localhost", "127.0.0.1", "0.0.0.0")


def _seed(tmp_path):
    db = tmp_path / "loom.db"
    engine = make_engine(f"sqlite:///{db}")
    init_db(engine)
    with DBSession(engine) as s:
        s.add(Run(run_id="r-old", user_id="u1", need="first", status=RunStatus.done,
                  program_id="prog-a", plane_issue_id="iss-1", created_ts=1.0, updated_ts=1.0))
        s.add(Run(run_id="r-new", user_id="u1", need="second", status=RunStatus.failed,
                  program_id="prog-a", plane_issue_id="iss-2", created_ts=2.0, updated_ts=2.0))
        s.add(Run(run_id="r-solo", user_id="u1", need="solo",
                  status=RunStatus.awaiting_approval, created_ts=3.0, updated_ts=3.0))
        upsert_program_node(s, program_id="prog-a", issue_id="iss-1", need="first",
                            status="done", pr_url="", now=lambda: 1.0)
        upsert_program_node(s, program_id="prog-a", issue_id="iss-2", need="second",
                            status="failed", pr_url="", now=lambda: 2.0)
        s.commit()
    return db, engine


def _session(engine, calls):
    """Run ``calls`` [(tool, args)] through the in-memory MCP session pair."""
    async def go():
        server = M.build_server(engine)
        async with Client(server) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            replies = []
            for name, args in calls:
                res = await client.call_tool(name, args)
                assert res.is_error is False
                replies.append(json.loads(res.content[0].text))
            return names, replies
    return anyio.run(go)


def test_tools_match_page_read_functions(tmp_path):
    """SIMULATION scenario 5: MCP figures equal the page readers' figures on the same DB."""
    _db, engine = _seed(tmp_path)
    _names, (prog, prog_all, runs) = _session(engine, [
        ("program_status", {"program_id": "prog-a"}),
        ("program_status", {}),
        ("recent_runs", {}),
    ])
    view = read_program_view(engine, "prog-a")
    got = prog["programs"][0]
    assert got["program_id"] == "prog-a"
    assert got["status_label"] == view["status_label"]
    assert got["program"]["status"] == view["program"].status
    assert [(n["issue_id"], n["status"]) for n in got["nodes"]] == [
        (n.issue_id, n.status) for n in view["nodes"]]
    assert len(got["nodes"]) == len(view["nodes"]) == 2
    assert [p["program_id"] for p in prog_all["programs"]] == ["prog-a"]
    assert prog_all["programs"][0] == got
    assert runs["runs"] == read_run_rows(engine)
    assert [(r["run_id"], r["status"]) for r in runs["runs"]] == [
        ("r-solo", "awaiting_approval"), ("r-new", "failed"), ("r-old", "done")]


def test_every_tool_writes_nothing_and_tool_set_is_locked(tmp_path):
    """SIMULATION scenario 5: read-only arc — writable engine, so the check is independent
    of mode=ro; adding a tool fails this test until reviewed."""
    db, engine = _seed(tmp_path)
    observer = sqlite3.connect(db)

    def snapshot():
        tables = [r[0] for r in observer.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        counts = {t: observer.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                  for t in tables}
        version = observer.execute("PRAGMA data_version").fetchone()[0]
        return counts, version, list(observer.iterdump())

    before = snapshot()
    names, _ = _session(engine, [
        ("program_status", {}),
        ("program_status", {"program_id": "prog-a"}),
        ("program_status", {"program_id": "absent"}),
        ("recent_runs", {}),
    ])
    after = snapshot()
    observer.close()
    assert after == before
    assert names == M.TOOL_NAMES == frozenset({"program_status", "recent_runs"})


def test_readonly_engine_reads_and_refuses_writes(tmp_path):
    """SIMULATION scenario 5: production engine opens SQLite mode=ro; non-SQLite refused."""
    db, _engine = _seed(tmp_path)
    ro = M.open_readonly_engine(f"sqlite:///{db}")
    assert [r["run_id"] for r in read_run_rows(ro)] == ["r-solo", "r-new", "r-old"]
    with pytest.raises(OperationalError), ro.connect() as conn:
        conn.exec_driver_sql("DELETE FROM runs")
    with pytest.raises(ValueError):
        M.open_readonly_engine("postgresql://u@db/loom")


def test_module_names_no_network_transport():
    """SIMULATION scenario 5: stdio is the only transport; no listener in the module."""
    tree = ast.parse(Path(M.__file__).read_text(encoding="utf-8"))
    idents: set[str] = set()
    texts: list[str] = []
    transports: list[object] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            idents.add(node.id.lower())
        elif isinstance(node, ast.Attribute):
            idents.add(node.attr.lower())
        elif isinstance(node, ast.alias):
            idents.update(part.lower() for part in node.name.split("."))
        elif isinstance(node, ast.keyword) and node.arg:
            idents.add(node.arg.lower())
            if node.arg == "transport":
                transports.append(getattr(node.value, "value", None))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            texts.append(node.value.lower())
    assert idents.isdisjoint(_FORBIDDEN_NAMES)
    assert not [t for t in texts for bad in _FORBIDDEN_TEXT if bad in t]
    assert transports == ["stdio"]
