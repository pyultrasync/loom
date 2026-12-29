"""CI contract gates for loom.programs.read_model.

Gates:
  (1) test_allowlist_is_frozenset — READ_MODEL_ALLOWLIST type and value.
  (2) test_read_model_symbols / test_no_write_paths — symbol existence and write-path absence.
  (3) test_no_new_fields_on_result_types — field sets locked to baseline frozensets.
"""

import dataclasses
import pathlib

import pytest

from loom.programs.constants import READ_MODEL_ALLOWLIST
from loom.programs.read_model import (
    BatteryResultRow,
    ProgramNodeRow,
    ProgramRow,
    ProofArtifact,
    collect_ghost_reruns,
    get_plane_issue,
    get_program_nodes,
    list_programs,
    read_battery_results,
    read_proof_artifacts,
)

pytestmark = pytest.mark.unit

_READ_MODEL_SRC = (
    pathlib.Path(__file__).parent.parent / "loom" / "programs" / "read_model.py"
).read_text(encoding="utf-8")

_EXPECTED_ALLOWLIST = frozenset(
    {
        "list_programs",
        "get_program_nodes",
        "get_plane_issue",
        "read_battery_results",
        "read_proof_artifacts",
        "collect_ghost_reruns",
    }
)

_FIELD_BASELINES: dict[type, frozenset[str]] = {
    ProgramRow: frozenset({"program_id", "user_id", "need", "status", "created_ts", "updated_ts"}),
    ProgramNodeRow: frozenset({"program_id", "issue_id", "need", "status", "pr_url", "updated_ts"}),
    BatteryResultRow: frozenset({"program_id", "scenario_id", "theme", "status"}),
    ProofArtifact: frozenset({"program_id", "filename", "content"}),
}


def test_allowlist_is_frozenset():
    """Gate 1: READ_MODEL_ALLOWLIST is a frozenset with exactly the 6 permitted names."""
    assert isinstance(READ_MODEL_ALLOWLIST, frozenset)
    assert READ_MODEL_ALLOWLIST == _EXPECTED_ALLOWLIST


def test_read_model_symbols():
    """Gate 2a: all 6 names are importable from loom.programs.read_model and callable."""
    for fn in (
        list_programs,
        get_program_nodes,
        get_plane_issue,
        read_battery_results,
        read_proof_artifacts,
        collect_ghost_reruns,
    ):
        assert callable(fn), f"{fn.__name__} must be callable"


def test_no_write_paths():
    """Gate 2b: no session.add / session.commit / session.delete in read_model.py."""
    for marker in ("session.add", "session.commit", "session.delete"):
        assert marker not in _READ_MODEL_SRC, (
            f"Write-path marker '{marker}' found in loom/programs/read_model.py"
        )


@pytest.mark.parametrize("cls,expected", list(_FIELD_BASELINES.items()))
def test_no_new_fields_on_result_types(cls, expected):
    """Gate 3: field sets of result dataclasses match the locked baseline."""
    actual = frozenset(f.name for f in dataclasses.fields(cls))
    assert actual == expected, (
        f"{cls.__name__}: fields {actual} != baseline {expected}"
    )
