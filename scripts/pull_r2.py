"""Copy shadow/voting VM probe results from Cloudflare R2 into the checked-out data branch.

  python scripts/pull_r2.py --store store --networks gcp,oracle-a,oracle-b [--retention-days 14]

On every pass, lists the remote files for every day inside the retention window (default 14 days,
`--retention-days` or `PULL_R2_RETENTION_DAYS`) and downloads only the files that are missing locally.
Files already present locally are not downloaded again (minute files are create-only in R2, so their bytes
do not change).

A cursor per network (`chains/<net>/pull_cursor.json`) records the oldest day from which every later pass
must keep listing. After a successful pass it is moved forward to the start of the retention window, so a
later pass after a long gap still lists the days that have since fallen out of the window. Days are never
marked permanently complete inside the window, so a file that appears late in an older day is still copied.

Then advances `chains/<net>/head.json` along the canonical chain chosen by `probe/chainpick.py`, which
follows prev/seq links (suffixed files such as `1200-5.jsonl` can be the real continuation). Only local
files from the head's day onward are parsed.

Safety properties:
  - Isolates errors per network so one failing network does not stop the others, and exits non-zero
    if any network failed.
  - Exits cleanly with status 0 when R2 environment settings are missing.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

from probe.chain import GENESIS
from probe.chainpick import load_segments, walk_chain
from probe.store import R2Store

REQUIRED_R2_ENV = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DEFAULT_RETENTION_DAYS = 14


def r2_configured(env: Mapping[str, str] = os.environ) -> bool:
    return all(bool(env.get(k, "").strip()) for k in REQUIRED_R2_ENV)


def _advance_head_linked(dst: Path, network: str) -> Optional[dict]:
    """Advance head.json along the canonical chain chosen by probe.chainpick (links, not file names)."""
    head_path = dst / "chains" / network / "head.json"
    if head_path.exists():
        cur = json.loads(head_path.read_text())
        start_seq, start_hash, start_at = int(cur["seq"]), cur["hash"], cur.get("at")
    else:
        start_seq, start_hash, start_at = 0, GENESIS, None
    # Only parse local files newer than (or in the same day as) the head.
    min_day = start_at[:10] if isinstance(start_at, str) and DAY_RE.match(start_at[:10]) else None
    segments = load_segments(dst, network, min_day=min_day)
    walk = walk_chain(segments, start_hash, start_seq)
    if walk.chain and walk.tip["seq"] > start_seq:
        head_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = head_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(walk.tip))
        tmp.replace(head_path)
        return walk.tip
    return None


def pull_network(
    remote_store,
    dst: Path,
    network: str,
    now: Optional[datetime] = None,
    retention_days: int = DEFAULT_RETENTION_DAYS,
) -> int:
    """Compare remote vs local for every day in the retention window, copy missing files, advance head."""
    now = now or datetime.now(timezone.utc)
    oldest = (now - timedelta(days=max(1, retention_days) - 1)).strftime("%Y-%m-%d")

    cursor_path = dst / "chains" / network / "pull_cursor.json"
    start = oldest
    if cursor_path.exists():
        try:
            saved = json.loads(cursor_path.read_text()).get("from_day")
            if isinstance(saved, str) and DAY_RE.match(saved) and saved < start:
                start = saved
        except (OSError, ValueError, AttributeError):
            pass

    days_by_remote: Dict[str, List[str]] = {}
    for key in sorted(remote_store.list(f"runs/{network}/")):
        parts = key.split("/")
        if len(parts) == 4 and DAY_RE.match(parts[2]) and parts[3].endswith(".jsonl") and parts[2] >= start:
            days_by_remote.setdefault(parts[2], []).append(key)

    copied = 0
    for day in sorted(days_by_remote):
        for key in sorted(days_by_remote[day]):
            out = dst / key
            if out.exists():
                continue                                       # already local: never downloaded again
            data = remote_store.get(key)
            if data is None:
                continue
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".jsonl.tmp")
            tmp.write_bytes(data)
            tmp.replace(out)
            copied += 1

    _pull_recovery(remote_store, dst, network, start)
    _advance_head_linked(dst, network)
    cursor_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cursor_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"from_day": oldest}))
    tmp.replace(cursor_path)
    return copied


def _pull_recovery(remote_store, dst: Path, network: str, start: str) -> int:
    """Copy alert markers and files saved after a quarantined break, keeping them outside canonical runs/."""
    copied = 0
    has_alert = False
    for key in sorted(remote_store.list(f"recovery/{network}/")):
        parts = key.split("/")
        if len(parts) != 4 or any(part in ("", ".", "..") for part in parts):
            continue
        if parts[2] in ("_alerts", "_gaps"):
            if not parts[3].endswith(".json"):
                continue
            if parts[2] == "_alerts":
                has_alert = True
        elif not (DAY_RE.match(parts[2]) and parts[2] >= start and parts[3].endswith(".jsonl")):
            continue
        out = dst / key
        if out.exists():
            continue
        data = remote_store.get(key)
        if data is None:
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(out)
        copied += 1
    if has_alert:
        # Mirror the current alert for the dead-man fallback, including removal by an operator.
        key = f"chains/{network}/upload_alert.json"
        data = remote_store.get(key)
        out = dst / key
        if data is None:
            if out.exists():
                out.unlink()
        elif not out.exists() or out.read_bytes() != data:
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(out.name + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(out)
    return copied


def pull_networks(
    remote_store,
    dst: Path,
    networks: Iterable[str],
    now: Optional[datetime] = None,
    retention_days: int = DEFAULT_RETENTION_DAYS,
) -> Tuple[Dict[str, int], Dict[str, str]]:
    """Pull each network independently. Returns (counts_by_net, errors_by_net)."""
    counts: Dict[str, int] = {}
    errors: Dict[str, str] = {}
    for net in networks:
        try:
            counts[net] = pull_network(remote_store, dst, net, now=now, retention_days=retention_days)
        except Exception as e:
            errors[net] = f"{type(e).__name__}: {e}"
    return counts, errors


def main(argv: Optional[List[str]] = None, env: Mapping[str, str] = os.environ) -> int:
    ap = argparse.ArgumentParser(description="Pull per-minute probe files from R2 into a local store")
    ap.add_argument("--store", default="store")
    ap.add_argument("--networks", required=True, help="comma-separated list of network names (e.g. gcp,oracle-a,oracle-b)")
    ap.add_argument("--retention-days", type=int,
                    default=int(env.get("PULL_R2_RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS))),
                    help="compare remote vs local for this many days back (default 14)")
    a = ap.parse_args(argv)
    if not r2_configured(env):
        print("pull_r2: R2 settings not configured; skipping cleanly.")
        return 0
    nets = [n.strip() for n in a.networks.split(",") if n.strip()]
    if not nets:
        return 0
    store = R2Store(dict(env))
    counts, errors = pull_networks(store, Path(a.store), nets, retention_days=a.retention_days)
    for net, n in counts.items():
        print(f"pull_r2 {net}: {n} new minute file(s)")
    if errors:
        for net, err in errors.items():
            print(f"ERROR: pull_r2 failed for {net}: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
