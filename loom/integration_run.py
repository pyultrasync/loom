"""B59 loop half — after a verified self-deploy, select EXACTLY the declared probes
tied to the change, run each via the SAME injected command seam self_deploy_check owns,
map exit-code -> terminal RunStatus, record pass/fail as a typed event (a pass IS the
done-evidence).
"""
from __future__ import annotations

import os
import shlex
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from pydantic import BaseModel

from loom.integration_probe import RUN_END_TO_END_PROBE, IntegrationProbe
from loom.storage import RunStatus

if TYPE_CHECKING:
    from loom.core.events import EventLedger


PROBE_REGISTRY: tuple[IntegrationProbe, ...] = (RUN_END_TO_END_PROBE,)
INTEGRATION_PROBE_RUN_ID = "loom-integration-probe"


def _integration_probes_enabled() -> bool:
    return os.environ.get("LOOM_INTEGRATION_PROBES", "0").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _probe_covered_path(probe: IntegrationProbe) -> str | None:
    toks = shlex.split(probe.command)
    if "-m" not in toks:
        return None
    i = toks.index("-m")
    if i + 1 >= len(toks):
        return None
    return toks[i + 1].replace(".", "/") + ".py"


def select_probes(
    changed_files: Iterable[str],
    registry: tuple[IntegrationProbe, ...] = PROBE_REGISTRY,
) -> list[IntegrationProbe]:
    changed = set(changed_files)
    return [
        p
        for p in registry
        if (cp := _probe_covered_path(p)) is not None and cp in changed
    ]


def _outcome_state(returncode: int) -> RunStatus:
    return RunStatus.done if returncode == 0 else RunStatus.failed


class ProbeOutcome(BaseModel):
    name: str
    feature: str
    expected: RunStatus
    actual: RunStatus
    passed: bool


def run_probe(
    probe: IntegrationProbe,
    *,
    run: Callable[[list[str]], tuple[int, str]],
    ledger: EventLedger,
) -> ProbeOutcome:
    from loom.core.events import (
        event_integration_probe_failed,
        event_integration_probe_passed,
    )

    code, out = run(shlex.split(probe.command))
    actual = _outcome_state(code)
    passed = actual == probe.expected_terminal_state
    ledger.append(
        kind=event_integration_probe_passed if passed else event_integration_probe_failed,
        run_id=INTEGRATION_PROBE_RUN_ID,
        detail={
            "name": probe.name,
            "feature": probe.feature,
            "target": probe.target,
            "expected": probe.expected_terminal_state.value,
            "actual": actual.value,
            "returncode": code,
            "output": out[:500],
        },
    )
    return ProbeOutcome(
        name=probe.name,
        feature=probe.feature,
        expected=probe.expected_terminal_state,
        actual=actual,
        passed=passed,
    )


def run_post_deploy_probes(
    *,
    run: Callable[[list[str]], tuple[int, str]],
    ledger: EventLedger,
    old_sha: str | None,
    new_sha: str,
    registry: tuple[IntegrationProbe, ...] = PROBE_REGISTRY,
    enabled: bool | None = None,
) -> list[ProbeOutcome]:
    if enabled is None:
        enabled = _integration_probes_enabled()
    if not enabled:
        return []

    from loom.core.events import (
        event_integration_probe_skipped,
        event_integration_probes_selected,
    )

    if old_sha is None:
        ledger.append(
            kind=event_integration_probe_skipped,
            run_id=INTEGRATION_PROBE_RUN_ID,
            detail={"reason": "no-baseline-sha", "new_sha": new_sha},
        )
        return []

    code, out = run(["git", "diff", "--name-only", old_sha, new_sha])
    if code != 0:
        ledger.append(
            kind=event_integration_probe_skipped,
            run_id=INTEGRATION_PROBE_RUN_ID,
            detail={"reason": "diff-failed", "returncode": code, "output": out[:500]},
        )
        return []

    changed = [ln.strip() for ln in out.splitlines() if ln.strip()]
    selected = select_probes(changed, registry)
    ledger.append(
        kind=event_integration_probes_selected,
        run_id=INTEGRATION_PROBE_RUN_ID,
        detail={"selected": [p.name for p in selected], "changed_files": changed},
    )
    return [run_probe(p, run=run, ledger=ledger) for p in selected]
