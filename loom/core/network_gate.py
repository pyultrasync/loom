"""b38 network canary — a single cheap reachability probe of a run's repo host,
run at create_run admission BEFORE any DB row or token spend. Offline raises a
typed NetworkUnavailable (classified `resource` by loom.core.failures) whose
message names the unreachable host, so the operator sees 'network down' instead
of a phantom downstream failure. Local-path repos are exempt (no host to probe).

One probe, one verdict — no retry/backoff here (resume-on-return is the
orchestrator's existing resource-pause machinery, not this gate). The
offline->online recovery is logged EXACTLY once via a module-level edge-trigger
flag, never per call.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

_log = logging.getLogger("loom.core.network_gate")

DEFAULT_TIMEOUT_SEC = 5.0

# Module-level edge-trigger flag: True after a probe found the host offline, so
# the next reachable probe logs the offline->online transition EXACTLY once
# (never on every reachable call). Process-global — tests reset via _reset_state().
_last_offline = False


class NetworkUnavailable(RuntimeError):
    """RESOURCE-class admission failure (§6.1): the run's repo host was
    unreachable at the door. Carries the host so the operator reads the cause;
    loom.core.failures.classify_failure maps it to `resource`."""

    def __init__(self, host: str, detail: str = "") -> None:
        self.host = host
        msg = f"network unavailable: host {host!r} unreachable"
        if detail:
            msg += f": {detail}"
        super().__init__(msg)


def _default_opener(url: str, *, timeout: float) -> None:
    """Real stdlib opener: a cheap HEAD with a hard timeout. Any HTTP response
    (even 4xx/5xx, surfaced as HTTPError) proves the host answered — only a
    connection-level failure means offline."""
    urlopen(Request(url, method="HEAD"), timeout=timeout)


def check_network_reachable(
    repo_url: str,
    *,
    opener: Callable[..., object] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    log: Callable[..., None] | None = None,
) -> None:
    """Probe the repo host once before admission. Return silently when reachable
    (or when repo_url is a local path — no host, opener never invoked); raise
    NetworkUnavailable(host) when the host is unreachable (connection refused /
    DNS failure / timeout). Edge-triggered: the offline->online transition is
    logged exactly once."""
    global _last_offline
    if not repo_url.startswith("https://"):
        return  # local filesystem repo — no host, opener never invoked
    host = urlsplit(repo_url).netloc
    opener = opener or _default_opener
    log = log or _log.info
    try:
        opener(f"https://{host}", timeout=timeout)
    except HTTPError:
        pass  # host answered with an HTTP status — reachable
    except (URLError, OSError) as exc:  # refused / DNS / timeout — offline
        _last_offline = True
        raise NetworkUnavailable(host, str(exc)) from exc
    if _last_offline:  # edge: previously offline, now reachable — log once
        log("network reachable again: repo host %s responded", host)
        _last_offline = False


def _reset_state() -> None:
    """Test hook: clear the module-level edge-trigger flag so edge assertions
    never order-couple across cases."""
    global _last_offline
    _last_offline = False
