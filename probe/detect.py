"""Turn signed probe records from several networks into outage events, using the rules in trigger_v1.json.

  python -m probe.detect daily/2026-11-08/ --config trigger_v1.json

Per minute and per service, each operator (Microsoft, Cloudflare, Google, ...) is one of:
  ok        at least one of its networks completed the check
  fail      its networks reached a site outside AWS (control check passed) but the AWS check failed
  unusable  its probe was down (control failed) or it sent nothing for that minute
A service-minute is DOWN when `operators_required` operators say fail, UNKNOWN when fewer than that are usable.
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .networks import is_voting_network, operator_map

FMT = "%Y-%m-%dT%H:%MZ"
DEFAULT_REGION = "us-east-1"


def matches_target(record: dict, region: str = DEFAULT_REGION) -> bool:
    """Return True if `record` belongs to `region`.

    Old records that genuinely lack the `target` field are treated as us-east-1 only.
    Records with an explicit `target` (including empty or None) must match `region` exactly.
    """
    if "target" not in record:
        return region == DEFAULT_REGION
    return record["target"] == region


def round_counts(records: Iterable[dict], cfg: dict, region: Optional[str] = None):
    """Count checks per minute, network and service: ({minute: {network: {service: [failed, usable]}}}, minutes).

    A network's round counts only if its control check in the same round worked; a failure counts only if its kind
    means the service was down. `minutes` lists every minute in which a counted network sent anything (even a round
    whose control check failed). Reference networks are skipped. The app stores these counts so it can apply the
    rules over long periods without re-reading every record.
    """
    fail_kinds = set(cfg.get("fail_kinds", ["server_error", "timeout", "network", "throttled"]))
    counts: Dict[str, Dict[str, Dict[str, List[int]]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: [0, 0])))
    rounds = defaultdict(dict)                                # (minute, network, at) -> {service: record}
    target_region = region or cfg.get("region", DEFAULT_REGION)
    for r in records:
        if not matches_target(r, target_region):
            continue
        if not is_voting_network(r["network"], cfg):
            continue                                          # reference or shadow network: recorded, never votes
        rounds[(r["minute"], r["network"], r.get("at", r["minute"]))][r["service"]] = r
    for (minute, net, _), res in rounds.items():
        ctl = res.get("control")
        if ctl is None or not ctl["ok"]:
            continue                                          # the probe itself couldn't reach the outside world
        if ctl.get("clock_synced") is False:
            continue                                          # local chrony not synced: round is unusable
        offset_ms = ctl.get("clock_offset_ms")
        if offset_ms is not None and abs(offset_ms) > 1000:
            continue                                          # local clock offset > 1 s: round is unusable
        for svc in cfg["services"]:
            r = res.get(svc)
            if r is None:
                continue
            kind = r.get("kind", "ok" if r["ok"] else "server_error")
            if not r["ok"] and kind not in fail_kinds:
                continue                                      # e.g. 403: AWS answered, so this says nothing about an outage
            c = counts[minute][net][svc]
            c[0] += 0 if r["ok"] else 1
            c[1] += 1
    return counts, sorted({k[0] for k in rounds})


def states_from_counts(counts: Dict[str, Dict[str, Dict[str, List[int]]]], minutes: List[str], cfg: dict) -> Dict[str, Dict[str, str]]:
    """{minute: {service: 'down' | 'up' | 'unknown'}} from per-network counts (see round_counts)."""
    ops = operator_map(cfg)
    by_op: Dict[str, Dict[str, Dict[str, List[int]]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: [0, 0])))
    for minute, nets in counts.items():
        for net, svcs in nets.items():
            for svc, (f, n) in svcs.items():
                c = by_op[minute][ops.get(net, net)][svc]
                c[0] += f
                c[1] += n
    window, share = int(cfg.get("window_minutes", 1)), float(cfg.get("window_fail_share", 1.0))
    need = cfg["operators_required"]
    all_ops = sorted({op for m in by_op.values() for op in m})
    out: Dict[str, Dict[str, str]] = {}
    for i, minute in enumerate(minutes):
        t_now = datetime.strptime(minute, FMT)
        recent = [m for m in minutes[max(0, i - window * 2):i + 1]
                  if (t_now - datetime.strptime(m, FMT)).total_seconds() < window * 60]
        out[minute] = {}
        for svc in cfg["services"]:
            fails = usable = 0
            for op in all_ops:
                f = sum(by_op[m][op][svc][0] for m in recent if op in by_op[m])
                n = sum(by_op[m][op][svc][1] for m in recent if op in by_op[m])
                # share 1.0 (the minute rule): an operator fails only if every usable check it made failed
                st = "unusable" if n == 0 else ("fail" if f / n >= share else "ok")
                fails += st == "fail"
                usable += st != "unusable"
            out[minute][svc] = "down" if fails >= need else ("unknown" if usable < need else "up")
    return out


def minute_states(records: Iterable[dict], cfg: dict, region: Optional[str] = None) -> Dict[str, Dict[str, str]]:
    """{minute: {service: 'down' | 'up' | 'unknown'}}

    An operator fails a service when at least "window_fail_share" of its usable checks over the last
    "window_minutes" failed (defaults 1.0 and 1: every check that minute failed). A rolling window with a lower share
    catches partial outages, where some calls still succeed, which a single-minute rule sees as flickering.
    Several checks a minute (probe.run --rounds) make that judgement much less noisy.
    """
    counts, minutes = round_counts(records, cfg, region=region)
    return states_from_counts(counts, minutes, cfg)


def events(states: Dict[str, Dict[str, str]], cfg: dict, key: Optional[str] = None) -> List[dict]:
    """Outage events for one service (key) or for the region (key=None: any service down)."""
    if not states:
        return []
    mins = sorted(states)
    t, end = datetime.strptime(mins[0], FMT), datetime.strptime(mins[-1], FMT)
    timeline = []
    while t <= end:
        m = t.strftime(FMT)
        s = states.get(m, {})
        vals = [s.get(key, "unknown")] if key else [s.get(v, "unknown") for v in cfg["services"]]
        timeline.append((m, "down" if "down" in vals else ("up" if all(v == "up" for v in vals) else "unknown"),
                         sorted(v for v in cfg["services"] if s.get(v) == "down") if not key else [key]))
        t += timedelta(minutes=1)
    out, cur, clear = [], None, 0
    for m, st, svcs in timeline:
        if st == "down":
            if cur is None:
                cur = {"start": m, "end": m, "down_minutes": 0, "unknown_minutes": 0, "services": set()}
            cur["end"], clear = m, 0
            cur["down_minutes"] += 1
            cur["services"].update(svcs)
        elif cur is not None:
            if st == "unknown":
                cur["unknown_minutes"] += 1
            else:
                clear += 1
                if clear >= cfg["recovery_minutes"]:
                    out.append(cur); cur, clear = None, 0
    if cur is not None:
        cur["ongoing"] = True
        out.append(cur)
    for e in out:
        e["duration_min"] = int((datetime.strptime(e["end"], FMT) - datetime.strptime(e["start"], FMT)).total_seconds() // 60) + 1
        e["services"] = sorted(e["services"])
        e["meets_waiting_period"] = {str(w): e["duration_min"] >= w for w in cfg["waiting_periods_min"]}
    return out


def detect(records: Iterable[dict], cfg: dict, region: Optional[str] = None) -> dict:
    st = minute_states(list(records), cfg, region=region)
    return {"rules": cfg["version"], "minutes": len(st), "region": events(st, cfg),
            "by_service": {s: events(st, cfg, s) for s in cfg["services"]}}


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description="Find outage events in probe results")
    ap.add_argument("path", help="a folder of <network>.jsonl files (e.g. daily/2026-11-08/) or one file")
    ap.add_argument("--config", default="trigger_v1.json")
    a = ap.parse_args(argv)
    p = Path(a.path)
    files = sorted(p.glob("*.jsonl")) if p.is_dir() else [p]
    recs = [json.loads(line) for f in files for line in f.read_text().splitlines() if line.strip()]
    print(json.dumps(detect(recs, json.loads(Path(a.config).read_text())), indent=2))


if __name__ == "__main__":
    main()


def minute_voters(records: Iterable[dict], cfg: dict, region: Optional[str] = None) -> Dict[str, List[str]]:
    """Return {minute: [sorted company names with usable voting data]} so every minute records who voted."""
    counts, minutes = round_counts(records, cfg, region=region)
    ops = operator_map(cfg)
    out: Dict[str, List[str]] = {}
    for m in minutes:
        voters = sorted({ops.get(net, net) for net in counts.get(m, {}) if counts[m][net]})
        out[m] = voters
    return out
