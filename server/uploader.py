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
  - Quarantines only a file that is itself corrupt JSON or fails its signature/hash, and writes a durable
    gap/alert marker locally and to R2 (chains/<net>/upload_alert.json), which the dead-man check reports.
    Later valid files after such a break are uploaded unchanged to recovery/<net>/..., following their own
    prev/seq links. The canonical head never advances across the break. A chain break without a quarantined
    file stops the pass with an ALERT. Files after a break are never quarantined for that break.
  - fsyncs the append-only upload ledger on every confirmed file.
  - Prunes local spool files confirmed uploaded and older than 7 days, always keeping the newest uploaded
    file and the local head; warns at >=80% disk usage; never deletes anything not yet confirmed uploaded.
"""
from __future__ import annotations

import argparse
import hashlib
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
    if not seg.ok:
        return None
    for r in seg.records:
        if not isinstance(r.get("hash"), str) or not isinstance(r.get("prev"), str):
            return "record hash or prev is not a string"
    if pub is None:
        return None
    try:
        problems = verify(seg.records, pub)
    except (TypeError, ValueError, AttributeError) as e:
        return f"record cannot be checked: {e}"
    # Link problems against the previous file are chain questions, not corruption of this file.
    bad = [p for p in problems if "does not link" not in p and "sequence jumps" not in p]
    return "; ".join(bad[:3]) if bad else None


def _json_bytes(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _put_new(remote_store, key: str, data: bytes) -> None:
    if hasattr(remote_store, "put_if_absent"):
        remote_store.put_if_absent(key, data)
    else:
        remote_store.put(key, data)


def _write_alert_marker(spool_dir: Path, network: str, file_path: Path, rel: str, reason: str) -> dict:
    try:
        raw = file_path.read_bytes()
    except OSError:
        raw = b""
    digest = hashlib.sha256(raw).hexdigest()
    ident = hashlib.sha256((rel + "\0" + digest).encode("utf-8")).hexdigest()[:24]
    marker: dict = {
        "type": "UPLOAD_GAP_ALERT", "id": ident, "network": network, "file": rel,
        "reason": reason, "sha256": digest, "first_seq": None, "last_seq": None,
    }
    seg = parse_segment(file_path, rel)
    if seg.ok:
        marker["first_seq"] = int(seg.first["seq"])
        marker["last_seq"] = int(seg.last["seq"])
    path = spool_dir / "upload_alerts" / network / f"{ident}.json"
    if not path.exists():
        _write_json_fsync(path, marker)
    return marker


def _quarantine(spool_dir: Path, network: str, file_path: Path, reason: str) -> Path:
    q_dir = spool_dir / "quarantine" / network / file_path.parent.name
    q_dir.mkdir(parents=True, exist_ok=True)
    dest = q_dir / file_path.name
    rel = file_path.relative_to(spool_dir).as_posix()
    # Durable marker first: a crash before or after the move still leaves the alert.
    _write_alert_marker(spool_dir, network, file_path, rel, reason)
    if dest.exists():
        try:
            same = dest.read_bytes() == file_path.read_bytes()
        except OSError:
            same = False
        if not same:
            n = 1
            while (q_dir / f"{file_path.name}.{n}").exists():
                n += 1
            dest = q_dir / f"{file_path.name}.{n}"
    shutil.move(str(file_path), str(dest))
    print(f"ALERT: quarantined corrupt spool file {file_path} -> {dest} ({reason})", file=sys.stderr, flush=True)
    return dest


def _load_alerts(spool_dir: Path, network: str) -> List[dict]:
    q_root = spool_dir / "quarantine" / network
    m_root = spool_dir / "upload_alerts" / network
    migrated = spool_dir / f"quarantine_alerts_migrated.{network}"
    if q_root.exists() and not migrated.exists():
        # Files quarantined by an older uploader have no marker yet.
        known = set()
        if m_root.exists():
            for p in m_root.glob("*.json"):
                known.add(json.loads(p.read_text(encoding="utf-8"))["file"])
        for q in sorted(q_root.glob("*/*")):
            if q.is_file():
                name = q.name
                if ".jsonl." in name:
                    name = name.split(".jsonl.")[0] + ".jsonl"
                rel = f"runs/{network}/{q.parent.name}/{name}"
                if rel not in known:
                    _write_alert_marker(spool_dir, network, q, rel, "quarantined corrupt spool file")
                    known.add(rel)
        migrated.touch()
    if not m_root.exists():
        return []
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(m_root.glob("*.json"))]


def _publish_alerts(spool_dir: Path, network: str, remote_store, alerts: List[dict]) -> None:
    if not alerts:
        return
    sent_path = spool_dir / f"upload_alerts_sent.{network}.txt"
    sent = set(_load_uploaded_order(sent_path))
    pending = [a for a in alerts if a["id"] not in sent]
    if not pending:
        return
    for a in pending:
        _put_new(remote_store, f"recovery/{network}/_alerts/{a['id']}.json", _json_bytes(a))
    # Sticky current alert read by workers/src/deadman.js. Stays until an operator resolves and removes it.
    latest = pending[-1]
    remote_store.put(f"chains/{network}/upload_alert.json", _json_bytes({
        "type": "UPLOAD_GAP_ALERT", "network": network, "active": True,
        "file": latest["file"], "reason": latest["reason"], "id": latest["id"],
        "quarantined_count": len(alerts),
    }))
    for a in pending:
        _record_uploaded(sent_path, a["id"])


def _minute_of_rel(rel: str) -> Optional[str]:
    parts = rel.split("/")
    if len(parts) == 4 and len(parts[3]) >= 4 and parts[3][:4].isdigit():
        return f"{parts[2]}T{parts[3][:2]}:{parts[3][2:4]}"
    return None


def _explains_break(alert: dict, tip: Optional[dict], seg: Segment) -> bool:
    """Whether a quarantined file lies between the current upload position and a later valid file."""
    tip_seq = int(tip["seq"]) if tip else 0
    first = int(seg.first["seq"])
    if alert.get("first_seq") is not None and alert.get("last_seq") is not None:
        if int(alert["last_seq"]) > tip_seq and int(alert["first_seq"]) < first:
            return True
    cm = _minute_of_rel(str(alert.get("file", "")))
    sm = str(seg.first.get("minute") or seg.first.get("at") or "")[:16]
    if cm is None or not sm:
        return False
    tm = str(tip.get("at") or "")[:16] if tip else ""
    if tm and cm <= tm:
        return False
    return cm <= sm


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
    recovered: Optional[List[str]] = None,
) -> int:
    """Delete confirmed-uploaded spool files older than max_age_s, keeping the newest uploaded file and local head."""
    spool_dir = Path(spool_dir)
    runs_root = spool_dir / "runs" / network
    recovered = recovered or []
    if not runs_root.exists() or not (uploaded_order or recovered):
        return 0
    keep: Set[str] = set()
    if uploaded_order:
        keep.add(uploaded_order[-1])                          # newest uploaded file (ledger order)
    if recovered:
        keep.add(recovered[-1])                               # newest recovery upload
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
    done = set(uploaded_order) | set(recovered)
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
    recovery_ledger = spool_dir / f"recovered.{network}.txt"
    recovery_order = _load_uploaded_order(recovery_ledger)
    recovery_top_path = spool_dir / f"last_recovery_top.{network}.json"
    done = set(uploaded_order) | set(recovery_order)

    # Pending queue: only files not yet in the ledger are read and verified, each once per pass.
    # Already-uploaded files are not re-read or re-verified.
    segments: List[Segment] = []
    young_corrupt = False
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
            young_corrupt = True
        segments.append(seg)

    # Durable confirmed top, written after every confirmed upload. The ledger stays the source of truth:
    # the newest ledger entry's file (kept by pruning) is read once to confirm or rebuild the top, so a
    # restart with a lost or stale top file recovers from the ledger without re-reading the whole spool.
    confirmed_top = _read_json(top_state_path)
    if uploaded_order:
        newest = spool_dir / uploaded_order[-1]
        if newest.exists():
            seg = parse_segment(newest, uploaded_order[-1])
            problem = seg.error if not seg.ok else _signature_problem(seg, pub)
            if problem:
                m = _mtime(newest)
                if m is not None and now - m >= min_age_s:
                    _quarantine(spool_dir, network, newest, problem)
                # Do not use a corrupt anchor; the durable confirmed top remains the last good position.
                seg = Segment(rel=seg.rel, path=seg.path, error=problem)
            if seg.ok:
                top = seg.head()
                if confirmed_top is None or confirmed_top.get("hash") != top["hash"]:
                    confirmed_top = top
        if confirmed_top is None:
            confirmed_top = rebuild_confirmed_top(spool_dir, network, uploaded_order, load_segments(spool_dir, network))
    elif confirmed_top is not None and int(confirmed_top.get("seq", 0)) != 0:
        confirmed_top = None                                   # empty ledger: nothing confirmed

    recovery_top = _read_json(recovery_top_path) if recovery_order else None
    if recovery_order:
        newest_r = spool_dir / recovery_order[-1]
        if newest_r.exists():
            rseg = parse_segment(newest_r, recovery_order[-1])
            problem = rseg.error if not rseg.ok else _signature_problem(rseg, pub)
            if problem:
                m = _mtime(newest_r)
                if m is not None and now - m >= min_age_s:
                    _quarantine(spool_dir, network, newest_r, problem)
            else:
                recovery_top = rseg.head()
        if recovery_top is None:
            for rel in reversed(recovery_order[:-1]):
                p = spool_dir / rel
                if p.exists():
                    rseg = parse_segment(p, rel)
                    if rseg.ok and not _signature_problem(rseg, pub):
                        recovery_top = rseg.head()
                        break

    written_head = _read_json(written_head_path) or {"seq": 0}
    uploaded = 0
    allow_recovery = False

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
            allow_recovery = not stopped and not walk.held
            break

    # Write R2 head with NO R2 reads; retry on next pass if a previous head write failed.
    if confirmed_top is not None and int(confirmed_top["seq"]) > int(written_head.get("seq", 0)):
        remote_store.put(f"chains/{network}/head.json", json.dumps(confirmed_top).encode("utf-8"))
        _write_json_fsync(written_head_path, confirmed_top)

    alerts = _load_alerts(spool_dir, network)
    _publish_alerts(spool_dir, network, remote_store, alerts)

    if allow_recovery and alerts and not young_corrupt:
        recovery_done = set(recovery_order)
        while True:
            progressed_r = False
            position = confirmed_top
            if recovery_top is not None and (position is None or int(recovery_top["seq"]) >= int(position["seq"])):
                position = recovery_top
            tip_seq = int(position["seq"]) if position else 0
            remaining = [x for x in segments if x.ok and x.rel not in done and int(x.first["seq"]) > tip_seq]
            if not remaining:
                break

            rw = None
            if recovery_top is not None and position is recovery_top:
                rw = walk_chain(remaining, recovery_top["hash"], tip_seq)
                if not rw.chain and not rw.held:
                    rw = None
            if rw is None:
                first_seq = min(int(x.first["seq"]) for x in remaining)
                roots = [x for x in remaining if int(x.first["seq"]) == first_seq]
                candidates = []
                seen_starts = set()
                for root in roots:
                    key = root.start
                    if key in seen_starts:
                        continue
                    seen_starts.add(key)
                    if any(_explains_break(a, position, root) for a in alerts):
                        candidates.append((root, walk_chain(remaining, root.first["prev"], first_seq - 1)))
                if not candidates:
                    break
                if len(candidates) > 1:
                    # Several disconnected starts: follow one only if later files resolve the fork.
                    continued = [(root, w) for root, w in candidates if len(w.chain) > 1]
                    if len(continued) != 1:
                        print(f"{network}: holding undecided recovery files {[x.rel for x in roots]}", flush=True)
                        break
                    candidates = continued
                root, rw = candidates[0]
                if rw.chain:
                    gap_ids = [a["id"] for a in alerts if _explains_break(a, position, root)]
                    gap = {
                        "type": "UPLOAD_CHAIN_GAP", "network": network,
                        "after_seq": tip_seq,
                        "after_hash": position["hash"] if position else GENESIS,
                        "resumed_seq": int(root.first["seq"]),
                        "resumed_prev": root.first["prev"],
                        "resumed_file": root.rel,
                        "alerts": gap_ids,
                    }
                    gap_id = hashlib.sha256(_json_bytes(gap)).hexdigest()[:24]
                    _put_new(remote_store, f"recovery/{network}/_gaps/{gap_id}.json", _json_bytes(gap))
            if rw.held and not rw.chain:
                print(f"{network}: holding undecided recovery sibling files {[x.rel for x in rw.held]}", flush=True)
                break

            stop_r = False
            for seg in rw.chain:
                m = _mtime(seg.path)
                if m is None or now - m < min_age_s:
                    stop_r = True
                    break
                data = seg.path.read_bytes()
                # Original bytes and signatures; separate prefix keeps the break visible to every consumer.
                key = "recovery/" + seg.rel[len("runs/"):]
                _put_new(remote_store, key, data)
                if seg.rel not in recovery_done:
                    _record_uploaded(recovery_ledger, seg.rel)
                    recovery_order.append(seg.rel)
                    recovery_done.add(seg.rel)
                done.add(seg.rel)
                uploaded += 1
                recovery_top = seg.head()
                _write_json_fsync(recovery_top_path, recovery_top)
                progressed_r = True
                notify_fn("WATCHDOG=1")
            if stop_r or rw.held or not progressed_r:
                break

    if allow_recovery:
        tip_seq = int(confirmed_top["seq"]) if confirmed_top else 0
        if recovery_top is not None:
            tip_seq = max(tip_seq, int(recovery_top["seq"]))
        ahead = [x.rel for x in segments if x.ok and x.rel not in done and int(x.first["seq"]) > tip_seq]
        if ahead:
            kind = "recovery chain break" if recovery_order else "chain break"
            print(f"ALERT: {network}: {kind} after seq {tip_seq}; files not linked to the chain were left "
                  f"in place (not quarantined): {sorted(ahead)}", file=sys.stderr, flush=True)

    prune_old_uploaded(network, spool_dir, uploaded_order, now=now, max_age_s=prune_age_s,
                       recovered=recovery_order)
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
