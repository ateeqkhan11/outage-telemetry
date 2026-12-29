#!/usr/bin/env bash
# Set up an always-on NimbusIndex probe VM (Ubuntu/Debian) for GCP or Oracle.
# Run on the VM as root:
#   sudo bash server/setup.sh <network-id>    # e.g. gcp, oracle-a, or oracle-b
#
# Generates the Ed25519 signing key ON THIS SERVER so the private key never leaves the VM.
# Does NOT enable services until /etc/nimbus-probe/env passes validation; once it passes,
# nimbus-uploader.service and nimbus-probe.service are enabled and started.
set -euo pipefail

NETWORK="${1:-}"
if [ -z "$NETWORK" ]; then
  echo "Usage: sudo bash server/setup.sh <network-id>   (e.g. gcp, oracle-a, oracle-b)" >&2
  exit 1
fi

REPO_SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL_DIR="/opt/nimbus-probe"
SPOOL_DIR="/var/lib/nimbus-probe/spool"
CONF_DIR="/etc/nimbus-probe"
KEY_FILE="$CONF_DIR/signing.key"
ENV_FILE="$CONF_DIR/env"

echo "[1/7] Installing system packages (python3, venv, chrony, rsync)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv chrony rsync ca-certificates

echo "[2/7] Configuring chrony (provider NTP for $NETWORK + 2 independent public pools, no AWS dependencies)..."
PROVIDER_NTP=""
case "$NETWORK" in
  gcp)
    PROVIDER_NTP="server metadata.google.internal iburst prefer"
    ;;
  oracle|oracle-*)
    PROVIDER_NTP="server 169.254.169.254 iburst prefer"
    ;;
esac
{
  if [ -n "$PROVIDER_NTP" ]; then
    echo "$PROVIDER_NTP"
  fi
  echo "pool pool.ntp.org iburst maxsources 2"
  echo "pool time.cloudflare.com iburst maxsources 2"
} >/etc/chrony/conf.d/nimbus-probe.conf
systemctl enable --now chrony
systemctl restart chrony || true

echo "[3/7] Creating nimbus-probe service user and directories..."
if ! id -u nimbus-probe >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin nimbus-probe
fi
install -d -o nimbus-probe -g nimbus-probe -m 0750 "$SPOOL_DIR"
install -d -o root -g nimbus-probe -m 0750 "$CONF_DIR"
install -d -o root -g root -m 0755 "$INSTALL_DIR/repo"

echo "[4/7] Installing repository (rsync --exclude .git) and Python virtualenv..."
# Record the commit SHA before rsync drops .git, so records carry the installed sw_version.
if VERSION_SHA="$(git -C "$REPO_SRC" rev-parse HEAD 2>/dev/null)" && [ -n "$VERSION_SHA" ]; then
  echo "$VERSION_SHA" > "$REPO_SRC/VERSION"
elif [ ! -s "$REPO_SRC/VERSION" ]; then
  echo "ERROR: cannot determine the commit SHA of $REPO_SRC and no VERSION file is present." >&2
  exit 1
fi
rsync -a --delete --exclude '.git' "$REPO_SRC/" "$INSTALL_DIR/repo/"
chmod +x "$INSTALL_DIR/repo/server/wait_chrony.sh"
python3 -m venv "$INSTALL_DIR/venv"
"$INSTALL_DIR/venv/bin/pip" install -q --upgrade pip
"$INSTALL_DIR/venv/bin/pip" install -q -r "$INSTALL_DIR/repo/requirements.txt"

echo "[5/7] Generating Ed25519 signing key on-server (if not already present)..."
if [ ! -f "$KEY_FILE" ]; then
  umask 077
  PUB_KEY="$("$INSTALL_DIR/venv/bin/python" - <<'PY' "$KEY_FILE"
import base64, sys
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

