"""Tests for scripts/pull_r2.py."""
import json
from datetime import datetime, timezone

import pytest

from probe.chain import GENESIS
from probe.store import LocalStore, to_jsonl
from scripts import prune_forks
from scripts.pull_r2 import main, pull_network, pull_networks

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


def _linked_recs(net, day, hhmm, start_seq, count, prev_hash, tag="m"):
    at = f"{day}T{hhmm[:2]}:{hhmm[2:]}:00.000Z"
    out = []
    h = prev_hash
    for i in range(count):
        seq = start_seq + i
        cur_h = f"{net}-{tag}-h{seq}"
        out.append({"network": net, "seq": seq, "hash": cur_h, "prev": h, "at": at})
        h = cur_h
    return out, h


def test_pull_r2_pulls_all_unpulled_days_and_tracks_state(tmp_path):
    remote = LocalStore(tmp_path / "r2")
    dst = tmp_path / "store"
    r1, h1 = _linked_recs("gcp", "2026-12-25", "0100", 1, 2, GENESIS)
    r2, h2 = _linked_recs("gcp", "2026-12-28", "2359", 3, 2, h1)
    r3, h3 = _linked_recs("gcp", "2026-12-29", "0000", 5, 2, h2)
    remote.put("runs/gcp/2026-12-25/0100.jsonl", to_jsonl(r1))
    remote.put("runs/gcp/2026-12-28/2359.jsonl", to_jsonl(r2))
    remote.put("runs/gcp/2026-12-29/0000.jsonl", to_jsonl(r3))
    # Remote head is artificially ahead
    remote.put("chains/gcp/head.json", json.dumps({"seq": 999, "hash": "future", "at": "2026-12-29T12:00:00.000Z"}).encode())

    counts, errors = pull_networks(remote, dst, ["gcp", "oracle-a", "oracle-b"], now=NOW)
    assert errors == {}
    assert counts == {"gcp": 3, "oracle-a": 0, "oracle-b": 0}
    assert (dst / "runs/gcp/2026-12-25/0100.jsonl").exists()
    assert (dst / "runs/gcp/2026-12-28/2359.jsonl").exists()
    assert (dst / "runs/gcp/2026-12-29/0000.jsonl").exists()
    head = json.loads((dst / "chains/gcp/head.json").read_text())
    assert head == {"seq": 6, "hash": h3, "at": "2026-12-29T00:00:00.000Z"}

    # State file marks completed older day (2026-12-25) as pulled, not yesterday/today
    state = json.loads((dst / "chains/gcp/pull_r2_state.json").read_text())
    assert state["pulled_days"] == ["2026-12-25"]

    # Re-running is idempotent
    assert pull_network(remote, dst, "gcp", now=NOW) == 0


def test_pull_r2_fork_at_seq_102_never_becomes_head_and_prune_keeps_main(tmp_path):
    """Regression test: main chain ends at seq 6, fork ends at seq 102 -> head stays at 6, prune never archives main."""
    remote = LocalStore(tmp_path / "r2")
    dst = tmp_path / "store"
    m1, h1 = _linked_recs("gcp", "2026-12-29", "1157", 1, 3, GENESIS)
    m2, h2 = _linked_recs("gcp", "2026-12-29", "1158", 4, 3, h1)
    # Fork branches off seq 3 (h1) with higher seq numbers 101..102 in a fork file 1159-101.jsonl
    fork_recs, _ = _linked_recs("gcp", "2026-12-29", "1159", 101, 2, h1, tag="fork")
    # Also test a canonical-named disconnected file at seq 101..102 that does NOT link to seq 6
    disconnected, _ = _linked_recs("gcp", "2026-12-29", "1200", 101, 2, "unlinked-hash", tag="disc")

    remote.put("runs/gcp/2026-12-29/1157.jsonl", to_jsonl(m1))
    remote.put("runs/gcp/2026-12-29/1158.jsonl", to_jsonl(m2))
    remote.put("runs/gcp/2026-12-29/1159-101.jsonl", to_jsonl(fork_recs))
    remote.put("runs/gcp/2026-12-29/1200.jsonl", to_jsonl(disconnected))

    pull_network(remote, dst, "gcp", now=NOW)
    head = json.loads((dst / "chains/gcp/head.json").read_text())
    assert head["seq"] == 6 and head["hash"] == h2

    # Run prune_forks: main chain files (1157.jsonl, 1158.jsonl) must NOT be archived!
    rc = prune_forks.main(["--store", str(dst), "--network", "gcp"])
    assert rc == 0
    assert (dst / "runs/gcp/2026-12-29/1157.jsonl").exists()
    assert (dst / "runs/gcp/2026-12-29/1158.jsonl").exists()
    # Fork file branching off h1 is archived cleanly
    assert not (dst / "runs/gcp/2026-12-29/1159-101.jsonl").exists()
    assert (dst / "archive/forks/gcp/2026-12-29/1159-101.jsonl").exists()


def test_pull_r2_refuses_differing_bytes_and_isolates_network_errors(tmp_path):
    remote = LocalStore(tmp_path / "r2")
    dst = tmp_path / "store"
    # oracle-a has a byte mismatch
    key_a = "runs/oracle-a/2026-12-29/1100.jsonl"
    orig, _ = _linked_recs("oracle-a", "2026-12-29", "1100", 1, 2, GENESIS)
    tampered, _ = _linked_recs("oracle-a", "2026-12-29", "1100", 99, 2, GENESIS)
    (dst / key_a).parent.mkdir(parents=True, exist_ok=True)
    (dst / key_a).write_bytes(to_jsonl(orig))
    remote.put(key_a, to_jsonl(tampered))

    # gcp is valid and must still succeed even though oracle-a failed
    gcp_recs, _ = _linked_recs("gcp", "2026-12-29", "1100", 1, 2, GENESIS)
    remote.put("runs/gcp/2026-12-29/1100.jsonl", to_jsonl(gcp_recs))

    counts, errors = pull_networks(remote, dst, ["oracle-a", "gcp"], now=NOW)
    assert "oracle-a" in errors and "differ" in errors["oracle-a"]
    assert counts["gcp"] == 1
    assert (dst / key_a).read_bytes() == to_jsonl(orig)
    assert (dst / "runs/gcp/2026-12-29/1100.jsonl").exists()


def test_pull_r2_skips_cleanly_when_env_missing(tmp_path):
    rc = main(["--store", str(tmp_path), "--networks", "gcp,oracle-a,oracle-b"], env={})
    assert rc == 0
