"""Move abandoned chain branches out of runs/ into archive/forks/, openly.

  python scripts/prune_forks.py --store store --network aws

If a probe is started twice in the same minute, both copies extend the chain from the same head and the chain forks.
Only one branch continues: the one the network's head.json leads back to. A file is moved to
archive/forks/<network>/<day>/ only when every record in it is on an abandoned branch, i.e. off the main path AND its
own `prev` links lead back onto the main path (a real fork). Moves are listed in archive/forks/log/<YYYY-MM-DD>.md, so
nothing is deleted or hidden and the main chain verifies again.

It refuses to move anything when it cannot be sure what the main path is:
  - head.json names a record that is not in runs/ (e.g. the head was copied from S3 after the files were synced; until
    29 Nov 2026 this made every file look abandoned and whole days were archived by mistake);
  - more than --max-files files would move in one run (real forks are a few files; anything larger is a bug).
Files that mix main-path and off-path records, and off-path records whose ancestry never reaches the main path, are left
in place and reported.
"""
import argparse
import sys
from pathlib import Path as _P

sys.path.insert(0, str(_P(__file__).resolve().parent.parent))
from probe.chainpick import undecided_files  # noqa: E402
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

LOG_DIR = Path("archive") / "forks" / "log"
LOG_HEADER = ("# Abandoned chain branches, {day}\n\nA probe started twice in one minute; both copies signed records "
              "from the same chain head. The branch the chain did not continue from was moved here. Its records are "
              "genuine and still verify with the network's key.\n\n")


def load(root: Path, network: str):
    by_hash, files = {}, {}
    for f in sorted((root / "runs" / network).glob("*/*.jsonl")):
        recs = [json.loads(line) for line in f.read_text().splitlines() if line.strip()]
        files[f] = recs
        for r in recs:
            by_hash[r["hash"]] = r
    return by_hash, files


def main_path(by_hash: dict, head_hash: str) -> set:
    path, h = set(), head_hash
    while h in by_hash and h not in path:
        path.add(h)
        h = by_hash[h]["prev"]
    return path


def forked(by_hash: dict, main: set) -> set:
    """Off-main records whose prev links reach the main path (a real fork). Records whose ancestry runs out first are
    not judged: their history is simply missing from runs/."""
    verdict = {}
    for start in by_hash:
        if start in main or start in verdict:
            continue
        trail, h, result = [], start, False
        while True:
            if h in main:
                result = True
                break
            if h in verdict:
                result = verdict[h]
                break
            if h not in by_hash or h in trail:
                break
            trail.append(h)
            h = by_hash[h]["prev"]
        for t in trail:
            verdict[t] = result
    return {h for h, v in verdict.items() if v}


def plan(root: Path, network: str):
    """(files to move, notes). Moves nothing itself."""
    head_p = root / "chains" / network / "head.json"
    if not head_p.exists():
        return [], [f"{network}: no head, nothing to prune"]
    by_hash, files = load(root, network)
    head_hash = json.loads(head_p.read_text())["hash"]
    if head_hash not in by_hash:
        return [], [f"{network}: head record not in runs/ yet; skipped (nothing moved)"]
    main = main_path(by_hash, head_hash)
    fork = forked(by_hash, main)
    moves, notes = [], []
    held = undecided_files(root, network)
    for f, recs in files.items():
        rel = f.relative_to(root).as_posix()
        if rel in held:
            notes.append(f"{network}: {f.parent.name}/{f.name} is held by chainpick (undecided siblings); left in place")
            continue
        off = [r for r in recs if r["hash"] not in main]
        if not off:
            continue
        if len(off) != len(recs):
            notes.append(f"{network}: {f.parent.name}/{f.name} mixes main and abandoned records; left in place")
        elif not all(r["hash"] in fork for r in recs):
            notes.append(f"{network}: {f.parent.name}/{f.name} is off the main path but does not join it; left in place")
        else:
            moves.append((f, recs))
    return moves, notes


def log_moves(root: Path, network: str, moves) -> None:
    now = datetime.now(timezone.utc)
    log = root / LOG_DIR / f"{now:%Y-%m-%d}.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    if not log.exists():
        log.write_text(LOG_HEADER.format(day=f"{now:%Y-%m-%d}"))
    with log.open("a") as fh:
        for f, recs in moves:
            fh.write(f"- {now:%Y-%m-%dT%H:%MZ} moved {network}/{f.parent.name}/{f.name}: "
                     f"{len(recs)} records, seq {recs[0]['seq']}-{recs[-1]['seq']}, at {recs[0]['at']}\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", default="store")
    ap.add_argument("--network", required=True)
    ap.add_argument("--max-files", type=int, default=30, help="refuse to move more files than this in one run")
    a = ap.parse_args(argv)
    root = Path(a.store)
    moves, notes = plan(root, a.network)
    for n in notes:
        print(n)
    if len(moves) > a.max_files:
        print(f"{a.network}: {len(moves)} files look abandoned, more than --max-files {a.max_files}; "
              "refusing to move any (check the chain by hand)")
        return 2
    for f, _ in moves:
        dest = root / "archive" / "forks" / a.network / f.parent.name / f.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(f), dest)
    if moves:
        log_moves(root, a.network, moves)
    print(f"{a.network}: {len(moves)} abandoned file(s) archived")
    return 0


if __name__ == "__main__":
    sys.exit(main())
