import base64
import json

from probe.chain import load_private, load_public, public_b64, verify
from probe.daily import build_day
from probe.run import run_minutes
from probe.store import LocalStore, read_jsonl

KEY = load_private(base64.b64encode(bytes(range(32))).decode())


def ok():
    pass


def boom():
    raise TimeoutError("timed out")


def fake_clock(start):
    t = [start]
    def clock():
        return t[0]
    def sleep(s):
        t[0] += s
    return clock, sleep


def test_run_writes_one_object_per_minute_and_continues_the_chain(tmp_path):
    store = LocalStore(tmp_path)
    clock, sleep = fake_clock(1793714700.0)                 # 2026-11-03 14:05:00 UTC
    checks = [("s3", "GetObject", ok), ("dynamodb", "GetItem", boom)]
    n = run_minutes("local", 3, store, KEY, checks, ("control", "HTTPS GET", ok), wait=True, clock=clock, sleep=sleep)
    assert n == 9
    runs = store.list("runs/local/")
    assert len(runs) == 3 and all(k.endswith(".jsonl") for k in runs)
    recs = [r for k in runs for r in read_jsonl(store.get(k))]
    assert [r["seq"] for r in recs] == list(range(1, 10))
    assert verify(recs, load_public(public_b64(KEY))) == []
    failed = [r for r in recs if not r["ok"]]
    assert len(failed) == 3 and all(r["service"] == "dynamodb" and r["error"].startswith("TimeoutError") for r in failed)
    assert all(r["kind"] == "timeout" for r in failed) and all(r["kind"] == "ok" for r in recs if r["ok"])
    # a second run picks up from the saved head
    run_minutes("local", 1, store, KEY, checks, ("control", "HTTPS GET", ok), wait=True, clock=clock, sleep=sleep)
    head = json.loads(store.get("chains/local/head.json"))
    assert head["seq"] == 12


def test_daily_file_verifies_and_reports_gaps(tmp_path):
    store = LocalStore(tmp_path / "s")
    clock, sleep = fake_clock(1793714700.0)
    run_minutes("local", 5, store, KEY, [("s3", "GetObject", ok)], ("control", "HTTPS GET", ok), clock=clock, sleep=sleep)
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "local.pub").write_text(public_b64(KEY))
    m = build_day(store, "2026-11-03", str(keys))
    s = m["networks"]["local"]
    assert s["chain_valid"] and s["records"] == 10 and s["minutes_covered"] == 5
    assert s["longest_gap_min"] > 0 and len(s["sha256"]) == 64
    assert store.get("daily/2026-11-03/local.jsonl") and store.get("daily/2026-11-03/manifest.json")


def test_records_say_what_started_the_run(tmp_path, monkeypatch):
    monkeypatch.setenv("PROBE_STARTED_BY", "cloudflare-croné\n")      # user-supplied input: cleaned to ASCII
    store = LocalStore(tmp_path)
    clock, sleep = fake_clock(1793714700.0)
    run_minutes("local", 1, store, KEY, [("s3", "GetObject", ok)], ("control", "HTTPS GET", ok), wait=True,
                clock=clock, sleep=sleep)
    recs = [r for k in store.list("runs/local/") for r in read_jsonl(store.get(k))]
    assert recs and all(r["started_by"] == "cloudflare-cron" for r in recs)
    assert verify(recs, load_public(public_b64(KEY))) == []


