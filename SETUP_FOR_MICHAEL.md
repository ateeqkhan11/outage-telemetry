# Setup Steps for Michael (Human-Required Actions Only)

Most automation is on the `mike_multi_network` branch (including `server/runner.py`, which you approved on Dec 29, 2026). The steps below require your credit card, ID verification, cloud console access, or founder approval.

**Recommended order:**
0. Push `mike_multi_network` to your fork, get it reviewed (and merged by Ateeq if he agrees), then copy that commit's full 40-character SHA into `REPO_REF` in `server/cloud-init-gcp.yaml` and `server/cloud-init-oracle.yaml`. Cloud-init clones `https://github.com/ateeqkhan11/outage-telemetry.git` by default (override `REPO_URL` if the commit only exists on your fork) and refuses anything that is not a 40-character SHA.
1. Confirm Ateeq's live deploy of `nimbus-app` (`3f067f9`) and start the `us-east-1` clean-data clock first.
2. Complete the `nimbus-app` `mike_region_filter` branch on your Mac before enabling any region beyond `us-east-1`.
3. Provision GCP and Oracle VMs in **shadow mode** (`PROBE_REGIONS=us-east-1`).
4. **Required before the 14-day shadow clock starts:** enable and configure the dead-man check (Step 6). The 14-day shadow period for a VM network does not start until the dead-man is deployed, enabled and configured for that network.

---

## Step 1: Google Cloud Account & `gcp` VM

