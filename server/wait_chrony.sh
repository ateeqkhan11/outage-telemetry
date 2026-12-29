#!/usr/bin/env bash
# Wait up to 120 seconds for chrony to synchronize before starting the probe service.
set -euo pipefail

if ! command -v chronyc >/dev/null 2>&1; then
  echo "ERROR: chronyc not found; cannot verify clock sync" >&2
  exit 1
fi

# 12 attempts * 10 seconds = 120 seconds max wait; require offset <= 0.5 s
if chronyc waitsync 12 0.5 0.0 10; then
  exit 0
fi

echo "ERROR: chrony did not synchronize within 120 seconds" >&2
chronyc tracking >&2 || true
exit 1
