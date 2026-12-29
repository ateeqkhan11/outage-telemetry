"""Regression tests for canonical chain selection (probe/chainpick.py) shared by the uploader and pull_r2.

Reviewer scenarios:
  (i)   chain through 11:59, two 12:00 files both starting at seq 4; abandoned copy is 1200-5; real chain is
        1200.jsonl -> 1201.jsonl. The uploader must upload the real chain and end the head on the real 1201.
  (ii)  same, but the real continuation is 1200-5 -> 1201 -> 1202. pull_r2 must move the head along 1200-5 and
        prune_forks must archive the abandoned 1200.jsonl, not the real chain.
  (iii) main chain ends at seq 6, fork ends at seq 102: head stays at 6.
"""
import base64
import json
import os
from datetime import datetime, timezone

from probe.chain import GENESIS, load_private, seal
from probe.chainpick import load_segments, walk_chain
from probe.store import LocalStore, to_jsonl
from scripts import prune_forks
from scripts.pull_r2 import pull_network
from server.uploader import drain_once

KEY = load_private(base64.b64encode(bytes(range(32))).decode())
NOW_TS = 1_800_000_000.0
NOW = datetime(2026, 12, 29, 12, 30, tzinfo=timezone.utc)
DAY = "2026-12-29"


def minute_file(network, hhmm, seq0, prev, tag=""):
    """Two signed records for one minute; returns (records, last_seq, last_hash)."""
    recs, seq, h = [], seq0, prev
    for svc in ("control", "s3"):
        rec = {"v": 1, "network": network, "host": network, "target": "us-east-1", "service": svc,
               "op": "x", "minute": f"{DAY}T{hhmm[:2]}:{hhmm[2:]}Z", "at": f"{DAY}T{hhmm[:2]}:{hhmm[2:]}:00.000Z",
               "ok": True, "kind": "ok", "latency_ms": 1, "error": None, "status": None}
        if tag:
            rec["host"] = f"{network}-{tag}"
        seq += 1
        r = seal(rec, h, seq, KEY)
        h = r["hash"]
        recs.append(r)
    return recs, seq, h


def build_scenario(root, real_is_suffixed):
    """Write the reviewer's fork scenario under root/runs/gcp/DAY. Returns dict of paths and hashes."""
    store = LocalStore(root)
    files = {}
    # chain through 11:59: 1158 (seq 1-2), 1159 (seq 3-4)
    a, seq, h1158 = minute_file("gcp", "1158", 0, GENESIS)
    b, seq, h1159 = minute_file("gcp", "1159", seq, h1158)
    files["1158"] = a
    files["1159"] = b
    assert seq == 4
    # two 12:00 copies, both starting from seq 4 (h1159)
    plain, _, h_plain = minute_file("gcp", "1200", 4, h1159, tag="plain")  # first seq 5
    suffixed, _, h_suffixed = minute_file("gcp", "1200", 4, h1159, tag="suffixed")
    files["1200"] = plain
    files["1200-5"] = suffixed
    real_h = h_suffixed if real_is_suffixed else h_plain
    c, seq, h1201 = minute_file("gcp", "1201", 6, real_h)  # first seq 7
    files["1201"] = c
    if real_is_suffixed:
        d, seq, h1202 = minute_file("gcp", "1202", seq, h1201)
        files["1202"] = d
    for name, recs in files.items():
        p = root / "runs" / "gcp" / DAY / f"{name}.jsonl"
        store.put(f"runs/gcp/{DAY}/{name}.jsonl", to_jsonl(recs))
        os.utime(p, (NOW_TS - 60, NOW_TS - 60))
    return {"h1159": h1159, "h_plain": h_plain, "h_suffixed": h_suffixed, "last_seq": seq}


