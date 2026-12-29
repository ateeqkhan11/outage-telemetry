"""Tests for scripts/pull_r2.py."""
import json
from datetime import datetime, timezone

import pytest

from probe.store import LocalStore, to_jsonl
from scripts.pull_r2 import main, pull_network, pull_networks

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


def _recs(net, day, hhmm, seq0):
    at = f"{day}T{hhmm[:2]}:{hhmm[2:]}:00.000Z"
    return [
        {"network": net, "seq": seq0, "hash": f"h{seq0}", "prev": f"h{seq0 - 1}", "at": at},
        {"network": net, "seq": seq0 + 1, "hash": f"h{seq0 + 1}", "prev": f"h{seq0}", "at": at},
    ]


def test_pull_r2_copies_yesterday_and_today_and_derives_safe_head(tmp_path):
    remote = LocalStore(tmp_path / "r2")
    dst = tmp_path / "store"
    # Old day (should be ignored)
    remote.put("runs/gcp/2026-12-26/0100.jsonl", to_jsonl(_recs("gcp", "2026-12-26", "0100", 1)))
    # Yesterday and today
    remote.put("runs/gcp/2026-12-28/2359.jsonl", to_jsonl(_recs("gcp", "2026-12-28", "2359", 10)))
    remote.put("runs/gcp/2026-12-29/0000.jsonl", to_jsonl(_recs("gcp", "2026-12-29", "0000", 12)))
    # Remote head is artificially ahead of the copied files (simulating an in-flight upload)
    remote.put("chains/gcp/head.json", json.dumps({"seq": 999, "hash": "future", "at": "2026-12-29T12:00:00.000Z"}).encode())

    counts = pull_networks(remote, dst, ["gcp", "oracle-a", "oracle-b"], now=NOW)
    assert counts == {"gcp": 2, "oracle-a": 0, "oracle-b": 0}
    assert not (dst / "runs/gcp/2026-12-26/0100.jsonl").exists()
    assert (dst / "runs/gcp/2026-12-28/2359.jsonl").exists()
    assert (dst / "runs/gcp/2026-12-29/0000.jsonl").exists()
    # Head must match highest copied file (seq 13), NOT remote's ahead head (seq 999)
    head = json.loads((dst / "chains/gcp/head.json").read_text())
    assert head == {"seq": 13, "hash": "h13", "at": "2026-12-29T00:00:00.000Z"}

    # Re-running is idempotent
    assert pull_network(remote, dst, "gcp", now=NOW) == 0


def test_pull_r2_refuses_differing_bytes(tmp_path):
    remote = LocalStore(tmp_path / "r2")
    dst = tmp_path / "store"
    key = "runs/oracle-a/2026-12-29/1100.jsonl"
    orig = to_jsonl(_recs("oracle-a", "2026-12-29", "1100", 1))
    tampered = to_jsonl(_recs("oracle-a", "2026-12-29", "1100", 99))
    (dst / key).parent.mkdir(parents=True, exist_ok=True)
    (dst / key).write_bytes(orig)
    remote.put(key, tampered)

    with pytest.raises(ValueError, match="differ"):
        pull_network(remote, dst, "oracle-a", now=NOW)
    assert (dst / key).read_bytes() == orig


def test_pull_r2_skips_cleanly_when_env_missing(tmp_path):
    rc = main(["--store", str(tmp_path), "--networks", "gcp,oracle-a,oracle-b"], env={})
    assert rc == 0
