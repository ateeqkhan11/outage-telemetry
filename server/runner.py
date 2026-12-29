"""Always-on VM probe runner for the shadow server networks (gcp, oracle-a, oracle-b).

  python -m server.runner            # settings from the environment (see server/env.example)

Runs six rounds a minute at fixed UTC seconds 0, 10, 20, 30, 40 and 50. Each round runs the control check once,
then the five AWS checks in each configured region, seals every result onto this network's single hash chain,
and buffers the minute in memory. A minute is closed (written atomically to the local spool) at the next minute
plus 2 s, or when the next minute's first round starts, whichever comes first. The separate uploader
(server/uploader.py) drains the spool to R2; this runner never talks to R2.
"""
from __future__ import annotations

import errno
import fcntl
import http.client
import json
import os
import platform
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from probe import checks as chk
from probe.chain import GENESIS, seal
from probe.chainpick import load_segments, walk_chain
from probe.run import RECORD_VERSION, load_signing_key
from probe.store import to_jsonl
from server.uploader import sd_notify

SERVER_NETWORKS = ("gcp", "oracle-a", "oracle-b")
SLOT_S = 10
CLOSE_DELAY_S = 2.0
IDLE_WATCHDOG_S = 15.0
SLOT_LATE_TOLERANCE_S = 1.0
DEFAULT_SPOOL = "/var/lib/nimbus-probe/spool"
CREDENTIAL_ERRORS = {
    "NoCredentialsError", "PartialCredentialsError", "CredentialRetrievalError", "UnauthorizedSSOTokenError",
    "SSOTokenLoadError", "TokenRetrievalError", "NoAuthTokenError", "RefreshWithMFAUnsupportedError",
}


class RunnerError(RuntimeError):
    pass


def log(msg: str, err: bool = False) -> None:
    print(msg, file=sys.stderr if err else sys.stdout, flush=True)


def _dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc)


def iso_ms(ts: float) -> str:
    d = _dt(ts)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def iso_minute(ts: float) -> str:
    return _dt(ts).strftime("%Y-%m-%dT%H:%MZ")


def minute_start(ts: float) -> float:
    return ts - (ts % 60)


