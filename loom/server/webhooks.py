from __future__ import annotations

import hashlib
import hmac
import json
import logging

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session as DBSession

from loom.config import config
from loom.plane.mapping import APPROVAL_STATE
from loom.plane.webhook_probe import WEBHOOK_PATH
from loom.server.approval import RESUMED_OUTCOMES, approve_wait
from loom.storage import WebhookEvent

_log = logging.getLogger("loom.webhooks")


def register_plane_webhook(app, *, engine, runner, now):
    secret = config().plane_webhook_secret
    if not secret:
        _log.warning(
            "PLANE_WEBHOOK_SECRET empty — /webhooks/plane NOT registered; "
            "reconciler poll is the sole resume path (§7 RR15)"
        )
        return

    @app.post(WEBHOOK_PATH)
    async def plane_webhook(request: Request):
        raw = await request.body()

        sig = request.headers.get("X-Plane-Signature", "")
        expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not sig or not hmac.compare_digest(expected, sig):
            _log.warning("webhook rejected: bad/absent X-Plane-Signature")
            return JSONResponse({"error": "bad signature"}, status_code=401)

        delivery = request.headers.get("X-Plane-Delivery", "")
        if delivery:
            with DBSession(engine) as db:
                if db.get(WebhookEvent, delivery) is not None:
                    return JSONResponse({"status": "duplicate"})
                try:
                    db.add(WebhookEvent(event_id=delivery, received_ts=now()))
                    db.commit()
                except IntegrityError:
                    db.rollback()
                    return JSONResponse({"status": "duplicate"})

        try:
            body = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            _log.info("webhook non-JSON body — no-op")
            return JSONResponse({"status": "ignored"})

        event = body.get("event")
        action = body.get("action")
        data = body.get("data") or {}

        if (
            event == "issue"
            and action == "updated"
            and (data.get("state") or {}).get("name") == APPROVAL_STATE
        ):
            issue_id = data.get("id")
            if runner is not None:
                # shared-approval-step: the ONE record-and-resume step. Plane IS the board
                # here and already says Approved, so no board write; an echo of loom's
                # own Approved write finds the run in flight -> typed no-op, never 2 resumes.
                outcome = approve_wait(engine, runner, issue_id, now=now)
                if outcome in RESUMED_OUTCOMES:
                    return JSONResponse({"status": "resumed"})
            _log.warning(
                "webhook approval for unknown/non-claimable issue %s — no-op", issue_id
            )
            return JSONResponse({"status": "unknown"})

        return JSONResponse({"status": "ok"})
