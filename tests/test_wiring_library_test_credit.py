"""library-deliverable-test-use-credit — when the brief declares a library deliverable
and WIRING_LIBRARY_TEST_CREDIT is on, the wiring gate credits orphan new public symbols
a changed test file uses beyond importing them. SIMULATION: library-deliverable-test-use-credit."""
import subprocess

import pytest

from loom import switch_registry
from loom.config import config, reset_config
from loom.core import events
from loom.core.contracts import PlanContract, WiringConsumer
from loom.core.graph import WiringGateRefusal, _tracked_test_files, _wiring_refusal
from loom.wiring_census import symbols_used_by_tests

pytestmark = pytest.mark.unit

ENTRY = {"loom/server/app.py": "def main():\n    return 1\n"}
LIB = {"loom/lib.py": "class Widget:\n    pass\n"}
CALL_USE = ("from loom.lib import Widget\n\n\n"
            "def test_w():\n    assert isinstance(Widget(), Widget)\n")
CHANGED = ["loom/lib.py", "tests/test_lib.py"]


def _repo(tmp_path, files):
    """Write real files under tmp_path, return str(root)."""
    for rel, src in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    return str(tmp_path)


def _plan(consumers=()):
    return PlanContract(slug="p", title="p", objective="o",
                        allowed_files=["loom/lib.py"],
                        wiring_consumers=list(consumers))


@pytest.fixture
def switch(monkeypatch):
    monkeypatch.setenv("WIRING_LIBRARY_TEST_CREDIT", "true")
    reset_config()
    yield
    monkeypatch.delenv("WIRING_LIBRARY_TEST_CREDIT", raising=False)
    reset_config()


def _run(tmp_path, test_src, *, lib=LIB, decl=True):
    root = _repo(tmp_path, {**ENTRY, **lib, "tests/test_lib.py": test_src})
    got: list[tuple[str, str, str]] = []
    r = _wiring_refusal(CHANGED, root, _plan(), "p", library_deliverable=decl,
                        credit_emit=lambda m, s, t: got.append((m, s, t)))
    return r, got


def test_switch_defaults_on(monkeypatch):
    """SIMULATION: library-deliverable-test-use-credit — unset env == on; 'false' == off."""
    monkeypatch.delenv("WIRING_LIBRARY_TEST_CREDIT", raising=False)
    reset_config()
    assert config().wiring_library_test_credit is True
    monkeypatch.setenv("WIRING_LIBRARY_TEST_CREDIT", "false")
    reset_config()
    assert config().wiring_library_test_credit is False


def test_event_constant_registered():
    """SIMULATION: library-deliverable-test-use-credit — typed event is registered."""
    assert events.event_wiring_library_test_use_credited == "wiring_library_test_use_credited"
    assert (switch_registry.SWITCH_REGISTRY["WIRING_LIBRARY_TEST_CREDIT"].fire_event
            == events.event_wiring_library_test_use_credited)


def test_call_use_credits_and_emits_once(tmp_path, switch):
    """SIMULATION: library-deliverable-test-use-credit — a call use credits, one emit."""
    r, got = _run(tmp_path, CALL_USE)
    assert r is None
    assert got == [("loom/lib.py", "Widget", "tests/test_lib.py")]


def test_attribute_use_credits(tmp_path, switch):
    """SIMULATION: library-deliverable-test-use-credit — attribute load use credits."""
    r, got = _run(tmp_path, "import loom.lib\n\n\ndef test_w():\n    loom.lib.Widget()\n")
    assert r is None
    assert got == [("loom/lib.py", "Widget", "tests/test_lib.py")]


def test_import_only_still_refused(tmp_path, switch):
    """SIMULATION: library-deliverable-test-use-credit — a bare import never credits."""
    r, got = _run(tmp_path, "from loom.lib import Widget  # noqa: F401\n")
    assert isinstance(r, WiringGateRefusal)
    assert r.reason == "orphan_unexcused"
    assert r.orphans == ("loom/lib.py::Widget",)
    assert got == []


def test_no_mention_still_refused(tmp_path, switch):
    """SIMULATION: library-deliverable-test-use-credit — unmentioned symbol stays refused."""
    r, got = _run(tmp_path, "def test_x():\n    assert 1\n")
    assert isinstance(r, WiringGateRefusal)
    assert r.orphans == ("loom/lib.py::Widget",)
    assert got == []


def test_comment_and_string_mention_not_credited(tmp_path, switch):
    """SIMULATION: library-deliverable-test-use-credit — comments/strings never credit."""
    r, got = _run(tmp_path, 'import loom.lib  # noqa: F401\n\n# Widget\nx = "Widget"\n')
    assert isinstance(r, WiringGateRefusal)
    assert r.orphans == ("loom/lib.py::Widget",)
    assert got == []


