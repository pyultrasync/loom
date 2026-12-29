"""Authoritative allowlist of public read-model function names.

Downstream consumers (web and CLI read-model importers) assert their
loom.programs.read_model imports against READ_MODEL_ALLOWLIST instead of
inlining duplicate frozensets.  Do not import read_model here — this module
must remain import-cycle-free and contain only the constant.
"""

READ_MODEL_ALLOWLIST: frozenset[str] = frozenset(
    {
        "list_programs",
        "get_program_nodes",
        "get_plane_issue",
        "read_battery_results",
        "read_proof_artifacts",
        "collect_ghost_reruns",
    }
)
