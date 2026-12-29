#!/usr/bin/env bash
# Non-fatal chrony check before the probe starts. Waits at most ~20 seconds, logs a warning if chrony is
# not synchronized, and ALWAYS exits 0 so the runner starts anyway. Unsynced rounds are recorded with
# clock_synced=false and scoring treats them as unknown.
set -uo pipefail

if ! command -v chronyc >/dev/null 2>&1; then
  echo "WARNING: chronyc not found; starting anyway (rounds will be recorded as unsynced)" >&2
  exit 0
fi

# 4 attempts * 5 seconds = ~20 seconds max; require offset <= 0.5 s
if chronyc waitsync 4 0.5 0.0 5; then
  exit 0
fi

echo "WARNING: chrony not synchronized yet; starting anyway (unsynced rounds are recorded and scored unknown)" >&2
chronyc tracking >&2 || true
exit 0
