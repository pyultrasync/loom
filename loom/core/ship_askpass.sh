#!/bin/sh
# GIT_ASKPASS helper for the ship seam (GRAPH-SPEC §4). Contains NO secret:
# the token lives only in the invoking subprocess's env (LOOM_SHIP_TOKEN),
# so nothing sensitive touches disk or argv. Git calls this once for the
# username prompt and once for the password prompt.
case "$1" in
  *sername*) echo "x-access-token" ;;
  *) echo "${LOOM_SHIP_TOKEN}" ;;
esac
