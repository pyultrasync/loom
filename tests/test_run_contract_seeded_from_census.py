"""run-contract-seeded-from-node-census -- with RUN_CONTRACT_SEED_FROM_CENSUS on, graph
_schedule unions the RunBrief declared_file_census WRITE-mode paths into every plan's
allowed_files and carries declared_boundaries verbatim, emitting one typed
run_contract_seeded_from_census per seeded plan. SIMULATION: E-RCSC-1 (default on /
switch off byte-identical / empty boundaries invisible), E-RCSC-2 (write-mode union,
read-only never granted), E-RCSC-3 (boundaries verbatim), E-RCSC-4 (no census -> identical),
E-RCSC-5 (one event per seeded plan; forbidden census path reported, not added)."""
import pytest

from loom.config import config, reset_config
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger, event_run_contract_seeded_from_census
from loom.core.graph import GraphDeps, _schedule

pytestmark = pytest.mark.unit


@pytest.fixture
def switch(monkeypatch):
    def _set(value):
        if value is None:
            monkeypatch.delenv("RUN_CONTRACT_SEED_FROM_CENSUS", raising=False)
        else:
            monkeypatch.setenv("RUN_CONTRACT_SEED_FROM_CENSUS", value)
        reset_config()
    yield _set
    reset_config()


