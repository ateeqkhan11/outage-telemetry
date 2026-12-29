#!/usr/bin/env bash
# Set up an always-on NimbusIndex probe VM (Ubuntu/Debian) for GCP or Oracle.
# Run on the VM as root:
#   sudo bash server/setup.sh <network-id>    # e.g. gcp, oracle-a, or oracle-b
#
# Generates the Ed25519 signing key ON THIS SERVER so the private key never leaves the VM.
# Prints the public key and the provenance snippet to commit to keys/<network>.pub and keys/PROVENANCE.md.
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

echo "[1/7] Installing system packages (python3, venv, chrony)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv chrony ca-certificates

echo "[2/7] Configuring chrony (provider NTP + 2 independent public pools, no AWS dependencies)..."
cat >/etc/chrony/conf.d/nimbus-probe.conf <<'EOF'
# Public independent NTP pools (kept alongside the cloud provider's local time source)
pool pool.ntp.org iburst maxsources 2
pool time.cloudflare.com iburst maxsources 2
EOF
systemctl enable --now chrony
systemctl restart chrony || true

echo "[3/7] Creating nimbus-probe service user and directories..."
if ! id -u nimbus-probe >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin nimbus-probe
fi
install -d -o nimbus-probe -g nimbus-probe -m 0750 "$SPOOL_DIR"
install -d -o root -g nimbus-probe -m 0750 "$CONF_DIR"
install -d -o root -g root -m 0755 "$INSTALL_DIR"

echo "[4/7] Installing repository and Python virtualenv..."
rm -rf "$INSTALL_DIR/repo"
cp -a "$REPO_SRC" "$INSTALL_DIR/repo"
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
import base64, sys
from pathlib import Path
from probe.chain import load_private, public_b64
k = load_private(Path(sys.argv[1]).read_text().strip())
print(public_b64(k))
PY
)"
fi

echo "[6/7] Installing /etc/nimbus-probe/env template and systemd units..."
cp "$INSTALL_DIR/repo/server/env.example" "$CONF_DIR/env.example"
if [ ! -f "$ENV_FILE" ]; then
  sed "s/^PROBE_NETWORK=.*/PROBE_NETWORK=$NETWORK/" "$INSTALL_DIR/repo/server/env.example" > "$ENV_FILE"
  chown root:nimbus-probe "$ENV_FILE"
  chmod 0640 "$ENV_FILE"
fi
cp "$INSTALL_DIR/repo/server/systemd/nimbus-probe.service" /etc/systemd/system/nimbus-probe.service
cp "$INSTALL_DIR/repo/server/systemd/nimbus-uploader.service" /etc/systemd/system/nimbus-uploader.service
systemctl daemon-reload
systemctl enable nimbus-probe.service nimbus-uploader.service

echo "[7/7] Setup complete."
echo
echo "=== COMMIT THIS PUBLIC KEY TO keys/${NETWORK}.pub ==="
echo "$PUB_KEY"
echo
echo "=== ADD THIS LINE TO keys/PROVENANCE.md ==="
echo "| ${NETWORK} | $(date -u +%Y-%m-%d) | Generated on VM ($(hostname)) via server/setup.sh; private key in /etc/nimbus-probe/signing.key (0600 nimbus-probe) | Rotate annually or on VM rebuild |"
echo
echo "Next steps:"
echo "  1. Fill in real AWS read-only and scoped R2 API credentials in $ENV_FILE"
echo "  2. Start services: sudo systemctl start nimbus-probe nimbus-uploader"
echo "  3. Check status:   sudo systemctl status nimbus-probe nimbus-uploader && chronyc tracking"
