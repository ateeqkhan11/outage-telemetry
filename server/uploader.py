"""Separate spool uploader: drains signed minute files from the local spool to R2 in canonical chain order.

  python -m server.uploader --network gcp --spool /var/lib/nimbus-probe/spool

Safety properties:
  - Files are ordered by the chain (probe.chainpick, following prev/seq links), never by file name.
    Suffixed siblings (HHMM-<seq>.jsonl) are treated like HHMM.jsonl; undecided siblings are held.
  - No R2 reads for head tracking: the last confirmed top is rebuilt from the upload ledger on every
    pass, and R2 chains/<net>/head.json is written whenever the confirmed top advances (a failed head
    write is retried on the next pass).
  - Uploads minute files create-only (If-None-Match: *), treating identical bytes already present as success.
  - Stops the pass at the first file that is younger than 5 seconds (never skips past it).
  - Quarantines only a file that is itself corrupt JSON or fails its signature/hash. A real chain break
    stops the pass with an ALERT and never quarantines the files after the break.
  - fsyncs the append-only upload ledger on every confirmed file.
  - Prunes local spool files confirmed uploaded and older than 7 days, always keeping the newest uploaded
    file and the local head; warns at >=80% disk usage; never deletes anything not yet confirmed uploaded.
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
from typing import Callable, Dict, List, Optional, Set

from probe.chain import GENESIS, load_private, load_public, public_b64, verify
from probe.chainpick import Segment, load_segments, parse_segment, walk_chain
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


def load_verify_key(network: str, env=os.environ):
    """Public key used to check signatures: PROBE_PUBLIC_KEY_FILE, keys/<net>.pub, or derived from the signing key."""
    p = env.get("PROBE_PUBLIC_KEY_FILE", "").strip()
    if p and Path(p).is_file():
        return load_public(Path(p).read_text().strip())
    repo_pub = Path(__file__).resolve().parent.parent / "keys" / f"{network}.pub"
    if repo_pub.is_file():
        return load_public(repo_pub.read_text().strip())
    kf = env.get("PROBE_SIGNING_KEY_FILE", "").strip()
    if kf and Path(kf).is_file():
        return load_public(public_b64(load_private(Path(kf).read_text().strip())))
    return None


def _load_uploaded_order(ledger: Path) -> List[str]:
    if not ledger.exists():
        return []
    out: List[str] = []
    seen: Set[str] = set()
    for line in ledger.read_text().splitlines():
        rel = line.strip()
        if rel and rel not in seen:          # O(1) membership
            seen.add(rel)
            out.append(rel)
    return out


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


def _signature_problem(seg: Segment, pub) -> Optional[str]:
    if pub is None or not seg.ok:
        return None
    problems = verify(seg.records, pub)
    # Link problems against the previous file are chain questions, not corruption of this file.
    bad = [p for p in problems if "does not link" not in p and "sequence jumps" not in p]
    return "; ".join(bad[:3]) if bad else None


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


def rebuild_confirmed_top(spool_dir: Path, network: str, uploaded_order: List[str],
                          segments: List[Segment]) -> Optional[dict]:
    """Rebuild the last confirmed top from the ledger.

    Uses the ledger entries whose files are still present. If older uploaded files were pruned, the walk
    starts from the earliest remaining uploaded file's own start instead of GENESIS.
    """
    done = set(uploaded_order)
    ups = [s for s in segments if s.ok and s.rel in done]
    if not ups:
        return None
    by_rel = {s.rel: s for s in ups}
    walk = walk_chain(ups)
    if walk.chain:
        return walk.tip
    # The chain start was pruned: begin at the earliest remaining uploaded file (ledger order).
    for rel in uploaded_order:
        s = by_rel.get(rel)
        if s is None:
            continue
        w = walk_chain(ups, s.first["prev"], int(s.first["seq"]) - 1)
        if w.chain:
            return w.tip
    return None


def prune_old_uploaded(
    network: str,
    spool_dir: Path,
    uploaded_order: List[str],
    now: float,
    max_age_s: float = PRUNE_AGE_S,
) -> int:
    """Delete confirmed-uploaded spool files older than max_age_s, keeping the newest uploaded file and local head."""
    spool_dir = Path(spool_dir)
    runs_root = spool_dir / "runs" / network
    if not runs_root.exists() or not uploaded_order:
        return 0
    keep: Set[str] = {uploaded_order[-1]}                     # newest uploaded file (ledger order)
    head_path = spool_dir / "chains" / network / "head.json"  # local head written by the runner: never deleted
    if head_path.exists():
        try:
            head_hash = json.loads(head_path.read_text()).get("hash")
        except (OSError, json.JSONDecodeError):
            head_hash = None
        head_minute = None
        try:
            head_minute = json.loads(head_path.read_text()).get("minute")
        except (OSError, json.JSONDecodeError):
            head_minute = None
        if head_hash:
            if isinstance(head_minute, str) and len(head_minute) >= 16:
                day, hhmm = head_minute[:10], head_minute[11:16].replace(":", "")
                candidates = sorted((runs_root / day).glob(f"{hhmm}*.jsonl"))
            else:
                candidates = sorted(runs_root.glob("*/*.jsonl"))
            for f in candidates:
                s = parse_segment(f, f.relative_to(spool_dir).as_posix())
                if s.ok and s.last.get("hash") == head_hash:
                    keep.add(s.rel)
    done = set(uploaded_order)
    removed = 0
    for f in sorted(runs_root.glob("*/*.jsonl")):
        rel = f.relative_to(spool_dir).as_posix()
        if rel not in done or rel in keep:
            continue
        try:
            age = now - f.stat().st_mtime
        except FileNotFoundError:
            continue
        if age > max_age_s:
            f.unlink()
            removed += 1
    return removed


def _mtime(p: Path) -> Optional[float]:
    try:
        return p.stat().st_mtime
    except FileNotFoundError:
        return None


def drain_once(
    network: str,
    spool_dir: Path,
    remote_store,
    notify_fn: Callable[[str], bool] = sd_notify,
    now_fn: Callable[[], float] = time.time,
    min_age_s: float = MIN_FILE_AGE_S,
    prune_age_s: float = PRUNE_AGE_S,
    disk_usage_fn=shutil.disk_usage,
    pub=None,
) -> int:
    """Upload pending minute files for `network` in canonical chain order; return count uploaded."""
    spool_dir = Path(spool_dir)
    spool_dir.mkdir(parents=True, exist_ok=True)
    now = now_fn()
    _check_disk_usage(spool_dir, disk_usage_fn=disk_usage_fn)
    if pub is None:
        pub = load_verify_key(network)

    ledger = spool_dir / f"uploaded.{network}.txt"
    written_head_path = spool_dir / f"last_head_written.{network}.json"
    top_state_path = spool_dir / f"last_confirmed_top.{network}.json"

    uploaded_order = _load_uploaded_order(ledger)
    done = set(uploaded_order)

    # Pending queue: only files not yet in the ledger are read and verified, each once per pass.
    # Already-uploaded files are not re-read or re-verified.
    segments: List[Segment] = []
    base = spool_dir / "runs" / network
    pending_files = sorted(base.glob("*/*.jsonl")) if base.exists() else []
    for i, f in enumerate(pending_files):
        if i % 200 == 0:
            notify_fn("WATCHDOG=1")          # long scans must not starve the watchdog
        rel = f.relative_to(spool_dir).as_posix()
        if rel in done:
            continue
        seg = parse_segment(f, rel)
        reason = seg.error if not seg.ok else _signature_problem(seg, pub)
        if reason:
            m = _mtime(f)
            if m is not None and now - m >= min_age_s:
                _quarantine(spool_dir, network, f, reason)
                continue
        segments.append(seg)

    # Durable confirmed top, written after every confirmed upload. The ledger stays the source of truth:
    # the newest ledger entry's file (kept by pruning) is read once to confirm or rebuild the top, so a
    # restart with a lost or stale top file recovers from the ledger without re-reading the whole spool.
    confirmed_top = _read_json(top_state_path)
    if uploaded_order:
        newest = spool_dir / uploaded_order[-1]
        if newest.exists():
            seg = parse_segment(newest, uploaded_order[-1])
            if seg.ok:
                top = seg.head()
                if confirmed_top is None or confirmed_top.get("hash") != top["hash"]:
                    confirmed_top = top
        elif confirmed_top is None:
            confirmed_top = rebuild_confirmed_top(spool_dir, network, uploaded_order, load_segments(spool_dir, network))
    elif confirmed_top is not None and int(confirmed_top.get("seq", 0)) != 0:
        confirmed_top = None                                   # empty ledger: nothing confirmed
    written_head = _read_json(written_head_path) or {"seq": 0}
    uploaded = 0

    while True:
        start_hash = confirmed_top["hash"] if confirmed_top else GENESIS
        start_seq = int(confirmed_top["seq"]) if confirmed_top else 0
        walk = walk_chain(segments, start_hash, start_seq)
        if walk.held:
            print(f"{network}: holding undecided sibling files {[s.rel for s in walk.held]} until a later minute links back",
                  flush=True)
        progressed = False
        stopped = False
        for seg in walk.chain:
            if seg.rel in done:
                continue
            m = _mtime(seg.path)
            if m is None:
                stopped = True
                break
            if now - m < min_age_s:
                stopped = True  # too young: stop the pass here, never skip past it
                break
            data = seg.path.read_bytes()
            if hasattr(remote_store, "put_if_absent"):
                remote_store.put_if_absent(seg.rel, data)
            else:
                remote_store.put(seg.rel, data)
            _record_uploaded(ledger, seg.rel)
            uploaded_order.append(seg.rel)
            done.add(seg.rel)
            uploaded += 1
            confirmed_top = seg.head()
            _write_json_fsync(top_state_path, confirmed_top)
            progressed = True
            notify_fn("WATCHDOG=1")
        if stopped or not progressed:
            if not stopped and not walk.held:
                tip_seq = int(confirmed_top["seq"]) if confirmed_top else 0
                ahead = [s.rel for s in segments if s.ok and s.rel not in done and int(s.first["seq"]) > tip_seq]
                if ahead:
                    print(f"ALERT: {network}: chain break after seq {tip_seq}; files not linked to the chain were left "
                          f"in place (not quarantined): {sorted(ahead)}", file=sys.stderr, flush=True)
            break

    # Write R2 head with NO R2 reads; retry on next pass if a previous head write failed.
    if confirmed_top is not None and int(confirmed_top["seq"]) > int(written_head.get("seq", 0)):
        remote_store.put(f"chains/{network}/head.json", json.dumps(confirmed_top).encode("utf-8"))
        _write_json_fsync(written_head_path, confirmed_top)

    prune_old_uploaded(network, spool_dir, uploaded_order, now=now, max_age_s=prune_age_s)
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
