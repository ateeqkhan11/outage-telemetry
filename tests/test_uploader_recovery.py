"""A corrupt spool file is quarantined and alerted without halting later valid uploads."""
import json

import pytest

from probe.chain import GENESIS, load_public, public_b64, verify
from probe.store import LocalStore, to_jsonl
from server.uploader import drain_once
from tests.test_chainpick import DAY, KEY, NOW, NOW_TS, minute_file
from scripts.pull_r2 import pull_network

PUB = load_public(public_b64(KEY))


def setup_files(tmp_path, count=5):
    spool = tmp_path / "spool"
    files = []
    seq, h = 0, GENESIS
    for i in range(count):
        hhmm = f"12{i:02d}"
        recs, seq, h = minute_file("gcp", hhmm, seq, h)
        rel = f"runs/gcp/{DAY}/{hhmm}.jsonl"
        put(spool, rel, to_jsonl(recs))
        files.append((rel, recs))
    return spool, files


def put(spool, rel, data, age=60):
    import os
    LocalStore(spool).put(rel, data)
    os.utime(spool / rel, (NOW_TS - age, NOW_TS - age))


def drain(spool, remote):
    return drain_once("gcp", spool, remote, notify_fn=lambda _: True, now_fn=lambda: NOW_TS, pub=PUB)


def recovery(rel):
    return "recovery/" + rel[len("runs/"):]


@pytest.mark.parametrize("corruption", ["json", "signature"])
def test_corrupt_file_quarantined_alerted_and_later_files_uploaded(tmp_path, capsys, corruption):
    spool, files = setup_files(tmp_path)
    remote = LocalStore(tmp_path / "r2")
    bad_rel, bad_recs = files[1]

    if corruption == "json":
        bad = b"{broken json\n"
    else:
        changed = [dict(r) for r in bad_recs]
        changed[0]["ok"] = False
        bad = to_jsonl(changed)
    put(spool, bad_rel, bad)
    # Corrupt a second file too: recovery must cross another marked gap.
    put(spool, files[3][0], b"")

    assert drain(spool, remote) == 3
    assert (spool / "quarantine/gcp" / DAY / "1201.jsonl").read_bytes() == bad
    assert remote.list(f"runs/gcp/") == [files[0][0]]
    assert remote.get(files[0][0]) == to_jsonl(files[0][1])
    for i in (2, 4):
        assert remote.get(recovery(files[i][0])) == to_jsonl(files[i][1])
        assert verify(files[i][1], PUB) == []
    assert remote.get(recovery(files[1][0])) is None
    assert remote.get(recovery(files[3][0])) is None

    head = json.loads(remote.get("chains/gcp/head.json"))
    assert head["seq"] == files[0][1][-1]["seq"]
    assert head["hash"] == files[0][1][-1]["hash"]

    alert = json.loads(remote.get("chains/gcp/upload_alert.json"))
    assert alert["active"] is True and alert["quarantined_count"] == 2
    assert len(remote.list("recovery/gcp/_alerts/")) == 2
    assert len(list((spool / "upload_alerts/gcp").glob("*.json"))) == 2
    gaps = [json.loads(remote.get(k)) for k in remote.list("recovery/gcp/_gaps/")]
    assert sorted((g["after_seq"], g["resumed_seq"]) for g in gaps) == [(2, 5), (6, 9)]
    assert "ALERT: quarantined corrupt spool file" in capsys.readouterr().err

    # Restart loses durable recovery state: the recovery ledger restores the position.
    (spool / "last_recovery_top.gcp.json").unlink()
    assert drain(spool, remote) == 0
    last = files[4][1][-1]
    more, seq, h = minute_file("gcp", "1205", last["seq"], last["hash"])
    rel = f"runs/gcp/{DAY}/1205.jsonl"
    put(spool, rel, to_jsonl(more), age=1)
    assert drain(spool, remote) == 0                 # too young
    put(spool, rel, to_jsonl(more))
    assert drain(spool, remote) == 1
    assert remote.get(recovery(rel)) == to_jsonl(more)

    dst = tmp_path / "data"
    pull_network(remote, dst, "gcp", now=NOW)
    assert (dst / recovery(rel)).read_bytes() == to_jsonl(more)
    assert (dst / "chains/gcp/upload_alert.json").exists()
    assert json.loads((dst / "chains/gcp/head.json").read_text())["seq"] == 2


def test_alert_upload_failure_retries_before_recovery_and_keeps_files(tmp_path):
    spool, files = setup_files(tmp_path, count=2)
    put(spool, files[0][0], b"broken")

    class Flaky(LocalStore):
        fail = True

        def put(self, key, data):
            if key.endswith("/upload_alert.json") and self.fail:
                raise RuntimeError("alert unavailable")
            return super().put(key, data)

    remote = Flaky(tmp_path / "r2")
    with pytest.raises(RuntimeError, match="alert unavailable"):
        drain(spool, remote)
    assert (spool / files[1][0]).exists()
    assert remote.list("recovery/gcp/2026") == []
    remote.fail = False
    assert drain(spool, remote) == 1
    assert remote.get("chains/gcp/upload_alert.json") is not None
    assert remote.get(recovery(files[1][0])) == to_jsonl(files[1][1])
    assert remote.get("chains/gcp/head.json") is None


def test_recovery_holds_undecided_siblings(tmp_path):
    spool, files = setup_files(tmp_path, count=1)
    put(spool, files[0][0], b"broken")
    a, _, _ = minute_file("gcp", "1201", 2, files[0][1][-1]["hash"], tag="a")
    b, _, _ = minute_file("gcp", "1201", 2, files[0][1][-1]["hash"], tag="b")
    put(spool, f"runs/gcp/{DAY}/1201.jsonl", to_jsonl(a))
    put(spool, f"runs/gcp/{DAY}/1201-dup-3.jsonl", to_jsonl(b))
    remote = LocalStore(tmp_path / "r2")
    assert drain(spool, remote) == 0
    assert remote.list(f"recovery/gcp/{DAY}/") == []


def test_deadman_reports_uploader_alert():
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    root = Path(__file__).resolve().parent.parent
    result = subprocess.run([node, "workers/test/deadman.mjs"], cwd=root, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
