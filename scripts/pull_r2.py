"""Copy shadow/voting VM probe results from Cloudflare R2 into the checked-out data branch.

  python scripts/pull_r2.py --store store --networks gcp,oracle-a,oracle-b [--retention-days 14]

On every pass, lists the remote files for every day inside the retention window (default 14 days,
`--retention-days` or `PULL_R2_RETENTION_DAYS`) and downloads only the files that are missing locally.
Files already present locally are compared with the size and ETag (or SHA-256) returned by the listing,
without downloading them again. On a mismatch the network is refused with an ALERT; the local file, head
and cursor are left unchanged.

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
import hashlib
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


MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")


class PullMismatch(ValueError):
    pass


def _metadata(remote_store, prefix: str) -> Optional[dict]:
    fn = getattr(remote_store, "list_metadata", None)
    if callable(fn):
        return fn(prefix)
    return None


def _mismatch(data: bytes, meta: dict) -> Optional[str]:
    """Describe a metadata mismatch; None means the available metadata matches."""
    size = meta.get("size")
    if size is not None and len(data) != int(size):
        return f"size local {len(data)} != remote {size}"
    sha = meta.get("sha256")
    if sha and hashlib.sha256(data).hexdigest() != str(sha).lower():
        return "SHA-256 differs"
    etag = str(meta.get("etag") or "").strip('"')
    if MD5_RE.match(etag):
        if hashlib.md5(data).hexdigest() != etag.lower():
            return "MD5 differs from remote ETag"
    return None


def _has_checksum(meta: dict) -> bool:
    return bool(meta.get("sha256")) or bool(MD5_RE.match(str(meta.get("etag") or "").strip('"')))


def _check_existing(remote_store, dst: Path, key: str, meta: Optional[dict]) -> Optional[str]:
    local = (dst / key).read_bytes()
    if meta is not None:
        problem = _mismatch(local, meta)
        if problem:
            return problem
        if _has_checksum(meta):
            return None
    # No usable checksum in the listing: download only this object rather than silently skipping the check.
    remote = remote_store.get(key)
    if remote is not None and remote != local:
        return "remote bytes differ"
    return None


def _refuse(dst: Path, network: str, problems: List[dict]) -> None:
    for item in problems:
        print(f"ALERT: pull_r2 {network}: refusing {item['file']}: local copy differs from remote "
              f"({item['problem']}); local file kept", file=sys.stderr, flush=True)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::error::pull_r2 {network}: {len(problems)} local file(s) differ from remote; "
              f"network refused", file=sys.stderr, flush=True)
    path = dst / "chains" / network / "pull_alert.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    marker = {"type": "PULL_MISMATCH_ALERT", "network": network, "active": True, "files": problems}
    data = json.dumps(marker, sort_keys=True)
    if not path.exists() or path.read_text() != data:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(data)
        tmp.replace(path)
    raise PullMismatch(
        "refusing to overwrite or advance: remote bytes differ from existing local copy: "
        + ", ".join(f"{item['file']} ({item['problem']})" for item in problems)
    )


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

    metadata = _metadata(remote_store, f"runs/{network}/")
    keys = metadata if metadata is not None else remote_store.list(f"runs/{network}/")
    days_by_remote: Dict[str, List[str]] = {}
    for key in sorted(keys):
        parts = key.split("/")
        if len(parts) == 4 and DAY_RE.match(parts[2]) and parts[3].endswith(".jsonl") and parts[2] >= start:
            days_by_remote.setdefault(parts[2], []).append(key)

    # Check every existing file first, so a mismatch refuses this network before copying more files.
    problems: List[dict] = []
    for day in sorted(days_by_remote):
        for key in sorted(days_by_remote[day]):
            if (dst / key).exists():
                meta = metadata.get(key) if metadata is not None else None
                problem = _check_existing(remote_store, dst, key, meta)
                if problem:
                    problems.append({"file": key, "problem": problem})
    if problems:
        _refuse(dst, network, problems)

    copied = 0
    for day in sorted(days_by_remote):
        for key in sorted(days_by_remote[day]):
            out = dst / key
            if out.exists():
                continue                                       # already local: checked with listing metadata
            data = remote_store.get(key)
            if data is None:
                continue
            if metadata is not None:
                problem = _mismatch(data, metadata.get(key) or {})
                if problem:
                    _refuse(dst, network, [{"file": key, "problem": "download: " + problem}])
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".jsonl.tmp")
            tmp.write_bytes(data)
            tmp.replace(out)
            copied += 1

    _pull_recovery(remote_store, dst, network, start)
    _advance_head_linked(dst, network)
    alert_path = dst / "chains" / network / "pull_alert.json"
    if alert_path.exists():
        alert_path.unlink()
    cursor_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cursor_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"from_day": oldest}))
    tmp.replace(cursor_path)
    return copied


def _pull_recovery(remote_store, dst: Path, network: str, start: str) -> int:
    """Copy alert markers and files saved after a quarantined break, keeping them outside canonical runs/."""
    copied = 0
    has_alert = False
    problems: List[dict] = []
    metadata = _metadata(remote_store, f"recovery/{network}/")
    keys = metadata if metadata is not None else remote_store.list(f"recovery/{network}/")
    for key in sorted(keys):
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
            meta = metadata.get(key) if metadata is not None else None
            problem = _check_existing(remote_store, dst, key, meta)
            if problem:
                problems.append({"file": key, "problem": problem})
            continue
        data = remote_store.get(key)
        if data is None:
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(out)
        copied += 1
    if problems:
        _refuse(dst, network, problems)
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
