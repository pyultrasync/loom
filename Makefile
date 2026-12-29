# loom operator Makefile — supervision + safe restart (safe-restart doctrine).
# Repo-only: the operator installs deploy/launchd/com.loom.server.plist by hand;
# this file never runs launchctl bootstrap/load. deploy-restart restarts an
# already-loaded job and never pulls from git (instance-currency doctrine).

.PHONY: serve deploy-restart _deploy-restart-locked

# Foreground server — identical to catalog.yaml services.loom-server.start and the
# launchd plist ProgramArguments so all three agree on one command.
serve:
	@mkdir -p logs
	uv run uvicorn --factory loom.server.app:app_from_config --host 127.0.0.1 --port 5757

# Safe restart, serialized against the watchdog's check+kickstart via the shared
# deploy lock (loom.liveness owns the single lock path; nothing here hardcodes it).
# Non-blocking: if the watchdog holds the lock the wrapper exits 75 and this restart
# fails loudly rather than racing — retry once the tick clears. Literal `make` (not
# $(MAKE)) so `make -n deploy-restart` prints without executing the wrapper.
deploy-restart:
	uv run python -m loom.liveness deploy-lock -- make --no-print-directory _deploy-restart-locked

# Internal: the actual check+kickstart critical section. REFUSE while any run is
# running/resuming. Only 'running' and 'resuming' count as active; an empty/
# unreadable sqlite3 result refuses loudly (never proceed on an unintelligible
# answer); a missing loom.db means no runs. Invoked ONLY under the deploy lock by
# deploy-restart above — do not call directly.
_deploy-restart-locked:
	@if [ -f loom.db ]; then \
	  active=$$(sqlite3 loom.db "SELECT count(*) FROM runs WHERE status IN ('running','resuming');" 2>/dev/null); \
	  if [ -z "$$active" ]; then \
	    echo "deploy-restart REFUSED: could not read the runs table from loom.db (unintelligible result); not restarting."; \
	    exit 1; \
	  fi; \
	  if [ "$$active" != "0" ]; then \
	    echo "deploy-restart REFUSED: $$active run(s) running or resuming. Wait for them to finish or pause them, then retry."; \
	    exit 1; \
	  fi; \
	fi
	@guard=$$(uv run python -m loom.liveness completion-guard); \
	if [ "$$guard" != "idle" ]; then \
	  echo "deploy-restart REFUSED: $$guard. Retry once the completion worker finishes or its COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC window expires."; \
	  exit 1; \
	fi
	@mkdir -p logs
	@echo "deploy-restart: no active runs — restarting com.loom.server."
	launchctl kickstart -k "gui/$$(id -u)/com.loom.server"
