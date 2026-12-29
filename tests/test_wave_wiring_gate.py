"""wave-gate-orphan-refuse-ship — wiring gate refuses ship on unexcused orphan
symbols. SIMULATION: wave-gate-orphan-refuse-ship."""
from pathlib import Path

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.core.contracts import PlanContract, WiringConsumer
from loom.core.graph import (
    GraphDeps,
    WiringGateRefusal,
    _diff_base_sources,
    _diff_changed_files,
    _diff_text,
    _wave_ship,
    _wiring_refusal,
)
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.git import run_git
from tests.conftest import IDENT

pytestmark = pytest.mark.unit


def _repo(tmp_path, files):
    """Write real files under tmp_path, return str(root)."""
    for rel, src in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    return str(tmp_path)


def _plan(consumers=()):
    return PlanContract(
        slug="p", title="p", objective="o",
        allowed_files=["loom/orphan.py"],
        wiring_consumers=list(consumers),
    )


# A module that lives under DEFAULT_ENTRYPOINTS so census counts it as wired.
ENTRY = {"loom/server/app.py": "def main():\n    return 1\n"}


# ── pure-helper tests ─────────────────────────────────────────────────


def test_orphan_unexcused_refuses(tmp_path):
    """An orphan public symbol with no inventory_tag must be refused."""
    root = _repo(tmp_path, {**ENTRY, "loom/orphan.py": "class Orphan:\n    pass\n"})
    r = _wiring_refusal(["loom/orphan.py"], root, _plan(), "p")
    assert isinstance(r, WiringGateRefusal)
    assert r.reason == "orphan_unexcused"
    assert any("Orphan" in o for o in r.orphans)


def test_orphan_with_inventory_tag_passes(tmp_path):
    """A WiringConsumer with inventory_tag set excuses the orphan."""
    root = _repo(tmp_path, {**ENTRY, "loom/orphan.py": "class Orphan:\n    pass\n"})
    plan = _plan([WiringConsumer(symbol="Orphan", inventory_tag="future-plan")])
    assert _wiring_refusal(["loom/orphan.py"], root, plan, "p") is None


def test_wired_symbol_passes(tmp_path):
    """A symbol imported by an entrypoint is wired — no refusal."""
    root = _repo(tmp_path, {
        "loom/server/app.py": "from loom.wired import Wired\n",
        "loom/wired.py": "class Wired:\n    pass\n",
    })
    assert _wiring_refusal(["loom/wired.py"], root, _plan(), "p") is None


def test_no_new_symbols_passes(tmp_path):
    """Editing an entrypoint file that already carries only wired symbols: no orphan."""
    root = _repo(tmp_path, ENTRY)
    assert _wiring_refusal(["loom/server/app.py"], root, _plan(), "p") is None


def test_import_site_only_does_not_excuse(tmp_path):
    """import_site without inventory_tag does NOT excuse an orphan."""
    root = _repo(tmp_path, {**ENTRY, "loom/orphan.py": "class Orphan:\n    pass\n"})
    plan = _plan([WiringConsumer(symbol="Orphan", import_site="loom/server/app.py")])
    r = _wiring_refusal(["loom/orphan.py"], root, plan, "p")
    assert r is not None and r.reason == "orphan_unexcused"


def test_unparseable_file_fails_loud(tmp_path):
    """A syntax-broken diff file is a census_unanalyzable refusal, never a pass."""
    root = _repo(tmp_path, {**ENTRY, "loom/broken.py": "def (:\n"})
    r = _wiring_refusal(["loom/broken.py"], root, _plan(), "p")
    assert r is not None and r.reason == "census_unanalyzable"


def test_deleted_file_fails_loud(tmp_path):
    """A deleted/absent diff file is a census_unanalyzable refusal."""
    root = _repo(tmp_path, ENTRY)  # loom/gone.py deliberately absent
    r = _wiring_refusal(["loom/gone.py"], root, _plan(), "p")
    assert r is not None and r.reason == "census_unanalyzable"


