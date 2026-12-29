"""board-backend-setting-resolver — the ONE resolution of the BOARD_BACKEND setting.

Every Plane client construction on a routed path calls resolve_board_backend first. The
accepted values are plane and local (local = loom.local_board.LocalBoard over loom's own
database). Blank or whitespace resolves to local (source default). Any other value emits a
typed refusal and raises, never falling back to a default."""

from __future__ import annotations

from loom.core.events import (
    EventLedger,
    event_board_backend_refused,
    event_board_backend_resolved,
)
from loom.local_board import LocalBoard

BOARD_BACKEND_PLANE = "plane"
BOARD_BACKEND_LOCAL = "local"
ACCEPTED_BOARD_BACKENDS = frozenset({BOARD_BACKEND_PLANE, BOARD_BACKEND_LOCAL})
PREFLIGHT_SKIP_REASON_LOCAL = "local_board_backend"
SOURCE_DEFAULT = "default"
SOURCE_OPERATOR = "operator"
REFUSAL_REASON = "unknown_board_backend"


class BoardBackendRefused(RuntimeError):
    """BOARD_BACKEND named an unaccepted value; start-up must stop (environment class)."""

    def __init__(self, value: str) -> None:
        super().__init__(f"BOARD_BACKEND={value!r} is not an accepted board backend "
                         f"(accepted: {sorted(ACCEPTED_BOARD_BACKENDS)})")
        self.value = value


def _resolve_setting(raw: str) -> tuple[str, str] | None:
    """The ONE unset-means-local rule: (backend, source) for a blank or accepted raw
    setting (blank -> local, source default), None for an unaccepted value."""
    stripped = raw.strip()
    if stripped == "":
        return BOARD_BACKEND_LOCAL, SOURCE_DEFAULT
    if stripped in ACCEPTED_BOARD_BACKENDS:
        return stripped, SOURCE_OPERATOR
    return None


def resolve_board_backend(raw: str, ledger: EventLedger, *, run_id: str) -> str:
    """Resolve the raw setting (config().board_backend) to the backend name, emitting
    exactly one typed event: board_backend_resolved on success, board_backend_refused
    and a raised BoardBackendRefused otherwise."""
    resolved = _resolve_setting(raw)
    if resolved is None:
        ledger.append(kind=event_board_backend_refused, run_id=run_id, detail={
            "value": raw, "accepted": sorted(ACCEPTED_BOARD_BACKENDS),
            "reason": REFUSAL_REASON, "failure_class": "environment"})
        raise BoardBackendRefused(raw)
    value, source = resolved
    ledger.append(kind=event_board_backend_resolved, run_id=run_id,
                  detail={"value": value, "source": source})
    return value


def local_board_selected(raw: str) -> bool:
    """The non-emitting twin of resolve_board_backend that the preflights, board-comment
    reads and local-board holds use: True when the raw setting resolves to local through
    _resolve_setting (blank or local); False for plane or an unaccepted value."""
    resolved = _resolve_setting(raw)
    return resolved is not None and resolved[0] == BOARD_BACKEND_LOCAL


def build_board(backend: str, engine, *, plane_factory=None):
    """Construct the board the RESOLVED backend names: LocalBoard over loom's own
    database for local; the Plane client otherwise (default, unchanged). PlaneClient
    is imported lazily so the client seam stays patchable at loom.plane.client.
    plane_factory (default None) lets a caller supply its own Plane seam. The program
    CLI passes loom.plan.__main__.PlaneClient. None keeps the server's lazy import
    unchanged."""
    if backend == BOARD_BACKEND_LOCAL:
        return LocalBoard(engine)
    if plane_factory is not None:
        return plane_factory()
    from loom.plane.client import PlaneClient
    return PlaneClient()
