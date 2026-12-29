#!/usr/bin/env bash
# Refresh the Google-issued OIDC identity token used for AWS workload identity federation.
#
# Google Compute Engine issues identity tokens from its metadata server:
#   GET http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?audience=...&format=full
# The token is short-lived (about 1 hour), so nimbus-gcp-token.timer runs this every 20 minutes and once at boot.
# boto3 re-reads AWS_WEB_IDENTITY_TOKEN_FILE whenever it refreshes its assumed-role credentials.
# The token is written atomically (tmp + rename) with mode 0640, root:nimbus-probe.
set -euo pipefail

ENV_FILE="${ENV_FILE:-/etc/nimbus-probe/env}"
get_env() { grep -E "^[[:space:]]*$1=" "$ENV_FILE" 2>/dev/null | tail -n 1 | cut -d= -f2- | tr -d '[:space:]' || true; }

TOKEN_FILE="${AWS_WEB_IDENTITY_TOKEN_FILE:-$(get_env AWS_WEB_IDENTITY_TOKEN_FILE)}"
AUDIENCE="${AWS_WIF_AUDIENCE:-$(get_env AWS_WIF_AUDIENCE)}"
AUDIENCE="${AUDIENCE:-sts.amazonaws.com}"
if [ -z "$TOKEN_FILE" ]; then
  echo "refresh_gcp_identity_token: AWS_WEB_IDENTITY_TOKEN_FILE is not set" >&2
  exit 1
fi

URL="http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?audience=${AUDIENCE}&format=full"
TMP="$(mktemp "${TOKEN_FILE}.XXXXXX")"
trap 'rm -f "$TMP"' EXIT
if ! curl -fsS -H "Metadata-Flavor: Google" "$URL" -o "$TMP"; then
  echo "refresh_gcp_identity_token: could not fetch an identity token from the Google metadata server" >&2
  exit 1
fi
if [ ! -s "$TMP" ]; then
  echo "refresh_gcp_identity_token: metadata server returned an empty token" >&2
  exit 1
fi
chown root:nimbus-probe "$TMP" 2>/dev/null || true
chmod 0640 "$TMP"
mv -f "$TMP" "$TOKEN_FILE"
trap - EXIT
echo "refresh_gcp_identity_token: wrote $TOKEN_FILE"
