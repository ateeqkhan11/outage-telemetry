"""Separate spool uploader: drains signed minute files from the local spool to R2 in order.

  python -m server.uploader --network gcp --spool /var/lib/nimbus-probe/spool

Safety properties:
  - Uploads minute files in strictly sorted order and retries with backoff until R2 confirms each.
  - Records confirmed uploads in an append-only local ledger (`<spool>/uploaded.<network>.txt`).
  - Updates `chains/<network>/head.json` in R2 ONLY from the highest-seq record of the confirmed
    minute files (never from a local head that may be ahead of uploaded files).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import time
from pathlib import Path
from typing import Callable, Optional, Set

from probe.store import R2Store
import socket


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


def drain_once(
    network: str,
    spool_dir: Path,
    remote_store,
    notify_fn: Callable[[str], bool] = sd_notify,
) -> int:
    """Upload all pending minute files for `network` in order; return count uploaded."""
    spool_dir = Path(spool_dir)
    ledger = spool_dir / f"uploaded.{network}.txt"
    done = _load_uploaded(ledger)
    runs_root = spool_dir / "runs" / network
    if not runs_root.exists():
        notify_fn("WATCHDOG=1")
        return 0

    files = sorted(runs_root.glob("*/*.jsonl"))
    uploaded = 0
    top = None

    for f in files:
        rel = f.relative_to(spool_dir).as_posix()
        if rel in done:
            continue
        data = f.read_bytes()
        lines = [ln for ln in data.decode("utf-8").splitlines() if ln.strip()]
        if not lines:
            continue
        first, last = json.loads(lines[0]), json.loads(lines[-1])
        remote_store.put(rel, data)
        _record_uploaded(ledger, rel)
        done.add(rel)
        uploaded += 1
        if top is None or last["seq"] > top["seq"]:
            top = {"seq": last["seq"], "hash": last["hash"], "at": first["at"]}
        notify_fn("WATCHDOG=1")

    if top is not None:
        head_key = f"chains/{network}/head.json"
        existing_raw = remote_store.get(head_key)
        existing = json.loads(existing_raw) if existing_raw else {"seq": 0}
        if top["seq"] > existing.get("seq", 0):
            remote_store.put(head_key, json.dumps(top).encode("utf-8"))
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