def test_program_downstream_consumer_spares_orphan(tmp_path):
    """program-dag-aware-wiring-spare: a foundation symbol whose inventory_tag
    names a DECLARED downstream program issue is spared. SIMULATION:
    wave-gate-orphan-refuse-ship."""
    root = _repo(tmp_path, {**ENTRY, "loom/orphan.py": "class Orphan:\n    pass\n"})
    plan = _plan([WiringConsumer(symbol="Orphan", inventory_tag="downstream-issue")])
    assert _wiring_refusal(
        ["loom/orphan.py"], root, plan, "p",
        program_downstream=frozenset({"downstream-issue"})) is None


def test_program_downstream_absent_consumer_still_refuses(tmp_path):
    """#421 dead-code guard preserved: in a program run, a symbol whose tag names
    NO issue in the program DAG is still refused. SIMULATION:
    wave-gate-orphan-refuse-ship."""
    root = _repo(tmp_path, {**ENTRY, "loom/orphan.py": "class Orphan:\n    pass\n"})
    plan = _plan([WiringConsumer(symbol="Orphan", inventory_tag="not-in-program")])
    r = _wiring_refusal(
        ["loom/orphan.py"], root, plan, "p",
        program_downstream=frozenset({"other-real-issue"}))
    assert r is not None and r.reason == "orphan_unexcused"


def _git_repo(tmp_path, files):
    root = tmp_path / "repo"
    _repo(root, files)
    run_git(["init", "--initial-branch=main", str(root)])
    run_git(["-C", str(root), "add", "-A"])
    run_git(["-C", str(root), *IDENT, "commit", "-m", "base"])
    return root


def _commit(root, files):
    _repo(root, files)
    run_git(["-C", str(root), "add", "-A"])
    run_git(["-C", str(root), *IDENT, "commit", "-m", "head"])
    return run_git(["-C", str(root), "rev-parse", "HEAD"]).stdout.strip()


def test_real_diff_preexisting_and_registered_symbols_pass(tmp_path):
    """run 75cd5e59 end-to-end over a REAL git diff: example_pkg/cli.py gained one import
    and one ``cli.add_command(contract)`` line; commands/contract.py is new. The gate
    must not name the pre-existing ``cli``/``daily_summary_cmd`` and must count the
    registration call as wiring — no refusal, no inventory_tag needed."""
    root = _git_repo(tmp_path, {
        "example_pkg/__init__.py": "",
        "example_pkg/commands/__init__.py": "",
        "example_pkg/cli.py": "def cli():\n    pass\n\n\ndef daily_summary_cmd():\n    return 1\n",
    })
    base = run_git(["-C", str(root), "rev-parse", "HEAD"]).stdout.strip()
    head = _commit(root, {
        "example_pkg/cli.py": (
            "from example_pkg.commands.contract import contract\n\n\n"
            "def cli():\n    pass\n\n\ndef daily_summary_cmd():\n    return 1\n\n\n"
            "cli.add_command(contract)\n"),
        "example_pkg/commands/contract.py": "def contract():\n    return 2\n",
    })
    changed = _diff_changed_files(str(root), base, head)
    assert changed == ["example_pkg/cli.py", "example_pkg/commands/contract.py"]
    sources = _diff_base_sources(str(root), base, changed)
    assert sources["example_pkg/commands/contract.py"] is None
    assert "daily_summary_cmd" in sources["example_pkg/cli.py"]
    assert _wiring_refusal(changed, str(root), _plan(), "p",
                           base_sources=sources,
                           diff_text=_diff_text(str(root), base, head)) is None


def test_real_diff_unreferenced_new_symbol_still_refused(tmp_path):
    """The #421 dead-code guard survives the narrowing: a NEW symbol nobody
    references on a production line is still an unexcused orphan, and the refusal
    names ONLY it — never the file's pre-existing symbols."""
    root = _git_repo(tmp_path, {"pkg/mod.py": "def old():\n    return 1\n"})
    base = run_git(["-C", str(root), "rev-parse", "HEAD"]).stdout.strip()
    head = _commit(root, {
        "pkg/mod.py": "def old():\n    return 1\n\n\ndef fresh():\n    return 2\n",
        "tests/test_mod.py": "from pkg.mod import fresh\n",
    })
    changed = _diff_changed_files(str(root), base, head)
    r = _wiring_refusal(changed, str(root), _plan(), "p",
                        base_sources=_diff_base_sources(str(root), base, changed),
                        diff_text=_diff_text(str(root), base, head))
    assert r is not None and r.reason == "orphan_unexcused"
    assert r.orphans == ("pkg/mod.py::fresh",)


