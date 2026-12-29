"""Tests for the hardened spool uploader and chrony clock-sync filtering in probe.detect.

Runner acceptance tests are in tests/test_runner_acceptance.py.
"""
import base64
import json
import os
from collections import namedtuple

import pytest

from probe.chain import load_private, seal
from probe.detect import round_counts
from probe.store import LocalStore, to_jsonl
from server.uploader import drain_once

KEY = load_private(base64.b64encode(bytes(range(32))).decode())
Usage = namedtuple("Usage", ["total", "used", "free"])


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


def _set_mtime(path, ts):
    os.utime(path, (ts, ts))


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


def test_uploader_no_r2_reads_retries_head_and_handles_create_only(tmp_path):
    spool = tmp_path / "spool"
    local = LocalStore(spool)
    now = 1_800_000_000.0
    r1, seq, h = _signed_minute("gcp", "2026-11-03T14:05Z", 0, "0" * 64)
    r2, seq, h = _signed_minute("gcp", "2026-11-03T14:06Z", seq, h)
    local.put("runs/gcp/2026-11-03/1405.jsonl", to_jsonl(r1))
    local.put("runs/gcp/2026-11-03/1406.jsonl", to_jsonl(r2))
    _set_mtime(spool / "runs/gcp/2026-11-03/1405.jsonl", now - 20)
    _set_mtime(spool / "runs/gcp/2026-11-03/1406.jsonl", now - 20)

    remote = LocalStore(tmp_path / "r2")
    # Pre-seed identical bytes for 1405.jsonl -> create-only upload must treat identical bytes as success
    remote.put("runs/gcp/2026-11-03/1405.jsonl", to_jsonl(r1))

    class WriteOnlyFlakyHeadStore:
        def __init__(self, inner):
            self.inner = inner
            self.head_attempts = 0

        def get(self, k):
            raise AssertionError("uploader must never read from R2")

        def put_if_absent(self, k, data):
            return self.inner.put_if_absent(k, data)

        def put(self, k, data):
            if k.endswith("head.json"):
                self.head_attempts += 1
                if self.head_attempts == 1:
                    raise RuntimeError("transient R2 head write failure")
            self.inner.put(k, data)

    store = WriteOnlyFlakyHeadStore(remote)
    with pytest.raises(RuntimeError, match="head write failure"):
        drain_once("gcp", spool, store, notify_fn=lambda s: True, now_fn=lambda: now)
    # Both minute files were uploaded and recorded, head failed once
    assert len(remote.list("runs/gcp/")) == 2
    assert remote.get("chains/gcp/head.json") is None

    # Next pass has 0 new minute files, but retries and completes the failed head write!
    n = drain_once("gcp", spool, store, notify_fn=lambda s: True, now_fn=lambda: now)
    assert n == 0
    head = json.loads(remote.get("chains/gcp/head.json"))
    assert head["seq"] == 4


def test_uploader_skips_fresh_files_quarantines_corrupt_prunes_old_and_warns_disk(tmp_path, capsys):
    spool = tmp_path / "spool"
    local = LocalStore(spool)
    now = 1_800_000_000.0

    r1, seq, h = _signed_minute("gcp", "2026-11-03T14:05Z", 0, "0" * 64)
    r2, seq, h = _signed_minute("gcp", "2026-11-03T14:06Z", seq, h)
    # 1405 is old (>7d) and valid -> uploaded then pruned
    p1 = spool / "runs/gcp/2026-11-03/1405.jsonl"
    local.put("runs/gcp/2026-11-03/1405.jsonl", to_jsonl(r1))
    _set_mtime(p1, now - 8 * 86400)

    # 1405b is corrupt JSON -> quarantined, must NOT block 1406
    p_bad = spool / "runs/gcp/2026-11-03/1405b.jsonl"
    local.put("runs/gcp/2026-11-03/1405b.jsonl", b"{not-json\n")
    _set_mtime(p_bad, now - 60)

    # 1406 is fresh (2s old) -> skipped for now and MUST NOT be pruned
    p2 = spool / "runs/gcp/2026-11-03/1406.jsonl"
    local.put("runs/gcp/2026-11-03/1406.jsonl", to_jsonl(r2))
    _set_mtime(p2, now - 2)

    remote = LocalStore(tmp_path / "r2")
    n = drain_once(
        "gcp", spool, remote,
        notify_fn=lambda s: True,
        now_fn=lambda: now,
        disk_usage_fn=lambda _: Usage(total=100, used=85, free=15),
    )
    err_out = capsys.readouterr().err
    assert n == 1
    assert "WARNING: spool disk usage at 85.0%" in err_out
    assert "ALERT: quarantined corrupt spool file" in err_out
    assert (spool / "quarantine/gcp/2026-11-03/1405b.jsonl").exists()
    assert p1.exists()  # >7d but it is the newest uploaded file, which pruning always keeps
    assert p2.exists()      # fresh & not uploaded -> kept!

    # Advance clock 10s -> 1406 is now >5s old, links cleanly to 1405, and uploads
    n2 = drain_once(
        "gcp", spool, remote,
        notify_fn=lambda s: True,
        now_fn=lambda: now + 10,
        disk_usage_fn=lambda _: Usage(total=100, used=10, free=90),
    )
    assert n2 == 1
    assert json.loads(remote.get("chains/gcp/head.json"))["seq"] == 4
    assert not p1.exists()  # now 1406 is the newest uploaded file, so old 1405 may be pruned


