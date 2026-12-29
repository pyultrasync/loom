"""Pure run-status -> run-light map shared by the run card and needs-me surfaces.

Mapping table (RunStatus -> light label):

	queued             -> not started
	running            -> running
	resuming           -> running
	awaiting_approval  -> waiting
	quota_paused       -> waiting
	resource_paused    -> waiting
	done               -> ok
	failed             -> failed
	cancelled          -> idle

The light reflects the RAW run status. The needs-me AttentionReason values
equal RunStatus strings, so there is no overlay: both surfaces compute the
same light from the same status.
"""

import enum
from collections.abc import Mapping
from types import MappingProxyType

from loom.storage import RunStatus


class RunLight(str, enum.Enum):
	"""The closed set of seven lights. `.value` is the label, `.name` the id."""

	ok = "ok"
	waiting = "waiting"
	failed = "failed"
	running = "running"
	idle = "idle"
	unknown = "unknown"
	not_started = "not started"


LIGHT_FOR_STATUS: Mapping[RunStatus, RunLight] = MappingProxyType(
	{
		RunStatus.queued: RunLight.not_started,
		RunStatus.running: RunLight.running,
		RunStatus.resuming: RunLight.running,
		RunStatus.awaiting_approval: RunLight.waiting,
		RunStatus.quota_paused: RunLight.waiting,
		RunStatus.resource_paused: RunLight.waiting,
		RunStatus.done: RunLight.ok,
		RunStatus.failed: RunLight.failed,
		RunStatus.cancelled: RunLight.idle,
	}
)

_LIGHT_BY_VALUE = {s.value: light for s, light in LIGHT_FOR_STATUS.items()}


def run_light(status: object) -> RunLight:
	"""Return the light for a RunStatus or its string value; unknown otherwise."""
	value = status.value if isinstance(status, RunStatus) else status
	if isinstance(value, str):
		return _LIGHT_BY_VALUE.get(value, RunLight.unknown)
	return RunLight.unknown