def test_missing_shas_fall_back_to_whole_file_census(tmp_path):
    """No base/head sha (or a non-git workspace): the helpers return None and the
    gate keeps its legacy whole-file behavior — never a crash, never a silent pass."""
    assert _diff_base_sources(str(tmp_path), "", ["x.py"]) is None
    assert _diff_text(str(tmp_path), "", "head") is None
    assert _diff_base_sources(str(tmp_path), "base", ["x.py"]) == {"x.py": None}
    assert _diff_text(str(tmp_path), "base", "head") is None


# ── wave_ship integration tests ───────────────────────────────────────


def _seed_run(engine):
    with Session(engine) as session:
        session.add(
            Run(run_id="r1", user_id="u1", need="build",
                repo_url="/local", status=RunStatus.running)
        )
        session.commit()


def _base_state(wt_path: str) -> dict:
    return {
        "waves": [["p1"]],
        "wave_index": 0,
        "failed_plans": [],
        "shipped": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {
            "p1": PlanContract(
                slug="p1", title="t", objective="o",
                allowed_files=["loom/orphan.py"],
            ).model_dump()
        },
        "worktree_paths": {
            "p1": {
                "path": wt_path,
                "branch": "impl/p1",
                "mode": "worktree",
                "lease_id": "L1",
            }
        },
        "base_shas": {"p1": "base"},
        "commit_shas": {"p1": "head"},
        "run_id": "r1",
        "user_id": "u1",
        "repo_url": "/local",
    }


def test_wiring_refusal_blocks_ship(tmp_path, monkeypatch):
    """A plan with orphan symbols and no wiring_consumers is refused:
    Approved->Blocked, no push, plan in failed_plans."""
    # workspace has an orphan symbol
    wt_path = str(tmp_path / "wt")
    _repo(Path(wt_path), {**ENTRY, "loom/orphan.py": "class Orphan:\n    pass\n"})

    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)

    push_calls = []
    transitions = []
    comments = []

    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(
        G, "_pl_transition",
        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)),
    )
    monkeypatch.setattr(
        G, "_diff_changed_files",
        lambda path, base, head: ["loom/orphan.py"],
    )

    class _Plane:
        def create_comment(self, pid, iid, html):
            comments.append((pid, iid, html))

    deps = GraphDeps(
        plane=_Plane(),
        engine=engine,
        run_agent=lambda *a, **k: None,
        push=lambda lease, url, token, **kw: push_calls.append((lease, url)),
        run_gate2=lambda workspace, contract: (0, ""),
        ship_token=lambda u: "",
        integrate_local=lambda *a: None,
        sleep=lambda s: None,
        monotonic=lambda: 0.0,
        now=lambda: 0.0,
    )

    result = _wave_ship(deps, _base_state(wt_path))

    assert len(push_calls) == 0
    assert result["failed_plans"] == ["p1"]
    assert result["shipped"] == []
    assert ("I", "Approved", "Blocked") in transitions
    assert any("wiring gate" in html for _, _, html in comments)


def test_wired_or_tagged_plan_ships(tmp_path, monkeypatch):
    """A plan whose orphan symbol has an inventory_tag passes the wiring gate
    and ships: gate2 passes, push called, Approved->Shipped."""
    wt_path = str(tmp_path / "wt")
    _repo(Path(wt_path), {**ENTRY, "loom/orphan.py": "class Orphan:\n    pass\n"})

    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)

    push_calls = []
    transitions = []

    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(
        G, "_pl_transition",
        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)),
    )
    monkeypatch.setattr(
        G, "_diff_changed_files",
        lambda path, base, head: ["loom/orphan.py"],
    )

    class _Plane:
        def create_comment(self, pid, iid, html):
            pass

    state = _base_state(wt_path)
    state["plan_contracts"]["p1"] = PlanContract(
        slug="p1", title="t", objective="o",
        allowed_files=["loom/orphan.py"],
        wiring_consumers=[WiringConsumer(symbol="Orphan", inventory_tag="future")],
    ).model_dump()

    deps = GraphDeps(
        plane=_Plane(),
        engine=engine,
        run_agent=lambda *a, **k: None,
        push=lambda lease, url, token, **kw: push_calls.append((lease, url)),
        run_gate2=lambda workspace, contract: (0, ""),
        ship_token=lambda u: "",
        integrate_local=lambda *a: None,
        sleep=lambda s: None,
        monotonic=lambda: 0.0,
        now=lambda: 0.0,
    )

    result = _wave_ship(deps, state)

    assert len(push_calls) == 1
    assert result["shipped"] == ["p1"]
    assert result["failed_plans"] == []
    assert ("I", "Approved", "Shipped") in transitions