def _deps(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    deps = GraphDeps(plane=None, engine=None, run_agent=lambda *a, **k: None,
                     ledger=ledger)
    return deps, ledger


def _plan(slug="p1", allowed=None, forbidden=None):
    return PlanContract(slug=slug, title="t", objective="o",
                        allowed_files=list(allowed or []),
                        forbidden_files=list(forbidden or [])).model_dump()


def _state(census, boundaries, plans):
    return {"run_id": "r1", "program_id": "P",
            "brief": {"program": "prog", "use_cases": [],
                      "declared_file_census": [{"path": p, "mode": m} for p, m in census],
                      "declared_boundaries": list(boundaries)},
            "plan_contracts": {p["slug"]: p for p in plans}}


def _events(ledger):
    return [e for e in ledger.read() if e["kind"] == event_run_contract_seeded_from_census]


def test_config_default_on_unset_and_blank(switch):
    """E-RCSC-1: unset and blank resolve to on; an explicit false/0/no/off turns it off."""
    switch(None)
    assert config().run_contract_seed_from_census is True
    switch("")
    assert config().run_contract_seed_from_census is True
    switch("true")
    assert config().run_contract_seed_from_census is True
    for off in ("false", "0", "no", "off", " OFF "):
        switch(off)
        assert config().run_contract_seed_from_census is False, off


def test_default_on_seeds_contract_from_census(tmp_path, switch):
    """E-RCSC-2: with the switch unset (default-on) _schedule seeds the census write path
    into allowed_files and emits one run_contract_seeded_from_census."""
    switch(None)
    deps, ledger = _deps(tmp_path)
    state = _state([("loom/b.py", "modify")], [], [_plan(allowed=["loom/a.py"])])
    out = _schedule(deps, state)
    assert out["plan_contracts"]["p1"]["allowed_files"] == ["loom/a.py", "loom/b.py"]
    assert [e["plan_slug"] for e in _events(ledger)] == ["p1"]


def test_switch_off_contract_identical(tmp_path, switch):
    """E-RCSC-1 regression lock: switch off -> plan_contracts byte-identical, no event."""
    switch("false")
    deps, ledger = _deps(tmp_path)
    plans = [_plan(allowed=["loom/a.py"])]
    state = _state([("loom/b.py", "modify")], ["x stays unchanged"], plans)
    out = _schedule(deps, state)
    assert out["plan_contracts"] == {"p1": _plan(allowed=["loom/a.py"])}
    assert _events(ledger) == []


def test_switch_on_unions_census_into_allowed(tmp_path, switch):
    """E-RCSC-2: write-mode census paths are unioned after the model-scoped files,
    normalized and deduped, never reordering or removing an existing entry."""
    switch("true")
    deps, _ledger = _deps(tmp_path)
    state = _state([("./loom/b.py", "create"), ("loom/b.py", "modify"),
                    ("loom/a.py", "modify")], [],
                   [_plan(allowed=["loom/a.py", "loom/extra.py"])])
    out = _schedule(deps, state)
    assert out["plan_contracts"]["p1"]["allowed_files"] == [
        "loom/a.py", "loom/extra.py", "loom/b.py"]


def test_switch_on_read_only_entry_not_granted(tmp_path, switch):
    """E-RCSC-2: a read-or-exists census entry is never a write grant."""
    switch("true")
    deps, _ledger = _deps(tmp_path)
    state = _state([("docs/x.md", "read-or-exists"), ("loom/b.py", "modify")], [],
                   [_plan(allowed=["loom/a.py"])])
    out = _schedule(deps, state)
    assert "docs/x.md" not in out["plan_contracts"]["p1"]["allowed_files"]


def test_switch_on_carries_boundaries_verbatim(tmp_path, switch):
    """E-RCSC-3: declared boundaries are carried verbatim and survive a round trip."""
    switch("true")
    deps, _ledger = _deps(tmp_path)
    state = _state([], ["loom/core/graph.py stays unchanged"],
                   [_plan(allowed=["loom/a.py"])])
    out = _schedule(deps, state)
    dump = out["plan_contracts"]["p1"]
    assert dump["declared_boundaries"] == ["loom/core/graph.py stays unchanged"]
    assert PlanContract.model_validate(dump).declared_boundaries == [
        "loom/core/graph.py stays unchanged"]


def test_switch_on_no_census_identical(tmp_path, switch):
    """E-RCSC-4: switch on with no census and no boundaries -> identical, no event."""
    switch("true")
    deps, ledger = _deps(tmp_path)
    out = _schedule(deps, _state([], [], [_plan(allowed=["loom/a.py"])]))
    assert out["plan_contracts"] == {"p1": _plan(allowed=["loom/a.py"])}
    assert _events(ledger) == []


def test_switch_on_emits_one_event_per_seeded_plan(tmp_path, switch):
    """E-RCSC-5: one typed event per seeded plan, carrying the added files and boundaries."""
    switch("true")
    deps, ledger = _deps(tmp_path)
    state = _state([("loom/b.py", "modify")], ["x stays unchanged"],
                   [_plan("p1", allowed=["loom/a.py"]),
                    _plan("p2", allowed=["loom/c.py"])])
    _schedule(deps, state)
    evs = _events(ledger)
    assert [e["plan_slug"] for e in evs] == ["p1", "p2"]
    for e in evs:
        assert e["run_id"] == "r1"
        assert e["detail"] == {"program_id": "P", "added_files": ["loom/b.py"],
                               "boundaries": ["x stays unchanged"],
                               "forbidden_conflicts": []}


def test_forbidden_census_path_reported_not_added(tmp_path, switch):
    """E-RCSC-5: a census path the plan forbids is reported, not added, and the
    seeded contract still validates (allowed and forbidden stay disjoint)."""
    switch("true")
    deps, ledger = _deps(tmp_path)
    state = _state([("loom/b.py", "modify")], [],
                   [_plan(allowed=["loom/a.py"], forbidden=["loom/b.py"])])
    out = _schedule(deps, state)
    dump = out["plan_contracts"]["p1"]
    assert "loom/b.py" not in dump["allowed_files"]
    evs = _events(ledger)
    assert len(evs) == 1
    assert evs[0]["detail"]["forbidden_conflicts"] == ["loom/b.py"]
    assert evs[0]["detail"]["added_files"] == []
    PlanContract.model_validate(dump)


def test_empty_boundaries_invisible_in_dump_and_schema():
    """E-RCSC-1: an unseeded contract's dump and the VP-facing schema omit the field."""
    plan = PlanContract(slug="p1", title="t", objective="o", allowed_files=["loom/a.py"])
    assert "declared_boundaries" not in plan.model_dump()
    assert "declared_boundaries" not in PlanContract.model_json_schema()["properties"]
