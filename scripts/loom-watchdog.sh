#!/bin/bash
# loom-watchdog (B32 / SIMULATION R1) - 5-minute launchd watchdog.
# Delegates the stale/active/fresh verdict to loom.liveness.decide (NO threshold
# logic in shell), kickstarts com.loom.server ONLY on a stale+idle beat, loudly
# logs a stale+active beat WITHOUT ever killing (safe-restart doctrine), and
# truncate-rotates the supervised server logs over 50 MB (pure helper does the math).
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
LABEL="com.loom.server"
STALE_SEC="${WATCHDOG_STALE_SEC:-900}"
HB_STALE_SEC="${WATCHDOG_HEARTBEAT_STALE_SEC:-900}"
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"

# check_kickstart: steps 2-3 (resolve active runs -> decide verdict -> kickstart).
# Held under the shared deploy lock so this check and the kickstart it justifies are
# ATOMIC w.r.t. `make deploy-restart` (loom.liveness owns the one lock path). Re-run as
# `bash "$SELF" --locked-check-kickstart` by the deploy-lock wrapper, which holds the
# lock for this whole child process. bash is indentation-agnostic, so the body below
# is the original steps 2-3 verbatim.
check_kickstart() {
# 2) Resolve active runs exactly as Makefile deploy-restart does - sqlite3 on
#    loom.db, only running/resuming count; an unreadable/absent answer fails SAFE
#    (treat as active so the watchdog never kickstarts on uncertainty).
active_flag="--idle"
if [ -f loom.db ]; then
	active="$(sqlite3 loom.db "SELECT count(*) FROM runs WHERE status IN ('running','resuming');" 2>/dev/null || true)"
	if [ -z "$active" ]; then
		echo "loom-watchdog: could not read runs table from loom.db (unintelligible) - treating as active; will NOT kickstart."
		active_flag="--active"
	elif [ "$active" != "0" ]; then
		active_flag="--active"
	fi
fi

# 3) Ask python for the verdict token; the shell only branches on it. GUARD the
#    command substitution: a broken loom.liveness import chain (or any non-zero
#    exit) must NOT abort the tick under `set -eu` - it degrades to verdict=unknown
#    so the self-deploy fix-forward step below still runs. The watchdog's repair
#    path must never depend on the code it exists to repair (red-review B7).
verdict="$(uv run python -m loom.liveness decide --name server --stale-sec "$STALE_SEC" "$active_flag")" || verdict=unknown

case "$verdict" in
	kickstart)
		guard="$(uv run python -m loom.liveness kickstart-guard || echo ok)"
		if [ "$guard" = "refuse" ]; then
			echo "loom-watchdog: server beat stale but HEAD is a known-bad self-deploy sha - NOT kickstarting (fix-forward required); operator should investigate."
		else
			echo "loom-watchdog: server beat stale and no active runs - kickstarting $LABEL."
			launchctl kickstart -k "gui/$(id -u)/$LABEL"
		fi
		;;
	log-only)
		echo "loom-watchdog: server beat STALE but runs are running/resuming - NOT restarting (safe-restart doctrine); operator should investigate."
		;;
	fresh)
		: # healthy beat - nothing to do
		;;
	unknown)
		echo "loom-watchdog: liveness decide FAILED (non-zero exit / broken import chain) - verdict 'unknown'; NOT kickstarting, continuing to the self-deploy step so the watchdog can still fix-forward past the bad commit."
		;;
	*)
		echo "loom-watchdog: unexpected verdict '$verdict' from loom.liveness - taking no action."
		;;
esac
}