1. Sign up at [cloud.google.com](https://cloud.google.com) with your credit card and create a project (e.g. `nimbusindex-probe`).
2. **Set a $1/month budget alert first:** Billing -> Budgets & alerts -> Create budget -> $1/month, email alerts at 50%, 90%, 100%.
3. **Create the VM:** Compute Engine -> VM instances -> Create instance:
   - **Name:** `nimbus-probe-gcp`
   - **Region / Zone:** `us-central1` (Iowa — never `us-west1`, which is in Oregon near AWS `us-west-2`).
   - **Machine type:** `e2-micro` (Always Free eligible).
   - **Boot disk:** Ubuntu 24.04 LTS, **Standard persistent disk** (30 GB max for Always Free — do **not** use the default Balanced persistent disk).
   - **Networking -> Network Service Tier:** **Standard** tier (do **not** use Premium tier; Standard keeps egress within the free allowance and exits Google's network closer to the VM).
   - **External IP:** Check your first bill after 24–48 hours to confirm whether Google bills ~$3.65/month for the ephemeral external IPv4.
   - **Startup / Cloud-init:** Paste `server/cloud-init-gcp.yaml` into Metadata -> `user-data` (or SSH in and run `server/setup.sh gcp` manually after cloning).
4. **Day-1 egress check:** After 24 hours of probing, check Billing -> Reports / Network egress for `nimbus-probe-gcp` and confirm monthly projected egress stays under the free allowance (~1 GB/month expected for `us-east-1`).

---

## Step 2: Oracle Cloud Account & `oracle-a` / `oracle-b` VMs

1. Sign up at [cloud.oracle.com](https://cloud.oracle.com) with your card and ID.
2. **Choose your Home Region carefully (PERMANENT — cannot be changed later):**
   - Pick **`us-phoenix-1`** or **`us-sanjose-1`**.
   - **NEVER pick `us-ashburn-1`** (same metro area as AWS `us-east-1`).
3. **Idle reclamation decision (Pay As You Go upgrade):**
   - Oracle reclaims Always Free instances that stay under 20% CPU and network utilization for 7 days, which a light probe will trigger.
   - **Decided (Michael, Dec 29, 2026):** upgrade the Oracle account to **Pay As You Go before shadow mode starts** (Oracle places a temporary ~$100 authorization hold on your card at upgrade). Whether PAYG exempts Always Free instances from idle reclamation, and whether Always Free shapes remain $0, **still has to be confirmed on Oracle's own page**. Immediately set a **$1/month budget alert** and compartment quota/spending limit.
   - Do not start the Oracle shadow period until the PAYG upgrade is done.
4. **Create TWO VMs in DIFFERENT Fault Domains:**
   - **VM 1 (`oracle-a`):** Compute -> Instances -> Create instance -> Ubuntu 24.04 -> Shape `VM.Standard.E2.1.Micro` (AMD — skip Arm A1 due to capacity errors) -> **Fault Domain 1**. Paste `server/cloud-init-oracle.yaml` (keeping `oracle-a`).
   - **VM 2 (`oracle-b`):** Same shape `VM.Standard.E2.1.Micro` -> **Fault Domain 2**. Paste `server/cloud-init-oracle.yaml` with the final line changed from `oracle-a` to `oracle-b`.

---

## Step 3: AWS Read-Only Test Credentials (One Account per Company)

To preserve independence, each company should probe its own AWS test account (read-only, limited to the 4 test resources in `us-east-1`):
1. Create (or reuse via AWS Organizations) one AWS test account for Google (`gcp`) and one for Oracle (`oracle-a` + `oracle-b`).
2. Run `infra/aws/setup.sh` / `infra/aws/targets.sh` in each test account (or attach `infra/aws/probe-policy.json` to a scoped read-only IAM user).
   - On GCP, you can optionally configure AWS IAM OIDC Workload Identity Federation later to eliminate static keys.
   - On Oracle, use a narrowly scoped IAM access key and set a calendar reminder to rotate it every 90 days.
3. **Do NOT run `infra/aws/regions_targets.sh` yet** — keep `us-west-2` and `eu-west-1` off until `nimbus-app` filters by `target` and `us-east-1` finishes its clean-data weeks.

---

## Step 4: Cloudflare R2 Bucket & Scoped Tokens

1. In Cloudflare Dashboard -> R2 -> Create bucket (e.g. `nimbus-probe-spool`).
2. Enable **Bucket Lock / retention ONLY on the `runs/` prefix**, leaving `chains/` (where `chains/<net>/head.json` is updated) **unlocked** so head updates succeed while historical minute files under `runs/` cannot be overwritten or deleted.
3. Create **three separate R2 API tokens** (one each for `gcp`, `oracle-a`, `oracle-b`) plus **one Object Read-only R2 token** for GitHub Actions `scripts/pull_r2.py`.
   - Note: Cloudflare R2 API tokens may only offer **Object Read** or **Object Read & Write** permissions (not write-only). Scope each VM token to the narrowest bucket or prefix scope offered on Cloudflare's R2 token page (e.g. per-bucket or per-prefix if supported), and confirm exact available permissions on Cloudflare's token creation page.
4. Add the GitHub Actions secrets/vars in `ateeqkhan11/outage-telemetry` (Settings -> Secrets and variables -> Actions):
   - Secrets: `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`
   - Variable: `R2_BUCKET`

---

## Step 5: Configure Each VM & Commit Public Keys

On each VM (`gcp`, `oracle-a`, `oracle-b`):
1. If you didn't use cloud-init, SSH in, clone the repo, and run:
   ```bash
   sudo bash server/setup.sh gcp       # or oracle-a / oracle-b
   ```
2. Copy the printed **public key** and commit it to `keys/<net>.pub`, and paste the printed provenance row into `keys/PROVENANCE.md` **before** starting the service.
3. Edit `/etc/nimbus-probe/env` (as root) with that VM's AWS read-only credentials (static keys, or federation mode on Google: `AWS_ROLE_ARN` plus `AWS_WEB_IDENTITY_TOKEN_FILE`) and scoped R2 API token.
4. Re-run `sudo bash server/setup.sh <net>` to validate `/etc/nimbus-probe/env`. Once validation passes, setup enables and starts both `nimbus-uploader` and `nimbus-probe` (`systemctl enable --now`). Then verify:
   ```bash
   sudo systemctl status nimbus-uploader nimbus-probe
   sudo journalctl -u nimbus-probe -n 20
   chronyc tracking
   ```
5. Confirm minute files appear in R2 and are pulled into the `data` branch by GitHub Actions in **shadow mode**.

---

## Step 6: Enable and Configure the Dead-Man Check (required before the 14-day shadow clock starts)

This step is **required**, not optional: do it before counting any day of a VM network's 14-day shadow period. The dead-man check ignores a VM network until it has a `start_date`.
1. After `gcp`, `oracle-a`, or `oracle-b` is running and uploading, note that day's UTC date.
2. In `workers/wrangler.toml`, set that network's `start_date` in `DEADMAN_MONITORED_JSON` (for example `"gcp":{"start_date":"2027-01-10","max_age_s":300}`).
3. Set `DEADMAN_HEADS_BASE_URL` to the raw URL of the data branch, bind `PROBE_R2`, and set the `DEADMAN_WEBHOOK_URL` and `DEADMAN_TOKEN` secrets.
4. Deploy the Worker with `DEADMAN_ENABLED = "1"` and confirm `GET /deadman` (with the bearer token) reports the network. Record the date this is done; the 14-day shadow clock for that network starts no earlier than this date.
5. Deploying is your action; nothing in this repo deploys it automatically.