def test_server_network_malformed_and_missing_clock_values_are_unusable_and_labelled(tmp_path):
    from datetime import datetime, timezone
    from probe.detect import round_counts_with_reasons
    from probe.status import build

    cfg = {
        "version": "1-test", "region": "us-east-1", "services": ["s3"],
        "operators": {"github": "microsoft", "gcp": "google", "oracle-a": "oracle"},
        "voting_networks": ["github", "gcp"],
        "operators_required": 2, "recovery_minutes": 3, "waiting_periods_min": [60],
    }
    cases = [
        ("missing_fields", {}),
        ("string_synced", {"clock_synced": "true", "clock_offset_ms": 0}),
        ("bool_offset", {"clock_synced": True, "clock_offset_ms": True}),
        ("float_offset", {"clock_synced": True, "clock_offset_ms": 1.5}),
        ("string_offset", {"clock_synced": True, "clock_offset_ms": "10"}),
        ("none_offset", {"clock_synced": True, "clock_offset_ms": None}),
        ("too_large", {"clock_synced": True, "clock_offset_ms": -1001}),
        ("unsynced", {"clock_synced": False, "clock_offset_ms": 0}),
    ]
    for label, fields in cases:
        recs = [
            {"network": "gcp", "minute": "2026-11-03T14:05Z", "at": "2026-11-03T14:05:00.000Z",
             "target": "us-east-1", "service": "control", "ok": True, **fields},
            {"network": "gcp", "minute": "2026-11-03T14:05Z", "at": "2026-11-03T14:05:00.000Z",
             "target": "us-east-1", "service": "s3", "ok": True, **fields},
        ]
        counts, _, reasons = round_counts_with_reasons(recs, cfg)
        assert counts == {}, f"{label} should be unusable"
        assert "2026-11-03T14:05Z" in reasons and "gcp" in reasons["2026-11-03T14:05Z"], f"{label} must record reason"

    # Readiness must NOT count clock-unusable minutes as covered, and status must label the unknown minute.
    store = LocalStore(tmp_path)
    now = datetime(2026, 11, 3, 14, 6, tzinfo=timezone.utc)
    gh = [
        {"network": "github", "minute": "2026-11-03T14:05Z", "at": "2026-11-03T14:05:00.000Z",
         "target": "us-east-1", "service": "control", "ok": True, "kind": "ok", "error": None, "latency_ms": 10, "seq": 1},
        {"network": "github", "minute": "2026-11-03T14:05Z", "at": "2026-11-03T14:05:00.000Z",
         "target": "us-east-1", "service": "s3", "ok": True, "kind": "ok", "error": None, "latency_ms": 10, "seq": 2},
    ]
    gcp_bad_clock = [
        {"network": "gcp", "minute": "2026-11-03T14:05Z", "at": "2026-11-03T14:05:00.000Z",
         "target": "us-east-1", "service": "control", "ok": True, "kind": "ok", "error": None, "latency_ms": 10, "seq": 1,
         "clock_synced": False, "clock_offset_ms": 0},
        {"network": "gcp", "minute": "2026-11-03T14:05Z", "at": "2026-11-03T14:05:00.000Z",
         "target": "us-east-1", "service": "s3", "ok": True, "kind": "ok", "error": None, "latency_ms": 10, "seq": 2,
         "clock_synced": False, "clock_offset_ms": 0},
    ]
    store.put("runs/github/2026-11-03/1405.jsonl", to_jsonl(gh))
    store.put("runs/gcp/2026-11-03/1405.jsonl", to_jsonl(gcp_bad_clock))
    s = build(store, str(tmp_path / "keys"), cfg, hours=1, now=now)
    assert s["overall"] == "unknown"
    assert s["readiness"]["operators"]["google"]["coverage_pct"] == 0.0
    assert s["clock_unusable_minutes"]["2026-11-03T14:05Z"]["gcp"] == "clock_unsynced"


