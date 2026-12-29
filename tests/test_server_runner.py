"""Tests for the spool uploader and chrony clock-sync filtering in probe.detect.

Note: server/runner.py tests will be enabled once server/runner.py is approved and added.
"""
import base64
import json

from probe.chain import load_private, seal
from probe.detect import round_counts
from probe.store import LocalStore, to_jsonl
from server.uploader import drain_once

KEY = load_private(base64.b64encode(bytes(range(32))).decode())


def _signed_minute(network, minute, seq0, prev):
    recs = []
    seq = seq0
    h = prev
    for svc in ("control", "s3"):
        rec = {
            "v": 1, "network": network, "host": f"{network} vm", "target": "us-east-1",
            "service": svc, "op": "HTTPS GET" if svc == "control" else "GetObject",
            "minute": minute, "at": minute[:-1] + ":00.000Z",
            "ok": True, "kind": "ok", "latency_ms": 10, "error": None, "status": None,
            "clock_synced": True, "clock_offset_ms": 5,
        }
        seq += 1
        r = seal(rec, h, seq, KEY)
        h = r["hash"]
        recs.append(r)
    return recs, seq, h


def test_unsynced_or_drifted_clock_marks_round_unusable():
    cfg = {"region": "us-east-1", "services": ["s3"], "operators": {"oracle-a": "oracle"}, "voting_networks": ["oracle-a"], "operators_required": 2}
    base = [
        {"network": "oracle-a", "minute": "2026-11-03T14:05Z", "at": "2026-11-03T14:05:00.000Z",
         "target": "us-east-1", "service": "control", "ok": True, "clock_synced": True, "clock_offset_ms": 1500},
        {"network": "oracle-a", "minute": "2026-11-03T14:05Z", "at": "2026-11-03T14:05:00.000Z",
         "target": "us-east-1", "service": "s3", "ok": True, "clock_synced": True, "clock_offset_ms": 1500},
    ]
    counts, _ = round_counts(base, cfg)
    assert counts == {}

    unsynced = [dict(r, clock_synced=False, clock_offset_ms=0) for r in base]
    counts2, _ = round_counts(unsynced, cfg)
    assert counts2 == {}

    good = [dict(r, clock_synced=True, clock_offset_ms=25) for r in base]
    counts3, _ = round_counts(good, cfg)
    assert counts3["2026-11-03T14:05Z"]["oracle-a"]["s3"] == [0, 1]


def test_uploader_drains_in_order_and_retries_safely(tmp_path):
    spool = tmp_path / "spool"
    local = LocalStore(spool)
    r1, seq, h = _signed_minute("gcp", "2026-11-03T14:05Z", 0, "0" * 64)
    r2, seq, h = _signed_minute("gcp", "2026-11-03T14:06Z", seq, h)
    local.put("runs/gcp/2026-11-03/1405.jsonl", to_jsonl(r1))
    local.put("runs/gcp/2026-11-03/1406.jsonl", to_jsonl(r2))

    remote = LocalStore(tmp_path / "r2")

    class FlakyStore:
        def __init__(self, inner):
            self.inner = inner
            self.calls = 0

        def get(self, k):
            return self.inner.get(k)

        def put(self, k, data):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("transient R2 503")
            self.inner.put(k, data)

    flaky = FlakyStore(remote)
    try:
        drain_once("gcp", spool, flaky, notify_fn=lambda s: True)
        assert False, "expected transient failure on second file"
    except RuntimeError:
        pass
    assert len(remote.list("runs/gcp/")) == 1
    assert remote.get("chains/gcp/head.json") is None

    n = drain_once("gcp", spool, flaky, notify_fn=lambda s: True)
    assert n == 1
    assert len(remote.list("runs/gcp/")) == 2
    head = json.loads(remote.get("chains/gcp/head.json"))
    assert head["seq"] == 4
    assert drain_once("gcp", spool, flaky, notify_fn=lambda s: True) == 0
