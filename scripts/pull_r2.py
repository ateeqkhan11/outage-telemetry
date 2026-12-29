"""Copy shadow/voting VM probe results from Cloudflare R2 into the checked-out data branch.

  python scripts/pull_r2.py --store store --networks gcp,oracle-a,oracle-b

Copies yesterday's and today's `runs/<net>/<day>/*.jsonl` files first, then writes `chains/<net>/head.json`
from the highest-seq record among the copied files (the same safe invariant as `scripts/checkpoint.py`, so
`head.json` can never point ahead of the copied minute files and trigger a mass fork-archive).

Safety properties:
  - Refuses any file whose remote bytes differ from an existing local copy (raises ValueError).
  - Exits cleanly with status 0 when R2 environment settings are missing.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional

from probe.store import R2Store

REQUIRED_R2_ENV = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")


def r2_configured(env: Mapping[str, str] = os.environ) -> bool:
    return all(bool(env.get(k, "").strip()) for k in REQUIRED_R2_ENV)


def pull_network(
    remote_store,
    dst: Path,
    network: str,
    now: Optional[datetime] = None,
) -> int:
    """Pull yesterday's and today's minute files for one network, then update head.json safely."""
    now = now or datetime.now(timezone.utc)
    days = [
        (now - timedelta(days=1)).strftime("%Y-%m-%d"),
        now.strftime("%Y-%m-%d"),
    ]
    copied = 0
    top = None

    for day in days:
        prefix = f"runs/{network}/{day}/"
        for key in sorted(remote_store.list(prefix)):
            if not key.endswith(".jsonl"):
                continue
            data = remote_store.get(key)
            if data is None:
                continue
            out = dst / key
            if out.exists():
                existing = out.read_bytes()
                if existing != data:
                    raise ValueError(f"refusing to overwrite {key}: remote bytes differ from existing local copy")
            else:
                out.parent.mkdir(parents=True, exist_ok=True)
                tmp = out.with_suffix(".jsonl.tmp")
                tmp.write_bytes(data)
                tmp.replace(out)
                copied += 1

            lines = [ln for ln in data.decode("utf-8").splitlines() if ln.strip()]
            if lines:
                first, last = json.loads(lines[0]), json.loads(lines[-1])
                if top is None or last["seq"] > top["seq"]:
                    top = {"seq": last["seq"], "hash": last["hash"], "at": first["at"]}

    if top is not None:
        head = dst / "chains" / network / "head.json"
        old = json.loads(head.read_text()) if head.exists() else {"seq": 0}
        if top["seq"] > old.get("seq", 0):
            head.parent.mkdir(parents=True, exist_ok=True)
            head.write_text(json.dumps(top))

    return copied


def pull_networks(
    remote_store,
    dst: Path,
    networks: Iterable[str],
    now: Optional[datetime] = None,
) -> Dict[str, int]:
    return {net: pull_network(remote_store, dst, net, now=now) for net in networks}


def main(argv: Optional[List[str]] = None, env: Mapping[str, str] = os.environ) -> int:
    ap = argparse.ArgumentParser(description="Pull per-minute probe files from R2 into a local store")
    ap.add_argument("--store", default="store")
    ap.add_argument("--networks", required=True, help="comma-separated list of network names (e.g. gcp,oracle-a,oracle-b)")
    a = ap.parse_args(argv)
    if not r2_configured(env):
        print("pull_r2: R2 settings not configured; skipping cleanly.")
        return 0
    nets = [n.strip() for n in a.networks.split(",") if n.strip()]
    if not nets:
        return 0
    store = R2Store(dict(env))
    counts = pull_networks(store, Path(a.store), nets)
    for net, n in counts.items():
        print(f"pull_r2 {net}: {n} new minute file(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