def _put(spool, rel, data, mtime):
    LocalStore(spool).put(rel, data if isinstance(data, bytes) else to_jsonl(data))
    _set_mtime(spool / rel, mtime)


def test_uploader_stops_at_young_file_and_does_not_skip_past_it(tmp_path):
    spool = tmp_path / "spool"
    now = 1_800_000_000.0
    r1, seq, h = _signed_minute("gcp", "2026-11-03T14:05Z", 0, "0" * 64)
    r2, seq, h = _signed_minute("gcp", "2026-11-03T14:06Z", seq, h)
    r3, seq, h = _signed_minute("gcp", "2026-11-03T14:07Z", seq, h)
    _put(spool, "runs/gcp/2026-11-03/1405.jsonl", r1, now - 60)
    _put(spool, "runs/gcp/2026-11-03/1406.jsonl", r2, now - 1)    # young
    _put(spool, "runs/gcp/2026-11-03/1407.jsonl", r3, now - 60)   # older, but after the young file in the chain
    remote = LocalStore(tmp_path / "r2")
    n = drain_once("gcp", spool, remote, notify_fn=lambda s: True, now_fn=lambda: now)
    assert n == 1
    assert remote.get("runs/gcp/2026-11-03/1407.jsonl") is None
    assert json.loads(remote.get("chains/gcp/head.json"))["seq"] == 2


def test_uploader_chain_break_alerts_and_never_quarantines_following_files(tmp_path, capsys):
    spool = tmp_path / "spool"
    now = 1_800_000_000.0
    r1, seq, h = _signed_minute("gcp", "2026-11-03T14:05Z", 0, "0" * 64)
    # 1406 is missing -> real chain break; 1407 and 1408 follow it and must stay in place
    r3, seq3, h3 = _signed_minute("gcp", "2026-11-03T14:07Z", seq + 2, "f" * 64)
    r4, seq4, h4 = _signed_minute("gcp", "2026-11-03T14:08Z", seq3, h3)
    _put(spool, "runs/gcp/2026-11-03/1405.jsonl", r1, now - 60)
    _put(spool, "runs/gcp/2026-11-03/1407.jsonl", r3, now - 60)
    _put(spool, "runs/gcp/2026-11-03/1408.jsonl", r4, now - 60)
    remote = LocalStore(tmp_path / "r2")
    n = drain_once("gcp", spool, remote, notify_fn=lambda s: True, now_fn=lambda: now)
    err = capsys.readouterr().err
    assert n == 1
    assert "ALERT: gcp: chain break after seq 2" in err
    assert (spool / "runs/gcp/2026-11-03/1407.jsonl").exists()
    assert (spool / "runs/gcp/2026-11-03/1408.jsonl").exists()
    assert not (spool / "quarantine").exists()
    assert json.loads(remote.get("chains/gcp/head.json"))["seq"] == 2


def test_uploader_quarantines_bad_signature_and_continues_if_chain_still_links(tmp_path):
    from probe.chain import load_public, public_b64
    spool = tmp_path / "spool"
    now = 1_800_000_000.0
    r1, seq, h = _signed_minute("gcp", "2026-11-03T14:05Z", 0, "0" * 64)
    r2, seq, h = _signed_minute("gcp", "2026-11-03T14:06Z", seq, h)
    bad = [dict(r) for r in r2]
    bad[0]["latency_ms"] = 999   # content no longer matches hash/signature
    _put(spool, "runs/gcp/2026-11-03/1405.jsonl", r1, now - 60)
    _put(spool, "runs/gcp/2026-11-03/1406-3.jsonl", bad, now - 60)   # corrupt sibling
    _put(spool, "runs/gcp/2026-11-03/1406.jsonl", r2, now - 60)
    remote = LocalStore(tmp_path / "r2")
    n = drain_once("gcp", spool, remote, notify_fn=lambda s: True, now_fn=lambda: now,
                   pub=load_public(public_b64(KEY)))
    assert n == 2
    assert (spool / "quarantine/gcp/2026-11-03/1406-3.jsonl").exists()
    assert json.loads(remote.get("chains/gcp/head.json"))["seq"] == 4