def test_alias_only_not_credited(tmp_path, switch):
    """SIMULATION: library-deliverable-test-use-credit — an `as` alias use never credits."""
    r, got = _run(tmp_path, "from loom.lib import Widget as W\n\n\ndef test_w():\n    W()\n")
    assert isinstance(r, WiringGateRefusal)
    assert r.orphans == ("loom/lib.py::Widget",)
    assert got == []


def test_partial_credit_keeps_refusal_for_rest(tmp_path, switch):
    """SIMULATION: library-deliverable-test-use-credit — only used symbols are credited."""
    lib = {"loom/lib.py": "class Widget:\n    pass\n\n\nclass Gadget:\n    pass\n"}
    r, got = _run(tmp_path, CALL_USE, lib=lib)
    assert isinstance(r, WiringGateRefusal)
    assert r.orphans == ("loom/lib.py::Gadget",)
    assert got == [("loom/lib.py", "Widget", "tests/test_lib.py")]


def test_symbols_used_by_tests_pure(tmp_path):
    """SIMULATION: library-deliverable-test-use-credit — pure helper returns the credit map."""
    root = _repo(tmp_path, {**ENTRY, **LIB, "tests/test_lib.py": CALL_USE})
    assert symbols_used_by_tests(CHANGED, root, [("loom/lib.py", "Widget")]) == {
        ("loom/lib.py", "Widget"): "tests/test_lib.py"}


ORPHAN = {"loom/orphan.py": "class Orphan:\n    pass\n"}
SHAPES = {
    "orphan_unexcused": (ORPHAN, ["loom/orphan.py"], ()),
    "orphan_tagged": (ORPHAN, ["loom/orphan.py"],
                      (WiringConsumer(symbol="Orphan", inventory_tag="later"),)),
    "wired": ({"loom/server/app.py": "from loom.wired import Wired\n",
               "loom/wired.py": "class Wired:\n    pass\n"}, ["loom/wired.py"], ()),
    "entrypoint": ({}, ["loom/server/app.py"], ()),
    "unparseable": ({"loom/broken.py": "def (\n"}, ["loom/broken.py"], ()),
    "deleted": ({}, ["loom/gone.py"], ()),
    "library_call_use": ({**LIB, "tests/test_lib.py": CALL_USE}, CHANGED, ()),
}


def _shape(tmp_path, name, decl):
    files, changed, consumers = SHAPES[name]
    root = _repo(tmp_path, {**ENTRY, **files})
    got: list[tuple[str, str, str]] = []
    r = _wiring_refusal(changed, root, _plan(consumers), "p", library_deliverable=decl,
                        credit_emit=lambda m, s, t: got.append((m, s, t)))
    return r, got


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_switch_off_declaration_present_byte_identical(tmp_path, monkeypatch, name):
    """SIMULATION: library-deliverable-test-use-credit — switch off: declaration is inert."""
    monkeypatch.setenv("WIRING_LIBRARY_TEST_CREDIT", "false")
    reset_config()
    baseline, _ = _shape(tmp_path, name, False)
    r, got = _shape(tmp_path, name, True)
    assert r == baseline
    assert got == []


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_switch_on_declaration_absent_byte_identical(tmp_path, monkeypatch, name):
    """SIMULATION: library-deliverable-test-use-credit — no declaration: switch is inert."""
    monkeypatch.delenv("WIRING_LIBRARY_TEST_CREDIT", raising=False)
    reset_config()
    baseline, _ = _shape(tmp_path, name, False)
    monkeypatch.setenv("WIRING_LIBRARY_TEST_CREDIT", "true")
    reset_config()
    r, got = _shape(tmp_path, name, False)
    assert r == baseline
    assert got == []
    monkeypatch.delenv("WIRING_LIBRARY_TEST_CREDIT", raising=False)
    reset_config()


def _run_tracked(tmp_path, files, changed, tracked, decl=True):
    root = _repo(tmp_path, files)
    got: list[tuple[str, str, str]] = []
    skips: list[str] = []
    r = _wiring_refusal(changed, root, _plan(), "p", library_deliverable=decl,
                        credit_emit=lambda m, s, t: got.append((m, s, t)),
                        tracked_files=tracked,
                        tracked_skip_emit=lambda t, _e: skips.append(t))
    return r, got, skips


