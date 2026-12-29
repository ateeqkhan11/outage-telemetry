# Signing Key Provenance

Every probe network has its own Ed25519 key pair. Private keys are never committed to git and are never shared across servers.
Before a new server's first record is accepted, its public key is committed to `keys/<network>.pub` and recorded here with a date.

| Network | Date Added | Key Generation & Private Key Storage | Rotation Policy |
|---|---|---|---|
| `github` | Pre-2026-11-30 | Generated via `scripts/genkey.py`; private seed stored in GitHub Actions secret `PROBE_SIGNING_KEY_GITHUB` | Rotate via new key + dated change-log entry |
| `cloudflare` | Pre-2026-11-30 | Generated via `scripts/genkey.py`; private seed stored in Cloudflare Worker secret `PROBE_SIGNING_KEY` | Rotate via new key + dated change-log entry |
| `aws` | Pre-2026-11-30 | Reference probe (inside AWS, never votes); private seed stored in AWS Lambda env | Rotate via new key + dated change-log entry |
| `gcp` | _Pending VM setup_ | Generate on GCP e2-micro via `server/setup.sh gcp`; private seed in `/etc/nimbus-probe/signing.key` (0600 `nimbus-probe`) | Rotate annually or on VM rebuild |
| `oracle-a` | _Pending VM setup_ | Generate on Oracle VM 1 (FD 1) via `server/setup.sh oracle-a`; private seed in `/etc/nimbus-probe/signing.key` (0600 `nimbus-probe`) | Rotate annually or on VM rebuild |
| `oracle-b` | _Pending VM setup_ | Generate on Oracle VM 2 (FD 2) via `server/setup.sh oracle-b`; private seed in `/etc/nimbus-probe/signing.key` (0600 `nimbus-probe`) | Rotate annually or on VM rebuild |
