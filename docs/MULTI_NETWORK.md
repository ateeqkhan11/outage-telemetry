# Multi-Network & Multi-Region Architecture

This document describes how NimbusIndex adds independent always-on probe networks (Google Cloud and Oracle Cloud) and prepares for additional AWS regions (`us-west-2`, `eu-west-1`) without disturbing the frozen `us-east-1` clean-data baseline.

## 1. Independent Companies & Pooled Servers

Quorum is counted by **independent company**, never by raw server count:

| Network ID | Company | Role (Initial) | Hosting |
|---|---|---|---|
| `github` | `microsoft` | Voter | GitHub Actions |
| `cloudflare` | `cloudflare` | Voter | Cloudflare Workers |
| `aws` | `aws` | Reference (never votes) | AWS Lambda (`us-west-2`) |
| `gcp` | `google` | Shadow | Google Cloud `e2-micro` (`us-east1`, South Carolina) |
| `oracle-a` | `oracle` | Shadow | Oracle Cloud `VM.Standard.E2.1.Micro` (Fault Domain 1) |
| `oracle-b` | `oracle` | Shadow | Oracle Cloud `VM.Standard.E2.1.Micro` (Fault Domain 2) |

### Why `oracle-a` and `oracle-b` are separate network IDs

Oracle Always Free provides two micro VMs. Running two VMs under a single network ID would risk chain forks whenever both VMs write to the same chain head. Instead, each VM has its own network ID (`oracle-a` and `oracle-b`), its own on-server Ed25519 key, and its own hash chain. Both IDs map to company `oracle` in `probe/networks.py` and `trigger_v1_multi_network_draft.json`.

- **Oracle vote rule (decided by Michael, Dec 29, 2026):** Votes are always counted by company, so Oracle is one vote. Before comparing the servers, drop any Oracle server with fewer than 5 usable calls for that service in that minute; its calls are excluded from Oracle's vote. If `oracle-a` and `oracle-b` each have at least 5 usable calls and disagree (one fails while the other is ok), Oracle's company vote for that minute is **unknown**. If only one Oracle server has at least 5 usable calls, that server decides Oracle's vote. If neither does, Oracle's vote is **unknown**. In a rolling window, each minute is filtered separately. Implemented in `probe/detect.py` before any shadow data exists. GitHub and Cloudflare scoring are unchanged.

Azure is intentionally excluded because GitHub Actions already represents Microsoft.

## 2. Shadow Mode & Promotion Rules

- **Explicit voting list:** A network votes only when listed in `voting_networks` (currently `["github", "cloudflare"]`). All other non-reference networks run in **shadow mode**: their records are signed, uploaded to R2, pulled into the `data` branch, chain-verified, and reported in coverage metrics, but they never affect outage states, uptime, or readiness.
- **Official scoring lives in `nimbus-app`:** This repository's `trigger_v1*.json` files are **not** the frozen Nov 30 (`1-2026-11-30`) or Dec 26 (`1-2026-12-26`) rules; official scoring runs in private `nimbus-app`. Neither the frozen files in `nimbus-app` nor `trigger_v1.json` / `trigger_v1_rolling.json` here are modified.
- **Tamper-evidence assumption:** Hash-chained records and public keys are **tamper-evident only if the `main` and `data` branches are branch-protected** (preventing force-pushes or silent key replacement).
- **Promotion bar:** A shadow network may be promoted to `voting_networks` **only after 14 consecutive days at >=95% per-minute coverage** with a valid signed chain.
- **Forward-only change log:** Every promotion is recorded as a dated change-log entry and applied **going forward only**. Historical minutes are never re-scored under a new voter set.
- **Per-minute voter attribution:** Every scored minute records which companies had usable voting data (`minute_voters` in `probe/detect.py`, surfaced in `status/latest.json` as `last_minute_voters`) so an earlier 2-company stretch is never compared as if it had 4 companies.
- **Quorum with 3 or more companies:** **PROPOSED, needs Michael's dated approval before first promotion; not implemented.** a service-minute is down only when at least 2 companies fail **and** the failing companies outnumber the working companies with usable data (so a 2-2 split is not down). A minute with only 1 company reporting is unknown.

## 3. Always-On VM Runner Design

> **Status note:** `server/runner.py` is implemented on this branch (approved by Michael on Dec 29, 2026), and `server/setup.sh` enables and starts `nimbus-probe.service` once `/etc/nimbus-probe/env` passes validation. `server/uploader.py`, `server/setup.sh`, `server/wait_chrony.sh`, systemd units, cloud-init, and `probe/detect.py` chrony filtering are implemented.

- **Cadence:** 6 wall-clock-aligned rounds per minute (10 seconds apart), matching GitHub and Cloudflare.
- **Local append-only spool:** One signed, hash-chained `.jsonl` file per minute written atomically to `/var/lib/nimbus-probe/spool`.
- **Separate uploader (`server/uploader.py`):** Drains the spool to Cloudflare R2 in strictly sorted order with exponential backoff. Updates R2 `chains/<net>/head.json` only from confirmed minute files (never ahead of uploaded files).
- **Corrupt spool files:** `server/uploader.py` moves a corrupt file to the local `quarantine/<net>/<day>/` directory and writes an alert marker locally and to R2 at `chains/<net>/upload_alert.json`. The dead-man check in `workers/src/deadman.js` reports this alert. Later valid files are uploaded unchanged under `recovery/<net>/<day>/`, with a gap marker under `recovery/<net>/_gaps/`; undecided forks are still held. `scripts/pull_r2.py` copies these into the data branch outside `runs/`. The canonical head does not advance across the break. After investigating, an operator may remove `chains/<net>/upload_alert.json` from R2 to clear the alert; the individual alert and gap records remain. Deploying the updated Worker is required for the immediate dead-man alert.
- **Reboot & gap handling:** Resumes from the local chain head and writes an explicit signed `GAP_MARKER` record for missed minutes. Never backfills probe results.
- **Clock integrity:** Queries `chronyc tracking` every round and records `clock_synced` (bool) and `clock_offset_ms` (integer ms). Any round where chrony is unsynced or `|clock_offset_ms| > 1000` is marked unusable and ignored by `probe/detect.py`.
- **Watchdog & dead-man check:** systemd `WatchdogSec` monitors local liveness; `workers/src/deadman.js` flags any shadow or voting network silent for >5 minutes.
- **No AWS dependencies:** DNS (`1.1.1.1`, `8.8.8.8`, `9.9.9.9`), NTP (provider local NTP + `pool.ntp.org` + `time.cloudflare.com`), and scheduling (systemd) do not depend on AWS.

## 4. Multi-Region Readiness (Off by Default)

- `PROBE_REGIONS` defaults to `us-east-1`, keeping default records byte-identical.
- When multiple regions are enabled later, all regions share the network's single chain and per-minute file path; each record's signed `target` field identifies its region.
- `probe/detect.py`, `probe/status.py`, and `probe/daily.py` filter strictly by `target` (treating only records that genuinely lack the `target` field as `us-east-1`).
- **Why `us-west-2` and `eu-west-1` stay OFF for now:**
  1. The private `nimbus-app` must also add a `region` column / primary key component and filter by `target` before any non-`us-east-1` records are collected.
  2. Each region requires its own separate 14-day clean-data clock and track record (never pooled with `us-east-1`).
  3. Before `us-west-2` is judged, the AWS reference probe in `us-west-2` cannot serve as the reference for `us-west-2` itself (add a reference outside `us-west-2`), and verify no probe trigger depends on `us-west-2`.