# heartbeat_kickstart: the false-healthy gap (watchdog-stale-heartbeat-kickstart). The
# reconciler background loop can wedge while the asyncio server beat + /healthz stay
# live, so the server-beat `decide` above reads FRESH. This reuses $active_flag set by
# check_kickstart (safe default --active on uncertainty), asks the python helper for a
# verdict over the reconciler LOOP beat + /healthz (the helper emits the typed event),
# and reuses the SAME guarded launchctl kickstart path on a `kickstart` token.
heartbeat_kickstart() {
hb="$(uv run python -m loom.liveness heartbeat-check --stale-sec "$HB_STALE_SEC" "${active_flag:---active}")" || hb=unknown
case "$hb" in
	kickstart)
		guard="$(uv run python -m loom.liveness kickstart-guard || echo ok)"
		if [ "$guard" = "refuse" ]; then
			echo "loom-watchdog: reconciler-loop heartbeat stale but HEAD is a known-bad self-deploy sha - NOT kickstarting (fix-forward required)."
		else
			echo "loom-watchdog: reconciler-loop heartbeat stale while /healthz answers 200 - kickstarting $LABEL (false-healthy loop wedge)."
			launchctl kickstart -k "gui/$(id -u)/$LABEL"
		fi
		;;
	fresh|log-only|endpoint-down)
		: # loop fresh, active-runs safe-hold, or /healthz already down (server-beat path owns a full outage)
		;;
	*)
		echo "loom-watchdog: unexpected heartbeat verdict '$hb' from loom.liveness - taking no action."
		;;
esac
}

# When re-invoked under the deploy lock, run ONLY the critical section and exit.
if [ "${1:-}" = "--locked-check-kickstart" ]; then
	check_kickstart
	heartbeat_kickstart
	exit 0
fi

# 1) Rotate the supervised server logs - the python helper owns the size arithmetic.
for f in logs/loom-server.log logs/loom-server.err; do
	[ -f "$f" ] && uv run python -m loom.liveness rotate "$f" || true
done

# 2+3) Run the check+kickstart section under the shared deploy lock, serialized
#      against `make deploy-restart` (non-blocking). On lock contention OR a broken
#      lock helper the section is skipped this tick and self-heals on the next; the
#      `|| echo` keeps it from aborting the tick under set -eu (B7 doctrine) and the
#      self-deploy step below still runs.
uv run python -m loom.liveness deploy-lock -- bash "$SELF" --locked-check-kickstart \
	|| echo "loom-watchdog: deploy lock busy or lock helper failed - skipping check+kickstart this tick (self-heals next tick)."


# 3b) B33 deploy verify/rollback pass (dark, DEPLOY_VERIFY_ROLLBACK): resolve the pending-deploy
#     record a PRIOR tick's self-deploy left, in its own process (never inline in the deploy).
#     Runs before step 4 so a rollback's bad-sha is in place before the currency check.
#     Fail-soft under set -eu; the python helper owns every decision and emits typed events.
verify_verdict="$(uv run python -m loom.liveness deploy-verify || true)"
echo "loom-watchdog: deploy-verify -> ${verify_verdict:-unknown}"

# 4) Currency check (B51): when origin/main has advanced and loom is idle, pull
#    --ff-only + guarded `make deploy-restart` + verify — so merged means running.
#    Runs LAST so the decide step above sees the pre-restart steady state; the
#    python helper owns every git/DB/HTTP decision and emits loud ledger events.
deploy_verdict="$(uv run python -m loom.liveness self-deploy || true)"
echo "loom-watchdog: self-deploy -> ${deploy_verdict:-unknown}"

# 5) B59 rerun loop: refire the probe program when a fix shipped since the last
#    failed attempt; write the completion proof and stop when it goes green.
rerun_verdict="$(uv run python -m loom.rerun_watchdog || true)"
echo "loom-watchdog: rerun-loop -> ${rerun_verdict:-unknown}"

# 6) B60 findings recurrence: surface recurring finding classes (>=2 distinct
#    PRs/runs) as one-shot triage proposals; the CLI injects the default ledger
#    path + emit seam into the pure recurrence_tick. Fail-soft under set -eu.
recurrence_verdict="$(uv run python -m loom.findings || true)"
echo "loom-watchdog: findings-recurrence -> ${recurrence_verdict:-unknown}"
