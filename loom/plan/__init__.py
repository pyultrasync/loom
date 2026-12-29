"""loom.plan — program-planner substrate (PROGRAM-PLANNER-SPEC.md §6).

Slice 1 (plan-core): the loom-owned ``issue_edges`` table + pure DAG algorithms
(Kahn's-layers ``topological_order``, ``cycle_check``) and the §6.2 typed
contracts. No Plane calls, no scheduler wiring — later slices build on this.
"""
