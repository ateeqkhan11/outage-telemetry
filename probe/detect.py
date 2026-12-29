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
from typing import Dict, Iterable, List, Optional, Set

from .networks import is_server_network, is_voting_network, operator_map

FMT = "%Y-%m-%dT%H:%MZ"
DEFAULT_REGION = "us-east-1"
ORACLE_MIN_USABLE_CALLS = 5          # per Oracle server, service and minute


def matches_target(record: dict, region: str = DEFAULT_REGION) -> bool:
    """Return True if `record` belongs to `region`.

    Old records that genuinely lack the `target` field are treated as us-east-1 only.
    Records with an explicit `target` (including empty or None) must match `region` exactly.
    """
    if "target" not in record:
        return region == DEFAULT_REGION
    return record["target"] == region


def clock_reject_reason(network: str, ctl: dict) -> Optional[str]:
    """Return a non-empty reason string if a round's chrony clock metadata makes it unusable, else None.

    For server networks (gcp, oracle-*), `clock_synced` MUST be strictly `True` and `clock_offset_ms`
    MUST be a plain int (not bool) with abs(offset) <= 1000. Malformed values are unusable, never an exception.
    """
    has_clock = ("clock_synced" in ctl) or ("clock_offset_ms" in ctl)
    if not is_server_network(network) and not has_clock:
        return None
    synced = ctl.get("clock_synced")
    offset = ctl.get("clock_offset_ms")
    if synced is False:
        return "clock_unsynced"
    if synced is not True:
        return "clock_malformed"
    if isinstance(offset, bool) or not isinstance(offset, int):
        return "clock_malformed"
    if abs(offset) > 1000:
        return "clock_offset_exceeded"
    return None


def round_counts_with_reasons(records: Iterable[dict], cfg: dict, region: Optional[str] = None):
    """Like `round_counts`, also returning clock rejection reasons per (minute, network)."""
    fail_kinds = set(cfg.get("fail_kinds", ["server_error", "timeout", "network", "throttled"]))
    counts: Dict[str, Dict[str, Dict[str, List[int]]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: [0, 0])))
    rounds = defaultdict(dict)                                # (minute, network, at) -> {service: record}
    clock_reasons: Dict[str, Dict[str, Set[str]]] = defaultdict(lambda: defaultdict(set))
    target_region = region or cfg.get("region", DEFAULT_REGION)
    for r in records:
        if not matches_target(r, target_region):
            continue
        if not is_voting_network(r["network"], cfg):
            continue                                          # reference or shadow network: recorded, never votes
        if r.get("service") == "gap":
            continue                                          # GAP_MARKER written by a server runner after a restart
        rounds[(r["minute"], r["network"], r.get("at", r["minute"]))][r["service"]] = r
    for (minute, net, _), res in rounds.items():
        ctl = res.get("control")
        if ctl is None or not ctl.get("ok"):
            continue                                          # the probe itself couldn't reach the outside world
        reason = clock_reject_reason(net, ctl)
        if reason is not None:
            clock_reasons[minute][net].add(reason)
            continue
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
    # Keep clock reason only for (minute, net) where the network had zero usable checks due to clock
    unusable_clock: Dict[str, Dict[str, str]] = {}
    for minute, nets in clock_reasons.items():
        for net, reasons in nets.items():
            if net not in counts.get(minute, {}):
                unusable_clock.setdefault(minute, {})[net] = ",".join(sorted(reasons))
    return counts, sorted({k[0] for k in rounds}), unusable_clock


def round_counts(records: Iterable[dict], cfg: dict, region: Optional[str] = None):
    """Count checks per minute, network and service: ({minute: {network: {service: [failed, usable]}}}, minutes)."""
    counts, minutes, _ = round_counts_with_reasons(records, cfg, region=region)
    return counts, minutes

def _server_state(f: int, n: int, share: float) -> str:
    return "unusable" if n == 0 else ("fail" if f / n >= share else "ok")


def _oracle_servers_disagree(by_net, recent, svc: str, share: float) -> bool:
    """Oracle vote rule (Michael, Dec 29, 2026): if oracle-a and oracle-b both count for the service
    (at least 5 usable calls in a minute) and their states differ, Oracle's company vote is unknown.
    Oracle is one vote."""
    states = []
    for net in ("oracle-a", "oracle-b"):
        eligible = [by_net[m][net][svc] for m in recent
                    if net in by_net[m] and svc in by_net[m][net]
                    and by_net[m][net][svc][1] >= ORACLE_MIN_USABLE_CALLS]
        f = sum(c[0] for c in eligible)
        n = sum(c[1] for c in eligible)
        states.append(_server_state(f, n, share))
    return "unusable" not in states and states[0] != states[1]


def states_from_counts(counts: Dict[str, Dict[str, Dict[str, List[int]]]], minutes: List[str], cfg: dict) -> Dict[str, Dict[str, str]]:
    """{minute: {service: 'down' | 'up' | 'unknown'}} from per-network counts (see round_counts)."""
    ops = operator_map(cfg)
    by_op: Dict[str, Dict[str, Dict[str, List[int]]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: [0, 0])))
    by_net: Dict[str, Dict[str, Dict[str, List[int]]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: [0, 0])))
    for minute, nets in counts.items():
        for net, svcs in nets.items():
            for svc, (f, n) in svcs.items():
                # Drop Oracle servers with too few usable calls before combining or comparing them.
                if ops.get(net, net) == "oracle" and n < ORACLE_MIN_USABLE_CALLS:
                    continue
                c = by_op[minute][ops.get(net, net)][svc]
                c[0] += f
                c[1] += n
                d = by_net[minute][net][svc]
                d[0] += f
                d[1] += n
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
                if op == "oracle" and _oracle_servers_disagree(by_net, recent, svc, share):
                    st = "unusable"                           # servers disagree: Oracle's one company vote is unknown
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
        voters = sorted({ops.get(net, net) for net in counts.get(m, {}) if counts[m][net]
                     and (ops.get(net, net) != "oracle"
                          or any(n >= ORACLE_MIN_USABLE_CALLS for _, n in counts[m][net].values()))})
        out[m] = voters
    return out
