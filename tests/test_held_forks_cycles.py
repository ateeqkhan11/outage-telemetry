"""Multi-cycle pull -> drop -> prune regression tests for files chainpick is still holding.

prune_forks used to decide from head.json alone and archived siblings chainpick was holding. In the tail-tie case
(1200.jsonl and 1200-5.jsonl, no 12:01 yet) 12:00 disappeared from runs/, and once 12:01 arrived the real 12:00
stayed stuck in archive/forks/. Held files, and anything after a held point, must stay in runs/.
"""
import base64
import json
import shutil
from datetime import datetime, timezone

from probe.chain import GENESIS, load_private, seal
from probe.store import LocalStore, to_jsonl
from scripts import drop_recopied_forks, prune_forks
from scripts.pull_r2 import pull_network

KEY = load_private(base64.b64encode(bytes(range(32))).decode())
NOW = datetime(2026, 12, 29, 12, 30, tzinfo=timezone.utc)
DAY = "2026-12-29"
NET = "gcp"


def mf(hhmm, seq0, prev, tag):
    recs, seq, h = [], seq0, prev
    for svc in ("control", "s3"):
        rec = {"v": 1, "network": NET, "host": f"{NET}-{tag}", "target": "us-east-1", "service": svc, "op": "x",
               "minute": f"{DAY}T{hhmm[:2]}:{hhmm[2:]}Z", "at": f"{DAY}T{hhmm[:2]}:{hhmm[2:]}:00.000Z",
               "ok": True, "kind": "ok", "latency_ms": 1, "error": None, "status": None}
        seq += 1
        r = seal(rec, h, seq, KEY)
        h = r["hash"]
        recs.append(r)
    return recs, seq, h


def put(remote, name, recs):
    LocalStore(remote).put(f"runs/{NET}/{DAY}/{name}.jsonl", to_jsonl(recs))


def cycle(remote, dst):
    pull_network(LocalStore(remote), dst, NET, now=NOW)
    drop_recopied_forks.main(["--store", str(dst), "--network", NET])
    prune_forks.main(["--store", str(dst), "--network", NET])


def runs(dst):
    d = dst / "runs" / NET / DAY
    return sorted(p.name for p in d.glob("*.jsonl")) if d.exists() else []


def archived(dst):
    d = dst / "archive" / "forks" / NET / DAY
    return sorted(p.name for p in d.glob("*.jsonl")) if d.exists() else []


def base(remote):
    a, seq, h = mf("1158", 0, GENESIS, "a")
    b, seq, h = mf("1159", seq, h, "b")
    put(remote, "1158", a)
    put(remote, "1159", b)
    assert seq == 4
    return h


def test_tail_tie_keeps_both_1200_files_until_1201_decides(tmp_path):
    remote, dst = tmp_path / "r2", tmp_path / "store"
    h = base(remote)
    plain, _, hp = mf("1200", 4, h, "plain")
    suffixed, _, hs = mf("1200", 4, h, "suffixed")
    put(remote, "1200", plain)
    put(remote, "1200-5", suffixed)
    for _ in range(3):
        cycle(remote, dst)
        assert runs(dst) == ["1158.jsonl", "1159.jsonl", "1200-5.jsonl", "1200.jsonl"]
        assert archived(dst) == []
    # 12:01 links back to the plain 12:00
    c, _, _ = mf("1201", 6, hp, "c")
    put(remote, "1201", c)
    for _ in range(3):
        cycle(remote, dst)
    assert "1200.jsonl" in runs(dst) and "1201.jsonl" in runs(dst)
    assert "1200.jsonl" not in archived(dst)
    assert archived(dst) == ["1200-5.jsonl"]


def test_three_way_overlap_without_link_back_is_held(tmp_path):
    remote, dst = tmp_path / "r2", tmp_path / "store"
    h = base(remote)
    for name, tag in (("1200", "p"), ("1200-5", "s"), ("1200-dup-5", "d")):
        recs, _, _ = mf("1200", 4, h, tag)
        put(remote, name, recs)
    for _ in range(3):
        cycle(remote, dst)
        assert runs(dst) == ["1158.jsonl", "1159.jsonl", "1200-5.jsonl", "1200-dup-5.jsonl", "1200.jsonl"]
        assert archived(dst) == []


def test_two_contradictory_link_backs_stay_in_runs(tmp_path):
    remote, dst = tmp_path / "r2", tmp_path / "store"
    h = base(remote)
    plain, _, hp = mf("1200", 4, h, "plain")
    suffixed, _, hs = mf("1200", 4, h, "suffixed")
    put(remote, "1200", plain)
    put(remote, "1200-5", suffixed)
    c1, _, _ = mf("1201", 6, hp, "c1")
    c2, _, _ = mf("1201-7", 6, hs, "c2")
    put(remote, "1201", c1)
    put(remote, "1201-7", c2)
    for _ in range(3):
        cycle(remote, dst)
        assert runs(dst) == ["1158.jsonl", "1159.jsonl", "1200-5.jsonl", "1200.jsonl", "1201-7.jsonl", "1201.jsonl"]
        assert archived(dst) == []


def test_gap_right_after_overlap_keeps_held_and_later_files(tmp_path):
    remote, dst = tmp_path / "r2", tmp_path / "store"
    h = base(remote)
    plain, _, hp = mf("1200", 4, h, "plain")
    suffixed, _, hs = mf("1200", 4, h, "suffixed")
    put(remote, "1200", plain)
    put(remote, "1200-5", suffixed)
    # 12:01 missing; 12:02 continues from the plain 12:00
    c, seq, hc = mf("1202", 6, hp, "c")
    put(remote, "1202", c)
    for _ in range(3):
        cycle(remote, dst)
        # 12:02 links back to the plain 12:00, so the overlap is decided: the real file stays in runs/.
        assert "1200.jsonl" in runs(dst) and "1202.jsonl" in runs(dst)
        assert "1200.jsonl" not in archived(dst) and "1202.jsonl" not in archived(dst)
