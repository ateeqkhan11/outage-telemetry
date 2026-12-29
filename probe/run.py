"""Run the probe: every minute, run all checks at once, seal the results onto this network's chain, save them.

  python -m probe.run --network github --minutes 110 --local out # in GitHub Actions (saved every 5 minutes)
  python -m probe.run --network local --minutes 30 --local out # on your laptop, results under ./out

Records are written one object per minute, and the chain head after each minute, so a run killed half-way loses
at most the minute in progress. Runs on one network must never overlap (GitHub: the workflow's concurrency group),
or two runs would both link to the same previous record.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional

from . import checks as chk
from .chain import GENESIS, load_private, seal
from .store import open_store, to_jsonl

RECORD_VERSION = 1


def _iso(ts: float, minute: bool = False) -> str:
    d = datetime.fromtimestamp(ts, timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%MZ") if minute else d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def where_am_i(network: str) -> str:
    """A short, ASCII description of the machine doing the probing (kept in every record)."""
    e = os.environ
    if e.get("GITHUB_RUN_ID"):
        return f"github-actions run {e['GITHUB_RUN_ID']} {e.get('RUNNER_OS', '')}".strip()
    if e.get("AWS_LAMBDA_FUNCTION_NAME"):
        return f"aws-lambda {e['AWS_LAMBDA_FUNCTION_NAME']} {e.get('AWS_REGION', '')}".strip()
    if e.get("WEBSITE_SITE_NAME"):
        return f"azure-functions {e['WEBSITE_SITE_NAME']} {e.get('REGION_NAME', '')}".strip()
    return f"{network} {platform.node()}"[:80]


def _label(text: str) -> str:
    """Short printable-ASCII label (records refuse non-ASCII; a workflow input is user-supplied)."""
    return "".join(c for c in text if 32 <= ord(c) < 127)[:60]


def probe_minute(network: str, checks: List[chk.Check], control: chk.Check, now: float,
                 target: str = chk.TARGET_REGION, extra_fields: Optional[dict] = None) -> List[dict]:
    """Run the control check and every AWS check in parallel; return unsealed records."""
    everything = [control] + checks
    with ThreadPoolExecutor(len(everything)) as ex:
        outcomes = list(ex.map(lambda c: chk.run_check(c[2]), everything))
    host = where_am_i(network)
    extra = {}
    if os.environ.get("PROBE_TARGET_ACCOUNT"):
        extra["account"] = os.environ["PROBE_TARGET_ACCOUNT"]
    if os.environ.get("PROBE_STARTED_BY"):                    # what started this run (fix 3: the scheduler is logged)
        extra["started_by"] = _label(os.environ["PROBE_STARTED_BY"])
    if extra_fields:
        extra.update(extra_fields)
    return [dict(v=RECORD_VERSION, network=network, host=host, target=target, service=svc, op=op,
                 minute=_iso(now, minute=True), at=_iso(now), **extra, **out)
            for (svc, op, _), out in zip(everything, outcomes)]


def run_minutes(network: str, minutes: int, store, key, checks: List[chk.Check], control: chk.Check,
                wait: bool = True, clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                rounds: int = 1, regions: Optional[List[str]] = None,
                checks_by_region: Optional[Dict[str, List[chk.Check]]] = None) -> int:
    """Probe for `minutes` minutes, `rounds` times a minute (evenly spaced), one stored object per minute.

    By default probes `TARGET_REGION` (us-east-1) using `checks`, producing byte-identical records.
    When `checks_by_region` (or `regions`) is supplied, probes each region one after another within each round
    onto the same network chain, recording each region in the signed `target` field.
    """
    head = json.loads(store.get(f"chains/{network}/head.json") or b"null") or {"seq": 0, "hash": GENESIS}
    seq, prev, written = head["seq"], head["hash"], 0
    if checks_by_region is not None:
        region_plan = [(reg, checks_by_region[reg]) for reg in (regions or list(checks_by_region.keys()))]
    elif regions is not None:
        region_plan = [(reg, checks) for reg in regions]
    else:
        region_plan = [(chk.TARGET_REGION, checks)]
    for i in range(minutes):
        if wait and (i > 0 or os.environ.get("PROBE_ALIGN", "1") == "1"):
            sleep(60 - (clock() % 60) + 0.5)                 # start each round just after the minute boundary
        now = clock()
        sealed = []
        for k in range(rounds):
            if k:
                sleep(max(0.0, now + k * 60 / rounds - clock()))
            for r_idx, (reg, reg_checks) in enumerate(region_plan):
                rec_now = clock() if (k or r_idx) else now
                for rec in probe_minute(network, reg_checks, control, rec_now, target=reg):
                    rec["minute"] = _iso(now, minute=True)        # every round in this minute belongs to it
                    seq += 1
                    r = seal(rec, prev, seq, key)
                    prev = r["hash"]
                    sealed.append(r)
        day, hhmm = _iso(now)[:10], _iso(now)[11:16].replace(":", "")
        name = f"runs/{network}/{day}/{hhmm}.jsonl"
        if store.get(name) is not None:                      # never overwrite; can only happen if runs overlap
            name = f"runs/{network}/{day}/{hhmm}-{sealed[0]['seq']}.jsonl"
        store.put(name, to_jsonl(sealed))
        store.put(f"chains/{network}/head.json", json.dumps({"seq": seq, "hash": prev, "at": _iso(now)}).encode())
        written += len(sealed)
        failed = [f"{r['service']}" for r in sealed if not r["ok"]]
        print(f"{_iso(now)} {network}: {len(sealed)} checks, {'failed: ' + ', '.join(sorted(set(failed))) if failed else 'all ok'}", flush=True)
    return written


def load_signing_key(env: Mapping[str, str] = os.environ):
    """Load the Ed25519 private key from PROBE_SIGNING_KEY_FILE (preferred on VMs) or PROBE_SIGNING_KEY."""
    key_file = env.get("PROBE_SIGNING_KEY_FILE", "").strip()
    if key_file:
        p = Path(key_file)
        if not p.is_file():
            raise SystemExit(f"PROBE_SIGNING_KEY_FILE does not exist: {key_file}")
        return load_private(p.read_text(encoding="utf-8").strip())
    seed = env.get("PROBE_SIGNING_KEY", "").strip()
    if not seed:
        raise SystemExit("Set PROBE_SIGNING_KEY_FILE or PROBE_SIGNING_KEY (make one with: python scripts/genkey.py --network NAME)")
    return load_private(seed)


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--network", required=True, help="probe network name: github, azure, cloudflare, gcp, oracle-a, oracle-b, local")
    ap.add_argument("--minutes", type=int, default=1)
    ap.add_argument("--local", help="write to this folder instead of R2")
    ap.add_argument("--no-wait", action="store_true", help="probe immediately instead of on minute boundaries")
    ap.add_argument("--rounds", type=int, default=int(os.environ.get("PROBE_ROUNDS", "6")),
                    help="checks per service per minute, evenly spaced (default 6, every 10 seconds)")
    ap.add_argument("--regions", help="comma-separated AWS regions to probe (default PROBE_REGIONS env or us-east-1)")
    a = ap.parse_args(argv)
    env = dict(os.environ)
    key = load_signing_key(env)
    if a.regions:
        env["PROBE_REGIONS"] = a.regions
    regions = chk.probe_regions(env)
    if regions == [chk.TARGET_REGION]:
        run_minutes(a.network, a.minutes, open_store(a.local), key, chk.aws_checks(env),
                    chk.control_check(env), wait=not a.no_wait, rounds=max(1, a.rounds))
    else:
        by_reg = {reg: chk.aws_checks(env, region=reg) for reg in regions}
        run_minutes(a.network, a.minutes, open_store(a.local), key, [],
                    chk.control_check(env), wait=not a.no_wait, rounds=max(1, a.rounds),
                    regions=regions, checks_by_region=by_reg)


if __name__ == "__main__":
    main()
