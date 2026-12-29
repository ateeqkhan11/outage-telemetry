"""Copy shadow/voting VM probe results from Cloudflare R2 into the checked-out data branch.

  python scripts/pull_r2.py --store store --networks gcp,oracle-a,oracle-b

Pulls every remote day that is not yet marked fully pulled in `chains/<net>/pull_r2_state.json`
(always re-checking yesterday and today UTC), then advances `chains/<net>/head.json` ONLY along
non-fork canonical minute files (`HHMM.jsonl`) whose `prev` links back to the current local head
(or `GENESIS` when no local head exists). Fork files (e.g. `1159-101.jsonl`) and disconnected
records can never become the head.

Safety properties:
  - Refuses any file whose remote bytes differ from an existing local copy (raises ValueError).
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
from probe.store import R2Store

REQUIRED_R2_ENV = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
CANONICAL_MINUTE_RE = re.compile(r"^\d{4}\.jsonl$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def r2_configured(env: Mapping[str, str] = os.environ) -> bool:
    return all(bool(env.get(k, "").strip()) for k in REQUIRED_R2_ENV)


def is_fork_filename(name: str) -> bool:
    """Return True for fork filenames such as '1159-101.jsonl' (anything not canonical 'HHMM.jsonl')."""
    return not bool(CANONICAL_MINUTE_RE.match(name))


def _load_state(dst: Path, network: str) -> dict:
    p = dst / "chains" / network / "pull_r2_state.json"
    if not p.exists():
        return {"pulled_days": []}
    return json.loads(p.read_text())


def _save_state(dst: Path, network: str, state: dict) -> None:
    p = dst / "chains" / network / "pull_r2_state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp.replace(p)


def _advance_head_linked(dst: Path, network: str) -> Optional[dict]:
    """Walk canonical (non-fork) minute files forward from the current head (or GENESIS).

    Only advances along records that form an unbroken `prev` + `seq` link from the current head
    (or GENESIS when no local head exists). Fork files (e.g. 1159-101.jsonl) are never eligible.
    """
    head_path = dst / "chains" / network / "head.json"
    if head_path.exists():
        cur = json.loads(head_path.read_text())
        cur_seq, cur_hash, cur_at = int(cur["seq"]), cur["hash"], cur.get("at")
    else:
        cur_seq, cur_hash, cur_at = 0, GENESIS, None

    runs_root = dst / "runs" / network
    if not runs_root.exists():
        return None

    # Index canonical minute files by (first_prev, first_seq) after verifying internal continuity.
    by_link: Dict[Tuple[str, int], Tuple[int, str, str]] = {}
    for f in sorted(runs_root.glob("*/*.jsonl")):
        if is_fork_filename(f.name):
            continue
        lines = [ln for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not lines:
            continue
        try:
            recs = [json.loads(ln) for ln in lines]
        except json.JSONDecodeError:
            continue
        valid = True
        for i in range(1, len(recs)):
            if recs[i].get("prev") != recs[i - 1].get("hash") or recs[i].get("seq") != recs[i - 1].get("seq", -1) + 1:
                valid = False
                break
        if not valid:
            continue
        first, last = recs[0], recs[-1]
        link = (first.get("prev"), first.get("seq"))
        if link not in by_link:
            by_link[link] = (int(last["seq"]), last["hash"], first.get("at"))

    start_seq = cur_seq
    while (cur_hash, cur_seq + 1) in by_link:
        next_seq, next_hash, next_at = by_link[(cur_hash, cur_seq + 1)]
        cur_seq, cur_hash, cur_at = next_seq, next_hash, next_at

    if cur_seq > start_seq:
        new_head = {"seq": cur_seq, "hash": cur_hash, "at": cur_at}
        head_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = head_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(new_head))
        tmp.replace(head_path)
        return new_head
    return None


def pull_network(
    remote_store,
    dst: Path,
    network: str,
    now: Optional[datetime] = None,
) -> int:
    """Pull all unpulled remote days (plus yesterday & today) for one network, then advance head safely."""
    now = now or datetime.now(timezone.utc)
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    today = now.strftime("%Y-%m-%d")
    always_check = {yesterday, today}

    state = _load_state(dst, network)
    pulled_days = set(state.get("pulled_days", []))

    all_remote_keys = sorted(remote_store.list(f"runs/{network}/"))
    days_by_remote: Dict[str, List[str]] = {}
    for key in all_remote_keys:
        parts = key.split("/")
        if len(parts) == 4 and DAY_RE.match(parts[2]) and parts[3].endswith(".jsonl"):
            days_by_remote.setdefault(parts[2], []).append(key)

    days_to_pull = sorted(
        d for d in days_by_remote if (d not in pulled_days or d in always_check)
    )

    copied = 0
    for day in days_to_pull:
        for key in sorted(days_by_remote[day]):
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
        if day < yesterday:
            pulled_days.add(day)

    _advance_head_linked(dst, network)
    _save_state(dst, network, {"pulled_days": sorted(pulled_days)})
    return copied


def pull_networks(
    remote_store,
    dst: Path,
    networks: Iterable[str],
    now: Optional[datetime] = None,
) -> Tuple[Dict[str, int], Dict[str, str]]:
    """Pull each network independently. Returns (counts_by_net, errors_by_net)."""
    counts: Dict[str, int] = {}
    errors: Dict[str, str] = {}
    for net in networks:
        try:
            counts[net] = pull_network(remote_store, dst, net, now=now)
        except Exception as e:
            errors[net] = f"{type(e).__name__}: {e}"
    return counts, errors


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
    counts, errors = pull_networks(store, Path(a.store), nets)
    for net, n in counts.items():
        print(f"pull_r2 {net}: {n} new minute file(s)")
    if errors:
        for net, err in errors.items():
            print(f"ERROR: pull_r2 failed for {net}: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
