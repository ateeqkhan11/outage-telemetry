"""Fix 2: no official call until enough independent companies have enough recent coverage."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from probe.status import build, readiness
from probe.store import LocalStore, to_jsonl

CFG = json.loads((Path(__file__).parent.parent / "trigger_v1_rolling.json").read_text())
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)


def minutes(hours_back: float, every: int = 1, stop_back_min: int = 1):
    end = NOW - timedelta(minutes=stop_back_min)
    t = NOW - timedelta(hours=hours_back)
    out = []
    while t <= end:
        out.append(t.strftime("%Y-%m-%dT%H:%MZ"))
        t += timedelta(minutes=every)
    return out


def test_two_companies_with_full_recent_coverage_can_decide():
    r = readiness({"microsoft": set(minutes(24)), "cloudflare": set(minutes(24))}, NOW, CFG)
    assert r["ok"] and r["reason"] is None


def test_low_coverage_means_not_enough_data():
    patchy = set(minutes(24, every=2))                     # about 50% of the day
    r = readiness({"microsoft": patchy, "cloudflare": set(minutes(24))}, NOW, CFG)
    assert not r["ok"]
    assert "microsoft" in r["reason"] and "95%" in r["reason"]
    assert r["operators"]["microsoft"]["meets_rule"] is False


def test_stale_company_means_not_enough_data():
    stale = set(minutes(24, stop_back_min=40))              # full day but silent for the last 40 minutes
    r = readiness({"microsoft": stale, "cloudflare": set(minutes(24))}, NOW, CFG)
    assert not r["ok"] and "last report" in r["reason"]


def test_one_company_is_never_enough():
    r = readiness({"cloudflare": set(minutes(24))}, NOW, CFG)
    assert not r["ok"] and "1 of the 2" in r["reason"]


def _records(network, mins, seq0=1):
    out, seq = [], seq0
    for m in mins:
        for svc in ["control"] + CFG["services"]:
            out.append({"network": network, "minute": m, "service": svc, "ok": True, "kind": "ok", "error": None,
                        "latency_ms": 50, "seq": seq, "at": m[:-1] + ":00.000Z", "host": network})
            seq += 1
    return out


def test_status_file_withholds_the_call_until_coverage_is_met(tmp_path):
    store = LocalStore(tmp_path)
    for net, mins in (("github", minutes(24, every=2)), ("cloudflare", minutes(24))):
        recs = _records(net, mins)
        store.put(f"runs/{net}/2026-11-22/all.jsonl", to_jsonl(recs))
    s = build(store, str(tmp_path / "keys"), CFG, now=NOW)
    assert s["can_decide"] is False
    assert s["readiness"]["reason"].startswith("Not enough data")
    assert s["networks"]["cloudflare"]["age_min"] <= 2 and s["networks"]["github"]["coverage_pct"] < 95


def test_status_and_daily_ignore_other_regions(tmp_path):
    from probe.daily import build_day
    store = LocalStore(tmp_path)
    mins = minutes(24)
    for net in ("github", "cloudflare"):
        east = [dict(r, target="us-east-1") for r in _records(net, mins)]
        # Add failing us-west-2 and eu-west-1 records for every minute (must never affect us-east-1)
        west = [dict(r, target="us-west-2", ok=(r["service"] == "control"),
                     kind=("ok" if r["service"] == "control" else "server_error"))
                for r in _records(net, mins, seq0=len(east) + 1)]
        eu = [dict(r, target="eu-west-1", ok=(r["service"] == "control"),
                   kind=("ok" if r["service"] == "control" else "timeout"))
              for r in _records(net, mins, seq0=len(east) + len(west) + 1)]
        store.put(f"runs/{net}/2026-11-22/all.jsonl", to_jsonl(east + west + eu))
    s = build(store, str(tmp_path / "keys"), CFG, now=NOW)
    assert s["overall"] == "up"
    assert s["outages"] == []
    assert all(s["services"][svc]["state"] == "up" for svc in CFG["services"])
    assert all(s["services"][svc]["failed"] == 0 for svc in CFG["services"])

    # Daily coverage for a day with only us-west-2 records must report 0 us-east-1 minutes covered.
    store2 = LocalStore(tmp_path / "d2")
    only_west = [dict(r, target="us-west-2", prev="0" * 64, hash="a" * 64) for r in _records("github", ["2026-11-22T10:00Z"])]
    store2.put("runs/github/2026-11-22/1000.jsonl", to_jsonl(only_west))
    m_east = build_day(store2, "2026-11-22", str(tmp_path / "keys"), region="us-east-1")
    assert m_east["networks"]["github"]["minutes_covered"] == 0
    m_west = build_day(store2, "2026-11-22", str(tmp_path / "keys"), region="us-west-2")
    assert m_west["networks"]["github"]["minutes_covered"] == 1


def test_status_records_shadow_networks_without_voting(tmp_path):
    multi = json.loads((Path(__file__).parent.parent / "trigger_v1_multi_network_draft.json").read_text())
    store = LocalStore(tmp_path)
    mins = minutes(24)
    for net in ("github", "cloudflare"):
        store.put(f"runs/{net}/2026-11-22/all.jsonl", to_jsonl([dict(r, target="us-east-1") for r in _records(net, mins)]))
    # gcp and oracle-a/oracle-b report 100% failure, but are shadow -> must not affect state or readiness.
    for net in ("gcp", "oracle-a", "oracle-b"):
        bad = [dict(r, target="us-east-1", ok=(r["service"] == "control"),
                    kind=("ok" if r["service"] == "control" else "server_error"))
               for r in _records(net, mins)]
        store.put(f"runs/{net}/2026-11-22/all.jsonl", to_jsonl(bad))
    s = build(store, str(tmp_path / "keys"), multi, now=NOW)
    assert s["overall"] == "up"
    assert s["can_decide"] is True
    assert s["voting_networks"] == ["cloudflare", "github"]
    assert s["shadow_networks"] == ["gcp", "oracle-a", "oracle-b"]
    assert s["independent_operators"] == ["cloudflare", "microsoft"]
    assert s["last_minute_voters"] == ["cloudflare", "microsoft"]
    assert s["networks"]["gcp"]["role"] == "shadow" and s["networks"]["gcp"]["counted"] is False
    assert s["networks"]["gcp"]["operator"] == "google" and s["networks"]["gcp"]["coverage_pct"] >= 95
    assert s["networks"]["oracle-a"]["operator"] == "oracle" and s["networks"]["oracle-a"]["role"] == "shadow"
    assert s["networks"]["oracle-b"]["operator"] == "oracle" and s["networks"]["oracle-b"]["role"] == "shadow"


def test_frozen_rolling_config_unchanged_with_failing_shadow_records(tmp_path):
    # Frozen trigger_v1_rolling.json has NO voting_networks key.
    assert "voting_networks" not in CFG
    mins = minutes(24)

    store_base = LocalStore(tmp_path / "base")
    store_shadow = LocalStore(tmp_path / "with_shadow")
    for net in ("github", "cloudflare"):
        data = to_jsonl([dict(r, target="us-east-1") for r in _records(net, mins)])
        store_base.put(f"runs/{net}/2026-11-22/all.jsonl", data)
        store_shadow.put(f"runs/{net}/2026-11-22/all.jsonl", data)

    for net in ("gcp", "oracle-a", "mystery-net"):
        bad = [dict(r, target="us-east-1", ok=(r["service"] == "control"),
                    kind=("ok" if r["service"] == "control" else "server_error"))
               for r in _records(net, mins)]
        store_shadow.put(f"runs/{net}/2026-11-22/all.jsonl", to_jsonl(bad))

    base = build(store_base, str(tmp_path / "keys"), CFG, now=NOW)
    with_shadow = build(store_shadow, str(tmp_path / "keys"), CFG, now=NOW)

    assert with_shadow["overall"] == base["overall"] == "up"
    assert with_shadow["can_decide"] == base["can_decide"] is True
    assert with_shadow["readiness"] == base["readiness"]
    assert with_shadow["independent_operators"] == base["independent_operators"] == ["cloudflare", "microsoft"]
    assert with_shadow["outages"] == base["outages"] == []
    assert with_shadow["voting_networks"] == base["voting_networks"] == ["cloudflare", "github"]
    assert with_shadow["shadow_networks"] == ["gcp", "mystery-net", "oracle-a"]
    for svc in CFG["services"]:
        assert with_shadow["services"][svc]["state"] == base["services"][svc]["state"] == "up"
        assert with_shadow["services"][svc]["uptime_pct"] == base["services"][svc]["uptime_pct"]
        assert with_shadow["services"][svc]["minutes_judged"] == base["services"][svc]["minutes_judged"]
        assert with_shadow["services"][svc]["checks"] == base["services"][svc]["checks"]
        assert with_shadow["services"][svc]["failed"] == base["services"][svc]["failed"] == 0
        assert with_shadow["services"][svc]["timeline"] == base["services"][svc]["timeline"]
        assert with_shadow["shadow"]["services"][svc]["failed"] > 0
    assert sorted(with_shadow["shadow"]["networks"].keys()) == ["gcp", "mystery-net", "oracle-a"]
    assert with_shadow["reference"]["networks"] == {}