k = Ed25519PrivateKey.generate()
seed = base64.b64encode(k.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())).decode()
pub = base64.b64encode(k.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
Path(sys.argv[1]).write_text(seed + "\n")
print(pub)
PY
)"
  chown nimbus-probe:nimbus-probe "$KEY_FILE"
  chmod 0600 "$KEY_FILE"
else
  PUB_KEY="$("$INSTALL_DIR/venv/bin/python" - <<'PY' "$KEY_FILE"
import sys
from pathlib import Path
sys.path.insert(0, "/opt/nimbus-probe/repo")
from probe.chain import load_private, public_b64
k = load_private(Path(sys.argv[1]).read_text().strip())
print(public_b64(k))
PY
)"
fi

echo "[6/7] Installing /etc/nimbus-probe/env template and hardened systemd units..."
cp "$INSTALL_DIR/repo/server/env.example" "$CONF_DIR/env.example"
if [ ! -f "$ENV_FILE" ]; then
  sed "s/^PROBE_NETWORK=.*/PROBE_NETWORK=$NETWORK/" "$INSTALL_DIR/repo/server/env.example" > "$ENV_FILE"
  chown root:nimbus-probe "$ENV_FILE"
  chmod 0640 "$ENV_FILE"
fi
cp "$INSTALL_DIR/repo/server/systemd/nimbus-probe.service" /etc/systemd/system/nimbus-probe.service
cp "$INSTALL_DIR/repo/server/systemd/nimbus-uploader.service" /etc/systemd/system/nimbus-uploader.service
systemctl daemon-reload

validate_env() {
  if grep -q "REPLACE_" "$ENV_FILE"; then
    return 1
  fi
  for var in PROBE_NETWORK PROBE_SIGNING_KEY_FILE PROBE_RULES_VERSION PROBE_BUCKET R2_ACCOUNT_ID R2_ACCESS_KEY_ID R2_SECRET_ACCESS_KEY R2_BUCKET; do
    if ! grep -Eq "^[[:space:]]*${var}=.+" "$ENV_FILE"; then
      echo "Missing $var in $ENV_FILE." >&2
      return 1
    fi
  done
  # AWS credentials: either static read-only keys, or federation mode (AWS_ROLE_ARN plus a web identity
  # token file, e.g. Google workload identity federation writing to AWS_WEB_IDENTITY_TOKEN_FILE).
  if grep -Eq "^[[:space:]]*AWS_ROLE_ARN=.+" "$ENV_FILE"; then
    if grep -Eq "^[[:space:]]*(AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY)=.+" "$ENV_FILE"; then
      echo "Mixed AWS credentials: AWS_ROLE_ARN (federation mode) and static AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY are both set." >&2
      echo "Remove the static keys for federation, or remove AWS_ROLE_ARN to use static keys." >&2
      return 1
    fi
    if ! grep -Eq "^[[:space:]]*AWS_WEB_IDENTITY_TOKEN_FILE=.+" "$ENV_FILE"; then
      echo "AWS_ROLE_ARN is set (federation mode) but AWS_WEB_IDENTITY_TOKEN_FILE is missing." >&2
      return 1
    fi
    FED_TOKEN="$(grep -E "^[[:space:]]*AWS_WEB_IDENTITY_TOKEN_FILE=.+" "$ENV_FILE" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]')"
    if [ "$NETWORK" = "gcp" ]; then
      # Google identity tokens expire after about 1 hour: install and start the refresh timer, then fetch once.
      cp "$INSTALL_DIR/repo/server/systemd/nimbus-gcp-token.service" /etc/systemd/system/nimbus-gcp-token.service
      cp "$INSTALL_DIR/repo/server/systemd/nimbus-gcp-token.timer" /etc/systemd/system/nimbus-gcp-token.timer
      chmod +x "$INSTALL_DIR/repo/server/refresh_gcp_identity_token.sh"
      systemctl daemon-reload
      systemctl enable --now nimbus-gcp-token.timer
      systemctl start nimbus-gcp-token.service || echo "WARNING: initial Google identity token fetch failed." >&2
    fi
    if id nimbus-probe >/dev/null 2>&1; then
      TOKEN_READABLE=0
      runuser -u nimbus-probe -- test -r "$FED_TOKEN" 2>/dev/null || sudo -u nimbus-probe test -r "$FED_TOKEN" 2>/dev/null || TOKEN_READABLE=1
    else
      TOKEN_READABLE=0
      [ -r "$FED_TOKEN" ] || TOKEN_READABLE=1
    fi
    if [ "$TOKEN_READABLE" != 0 ]; then
      echo "Federation token file $FED_TOKEN is not readable by nimbus-probe." >&2
      return 1
    fi
    if [ ! -s "$FED_TOKEN" ]; then
      echo "Federation token file $FED_TOKEN is missing, empty, or not readable by nimbus-probe." >&2
      return 1
    fi
  else
    for var in AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY; do
      if ! grep -Eq "^[[:space:]]*${var}=.+" "$ENV_FILE"; then
        echo "Set either static $var or AWS_ROLE_ARN + AWS_WEB_IDENTITY_TOKEN_FILE (federation mode)." >&2
        return 1
      fi
    done
  fi
  [ -f "$KEY_FILE" ]
}