def test_tracked_unchanged_test_use_credits_once(tmp_path, switch):
    """SIMULATION: library-test-credit-tracked-tests — an unchanged tracked test's use
    credits, exactly one emit naming it."""
    files = {**ENTRY, **LIB, "tests/test_old.py": CALL_USE}
    r, got, skips = _run_tracked(tmp_path, files, ["loom/lib.py"], sorted(files))
    assert r is None
    assert got == [("loom/lib.py", "Widget", "tests/test_old.py")]
    assert skips == []


def test_tracked_import_only_still_refused(tmp_path, switch):
    """SIMULATION: library-test-credit-tracked-tests — a tracked bare import never credits."""
    files = {**ENTRY, **LIB,
             "tests/test_old.py": "from loom.lib import Widget  # noqa: F401\n"}
    r, got, _ = _run_tracked(tmp_path, files, ["loom/lib.py"], sorted(files))
    assert isinstance(r, WiringGateRefusal)
    assert r.reason == "orphan_unexcused"
    assert r.orphans == ("loom/lib.py::Widget",)
    assert got == []


def test_tracked_unparseable_neither_credits_nor_refuses(tmp_path, switch):
    """SIMULATION: library-test-credit-tracked-tests — an unparseable tracked test is
    skipped with one report; it neither credits nor turns into census_unanalyzable."""
    files = {**ENTRY, **LIB, "tests/test_broken.py": "def (\n"}
    r, got, skips = _run_tracked(tmp_path / "a", files, ["loom/lib.py"], sorted(files))
    assert isinstance(r, WiringGateRefusal)
    assert r.reason == "orphan_unexcused"
    assert got == []
    assert skips == ["tests/test_broken.py"]

    files = {**files, "tests/test_old.py": CALL_USE}
    r, got, skips = _run_tracked(tmp_path / "b", files, ["loom/lib.py"], sorted(files))
    assert r is None
    assert got == [("loom/lib.py", "Widget", "tests/test_old.py")]
    assert skips == ["tests/test_broken.py"]


def test_changed_and_tracked_dedup_changed_wins(tmp_path, switch):
    """SIMULATION: library-test-credit-tracked-tests — a changed test keeps the credit
    even when a tracked-only test sorts first; exactly one emit."""
    files = {**ENTRY, **LIB, "tests/test_lib.py": CALL_USE, "tests/test_a_old.py": CALL_USE}
    r, got, _ = _run_tracked(tmp_path, files, CHANGED, sorted(files))
    assert r is None
    assert got == [("loom/lib.py", "Widget", "tests/test_lib.py")]


def test_tracked_non_test_file_never_credits(tmp_path, switch):
    """SIMULATION: library-test-credit-tracked-tests — a tracked non-test file never credits."""
    files = {**ENTRY, **LIB, "loom/other.py": CALL_USE}
    r, got, _ = _run_tracked(tmp_path, files, ["loom/lib.py"], sorted(files))
    assert isinstance(r, WiringGateRefusal)
    assert r.orphans == ("loom/lib.py::Widget",)
    assert got == []


@pytest.mark.parametrize("name", sorted(SHAPES))
def test_switch_off_tracked_files_inert(tmp_path, monkeypatch, name):
    """SIMULATION: library-test-credit-tracked-tests — switch off: tracked_files is inert."""
    monkeypatch.setenv("WIRING_LIBRARY_TEST_CREDIT", "false")
    reset_config()
    baseline, _ = _shape(tmp_path, name, True)
    files, changed, consumers = SHAPES[name]
    root = _repo(tmp_path, {"tests/test_old.py": CALL_USE})
    tracked = sorted({*ENTRY, *files, "tests/test_old.py"})
    got: list[tuple[str, str, str]] = []
    skips: list[str] = []
    r = _wiring_refusal(changed, root, _plan(consumers), "p", library_deliverable=True,
                        credit_emit=lambda m, s, t: got.append((m, s, t)),
                        tracked_files=tracked,
                        tracked_skip_emit=lambda t, _e: skips.append(t))
    assert r == baseline
    assert got == []
    assert skips == []


def test_tracked_test_files_lists_worktree_index(tmp_path, monkeypatch):
    """SIMULATION: library-test-credit-tracked-tests — the listing reads the worktree
    index (*.py only); a non-repo directory returns None."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    _repo(repo, {"loom/lib.py": "x = 1\n", "tests/test_old.py": "y = 2\n",
                 "README.md": "r\n"})
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    assert sorted(_tracked_test_files(str(repo))) == ["loom/lib.py", "tests/test_old.py"]

    nope = tmp_path / "nope"
    nope.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert _tracked_test_files(str(nope)) is None


def test_tracked_skip_event_constant():
    """SIMULATION: library-test-credit-tracked-tests — the skip event constant is typed."""
    assert (events.event_wiring_library_test_tracked_skipped
            == "wiring_library_test_tracked_skipped")