def next_slot(now: float) -> float:
    """The first slot time >= now (slots are exact multiples of 10 s since the epoch)."""
    s = int(now // SLOT_S) * SLOT_S
    return float(s) if s >= now else float(s + SLOT_S)


def _ascii(text: str, limit: int) -> str:
    return "".join(c for c in str(text) if 32 <= ord(c) < 127)[:limit]


# ---------------------------------------------------------------- clock

def parse_chrony_tracking(text: str) -> Tuple[bool, Optional[int]]:
    """Parse chronyc -c tracking CSV. Synced only when the leap status (last column) is Normal."""
    parts = [p.strip() for p in text.strip().split(",")]
    if len(parts) < 14:
        return False, None
    try:
        offset_ms = int(round(float(parts[4]) * 1000))
    except ValueError:
        return False, None
    return parts[-1] == "Normal", offset_ms


def chrony_clock() -> Tuple[bool, Optional[int]]:
    try:
        out = subprocess.run(["chronyc", "-c", "tracking"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False, None
    if out.returncode != 0:
        return False, None
    return parse_chrony_tracking(out.stdout)


def git_sha(repo: Path) -> str:
    # Installed copies have no .git (setup rsync excludes it); setup writes the commit SHA to VERSION first.
    try:
        v = (repo / "VERSION").read_text().strip()
        if v:
            return v
    except OSError:
        pass
    try:
        out = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
        sha = out.stdout.strip()
        if out.returncode == 0 and sha:
            return sha
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def rules_version(repo: Path) -> str:
    try:
        return str(json.loads((repo / "trigger_v1.json").read_text()).get("version", "unknown"))
    except (OSError, ValueError):
        return "unknown"


# ---------------------------------------------------------------- control check with a kept-alive connection

class KeepAliveControl:
    """HTTPS GET of the control URL, reusing one connection between rounds (reconnecting when it drops)."""

    def __init__(self, url: str, timeout: float = chk.TIMEOUT_S):
        self.url = url
        self.timeout = timeout
        self.conn: Optional[http.client.HTTPConnection] = None

    def _connect(self) -> http.client.HTTPConnection:
        u = urlsplit(self.url)
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        return cls(u.hostname, u.port, timeout=self.timeout)

    def __call__(self) -> None:
        u = urlsplit(self.url)
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        for attempt in (0, 1):
            if self.conn is None:
                self.conn = self._connect()
            try:
                self.conn.request("GET", path)
                resp = self.conn.getresponse()
                resp.read()
                if resp.status >= 400:
                    err = RuntimeError(f"HTTP {resp.status}")
                    err.status = resp.status  # type: ignore[attr-defined]
                    raise err
                return
            except (http.client.HTTPException, OSError) as e:
                try:
                    self.conn.close()
                finally:
                    self.conn = None
                if attempt == 1 or isinstance(e, (socket.timeout, TimeoutError)):
                    raise


# ---------------------------------------------------------------- durable writes

def fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_new(path: Path, data: bytes) -> None:
    """Write <name>.tmp, fsync it, link it into place (fails if the file exists), fsync the directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    try:
        os.link(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    os.unlink(tmp)
    fsync_dir(path.parent)


def atomic_write(path: Path, data: bytes) -> None:
    """Write <name>.tmp, fsync it, rename into place, fsync the directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


# ---------------------------------------------------------------- runner

class Runner:
    def __init__(
        self,
        env: Optional[Dict[str, str]] = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        checks_by_region: Optional[Dict[str, List[chk.Check]]] = None,
        control: Optional[chk.Check] = None,
        clock_status: Callable[[], Tuple[bool, Optional[int]]] = chrony_clock,
        notify: Callable[[str], bool] = sd_notify,
        hostname: Optional[str] = None,
        sw_version: Optional[str] = None,
    ):
        self.env = dict(os.environ if env is None else env)
        self.clock = clock
        self.sleep = sleep
        self.clock_status = clock_status
        self.notify = notify
        repo = Path(__file__).resolve().parent.parent

        # 1. network
        self.network = self.env.get("PROBE_NETWORK", "").strip()
        if self.network not in SERVER_NETWORKS:
            raise RunnerError(f"PROBE_NETWORK must be one of {', '.join(SERVER_NETWORKS)} (got {self.network!r}); refusing to start")
        host = hostname if hostname is not None else platform.node()
        self.host = _ascii(f"{self.network} {host}", 80)
        self.server_id = _ascii(self.env.get("PROBE_SERVER_ID", "").strip() or host, 80)
        self.sw_version = sw_version or git_sha(repo)
        self.rules_version = self.env.get("PROBE_RULES_VERSION", "").strip()
        if not self.rules_version:
            raise RunnerError("PROBE_RULES_VERSION must be set explicitly in the env file; refusing to start")
        self.account = self.env.get("PROBE_TARGET_ACCOUNT", "").strip()

        # 2. regions
        self.regions = chk.probe_regions(self.env)
        extra = [r for r in self.regions if r != chk.TARGET_REGION]
        if extra and self.env.get("ALLOW_EXTRA_REGIONS", "") != "1":
            raise RunnerError(f"PROBE_REGIONS includes {extra}; regions other than us-east-1 need ALLOW_EXTRA_REGIONS=1")

        self.spool = Path(self.env.get("PROBE_SPOOL_DIR", DEFAULT_SPOOL))
        self.key = None
        self._checks_by_region = checks_by_region
        self._control = control
        self.seq = 0
        self.prev = GENESIS
        self.last_minute: Optional[str] = None      # minute of the last closed file on the chain
        self.buffers: Dict[str, List[dict]] = {}    # minute -> sealed records not yet written
        self.pending: List[str] = []                # closed minutes waiting to be written (disk full)
        self.gap_pending: Optional[dict] = None
        self.gap_checked = False
        self.lock_fd: Optional[int] = None
        self.stop = False
        self.ready_sent = False
        self.rounds_run = 0

    # ---- setup

    def checks_for(self, region: str) -> List[chk.Check]:
        if self._checks_by_region is None:
            self._checks_by_region = {}
        if region not in self._checks_by_region:
            # 20/21: clients are created once per region and reused; default boto3 credential chain.
            self._checks_by_region[region] = chk.aws_checks(self.env, region=region)
        return self._checks_by_region[region]

    def control(self) -> chk.Check:
        if self._control is None:
            self._control = ("control", "HTTPS GET", KeepAliveControl(self.env.get("PROBE_CONTROL_URL", chk.CONTROL_URL)))
        return self._control

    def acquire_lock(self) -> None:
        self.spool.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.spool / f"{self.network}.lock"), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise RunnerError(f"another runner holds the {self.network} lock; refusing to start")
        self.lock_fd = fd

    def head_path(self) -> Path:
        return self.spool / "chains" / self.network / "head.json"

    def load_chain(self) -> None:
        """12. Resume from the local head, else rebuild from the last complete minute file; never from genesis
        when the spool already holds this network's files."""
        runs = self.spool / "runs" / self.network
        files = sorted(runs.glob("*/*.jsonl")) if runs.exists() else []
        segments = load_segments(self.spool, self.network)
        hp = self.head_path()
        head = None
        if hp.exists():
            try:
                h = json.loads(hp.read_text())
                if isinstance(h.get("seq"), int) and isinstance(h.get("hash"), str):
                    head = h
            except (OSError, ValueError, AttributeError):
                head = None

        tip = None
        if segments:
            walk = walk_chain(segments)
            starts = [s for s in segments if s.ok]
            if not walk.chain and starts:
                # Older files were pruned: start from the earliest remaining file's own start.
                first = min(starts, key=lambda s: int(s.first["seq"]))
                walk = walk_chain(segments, first.first["prev"], int(first.first["seq"]) - 1)
            if walk.held:
                raise RunnerError(f"{self.network}: undecided sibling files {[s.rel for s in walk.held]} in the spool; refusing to start")
            if walk.chain:
                tip = dict(walk.tip)
                tip["minute"] = walk.chain[-1].last.get("minute")
        if head is not None and (tip is None or head["seq"] >= tip["seq"]):
            chosen = head
        else:
            chosen = tip
        if chosen is None:
            if files or hp.exists():
                raise RunnerError(f"{self.network}: spool is not empty but the chain cannot be read; refusing to start")
            self.seq, self.prev, self.last_minute = 0, GENESIS, None
            return
        self.seq, self.prev = int(chosen["seq"]), chosen["hash"]
        minute = chosen.get("minute")
        if minute is None:
            for s in segments:
                if s.ok and s.last.get("hash") == self.prev:
                    minute = s.last.get("minute")
        if minute is None and chosen.get("at"):
            minute = str(chosen["at"])[:16] + "Z"
        self.last_minute = minute

    def start(self) -> None:
        self.acquire_lock()
        self.key = load_signing_key(self.env)
        self.load_chain()
        for region in self.regions:
            self.checks_for(region)
        self.control()
        synced, offset = self.clock_status()   # checked, but an unsynced clock never blocks start
        log(f"{self.network}: starting at seq {self.seq}; clock synced={synced} offset_ms={offset}")
        self.notify("READY=1")
        self.ready_sent = True

    # ---- gaps

    def plan_gap(self, slot: float) -> None:
        """Computed from the minute of the first new round, not from startup time."""
        if self.last_minute is None:
            return
        last = datetime.strptime(self.last_minute, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc).timestamp()
        cur = minute_start(slot)
        if cur - last >= 120:
            self.gap_pending = {
                "gap_from": iso_minute(last + 60),
                "gap_to": iso_minute(cur - 60),
                "reason": "runner restarted; minutes not probed are never backfilled",
            }

    # ---- records

    def _seal(self, rec: dict) -> dict:
        self.seq += 1
        r = seal(rec, self.prev, self.seq, self.key)
        self.prev = r["hash"]
        return r

    def _base(self, region: str, minute: str, at: str, rnd: int, clock: Tuple[bool, Optional[int]]) -> dict:
        d = dict(v=RECORD_VERSION, network=self.network, host=self.host, target=region)
        if self.account:
            d["account"] = self.account
        d["started_by"] = "systemd"
        d["minute"] = minute
        d["at"] = at
        synced, offset = clock
        d["clock_synced"] = synced is True
        d["clock_offset_ms"] = offset if isinstance(offset, int) and not isinstance(offset, bool) else None
        d["round"] = rnd
        d["sw_version"] = self.sw_version
        d["rules_version"] = self.rules_version
        d["server_id"] = self.server_id
        return d

    def _fix_outcome(self, out: dict) -> dict:
        err = out.get("error") or ""
        name = err.split(":", 1)[0]
        if not out.get("ok") and (name in CREDENTIAL_ERRORS or "Unable to locate credentials" in err):
            out = dict(out, kind="client_error")
            log(f"{self.network}: AWS credential error recorded as client_error: {err}", err=True)
        return out

    def run_round(self, slot: float) -> None:
        if self.rounds_run == 0 and not self.gap_checked:
            self.gap_checked = True
            self.plan_gap(slot)
        t_start = self.clock()
        clock = self.clock_status()
        minute = iso_minute(slot)
        rnd = int(round(slot % 60)) // SLOT_S
        ctl_service, ctl_op, ctl_fn = self.control()
        ctl_out = chk.run_check(ctl_fn)
        results = []
        for region in self.regions:
            checks = self.checks_for(region)
            with ThreadPoolExecutor(max(1, len(checks))) as ex:
                outs = list(ex.map(lambda c: chk.run_check(c[2]), checks))
            results.append((region, [(svc, op, o) for (svc, op, _), o in zip(checks, outs)]))
        t_end = self.clock()
        at = iso_ms(t_start)
        buf = self.buffers.setdefault(minute, [])
        if self.gap_pending is not None:
            g = self.gap_pending
            self.gap_pending = None
            rec = self._base(self.regions[0], minute, at, rnd, clock)
            rec.update(service="gap", op="GAP_MARKER", ok=False, kind="other", latency_ms=0, status=None, error=None,
                       t_start=iso_ms(t_start), t_end=iso_ms(t_end), **g)
            buf.append(self._seal(rec))
            log(f"{self.network}: GAP_MARKER {g['gap_from']} .. {g['gap_to']}", err=True)
        times = dict(t_start=iso_ms(t_start), t_end=iso_ms(t_end))
        for region, rows in results:
            base = self._base(region, minute, at, rnd, clock)
            buf.append(self._seal(dict(base, service=ctl_service, op=ctl_op, **times, **ctl_out)))
            for svc, op, out in rows:
                buf.append(self._seal(dict(base, service=svc, op=op, **times, **self._fix_outcome(out))))
        self.rounds_run += 1
        self.notify("WATCHDOG=1")

    # ---- writing minutes

    def close_minute(self, minute: str) -> None:
        if self.buffers.get(minute):
            if minute not in self.pending:
                self.pending.append(minute)
        else:
            self.buffers.pop(minute, None)
        self.flush_pending()

    def flush_pending(self) -> None:
        while self.pending:
            minute = self.pending[0]
            try:
                self.write_minute(minute, self.buffers[minute])
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    log(f"ALERT: {self.network}: disk full writing minute {minute}; will retry (nothing unuploaded is deleted)", err=True)
                    return
                raise
            self.pending.pop(0)
            self.buffers.pop(minute, None)

    def write_minute(self, minute: str, records: List[dict]) -> Path:
        day = minute[:10]
        hhmm = minute[11:16].replace(":", "")
        d = self.spool / "runs" / self.network / day
        path = d / f"{hhmm}.jsonl"
        data = to_jsonl(records)
        try:
            write_new(path, data)
        except FileExistsError:
            if path.read_bytes() == data:
                # An earlier attempt wrote this exact file but failed afterwards (e.g. ENOSPC on the
                # directory fsync). It is already written: only finish the head.
                return self._finish_head(minute, records, path)
            seq0 = records[0]["seq"]
            path = d / f"{hhmm}-dup-{seq0}.jsonl"
            log(f"ERROR: {self.network}: {hhmm}.jsonl already exists; writing {path.name} instead (never overwrite)", err=True)
            n = 2
            while True:
                try:
                    write_new(path, data)
                    break
                except FileExistsError:
                    if path.read_bytes() == data:
                        return self._finish_head(minute, records, path)
                    path = d / f"{hhmm}-dup-{seq0}-{n}.jsonl"
                    n += 1
        return self._finish_head(minute, records, path)

    def _finish_head(self, minute: str, records: List[dict], path: Path) -> Path:
        last = records[-1]
        atomic_write(self.head_path(), json.dumps({"seq": last["seq"], "hash": last["hash"], "at": last["at"],
                                                   "minute": minute}).encode())
        self.last_minute = minute
        return path

    def close_due(self, now: float) -> None:
        """14. Close minute M at M+1 plus 2 s (unless the next minute's first round already closed it)."""
        for minute in sorted(self.buffers):
            if minute in self.pending:
                continue
            start = datetime.strptime(minute, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc).timestamp()
            if now >= start + 60 + CLOSE_DELAY_S:
                self.close_minute(minute)
        self.flush_pending()

    def close_before_round(self, slot: float) -> None:
        slot_minute = iso_minute(slot)
        for minute in sorted(self.buffers):
            if minute < slot_minute and minute not in self.pending:
                self.close_minute(minute)

    # ---- main loop

    def _sleep_until(self, target: float) -> None:
        while not self.stop:
            now = self.clock()
            if now >= target:
                return
            wake = min(target, now + IDLE_WATCHDOG_S)
            for minute in self.buffers:
                if minute in self.pending:
                    continue
                start = datetime.strptime(minute, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc).timestamp()
                deadline = start + 60 + CLOSE_DELAY_S
                if now < deadline < wake:
                    wake = deadline
            self.sleep(max(0.0, wake - now))
            self.notify("WATCHDOG=1")
            self.close_due(self.clock())

    def serve(self, max_rounds: Optional[int] = None) -> None:
        slot = next_slot(self.clock())
        while not self.stop:
            self._sleep_until(slot)
            if self.stop:
                break
            late = self.clock() - slot
            if late > SLOT_LATE_TOLERANCE_S:
                # Delayed wakeup: never run an old slot late. Skip it and wait for the next slot.
                log(f"{self.network}: woke {int(late * 1000)} ms after slot {iso_ms(slot)}; skipping it (never run a slot late)", err=True)
                slot += SLOT_S
                continue
            self.close_before_round(slot)
            self.run_round(slot)
            if max_rounds is not None and self.rounds_run >= max_rounds:
                break
            end = self.clock()
            nxt = slot + SLOT_S
            while nxt <= end:
                log(f"{self.network}: round at {iso_ms(slot)} overran; skipping slot {iso_ms(nxt)}", err=True)
                nxt += SLOT_S
            slot = nxt
            self.close_due(self.clock())

    def shutdown(self) -> None:
        """17. Close the current minute with the rounds already completed, fsync, and exit."""
        for minute in sorted(self.buffers):
            if minute not in self.pending:
                self.close_minute(minute)
        self.flush_pending()
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None


def main(argv: Optional[List[str]] = None) -> None:
    try:
        runner = Runner()
        runner.start()
    except (RunnerError, SystemExit) as e:
        log(f"runner refused to start: {e}", err=True)
        raise SystemExit(1)

    def _stop(signum, frame):
        runner.stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        runner.serve()
    finally:
        runner.shutdown()


if __name__ == "__main__":
    main()
