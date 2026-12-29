"""Separate spool uploader: drains signed minute files from the local spool to R2 in order.

  python -m server.uploader --network gcp --spool /var/lib/nimbus-probe/spool

Safety properties:
  - No R2 reads for head tracking: keeps local `last_confirmed_top.<net>.json` and
    `last_head_written.<net>.json`, advancing R2 `chains/<net>/head.json` whenever the
    confirmed top advances and retrying failed head writes on the next pass.
  - Uploads minute files create-only (`If-None-Match: *`), treating identical bytes already
    present as success.
  - Skips files modified within the last 5 seconds (avoiding races with writers).
  - Validates JSON structure and chain links before uploading; quarantines corrupt files with
    an alert log so they never silently block subsequent minutes.
  - fsyncs the append-only upload ledger on every confirmed file.
  - Prunes local spool files confirmed uploaded and older than 7 days, and warns at >=80% disk
    usage; never deletes anything not yet confirmed uploaded.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Callable, List, Optional, Set, Tuple

from probe.chain import GENESIS
from probe.chainpick import load_segments, walk_chain
from probe.store import R2Store

MIN_FILE_AGE_S = 5.0
PRUNE_AGE_S = 7 * 86400
DISK_WARN_PCT = 80.0


def sd_notify(state: str) -> bool:
    """Send a systemd readiness/watchdog message if NOTIFY_SOCKET is configured."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(state.encode("ascii"), addr)
        return True
    except OSError:
        return False


def _load_uploaded(ledger: Path) -> Set[str]:
    if not ledger.exists():
        return set()
    return {line.strip() for line in ledger.read_text().splitlines() if line.strip()}


def _record_uploaded(ledger: Path, rel: str) -> None:
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as f:
        f.write(rel + "\n")
        f.flush()
        os.fsync(f.fileno())