def test_probe_regions_defaults_and_parsing():
    from probe.checks import probe_regions, region_env
    assert probe_regions({}) == ["us-east-1"]
    assert probe_regions({"PROBE_REGIONS": "  "}) == ["us-east-1"]
    assert probe_regions({"PROBE_REGIONS": "us-east-1, us-west-2, eu-west-1, us-west-2"}) == [
        "us-east-1", "us-west-2", "eu-west-1"
    ]
    env = {"PROBE_BUCKET": "base-b", "PROBE_BUCKET_US_WEST_2": "west-b"}
    assert region_env(env, "PROBE_BUCKET", "us-east-1") == "base-b"
    assert region_env(env, "PROBE_BUCKET", "us-west-2") == "west-b"
    assert region_env(env, "PROBE_BUCKET", "eu-west-1") == "base-b"
    import pytest
    with pytest.raises(ValueError, match="PROBE_BUCKET_EU_WEST_1"):
        region_env(env, "PROBE_BUCKET", "eu-west-1", require_override=True)
    with pytest.raises(ValueError, match="PROBE_TABLE_US_WEST_2"):
        region_env({"PROBE_TABLE": "outage-probe"}, "PROBE_TABLE", "us-west-2", require_override=True)


def test_probe_function_requires_per_region_override(monkeypatch):
    """Reviewer scenario: a non-default region must not silently invoke the us-east-1 Lambda."""
    import pytest
    from probe.checks import aws_checks
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    env = {
        "PROBE_BUCKET": "base-b", "PROBE_BUCKET_US_WEST_2": "west-b",
        "PROBE_TABLE": "base-t", "PROBE_TABLE_US_WEST_2": "west-t",
        "PROBE_FUNCTION": "east-fn",
    }
    with pytest.raises(ValueError, match="PROBE_FUNCTION_US_WEST_2"):
        aws_checks(env, "us-west-2")
    env["PROBE_FUNCTION_US_WEST_2"] = "west-fn"
    checks = aws_checks(env, "us-west-2")          # override present: builds, no AWS call
    assert [c[0] for c in checks] == ["s3", "dynamodb", "lambda", "ec2", "sts"]
    aws_checks({"PROBE_BUCKET": "b", "PROBE_TABLE": "t", "PROBE_FUNCTION": "east-fn"}, "us-east-1")


def test_run_multi_region_keeps_single_chain_and_signed_targets(tmp_path):
    store = LocalStore(tmp_path)
    clock, sleep = fake_clock(1793714700.0)
    by_region = {
        "us-east-1": [("s3", "GetObject", ok)],
        "us-west-2": [("s3", "GetObject", boom)],
        "eu-west-1": [("s3", "GetObject", ok)],
    }
    n = run_minutes("local", 1, store, KEY, [], ("control", "HTTPS GET", ok),
                    wait=True, clock=clock, sleep=sleep, rounds=2,
                    regions=["us-east-1", "us-west-2", "eu-west-1"], checks_by_region=by_region)
    # 2 rounds * 3 regions * (control + s3) = 12 records in one per-minute file and one chain
    assert n == 12
    runs = store.list("runs/local/")
    assert len(runs) == 1
    recs = read_jsonl(store.get(runs[0]))
    assert [r["seq"] for r in recs] == list(range(1, 13))
    assert verify(recs, load_public(public_b64(KEY))) == []
    by_target = {}
    for r in recs:
        by_target.setdefault(r["target"], []).append(r)
    assert sorted(by_target.keys()) == ["eu-west-1", "us-east-1", "us-west-2"]
    assert all(r["ok"] for r in by_target["us-east-1"] if r["service"] == "s3")
    assert all(not r["ok"] for r in by_target["us-west-2"] if r["service"] == "s3")
    assert all(r["ok"] for r in by_target["eu-west-1"] if r["service"] == "s3")


def test_load_signing_key_supports_key_file_and_env(tmp_path):
    from probe.run import load_signing_key
    seed = base64.b64encode(bytes(range(32))).decode()
    kf = tmp_path / "signing.key"
    kf.write_text(seed + "\n")
    k_from_file = load_signing_key({"PROBE_SIGNING_KEY_FILE": str(kf)})
    k_from_env = load_signing_key({"PROBE_SIGNING_KEY": seed})
    assert public_b64(k_from_file) == public_b64(k_from_env) == public_b64(KEY)
