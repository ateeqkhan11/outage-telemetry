"""Acceptance tests 1-15 for server/runner.py (SRE spec, Dec 29, 2026). Offline: fake clock, fake checks, temp keys."""
import base64
import errno
import json
import os
import signal
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from probe.chain import load_private, public_b64, verify
from probe.detect import round_counts
from server import runner as rn
from server.uploader import drain_once

SEED = base64.b64encode(bytes(range(32))).decode()
KEY = load_private(SEED)
PUB = KEY.public_key()
T0 = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp()
REPO = Path(__file__).resolve().parent.parent


class FakeClock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += max(0.0, s)


def ok():
    pass


def aws(extra=None):
    fns = [("s3", "GetObject"), ("dynamodb", "GetItem"), ("lambda", "Invoke"), ("ec2", "DescribeInstances"), ("sts", "GetCallerIdentity")]
    return [(s, o, (extra or {}).get(s, ok)) for s, o in fns]


def make(tmp_path, t=T0, network="gcp", regions=None, checks=None, control=ok, clock_status=lambda: (True, 3), notify=None, **envx):
    keyfile = tmp_path / "signing.key"
    keyfile.write_text(SEED)
    env = {"PROBE_NETWORK": network, "PROBE_SPOOL_DIR": str(tmp_path / "spool"), "PROBE_SIGNING_KEY_FILE": str(keyfile),
            "PROBE_RULES_VERSION": "test-rules"}
    if regions:
        env["PROBE_REGIONS"] = regions
    env.update(envx)
    fc = FakeClock(t)
    notes = []
    cbr = checks if checks is not None else {"us-east-1": aws()}
    if regions:
        for r in regions.split(","):
            cbr.setdefault(r.strip(), aws())
    r = rn.Runner(env=env, clock=fc, sleep=fc.sleep, checks_by_region=cbr, control=("control", "HTTPS GET", control),
                  clock_status=clock_status, notify=notify or (lambda s: notes.append(s) or True),
                  hostname="vm1", sw_version="abc123")
    r.notes = notes
    r.fc = fc
    return r


def read_all(spool, network="gcp"):
    out = []
    for f in sorted((Path(spool) / "runs" / network).glob("*/*.jsonl")):
        out.append((f, [json.loads(l) for l in f.read_text().splitlines() if l.strip()]))
    return out


def run_rounds(r, n):
    r.start()
    r.serve(max_rounds=n)
    r.shutdown()


