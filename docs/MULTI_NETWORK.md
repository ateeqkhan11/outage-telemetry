# Multi-Network & Multi-Region Architecture

This document describes how NimbusIndex adds independent always-on probe networks (Google Cloud and Oracle Cloud) and prepares for additional AWS regions (`us-west-2`, `eu-west-1`) without disturbing the frozen `us-east-1` clean-data baseline.

## 1. Independent Companies & Pooled Servers

Quorum is counted by **independent company**, never by raw server count:

| Network ID | Company | Role (Initial) | Hosting |
|---|---|---|---|
| `github` | `microsoft` | Voter | GitHub Actions |
| `cloudflare` | `cloudflare` | Voter | Cloudflare Workers |
| `aws` | `aws` | Reference (never votes) | AWS Lambda (`us-west-2`) |
| `gcp` | `google` | Shadow | Google Cloud `e2-micro` (`us-central1`) |
| `oracle-a` | `oracle` | Shadow | Oracle Cloud `VM.Standard.E2.1.Micro` (Fault Domain 1) |
| `oracle-b` | `oracle` | Shadow | Oracle Cloud `VM.Standard.E2.1.Micro` (Fault Domain 2) |

### Why `oracle-a` and `oracle-b` are separate network IDs

Oracle Always Free provides two micro VMs. Running two VMs under a single network ID would risk chain forks whenever both VMs write to the same chain head. Instead, each VM has its own network ID (`oracle-a` and `oracle-b`), its own on-server Ed25519 key, and its own hash chain. Both IDs map to company `oracle` in `probe/networks.py` and `trigger_v1_multi_network_draft.json`. Once promoted, scoring pools their usable calls into a single `oracle` company vote (~12 checks/minute across two fault domains, surviving single-VM reboots).

Azure is intentionally excluded because GitHub Actions already represents Microsoft.

## 2. Shadow Mode & Promotion Rules

- **Explicit voting list:** A network votes only when listed in `voting_networks` (currently `["github", "cloudflare"]`). All other non-reference networks run in **shadow mode**: their records are signed, uploaded to R2, pulled into the `data` branch, chain-verified, and reported in coverage metrics, but they never affect outage states, uptime, or readiness.
- **Frozen rules untouched:** Frozen rules files and their SHA-256 hashes are never modified. Explicit `voting_networks` configuration lives in `probe/networks.py` and `trigger_v1_multi_network_draft.json` until founder/actuarial sign-off.
- **Promotion bar:** A shadow network may be promoted to `voting_networks` **only after 14 consecutive days at >=95% per-minute coverage** with a valid signed chain.
- **Forward-only change log:** Every promotion is recorded as a dated change-log entry and applied **going forward only**. Historical minutes are never re-scored under a new voter set.
- **Per-minute voter attribution:** Every scored minute records which companies had usable voting data (`minute_voters` in `probe/detect.py`, surfaced in `status/latest.json` as `last_minute_voters`) so an earlier 2-company stretch is never compared as if it had 4 companies.
- **Quorum under N >= 3 companies (open founder/actuary decision):** Actuary recommends keeping the floor at 2 failing companies AND requiring failing companies to outnumber healthy companies with usable data (so a 2-2 split does not fail), written generally for N companies.

## 3. Always-On VM Runner Design

- **Cadence:** 6 wall-clock-aligned rounds per minute (10 seconds apart), matching GitHub and Cloudflare.
- **Local append-only spool:** One signed, hash-chained `.jsonl` file per minute written atomically to `/var/lib/nimbus-probe/spool`.
- **Separate uploader (`server/uploader.py`):** Drains the spool to Cloudflare R2 in strictly sorted order with exponential backoff. Updates R2 `chains/<net>/head.json` only from confirmed minute files (never ahead of uploaded files).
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