def test_chainpick_holds_undecided_siblings_and_treats_suffixed_names_equally(tmp_path):
    store = LocalStore(tmp_path)
    a, seq, h1 = minute_file("gcp", "1159", 0, GENESIS)
    p1, _, _ = minute_file("gcp", "1200", seq, h1, tag="plain")
    p2, _, _ = minute_file("gcp", "1200", seq, h1, tag="suffixed")
    store.put(f"runs/gcp/{DAY}/1159.jsonl", to_jsonl(a))
    store.put(f"runs/gcp/{DAY}/1200.jsonl", to_jsonl(p1))
    store.put(f"runs/gcp/{DAY}/1200-5.jsonl", to_jsonl(p2))
    walk = walk_chain(load_segments(tmp_path, "gcp"))
    assert [s.rel.split("/")[-1] for s in walk.chain] == ["1159.jsonl"]
    assert sorted(s.rel.split("/")[-1] for s in walk.held) == ["1200-5.jsonl", "1200.jsonl"]
    assert walk.abandoned == []
    assert walk.tip["seq"] == 2


def test_scenario_i_uploader_uploads_real_chain_and_head_ends_on_real_1201(tmp_path):
    spool = tmp_path / "spool"
    info = build_scenario(spool, real_is_suffixed=False)
    remote = LocalStore(tmp_path / "r2")
    drain_once("gcp", spool, remote, notify_fn=lambda s: True, now_fn=lambda: NOW_TS)
    head = json.loads(remote.get("chains/gcp/head.json"))
    assert head["seq"] == info["last_seq"] == 8
    real_1201 = (spool / "runs/gcp" / DAY / "1201.jsonl").read_bytes()
    assert head["hash"] == json.loads(real_1201.decode().splitlines()[-1])["hash"]
    # the real chain is uploaded
    for name in ("1158", "1159", "1200", "1201"):
        assert remote.get(f"runs/gcp/{DAY}/{name}.jsonl") == (spool / "runs/gcp" / DAY / f"{name}.jsonl").read_bytes()
    # the abandoned sibling was never quarantined
    assert (spool / "runs/gcp" / DAY / "1200-5.jsonl").exists()
    assert not (spool / "quarantine").exists()


def test_scenario_ii_pull_r2_follows_suffixed_real_chain_and_prune_archives_abandoned_plain(tmp_path):
    remote = tmp_path / "r2"
    info = build_scenario(remote, real_is_suffixed=True)
    dst = tmp_path / "store"
    pull_network(LocalStore(remote), dst, "gcp", now=NOW)
    head = json.loads((dst / "chains/gcp/head.json").read_text())
    assert head["seq"] == info["last_seq"] == 10
    last_1202 = json.loads((dst / "runs/gcp" / DAY / "1202.jsonl").read_text().splitlines()[-1])
    assert head["hash"] == last_1202["hash"]

    assert prune_forks.main(["--store", str(dst), "--network", "gcp"]) == 0
    for name in ("1158", "1159", "1200-5", "1201", "1202"):
        assert (dst / "runs/gcp" / DAY / f"{name}.jsonl").exists(), f"real chain file {name} must stay"
    assert not (dst / "runs/gcp" / DAY / "1200.jsonl").exists()
    assert (dst / "archive/forks/gcp" / DAY / "1200.jsonl").exists()


def test_scenario_iii_seq6_vs_seq102_head_stays_at_6(tmp_path):
    remote = tmp_path / "r2"
    store = LocalStore(remote)
    a, seq, h1 = minute_file("gcp", "1157", 0, GENESIS)
    b, seq, h2 = minute_file("gcp", "1158", seq, h1)
    assert seq == 4
    c, seq, h3 = minute_file("gcp", "1159", seq, h2)
    assert seq == 6
    fork, _, _ = minute_file("gcp", "1200", 101, h2, tag="fork")
    store.put(f"runs/gcp/{DAY}/1157.jsonl", to_jsonl(a))
    store.put(f"runs/gcp/{DAY}/1158.jsonl", to_jsonl(b))
    store.put(f"runs/gcp/{DAY}/1159.jsonl", to_jsonl(c))
    store.put(f"runs/gcp/{DAY}/1200-101.jsonl", to_jsonl(fork))
    dst = tmp_path / "store"
    pull_network(store, dst, "gcp", now=NOW)
    head = json.loads((dst / "chains/gcp/head.json").read_text())
    assert head["seq"] == 6 and head["hash"] == h3
    prune_forks.main(["--store", str(dst), "--network", "gcp"])
    for name in ("1157", "1158", "1159"):
        assert (dst / "runs/gcp" / DAY / f"{name}.jsonl").exists()