def test_uploader_restart_rebuilds_confirmed_top_from_ledger(tmp_path):
    spool = tmp_path / "spool"
    now = 1_800_000_000.0
    r1, seq, h = _signed_minute("gcp", "2026-11-03T14:05Z", 0, "0" * 64)
    r2, seq, h = _signed_minute("gcp", "2026-11-03T14:06Z", seq, h)
    _put(spool, "runs/gcp/2026-11-03/1405.jsonl", r1, now - 60)
    _put(spool, "runs/gcp/2026-11-03/1406.jsonl", r2, now - 60)
    remote = LocalStore(tmp_path / "r2")
    assert drain_once("gcp", spool, remote, notify_fn=lambda s: True, now_fn=lambda: now) == 2
    # Simulate restart with lost/stale state files: ledger is the source of truth.
    (spool / "last_confirmed_top.gcp.json").unlink(missing_ok=True)
    (spool / "last_confirmed_top.gcp.json").write_text(json.dumps({"seq": 0, "hash": "0" * 64, "at": None}))
    r3, seq, h = _signed_minute("gcp", "2026-11-03T14:07Z", seq, h)
    _put(spool, "runs/gcp/2026-11-03/1407.jsonl", r3, now - 30)
    assert drain_once("gcp", spool, remote, notify_fn=lambda s: True, now_fn=lambda: now) == 1
    assert json.loads(remote.get("chains/gcp/head.json"))["seq"] == 6
    ledger = (spool / "uploaded.gcp.txt").read_text().split()
    assert ledger == ["runs/gcp/2026-11-03/1405.jsonl", "runs/gcp/2026-11-03/1406.jsonl", "runs/gcp/2026-11-03/1407.jsonl"]


def test_uploader_pruning_keeps_newest_uploaded_and_local_head(tmp_path):
    spool = tmp_path / "spool"
    now = 1_800_000_000.0
    r1, seq, h = _signed_minute("gcp", "2026-11-03T14:05Z", 0, "0" * 64)
    r2, seq2, h2 = _signed_minute("gcp", "2026-11-03T14:06Z", seq, h)
    r3, seq3, h3 = _signed_minute("gcp", "2026-11-03T14:07Z", seq2, h2)
    old = now - 9 * 86400
    _put(spool, "runs/gcp/2026-11-03/1405.jsonl", r1, old)
    _put(spool, "runs/gcp/2026-11-03/1406.jsonl", r2, old)
    _put(spool, "runs/gcp/2026-11-03/1407.jsonl", r3, old)
    # local head (runner) points at 1406
    (spool / "chains/gcp").mkdir(parents=True, exist_ok=True)
    (spool / "chains/gcp/head.json").write_text(json.dumps({"seq": seq2, "hash": h2, "at": "x"}))
    remote = LocalStore(tmp_path / "r2")
    assert drain_once("gcp", spool, remote, notify_fn=lambda s: True, now_fn=lambda: now) == 3
    assert not (spool / "runs/gcp/2026-11-03/1405.jsonl").exists()
    assert (spool / "runs/gcp/2026-11-03/1406.jsonl").exists()   # local head's file kept
    assert (spool / "runs/gcp/2026-11-03/1407.jsonl").exists()   # newest uploaded kept
    assert (spool / "chains/gcp/head.json").exists()


def test_uploader_reads_only_pending_files_and_pings_watchdog_during_scan(tmp_path, monkeypatch):
    """SRE final QA item 2: uploaded files are not re-read each pass; the watchdog is pinged during the scan."""
    import server.uploader as up
    spool = tmp_path / "spool"
    now = 1_800_000_000.0
    seq, h = 0, "0" * 64
    for i in range(5):
        recs, seq, h = _signed_minute("gcp", f"2026-11-03T14:0{i}Z", seq, h)
        _put(spool, f"runs/gcp/2026-11-03/140{i}.jsonl", recs, now - 60)
    remote = LocalStore(tmp_path / "r2")
    assert drain_once("gcp", spool, remote, notify_fn=lambda s: True, now_fn=lambda: now) == 5
    parsed = []
    real = up.parse_segment

    def spy(path, rel):
        parsed.append(rel)
        return real(path, rel)

    monkeypatch.setattr(up, "parse_segment", spy)
    notes = []
    assert drain_once("gcp", spool, remote, notify_fn=lambda s: notes.append(s) or True, now_fn=lambda: now) == 0
    # Only the newest ledger file is read (to confirm the durable top); the other uploaded files are not.
    assert parsed == ["runs/gcp/2026-11-03/1404.jsonl"]
    assert "WATCHDOG=1" in notes
