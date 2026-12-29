"""loom.mcp_server — read-only MCP server for local agent sessions, over stdio only.

Exactly two tools, each a thin wrapper over the dashboard's own readers (no SQL, no
aggregation here): program_status -> loom.ui.programs_router.read_program_view (the
/ui/programs/{id} page composition); recent_runs -> loom.ui.routes.read_run_rows (the /ui/
home page rows, newest first). No tool writes. Production opens the SQLite file mode=ro.
Launch: python -m loom.mcp_server
"""

from __future__ import annotations

import dataclasses
import sqlite3
from typing import Any

from mcp.server.mcpserver import MCPServer
from sqlmodel import Session as DBSession
from sqlmodel import create_engine

from loom.config import config
from loom.programs.read_model import list_programs
from loom.ui.programs_router import read_program_view
from loom.ui.routes import read_run_rows

SERVER_NAME = "loom"
TOOL_NAMES: frozenset[str] = frozenset({"program_status", "recent_runs"})
_SQLITE_PREFIX = "sqlite:///"


def _plain(value: Any) -> Any:
    """Dataclass rows/sentinels -> plain dicts for the tool reply (formatting only)."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _program_view_json(engine, program_id: str) -> dict:
    view = read_program_view(engine, program_id)
    return {"program_id": program_id, **{k: _plain(v) for k, v in view.items()}}


def build_server(engine) -> MCPServer:
    """The MCP server over ``engine``; registers exactly TOOL_NAMES, all read-only."""
    server = MCPServer(SERVER_NAME)

    @server.tool(name="program_status")
    def program_status(program_id: str = "") -> dict:
        """Program lifecycle label and task map (nodes) as /ui/programs/{id} shows them.
        Empty program_id: every program the /ui/programs list shows."""
        if program_id:
            return {"programs": [_program_view_json(engine, program_id)]}
        with DBSession(engine) as db:
            ids = [p.program_id for p in list_programs(db)]
        return {"programs": [_program_view_json(engine, pid) for pid in ids]}

    @server.tool(name="recent_runs")
    def recent_runs() -> dict:
        """Runs newest first with status (verdict) and need, as the /ui/ home page shows."""
        return {"runs": read_run_rows(engine)}

    return server


def open_readonly_engine(database_url: str):
    """Engine whose every connection is a SQLite mode=ro URI open (defense in depth).
    A non-SQLite DATABASE_URL is refused loudly, never opened writable."""
    if not database_url.startswith(_SQLITE_PREFIX):
        scheme = database_url.split(":", 1)[0]
        raise ValueError(f"loom.mcp_server reads SQLite only; DATABASE_URL scheme is {scheme!r}")
    path = database_url[len(_SQLITE_PREFIX):]
    return create_engine(
        "sqlite://",
        creator=lambda: sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False),
    )


def serve() -> None:
    build_server(open_readonly_engine(config().database_url)).run(transport="stdio")


if __name__ == "__main__":
    serve()