echo "[7/7] Checking env validation before enabling services..."
if validate_env; then
  systemctl enable --now nimbus-uploader.service
  echo "Env validated: nimbus-uploader.service enabled and started."
  # enable --now does not restart an already running service, so a rerun would keep the old code.
  systemctl restart nimbus-uploader.service
  echo "nimbus-uploader.service restarted so it runs the installed code."
  PUB_IN_REPO="$REPO_SRC/keys/$NETWORK.pub"
  if [ ! -f "$INSTALL_DIR/repo/server/runner.py" ]; then
    systemctl disable nimbus-probe.service 2>/dev/null || true
    echo "NOTE: nimbus-probe.service left DISABLED because server/runner.py is missing."
  elif [ -f "$PUB_IN_REPO" ] && [ "$(tr -d '[:space:]' < "$PUB_IN_REPO")" = "$PUB_KEY" ]; then
    systemctl enable --now nimbus-probe.service
    systemctl restart nimbus-probe.service
    echo "Public key confirmed: keys/$NETWORK.pub matches this VM's key. nimbus-probe.service enabled and restarted."
  else
    systemctl disable --now nimbus-probe.service 2>/dev/null || true
    echo
    echo "nimbus-probe.service NOT enabled: keys/$NETWORK.pub in the checked-out repo is missing or does not match this VM's public key."
    echo "Records must not be signed by a key that is not published. Do this first:"
    echo "  1. Commit this public key to keys/$NETWORK.pub (and the provenance row below) in the repo checkout used for this VM."
    echo "  2. Copy the updated checkout to this VM and re-run: sudo bash server/setup.sh $NETWORK"
    echo
    echo "=== COMMIT THIS PUBLIC KEY TO keys/$NETWORK.pub ==="
    echo "$PUB_KEY"
    exit 1
  fi
else
  systemctl disable nimbus-probe.service nimbus-uploader.service 2>/dev/null || true
  echo "Services NOT enabled: $ENV_FILE still has placeholder or missing values."
  echo "Fill in real credentials in $ENV_FILE, then re-run: sudo bash server/setup.sh $NETWORK"
fi

echo
echo "REQUIRED before the 14-day shadow clock starts: enable and configure the dead-man check for $NETWORK (SETUP_FOR_MICHAEL.md, Step 6)."
echo
echo "=== COMMIT THIS PUBLIC KEY TO keys/${NETWORK}.pub ==="
echo "$PUB_KEY"
echo
echo "=== ADD THIS LINE TO keys/PROVENANCE.md ==="
echo "| ${NETWORK} | $(date -u +%Y-%m-%d) | Generated on VM ($(hostname)) via server/setup.sh; private key in /etc/nimbus-probe/signing.key (0600 nimbus-probe) | Rotate annually or on VM rebuild |"
