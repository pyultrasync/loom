"""board-save-failure-typed-refusal — when the board refuses the save (a PlaneAPIError
reply) or cannot be reached (httpx.TransportError), `run` and `persist` exit 1 with one
typed board_save_refused event and one stderr line, and keep the approved-plan artifact
for `persist --plan`. Hermetic: in-tmpdir SQLite, the real PlaneClient over
httpx.MockTransport, GRAPH_CHECKPOINT_PATH pointed at tmp_path. SIMULATION nearest row:
scenario 5, E13/E14.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from loom.config import config, reset_config
from loom.core.events import EventLedger, event_board_save_refused
from loom.plan.__main__ import main
from loom.plan.contracts import ProgramPlan
from loom.plan.persist import approved_plan_path, read_approved_plan, write_approved_plan
from loom.storage import init_db, make_engine
from tests.test_plan_cli import _approved_json, _brief_file, _plan_json, _transport
from tests.test_plan_persist import _client

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_require_brief_checkout_off(monkeypatch):
    """REQUIRE_BRIEF_CHECKOUT defaults on (2026-11-16 rule); these briefs carry no target
    checkout, so the switch is pinned off per test to keep the checkout-less path."""
    from loom.config import reset_config
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "false")
    reset_config()


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/board_save.db")
    init_db(e)
    return e


@pytest.fixture
def state_env(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite")
    )
    reset_config()
    yield
    reset_config()


def _taken(_request):
    return httpx.Response(409, json={"name": "The project name is already taken"})


def _server_error(_request):
    return httpx.Response(500, json={"detail": "boom"})


def _unreachable(request):
    raise httpx.ConnectError("connection refused", request=request)


BOARDS = [
    pytest.param(_taken, "refused", 409, id="taken"),
    pytest.param(_server_error, "refused", 500, id="server_error"),
    pytest.param(_unreachable, "unreachable", None, id="unreachable"),
]


class _KeyErrorClient:
    """A PlaneClient stand-in whose first persist call raises a non-board error."""

    def create_project(self, *a, **k):
        raise KeyError("not-a-board-error")


def _refusals() -> list[dict]:
    led = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
    return [r for r in led.read() if r["kind"] == event_board_save_refused]


@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize(("handler", "refusal_class", "http_status"), BOARDS)
def test_run_board_failure_typed_refusal(
    engine, tmp_path, state_env, capsys, handler, refusal_class, http_status
):
    """`run` turns a board refusal into exit 1 + one typed board_save_refused event + one
    stderr line, and the approved-plan artifact stays on disk. SIMULATION scenario 5,
    E13/E14."""
    code = main(
        ["run", "--brief", str(_brief_file(tmp_path))],
        transport=_transport(_plan_json(), _approved_json()),
        plane_client=_client(handler),
        engine=engine,
    )
    assert code == 1
    hits = _refusals()
    assert len(hits) == 1
    detail = hits[0]["detail"]
    assert detail["refusal_class"] == refusal_class
    assert detail["http_status"] == http_status
    assert detail["command"] == "run"
    art = approved_plan_path("widget-program")
    assert detail["artifact"] == str(art)
    assert art.exists()
    assert read_approved_plan(art).brief.config_answers["program"] == "widget-program"
    err = capsys.readouterr().err
    assert "Traceback" not in err
    lines = [ln for ln in err.splitlines() if ln.startswith(f"board save {refusal_class}")]
    assert len(lines) == 1


@pytest.mark.parametrize(("handler", "refusal_class", "http_status"), BOARDS)
def test_persist_board_failure_typed_refusal(
    engine, tmp_path, state_env, capsys, handler, refusal_class, http_status
):
    """`persist --plan` gives the same typed refusal as `run`, and the artifact bytes are
    untouched so the retry stays possible. SIMULATION scenario 5, E13/E14."""
    art = write_approved_plan(ProgramPlan.model_validate_json(_plan_json()))
    before = art.read_bytes()
    code = main(["persist", "--plan", str(art)], plane_client=_client(handler), engine=engine)
    assert code == 1
    hits = _refusals()
    assert len(hits) == 1
    detail = hits[0]["detail"]
    assert detail["refusal_class"] == refusal_class
    assert detail["http_status"] == http_status
    assert detail["command"] == "persist"
    assert art.read_bytes() == before
    err = capsys.readouterr().err
    assert len([ln for ln in err.splitlines() if ln.startswith("board save ")]) == 1


@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize("command", ["run", "persist"])
def test_non_board_error_propagates(engine, tmp_path, state_env, command):
    """A non-board exception from the save propagates unchanged and no refusal event is
    written. SIMULATION scenario 5, E13/E14."""
    if command == "run":
        argv = ["run", "--brief", str(_brief_file(tmp_path))]
        kwargs = {"transport": _transport(_plan_json(), _approved_json())}
    else:
        art = write_approved_plan(ProgramPlan.model_validate_json(_plan_json()))
        argv = ["persist", "--plan", str(art)]
        kwargs = {}
    with pytest.raises(KeyError):
        main(argv, plane_client=_KeyErrorClient(), engine=engine, **kwargs)
    assert _refusals() == []


def test_event_kind_registered():
    """The refusal event kind has its stable string value. SIMULATION scenario 5,
    E13/E14."""
    assert event_board_save_refused == "board_save_refused"