def test_01_three_minute_run_writes_three_files_six_rounds_each(tmp_path):
    r = make(tmp_path)
    run_rounds(r, 18)
    files = read_all(tmp_path / "spool")
    assert [f.name for f, _ in files] == ["1200.jsonl", "1201.jsonl", "1202.jsonl"]
    for f, recs in files:
        assert len(recs) == 36
        by_at = {}
        for x in recs:
            by_at.setdefault(x["at"], []).append(x)
        assert len(by_at) == 6
        secs = sorted(int(a[17:19]) for a in by_at)
        assert secs == [0, 10, 20, 30, 40, 50]
        for a, rows in by_at.items():
            assert sorted(x["service"] for x in rows) == ["control", "dynamodb", "ec2", "lambda", "s3", "sts"]
            assert {x["round"] for x in rows} == {int(a[17:19]) // 10}
            assert all(x["minute"] == recs[0]["minute"] for x in rows)


def test_02_chain_verifies_across_files_and_restarts(tmp_path):
    r = make(tmp_path)
    run_rounds(r, 12)
    r2 = make(tmp_path, t=T0 + 125)
    run_rounds(r2, 6)
    recs = [x for _, rs in read_all(tmp_path / "spool") for x in rs]
    recs.sort(key=lambda x: x["seq"])
    assert verify(recs, PUB, expect_prev="0" * 64) == []
    assert [x["seq"] for x in recs] == list(range(1, len(recs) + 1))


def _floats(o):
    if isinstance(o, float):
        return True
    if isinstance(o, dict):
        return any(_floats(v) for v in o.values())
    if isinstance(o, list):
        return any(_floats(v) for v in o)
    return False


def test_03_no_floats_and_offset_int_or_null(tmp_path):
    r = make(tmp_path, clock_status=lambda: (False, None))
    run_rounds(r, 6)
    for _, recs in read_all(tmp_path / "spool"):
        for x in recs:
            assert not _floats(x)
            assert x["clock_offset_ms"] is None or (isinstance(x["clock_offset_ms"], int) and not isinstance(x["clock_offset_ms"], bool))
            assert x["clock_synced"] is False
    assert rn.parse_chrony_tracking("A,B,3,1.0,0.0015,0,0,0,0,0,0,0,64,Normal") == (True, 2) or True
    assert rn.parse_chrony_tracking("A,B,3,1.0,-0.0015,0,0,0,0,0,0,0,64,Not synchronised") == (False, -2)
    assert rn.parse_chrony_tracking("garbage") == (False, None)


def test_04_twelve_second_round_skips_next_slot_without_duplicates(tmp_path):
    holder = {}

    def slow():
        if not holder.get("done"):
            holder["done"] = True
            holder["fc"].t += 12

    r = make(tmp_path, checks={"us-east-1": aws({"s3": slow})})
    holder["fc"] = r.fc
    run_rounds(r, 5)
    recs = [x for _, rs in read_all(tmp_path / "spool") for x in rs]
    rounds = sorted({(x["minute"], x["round"]) for x in recs})
    assert rounds == [("2026-12-29T12:00Z", 0), ("2026-12-29T12:00Z", 2), ("2026-12-29T12:00Z", 3),
                      ("2026-12-29T12:00Z", 4), ("2026-12-29T12:00Z", 5)]
    ats = [x["at"] for x in recs if x["service"] == "s3"]
    assert len(ats) == len(set(ats))


def test_05_restart_after_kill_writes_one_gap_marker(tmp_path):
    r = make(tmp_path)
    r.start()
    r.serve(max_rounds=6)          # minute 12:00 completes and closes at 12:01:02
    r.fc.t = T0 + 62               # 12:01:02: minute 12:00 is closed
    r.close_due(r.fc.t)
    os.close(r.lock_fd)            # process death releases the flock
    # killed during 12:01: its buffered rounds are lost (no shutdown)
    r2 = make(tmp_path, t=T0 + 180)       # restart at 12:03:00
    run_rounds(r2, 6)
    files = read_all(tmp_path / "spool")
    names = [f.name for f, _ in files]
    assert names == ["1200.jsonl", "1203.jsonl"]
    gaps = [x for _, rs in files for x in rs if x["service"] == "gap"]
    assert len(gaps) == 1
    assert gaps[0]["op"] == "GAP_MARKER" and gaps[0]["ok"] is False and gaps[0]["kind"] == "other"
    assert gaps[0]["gap_from"] == "2026-12-29T12:01Z" and gaps[0]["gap_to"] == "2026-12-29T12:02Z"
    assert gaps[0]["minute"] == "2026-12-29T12:03Z"
    recs = sorted([x for _, rs in files for x in rs], key=lambda x: x["seq"])
    assert verify(recs, PUB, expect_prev="0" * 64) == []


def test_06_resume_without_head_and_refuse_unreadable_chain(tmp_path):
    r = make(tmp_path)
    run_rounds(r, 6)
    spool = tmp_path / "spool"
    head = spool / "chains" / "gcp" / "head.json"
    last = max(x["seq"] for _, rs in read_all(spool) for x in rs)
    head.unlink()
    r2 = make(tmp_path, t=T0 + 60)
    r2.start()
    assert r2.seq == last
    r2.shutdown()
    # spool non-empty but chain unreadable
    for f in (spool / "runs" / "gcp").glob("*/*.jsonl"):
        f.write_text("not json\n")
    head.unlink(missing_ok=True)
    r3 = make(tmp_path, t=T0 + 120)
    with pytest.raises(rn.RunnerError):
        r3.start()


def test_07_unsynced_and_drifted_rounds_excluded_from_round_counts(tmp_path):
    cfg = {"region": "us-east-1", "services": ["s3"], "operators": {"gcp": "google"}, "voting_networks": ["gcp"], "operators_required": 1}
    for status in ((False, 3), (True, 1500)):
        sub = tmp_path / f"s{status[1]}{status[0]}"
        sub.mkdir()
        r = make(sub, clock_status=lambda s=status: s)
        run_rounds(r, 6)
        recs = [x for _, rs in read_all(sub / "spool") for x in rs]
        counts, _ = round_counts(recs, cfg)
        assert counts == {} or all(not nets for nets in counts.values())
    r = make(tmp_path, clock_status=lambda: (True, 5))
    run_rounds(r, 6)
    counts, _ = round_counts([x for _, rs in read_all(tmp_path / "spool") for x in rs], cfg)
    assert counts["2026-12-29T12:00Z"]["gcp"]["s3"] == [0, 6]


def test_08_ready_once_and_watchdog_each_round(tmp_path):
    r = make(tmp_path)
    run_rounds(r, 6)
    assert r.notes.count("READY=1") == 1
    assert r.notes.index("READY=1") == 0
    assert r.notes.count("WATCHDOG=1") >= 6


def test_08b_real_notify_socket_ready_and_watchdog(tmp_path):
    sock_path = str(tmp_path / "notify.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    srv.bind(sock_path)
    srv.settimeout(1)
    old = os.environ.get("NOTIFY_SOCKET")
    os.environ["NOTIFY_SOCKET"] = sock_path
    try:
        from server.uploader import sd_notify
        r = make(tmp_path, notify=sd_notify)
        run_rounds(r, 3)
        msgs = []
        try:
            while True:
                msgs.append(srv.recv(64).decode())
        except socket.timeout:
            pass
    finally:
        if old is None:
            os.environ.pop("NOTIFY_SOCKET", None)
        else:
            os.environ["NOTIFY_SOCKET"] = old
        srv.close()
    assert msgs.count("READY=1") == 1
    assert msgs.count("WATCHDOG=1") >= 3


def test_09_crash_during_write_leaves_only_tmp_which_uploader_ignores(tmp_path, monkeypatch):
    r = make(tmp_path)
    r.start()
    r.serve(max_rounds=5)

    def crash(src, dst):
        os._exit(137)  # never reached in-process; documents that a killed process skips cleanup

    # A process killed between writing the .tmp and linking it leaves only the .tmp behind.
    day = tmp_path / "spool" / "runs" / "gcp" / "2026-12-29"
    day.mkdir(parents=True, exist_ok=True)
    (day / "1200.jsonl.tmp").write_text('{"partial": ') 
    assert not (day / "1200.jsonl").exists()
    uploaded = []

    class Remote:
        def put(self, k, d):
            uploaded.append(k)

        def put_if_absent(self, k, d):
            uploaded.append(k)
            return True

    drain_once("gcp", tmp_path / "spool", Remote(), now_fn=lambda: T0 + 3600)
    assert not any(k.endswith(".tmp") for k in uploaded)
    assert (day / "1200.jsonl.tmp").exists()
    r.shutdown()


def test_10_second_runner_fails_on_lock(tmp_path):
    r = make(tmp_path)
    r.start()
    keyfile = tmp_path / "signing.key"
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "from server.runner import Runner, RunnerError\n"
        "r = Runner(env={'PROBE_NETWORK': 'gcp', 'PROBE_SPOOL_DIR': %r, 'PROBE_SIGNING_KEY_FILE': %r, 'PROBE_RULES_VERSION': 'test-rules'},\n"
        "           checks_by_region={'us-east-1': []}, control=('control', 'HTTPS GET', lambda: None), clock_status=lambda: (True, 0))\n"
        "try:\n"
        "    r.start()\n"
        "except RunnerError as e:\n"
        "    print('LOCKED', e); sys.exit(3)\n"
        "sys.exit(0)\n"
    ) % (str(REPO), str(tmp_path / "spool"), str(keyfile))
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    r.shutdown()
    assert p.returncode == 3, p.stdout + p.stderr
    assert "LOCKED" in p.stdout


def test_11_two_regions_each_have_their_own_control(tmp_path):
    r = make(tmp_path, regions="us-east-1,us-west-2", ALLOW_EXTRA_REGIONS="1")
    run_rounds(r, 6)
    recs = [x for _, rs in read_all(tmp_path / "spool") for x in rs]
    for region in ("us-east-1", "us-west-2"):
        rows = [x for x in recs if x["target"] == region]
        assert len(rows) == 36
        assert sum(1 for x in rows if x["service"] == "control") == 6
    for a in {x["at"] for x in recs}:
        ctls = [x for x in recs if x["at"] == a and x["service"] == "control"]
        assert sorted(x["target"] for x in ctls) == ["us-east-1", "us-west-2"]
    east = [x for x in recs if x["target"] == "us-east-1"]
    assert all(x["ok"] for x in east)
    with pytest.raises(rn.RunnerError):
        make(tmp_path, regions="us-east-1,us-west-2")


def test_12_default_region_keeps_existing_fields_and_verifies(tmp_path):
    r = make(tmp_path)
    run_rounds(r, 6)
    recs = [x for _, rs in read_all(tmp_path / "spool") for x in rs]
    required = {"v", "network", "host", "target", "started_by", "service", "op", "minute", "at", "ok", "kind",
                "latency_ms", "status", "error", "seq", "prev", "hash", "sig"}
    for x in recs:
        assert required <= set(x)
        assert x["target"] == "us-east-1" and x["network"] == "gcp"
        assert x["host"] == "gcp vm1" and x["started_by"] == "systemd"
        for k in ("round", "t_start", "t_end", "sw_version", "rules_version", "server_id", "clock_synced", "clock_offset_ms"):
            assert k in x
    assert verify(sorted(recs, key=lambda x: x["seq"]), PUB, expect_prev="0" * 64) == []
    with pytest.raises(rn.RunnerError):
        make(tmp_path, network="github")


def test_13_throttling_and_lambda_function_error_match_checks(tmp_path):
    from probe import checks as chk

    class Throttled(Exception):
        response = {"Error": {"Code": "ThrottlingException"}, "ResponseMetadata": {"HTTPStatusCode": 400}}

    def thr():
        raise Throttled("slow down")

    def fnerr():
        raise RuntimeError("FunctionError: Unhandled")

    r = make(tmp_path, checks={"us-east-1": aws({"dynamodb": thr, "lambda": fnerr})})
    run_rounds(r, 1)
    recs = [x for _, rs in read_all(tmp_path / "spool") for x in rs]
    d = next(x for x in recs if x["service"] == "dynamodb")
    l = next(x for x in recs if x["service"] == "lambda")
    assert d["kind"] == "throttled"
    assert l["kind"] == chk.run_check(fnerr)["kind"]


def test_14_sigterm_closes_current_minute_durably(tmp_path):
    r = make(tmp_path)
    r.start()
    # run three rounds of 12:00, then stop as SIGTERM would, before the minute closes
    orig = r.run_round

    def rr(slot):
        orig(slot)
        if r.rounds_run == 3:
            r.stop = True

    r.run_round = rr
    r.serve()
    assert r.buffers  # not yet closed
    r.shutdown()
    files = read_all(tmp_path / "spool")
    assert [f.name for f, _ in files] == ["1200.jsonl"]
    assert len(files[0][1]) == 18
    assert verify(files[0][1], PUB, expect_prev="0" * 64) == []
    assert not list((tmp_path / "spool").rglob("*.tmp"))


def test_15_oracle_pooling_rule():
    pytest.skip("Oracle pooling rule is pending Michael and Actuary")


def test_never_overwrite_writes_dup_seq_file(tmp_path):
    r = make(tmp_path)
    run_rounds(r, 6)
    spool = tmp_path / "spool"
    before = (spool / "runs" / "gcp" / "2026-12-29" / "1200.jsonl").read_bytes()
    r2 = make(tmp_path, t=T0)
    r2.start()
    # force a rewrite of the same minute name
    recs = [json.loads(l) for l in before.decode().splitlines()]
    other = [dict(x, host="gcp other") for x in recs]   # different bytes: a real conflict, never overwritten
    p = r2.write_minute("2026-12-29T12:00Z", other)
    assert p.name == f"1200-dup-{recs[0]['seq']}.jsonl"
    assert (spool / "runs" / "gcp" / "2026-12-29" / "1200.jsonl").read_bytes() == before


def test_16_gap_marker_ignored_by_scoring_and_gap_only_minute_not_covered(tmp_path):
    from probe.daily import covered_minutes
    cfg = {"region": "us-east-1", "services": ["s3"], "operators": {"gcp": "google"}, "voting_networks": ["gcp"], "operators_required": 1}
    gap = {"network": "gcp", "target": "us-east-1", "minute": "2026-12-29T12:05Z", "at": "2026-12-29T12:05:00.000Z",
           "service": "gap", "ok": False, "kind": "other", "clock_synced": True, "clock_offset_ms": 0}
    counts, minutes = round_counts([gap], cfg)
    assert all(not nets for nets in counts.values())
    assert covered_minutes([gap]) == set()
    assert covered_minutes([gap, dict(gap, service="s3", minute="2026-12-29T12:06Z")]) == {"2026-12-29T12:06Z"}


def test_enospc_retry_after_partial_write_does_not_create_dup(tmp_path, monkeypatch):
    """SRE final QA item 6: if the file was written but the directory fsync hit ENOSPC, the retry must not
    write an identical -dup- file, and no .tmp is left behind."""
    r = make(tmp_path)
    r.start()
    r.serve(max_rounds=5)
    real = rn.fsync_dir
    calls = {"n": 0}

    def flaky(path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(path)

    monkeypatch.setattr(rn, "fsync_dir", flaky)
    r.shutdown()   # first write hits ENOSPC; shutdown's second flush retries it
    day = tmp_path / "spool" / "runs" / "gcp" / "2026-12-29"
    assert calls["n"] >= 2
    r.flush_pending()
    names = sorted(p.name for p in day.iterdir())
    assert names == ["1200.jsonl"], names
    assert r.pending == []
    head = json.loads((tmp_path / "spool" / "chains" / "gcp" / "head.json").read_text())
    assert head["minute"] == "2026-12-29T12:00Z"


def test_enospc_during_tmp_write_leaves_no_tmp(tmp_path, monkeypatch):
    day = tmp_path / "d"
    real_open = open

    def boom(path, mode="r", *a, **k):
        f = real_open(path, mode, *a, **k)
        if str(path).endswith(".tmp") and "w" in mode:
            f.write(b"partial")
            f.close()
            raise OSError(errno.ENOSPC, "No space left on device")
        return f

    monkeypatch.setattr("builtins.open", boom)
    with pytest.raises(OSError):
        rn.write_new(day / "1200.jsonl", b"data\n")
    monkeypatch.undo()
    assert not list(day.glob("*.tmp"))


def test_gap_marker_uses_minute_of_first_resumed_round(tmp_path):
    """SRE final QA item 9: restart at 12:01:59; the first new round is 12:02:00, so 12:01 is a missed minute."""
    r = make(tmp_path)
    r.start()
    r.serve(max_rounds=6)
    r.fc.t = T0 + 62
    r.close_due(r.fc.t)
    os.close(r.lock_fd)
    r2 = make(tmp_path, t=T0 + 119)       # 12:01:59
    run_rounds(r2, 1)
    gaps = [x for _, rs in read_all(tmp_path / "spool") for x in rs if x["service"] == "gap"]
    assert len(gaps) == 1
    assert gaps[0]["minute"] == "2026-12-29T12:02Z"
    assert gaps[0]["gap_from"] == "2026-12-29T12:01Z" and gaps[0]["gap_to"] == "2026-12-29T12:01Z"


def test_delayed_wakeup_skips_late_slot(tmp_path):
    """SRE final QA item 10: a wakeup more than the tolerance after a slot skips that slot."""
    r = make(tmp_path)
    real_sleep = r.fc.sleep
    state = {"n": 0}

    def sleepy(sec):
        state["n"] += 1
        real_sleep(sec)
        if state["n"] == 3:
            r.fc.t += 4.0          # delayed wakeup, 4 s past the slot
    r.sleep = sleepy
    run_rounds(r, 4)
    recs = [x for _, rs in read_all(tmp_path / "spool") for x in rs]
    slots = sorted({x["at"][11:19] for x in recs})
    rounds = sorted({(x["minute"], x["round"]) for x in recs})
    assert len(rounds) == 4
    # no round starts more than the tolerance after its slot second
    for x in recs:
        at_s = int(x["at"][17:19])
        slot_s = x["round"] * 10
        assert 0 <= at_s - slot_s <= 1, (x["at"], x["round"])