def test_derive_wiring_consumers_from_dag_edges():
    """derive-wiring-consumers-from-dag-edges: a foundation plan gains one
    WiringConsumer per (new module × real downstream slug); no-downstream plans gain
    none. SIMULATION: wave-gate-orphan-refuse-ship."""
    from loom.core.graph import _derive_wiring_consumers
    found = PlanContract(slug="found", title="t", objective="o",
                         allowed_files=["loom/shared.py"])
    dep1 = PlanContract(slug="dep1", title="t", objective="o",
                        allowed_files=["loom/a.py"], depends_on=["found"])
    dep2 = PlanContract(slug="dep2", title="t", objective="o",
                        allowed_files=["loom/b.py"], depends_on=["found"])
    derived = _derive_wiring_consumers([found, dep1, dep2])
    assert {(c.symbol, c.inventory_tag) for c in derived["found"]} == {
        ("loom/shared.py", "dep1"), ("loom/shared.py", "dep2")}
    assert "dep1" not in derived and "dep2" not in derived


def test_foundation_first_dag_clears_wiring_gate(tmp_path):
    """The DAG-derived consumer spares the foundation module's orphan so a
    foundation-first program clears the wiring gate; without it the same orphan is
    refused. SIMULATION: wave-gate-orphan-refuse-ship."""
    from loom.core.graph import _derive_wiring_consumers
    root = _repo(tmp_path, {**ENTRY, "loom/shared.py": "class Shared:\n    pass\n"})
    found = PlanContract(slug="found", title="t", objective="o",
                         allowed_files=["loom/shared.py"])
    dep1 = PlanContract(slug="dep1", title="t", objective="o",
                        allowed_files=["loom/a.py"], depends_on=["found"])
    found.wiring_consumers = _derive_wiring_consumers([found, dep1])["found"]
    assert _wiring_refusal(["loom/shared.py"], root, found, "found",
                           program_downstream=frozenset({"dep1"})) is None
    bare = PlanContract(slug="found", title="t", objective="o",
                        allowed_files=["loom/shared.py"])
    r = _wiring_refusal(["loom/shared.py"], root, bare, "found",
                        program_downstream=frozenset({"dep1"}))
    assert r is not None and r.reason == "orphan_unexcused"


def test_schedule_derives_consumers_and_emits_event(tmp_path):
    """_schedule feeds the gate DAG-derived consumers and emits the typed event in a
    program run; a non-program run is untouched. SIMULATION:
    wave-gate-orphan-refuse-ship."""
    from loom.core.events import EventLedger, event_wiring_consumers_derived_from_dag
    from loom.core.graph import GraphDeps, _schedule
    found = PlanContract(slug="found", title="t", objective="o",
                         allowed_files=["loom/shared.py"])
    dep1 = PlanContract(slug="dep1", title="t", objective="o",
                        allowed_files=["loom/a.py"], depends_on=["found"])
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    deps = GraphDeps(plane=None, engine=None, run_agent=lambda *a, **k: None,
                     ledger=ledger)
    base = {"run_id": "r1", "plan_contracts": {
        "found": found.model_dump(), "dep1": dep1.model_dump()}}
    out = _schedule(deps, {**base, "program_id": "P"})
    got = PlanContract.model_validate(out["plan_contracts"]["found"])
    assert ("loom/shared.py", "dep1") in {
        (c.symbol, c.inventory_tag) for c in got.wiring_consumers}
    assert event_wiring_consumers_derived_from_dag in [e["kind"] for e in ledger.read()]
    out2 = _schedule(deps, base)
    assert PlanContract.model_validate(
        out2["plan_contracts"]["found"]).wiring_consumers == []