def _write_json_fsync(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def _read_json(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _quarantine(spool_dir: Path, network: str, file_path: Path, reason: str) -> Path:
    q_dir = spool_dir / "quarantine" / network / file_path.parent.name
    q_dir.mkdir(parents=True, exist_ok=True)
    dest = q_dir / file_path.name
    shutil.move(str(file_path), str(dest))
    print(f"ALERT: quarantined corrupt spool file {file_path} -> {dest} ({reason})", file=sys.stderr, flush=True)
    return dest


def _check_disk_usage(spool_dir: Path, disk_usage_fn=shutil.disk_usage) -> float:
    usage = disk_usage_fn(str(spool_dir))
    pct = (100.0 * usage.used / usage.total) if usage.total else 0.0
    if pct >= DISK_WARN_PCT:
        print(f"WARNING: spool disk usage at {pct:.1f}% (>= {DISK_WARN_PCT:.0f}%) on {spool_dir}", file=sys.stderr, flush=True)
    return pct


def prune_old_uploaded(
    network: str,
    spool_dir: Path,
    done: Set[str],
    now: float,
    max_age_s: float = PRUNE_AGE_S,
) -> int:
    """Delete local spool files that are BOTH confirmed uploaded AND older than max_age_s."""
    runs_root = spool_dir / "runs" / network
    if not runs_root.exists():
        return 0
    removed = 0
    for f in sorted(runs_root.glob("*/*.jsonl")):
        rel = f.relative_to(spool_dir).as_posix()
        if rel not in done:
            continue
        try:
            age = now - f.stat().st_mtime
        except FileNotFoundError:
            continue
        if age > max_age_s:
            f.unlink()
            removed += 1
    return removed


def _confirmed_from_ledger(spool_dir: Path, network: str, done: Set[str]) -> Optional[dict]:
    """Tip of the canonical chain among the files the ledger says were uploaded (used when the state file is missing)."""
    segs = [s for s in load_segments(spool_dir, network) if s.rel in done]
    if not segs:
        return None
    walk = walk_chain(segs)
    return walk.tip if walk.chain else None


def drain_once(
    network: str,
    spool_dir: Path,
    remote_store,
    notify_fn: Callable[[str], bool] = sd_notify,
    now_fn: Callable[[], float] = time.time,
    min_age_s: float = MIN_FILE_AGE_S,
    prune_age_s: float = PRUNE_AGE_S,
    disk_usage_fn=shutil.disk_usage,
) -> int:
    """Upload pending minute files for `network` in canonical chain order; return count uploaded."""
    spool_dir = Path(spool_dir)
    spool_dir.mkdir(parents=True, exist_ok=True)
    now = now_fn()
    _check_disk_usage(spool_dir, disk_usage_fn=disk_usage_fn)

    ledger = spool_dir / f"uploaded.{network}.txt"
    top_state_path = spool_dir / f"last_confirmed_top.{network}.json"
    written_head_path = spool_dir / f"last_head_written.{network}.json"

    done = _load_uploaded(ledger)
    confirmed_top = _read_json(top_state_path)
    if confirmed_top is None:
        confirmed_top = _confirmed_from_ledger(spool_dir, network, done)
    written_head = _read_json(written_head_path) or {"seq": 0}

    segments = load_segments(spool_dir, network)
    by_rel = {s.rel: s for s in segments}
    uploaded = 0
    quarantined: Set[str] = set()

    # Corrupt files (bad JSON / structure) are quarantined wherever they sit; they carry no usable links.
    for s in segments:
        if s.ok or s.rel in done:
            continue
        try:
            if now - s.path.stat().st_mtime < min_age_s:
                continue
        except FileNotFoundError:
            continue
        _quarantine(spool_dir, network, s.path, s.error or "corrupt")
        quarantined.add(s.rel)

    start_hash = confirmed_top["hash"] if confirmed_top else GENESIS
    start_seq = int(confirmed_top["seq"]) if confirmed_top else 0
    walk = walk_chain([s for s in segments if s.rel not in quarantined], start_hash, start_seq)
    if walk.held:
        print(f"{network}: holding undecided sibling files {[s.rel for s in walk.held]} until a later minute links back",
              flush=True)

    for seg in walk.chain:
        if seg.rel in done:
            continue
        try:
            mtime = seg.path.stat().st_mtime
        except FileNotFoundError:
            break
        if now - mtime < min_age_s:
            break  # too young: stop the pass here rather than skipping ahead in the chain
        data = seg.path.read_bytes()
        if hasattr(remote_store, "put_if_absent"):
            remote_store.put_if_absent(seg.rel, data)
        else:
            remote_store.put(seg.rel, data)
        _record_uploaded(ledger, seg.rel)
        done.add(seg.rel)
        uploaded += 1
        confirmed_top = seg.head()
        _write_json_fsync(top_state_path, confirmed_top)
        notify_fn("WATCHDOG=1")

    # Abandoned siblings and files that do not link are left in place (never quarantined for being a sibling).

    # Write R2 head with NO R2 reads; retry on next pass if a previous head write failed.
    if confirmed_top is not None and confirmed_top["seq"] > written_head.get("seq", 0):
        head_key = f"chains/{network}/head.json"
        remote_store.put(head_key, json.dumps(confirmed_top).encode("utf-8"))
        _write_json_fsync(written_head_path, confirmed_top)

    prune_old_uploaded(network, spool_dir, done, now=now, max_age_s=prune_age_s)
    notify_fn("WATCHDOG=1")
    return uploaded


def serve_forever(
    network: str,
    spool_dir: Path,
    remote_store,
    poll_s: float = 5.0,
    max_backoff_s: float = 60.0,
    sleep: Callable[[float], None] = time.sleep,
    notify_fn: Callable[[str], bool] = sd_notify,
) -> None:
    stop = [False]

    def _stop(_signum, _frame):
        stop[0] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    notify_fn("READY=1")
    backoff = poll_s
    while not stop[0]:
        try:
            n = drain_once(network, spool_dir, remote_store, notify_fn=notify_fn)
            if n:
                print(f"{network}: uploaded {n} minute file(s) to R2", flush=True)
            backoff = poll_s
        except Exception as e:
            print(f"{network}: upload error ({type(e).__name__}: {e}); retrying in {backoff:.0f}s", flush=True)
            notify_fn("WATCHDOG=1")
            sleep(backoff)
            backoff = min(max_backoff_s, backoff * 2)
            continue
        sleep(poll_s)


def main(argv: Optional[list] = None) -> None:
    ap = argparse.ArgumentParser(description="Drain local probe spool to R2 in order")
    ap.add_argument("--network", default=os.environ.get("PROBE_NETWORK"), required=not os.environ.get("PROBE_NETWORK"))
    ap.add_argument("--spool", default=os.environ.get("PROBE_SPOOL_DIR", "/var/lib/nimbus-probe/spool"))
    ap.add_argument("--poll", type=float, default=float(os.environ.get("UPLOAD_POLL_SECONDS", "5")))
    ap.add_argument("--once", action="store_true", help="drain once and exit")
    a = ap.parse_args(argv)
    store = R2Store()
    if a.once:
        n = drain_once(a.network, Path(a.spool), store)
        print(f"{a.network}: uploaded {n} minute file(s)")
    else:
        serve_forever(a.network, Path(a.spool), store, poll_s=a.poll)


if __name__ == "__main__":
    main()
