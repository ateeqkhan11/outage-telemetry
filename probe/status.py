"""Build the public status summary the dashboard reads: status/latest.json.

  python -m probe.status --local store --keys keys --config trigger_v1_rolling.json

Covers the last 24 hours of every probe network found in the store:
  - per service: current state, uptime, latency per network, and a 10-minute timeline of failed checks
  - outage events under the trigger rules (counting independent operators only)
  - per network: operator, last result and its age, coverage, longest gap, and whether its signed chain verifies
  - whether an official call can be made at all (fix 2): at least `operators_required` independent companies must each
    have covered 95%+ of the last 24 h and reported within the last 15 minutes; otherwise the state is "not enough data"
  - a few of the latest signed records, so anyone can check one by hand with the public key
"""
from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from .chain import load_public, verify
from .daily import covered_minutes
from .detect import DEFAULT_REGION, detect, matches_target, minute_states, minute_voters, round_counts_with_reasons
from .networks import is_voting_network, network_role, operator_of
from .store import open_store, read_jsonl

FMT = "%Y-%m-%dT%H:%MZ"
BUCKET_MIN = 10
COVERAGE_DEFAULT = {"window_hours": 24, "min_share": 0.95, "max_age_min": 15}


def readiness(minutes_by_operator: dict, now: datetime, cfg: dict) -> dict:
    """Can an official call be made? Each counted company needs enough recent coverage; missing data is never 'up'."""
    rule = {**COVERAGE_DEFAULT, **cfg.get("coverage_rule", {})}
    need = cfg["operators_required"]
    since = (now - timedelta(hours=rule["window_hours"])).replace(tzinfo=None)
    window = rule["window_hours"] * 60
    ops, short = {}, []
    for op, minutes in sorted(minutes_by_operator.items()):
        recent = {m for m in minutes if datetime.strptime(m, FMT) >= since}
        share = len(recent) / window
        last = max(minutes) if minutes else None
        age = int((now.replace(tzinfo=None) - datetime.strptime(last, FMT)).total_seconds() // 60) if last else None
        ok = share >= rule["min_share"] and age is not None and age <= rule["max_age_min"]
        ops[op] = {"coverage_pct": round(100 * share, 1), "age_min": age, "meets_rule": ok}
        if not ok:
            short.append(f"{op} {100 * share:.1f}% of the last {rule['window_hours']} h"
                         + (f", last report {age} min ago" if age is not None and age > rule["max_age_min"] else ""))
    meeting = sum(1 for v in ops.values() if v["meets_rule"])
    ok = meeting >= need
    if ok:
        reason = None
    elif len(ops) < need:
        reason = f"Not enough data: {len(ops)} of the {need} independent companies needed are reporting."
    else:
        reason = (f"Not enough data: {meeting} of the {need} companies needed have "
                  f"{int(rule['min_share'] * 100)}%+ coverage of the last {rule['window_hours']} h ("
                  + "; ".join(short) + ").")
    return {"ok": ok, "reason": reason, "operators": ops,
            "rule": f"{need} independent companies, each with {int(rule['min_share'] * 100)}%+ coverage of the last "
                    f"{rule['window_hours']} h and a report in the last {rule['max_age_min']} min"}


def load_window(store, hours: int, now: datetime) -> List[dict]:
    """Records from the last `hours` hours, read from the per-minute files of every network."""
    since = now - timedelta(hours=hours)
    days = {(since + timedelta(days=i)).strftime("%Y-%m-%d") for i in range((now - since).days + 2)}
    out = []
    for key in store.list("runs/"):
        parts = key.split("/")
        if len(parts) < 4 or parts[2] not in days:
            continue
        for r in read_jsonl(store.get(key)):
            if datetime.strptime(r["minute"], FMT).replace(tzinfo=timezone.utc) >= since:
                out.append(r)
    return sorted(out, key=lambda r: (r["network"], r["seq"]))


def build(store, keys_dir: str, cfg: dict, hours: int = 24, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    all_recs = load_window(store, hours, now)
    target_region = cfg.get("region", DEFAULT_REGION)
    recs = [r for r in all_recs if matches_target(r, target_region)]
    services = cfg["services"]
    reference = set(cfg.get("reference_networks", []))
    nets = sorted({r["network"] for r in all_recs})

    networks = {}
    for net in nets:
        chain_rs = [r for r in all_recs if r["network"] == net]
        rs = [r for r in recs if r["network"] == net]
        pub = Path(keys_dir) / f"{net}.pub"
        problems = verify(chain_rs, load_public(pub.read_text())) if pub.exists() else [f"no public key for {net}"]
        minutes = sorted(covered_minutes(rs))
        gaps, prev = [], None
        for m in minutes:
            t = datetime.strptime(m, FMT)
            if prev and (t - prev).total_seconds() > 60:
                gaps.append(int((t - prev).total_seconds() // 60) - 1)
            prev = t
        role = network_role(net, cfg)
        networks[net] = {
            "operator": "reference (inside AWS, not counted)" if role == "reference" else operator_of(net, cfg),
            "role": role,
            "counted": role == "voter",
            "last_minute": minutes[-1] if minutes else None,
            "age_min": int((now.replace(tzinfo=None) - datetime.strptime(minutes[-1], FMT)).total_seconds() // 60) if minutes else None,
            "coverage_pct": round(100 * len(minutes) / (hours * 60), 1),
            "minutes_covered": len(minutes), "minutes_in_window": hours * 60,
            "longest_gap_min": max(gaps, default=0), "records": len(rs),
            "chain_valid": not problems,
            "problems": problems[:5],
            "host": rs[-1].get("host") if rs else None,
            "account": rs[-1].get("account") if rs else None,
            "started_by": rs[-1].get("started_by") if rs else None,
        }

    counted = [r for r in recs if is_voting_network(r["network"], cfg)]
    usable_counts, _, clock_unusable = round_counts_with_reasons(counted, cfg)
    states = minute_states(counted, cfg)
    voters_by_min = minute_voters(counted, cfg)
    last_min = max(states) if states else None
    voting_nets = sorted(n for n in nets if is_voting_network(n, cfg))
    shadow_nets = sorted(n for n in nets if network_role(n, cfg) == "shadow")
    operators = sorted({operator_of(n, cfg) for n in voting_nets})
    by_op = defaultdict(set)
    for m_key, net_map in usable_counts.items():
        for net, svcs in net_map.items():
            if svcs:
                by_op[operator_of(net, cfg)].add(m_key)
    for op in operators:
        by_op.setdefault(op, set())
    ready = readiness(by_op, now, cfg)
    unknown_clock_reasons = {
        m_key: reasons
        for m_key, reasons in clock_unusable.items()
        if m_key in states and any(states[m_key][s] == "unknown" for s in services)
    }

    shadow_recs = [r for r in recs if network_role(r["network"], cfg) == "shadow"]
    ref_recs = [r for r in recs if network_role(r["network"], cfg) == "reference"]
    ref_nets = sorted(n for n in nets if network_role(n, cfg) == "reference")
    hour_ago = (now - timedelta(hours=1)).replace(tzinfo=None)

    def _group_svc_stats(group_recs: List[dict]) -> dict:
        out = {}
        for svc in services:
            g_rows = [r for r in group_recs if r["service"] == svc]
            g_by_net = defaultdict(list)
            for r in g_rows:
                g_by_net[r["network"]].append(r)
            out[svc] = {
                "checks": len(g_rows),
                "failed": sum(1 for r in g_rows if not r["ok"]),
                "latency_ms_p50_last_hour": {
                    n: int(statistics.median([r["latency_ms"] for r in rs if r["ok"] and datetime.strptime(r["minute"], FMT) >= hour_ago] or [0]))
                    for n, rs in g_by_net.items()
                },
                "last_error": next((r["error"] for r in reversed(g_rows) if r["error"]), None),
            }
        return out

    svc_out = {}
    for svc in services:
        # Voter-only rows for checks, failed counters, and timeline (shadow & reference kept separate).
        rows = [r for r in counted if r["service"] == svc]
        by_net = defaultdict(list)
        for r in rows:
            by_net[r["network"]].append(r)
        known = [m for m in states if states[m][svc] != "unknown"]
        up = sum(1 for m in known if states[m][svc] == "up")
        # timeline: share of failed checks per 10 minutes, voting networks only
        buckets = defaultdict(lambda: [0, 0])
        for r in rows:
            t = datetime.strptime(r["minute"], FMT)
            b = t.replace(minute=t.minute - t.minute % BUCKET_MIN).strftime(FMT)
            buckets[b][0] += 0 if r["ok"] else 1
            buckets[b][1] += 1
        timeline = []
        start = (now - timedelta(hours=hours)).replace(second=0, microsecond=0)
        start = start.replace(minute=start.minute - start.minute % BUCKET_MIN)
        t = start
        while t <= now:
            k = t.replace(tzinfo=None).strftime(FMT)
            f, n = buckets.get(k, (0, 0))
            timeline.append({"t": k, "checks": n, "failed": f})
            t += timedelta(minutes=BUCKET_MIN)
        svc_out[svc] = {
            "state": states[last_min][svc] if last_min else "unknown",
            "uptime_pct": round(100 * up / len(known), 3) if known else None,
            "minutes_judged": len(known),
            "latency_ms_p50_last_hour": {n: int(statistics.median([r["latency_ms"] for r in rs if r["ok"] and datetime.strptime(r["minute"], FMT) >= hour_ago] or [0]))
                                         for n, rs in by_net.items()},
            "checks": len(rows), "failed": sum(1 for r in rows if not r["ok"]),
            "last_error": next((r["error"] for r in reversed(rows) if r["error"]), None),
            "timeline": timeline,
        }

    shadow_section = {
        "networks": {n: networks[n] for n in shadow_nets},
        "services": _group_svc_stats(shadow_recs),
    }
    reference_section = {
        "networks": {n: networks[n] for n in ref_nets},
        "services": _group_svc_stats(ref_recs),
    }

    det = detect(counted, cfg) if counted else {"region": []}
    sample = {}
    for net in nets:
        rs = [r for r in recs if r["network"] == net]
        if rs:
            sample[net] = rs[-3:]
    return {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "window_hours": hours, "region": cfg["region"],
        "rules": {"version": cfg["version"], "operators_required": cfg["operators_required"],
                  "window_minutes": cfg.get("window_minutes", 1), "window_fail_share": cfg.get("window_fail_share", 1.0),
                  "waiting_periods_min": cfg["waiting_periods_min"],
                  "coverage_rule": {**COVERAGE_DEFAULT, **{k: v for k, v in cfg.get("coverage_rule", {}).items() if k != "note"}}},
        "independent_operators": operators,
        "voting_networks": voting_nets,
        "shadow_networks": shadow_nets,
        "last_minute_voters": voters_by_min.get(last_min, []) if last_min else [],
        "clock_unusable_minutes": unknown_clock_reasons,
        "shared_target_accounts": sorted({a for a in [networks[n].get("account") for n in voting_nets]
                                          if a and [networks[m].get("account") for m in voting_nets].count(a) > 1}),
        "can_decide": len(operators) >= cfg["operators_required"] and ready["ok"],
        "readiness": ready,
        "overall": ("down" if last_min and any(states[last_min][s] == "down" for s in services)
                    else ("up" if last_min and all(states[last_min][s] == "up" for s in services) else "unknown")),
        "last_minute": last_min,
        "services": svc_out, "networks": networks, "shadow": shadow_section, "reference": reference_section, "outages": det["region"],
        "public_keys": {n: (Path(keys_dir) / f"{n}.pub").read_text().strip() for n in nets if (Path(keys_dir) / f"{n}.pub").exists()},
        "sample_records": sample,
    }


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description="Build status/latest.json for the dashboard")
    ap.add_argument("--local", required=True, help="the checked-out data branch")
    ap.add_argument("--keys", default="keys")
    ap.add_argument("--config", default="trigger_v1_rolling.json")
    ap.add_argument("--hours", type=int, default=24)
    a = ap.parse_args(argv)
    store = open_store(a.local)
    s = build(store, a.keys, json.loads(Path(a.config).read_text()), a.hours)
    store.put("status/latest.json", json.dumps(s, separators=(",", ":")).encode())
    print(f"status: overall {s['overall']}, operators {s['independent_operators']}, "
          + ", ".join(f"{k} {v['state']}" for k, v in s["services"].items()))


if __name__ == "__main__":
    main()
