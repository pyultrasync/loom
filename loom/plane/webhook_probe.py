"""loom.plane.webhook_probe — read-only health probe over the live Plane webhook
registration (plane-webhook-registration-health-probe).

The Plane webhook is the fast path that resumes a deterministic merge-policy ship hold
(loom/server/webhooks.py); a dead or mis-pointed registration silently strands held ships
until the reconciler poll catches up. This module lists the live workspace webhook
registrations (read-only — never a Plane write) and reports a TYPED health-failure event
when the registration serving loom's /webhooks/plane route is inactive, mis-pointed vs the
operator's configured public URL, or in a reported failed delivery state. DARK: the live
entry no-ops unless PLANE_WEBHOOK_HEALTH_PROBE is set, so production is byte-identical.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from loom.core.events import event_webhook_health_probe_failed
from loom.plane.schemas import WebhookRegistration

# The route loom's FastAPI app serves the Plane webhook on. Single source: imported by
# loom/server/webhooks.py for its @app.post decorator, so the served path and the probe's
# comparison can never drift.
WEBHOOK_PATH = "/webhooks/plane"

# Synthetic run_id for the infra probe events (never a run-path step).
WEBHOOK_PROBE_RUN_ID = "loom-webhook-probe"

# Verdict tokens — exact string equality (determinism doctrine).
WEBHOOK_HEALTHY = "healthy"
WEBHOOK_NO_REGISTRATION = "no-registration"
WEBHOOK_INACTIVE = "inactive"
WEBHOOK_URL_MISMATCH = "url-mismatch"
WEBHOOK_DELIVERY_FAILING = "delivery-failing"


def _route_path(url: str) -> str:
    return urlsplit(url).path.rstrip("/") or "/"


def decide_webhook_health(
    registrations: list[WebhookRegistration], expected_url: str
) -> str:
    """Pure verdict. The registration serving WEBHOOK_PATH must exist, be active, not
    report a failed delivery, and (when expected_url is set) match it exactly. No I/O."""
    serving = [r for r in registrations if _route_path(r.url) == WEBHOOK_PATH]
    if not serving:
        return WEBHOOK_NO_REGISTRATION
    reg = serving[0]
    if not reg.is_active:
        return WEBHOOK_INACTIVE
    if reg.is_delivering is False:
        return WEBHOOK_DELIVERY_FAILING
    if expected_url and reg.url.rstrip("/") != expected_url.rstrip("/"):
        return WEBHOOK_URL_MISMATCH
    return WEBHOOK_HEALTHY


def probe_webhook_health(
    registrations: list[WebhookRegistration], expected_url: str, *, ledger,
    run_id: str = WEBHOOK_PROBE_RUN_ID,
) -> str:
    """Run the pure verdict and emit ONE typed webhook_health_probe_failed event on any
    non-healthy verdict (carrying the reason); a healthy registration is silent."""
    verdict = decide_webhook_health(registrations, expected_url)
    if verdict != WEBHOOK_HEALTHY:
        ledger.append(kind=event_webhook_health_probe_failed, run_id=run_id,
                      detail={"reason": verdict, "expected_url": expected_url})
    return verdict


def run_webhook_health_probe(client, *, ledger, cfg=None) -> str | None:
    """Knob-gated live entry (default-off PLANE_WEBHOOK_HEALTH_PROBE). Disabled -> return
    None with NO Plane read and no event (inert, byte-identical). Enabled -> list the
    workspace webhook registrations (read-only) and delegate to probe_webhook_health."""
    from loom.config import config
    cfg = cfg or config()
    if not cfg.plane_webhook_health_probe:
        return None
    regs = client.list_webhooks()
    return probe_webhook_health(regs.results, cfg.plane_webhook_url, ledger=ledger)
