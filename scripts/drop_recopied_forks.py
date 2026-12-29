"""Drop AWS run files that S3 sync copied back after they were already archived.

  python scripts/drop_recopied_forks.py --store store --network aws

Live save() syncs s3://$REF_BUCKET/runs/aws/<day> into store/runs/aws/<day>. prune_forks.py then moves abandoned
files into archive/forks/aws/<day>/. The bucket still holds those objects, so the next sync copies them back into
runs/, prune archives them again, and the daily archive log repeats the same moves.

This runs after that sync and before prune. A file is removed from runs/ only when archive/forks/aws/ already has
the same relative path and the same bytes. Archive copies are never deleted.

A matching file is left in runs/ and reported when:
  - any of its records is on the continuing main chain, or the main chain cannot be determined;
  - the walk back from head.json stops at a missing prev hash before the chain start (64 zeros);
  - it is the only remaining runs/ file for a minute the daily manifest would count as covered.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import prune_forks  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from probe.chainpick import undecided_files  # noqa: E402

# First record on a network chain: prev is 64 zeros (see docs/RECORD_FORMAT.md).
GENESIS = "0" * 64


def archive_copy(root: Path, network: str, run_file: Path) -> Path:
    return root / "archive" / "forks" / network / run_file.parent.name / run_file.name


def same_bytes(a: Path, b: Path) -> bool:
    return a.is_file() and b.is_file() and a.read_bytes() == b.read_bytes()


def minutes_in(path: Path):
    """Minutes the daily manifest would count from this file, or None if they cannot be read."""
    try:
        recs = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    minutes = set()
    for r in recs:
        m = r.get("minute")
        if not m:
            return None
        minutes.add(m)
    return minutes


def hashes_in(path: Path):
    try:
        recs = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    hashes = []
    for r in recs:
        h = r.get("hash")
        if not h:
            return None
        hashes.append(h)
    return hashes


def walk_reaches_start(by_hash: dict, main: set) -> bool:
    """True when the walk back from the head reached the first record.

    The first record marks the start with prev = 64 zeros. A normal start is not a gap.
    The walk is incomplete when it stops because the next prev hash is missing from runs/.
    """
    if not main:
        return False
    starts = [by_hash[h] for h in main if by_hash[h].get("prev") not in by_hash]
    return len(starts) == 1 and starts[0].get("prev") == GENESIS


def main_chain(root: Path, network: str):
    """(main hash set or None, reason if the chain cannot be determined)."""
    head_p = root / "chains" / network / "head.json"
    if not head_p.exists():
        return None, "no head.json"
    try:
        head_hash = json.loads(head_p.read_text())["hash"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return None, "head.json unreadable"
    by_hash, _ = prune_forks.load(root, network)
    if head_hash not in by_hash:
        return None, "head record not in runs/"
    main = prune_forks.main_path(by_hash, head_hash)
    if not walk_reaches_start(by_hash, main):
        return None, "main chain could not be fully determined"
    return main, None


def plan(root: Path, network: str):
    """Return (files to drop from runs/, notes). Does not delete anything."""
    notes = []
    matches = []
    runs_root = root / "runs" / network
    if not runs_root.exists():
        return [], [f"{network}: no runs/ files"]
    for f in sorted(runs_root.glob("*/*.jsonl")):
        archived = archive_copy(root, network, f)
        if same_bytes(f, archived):
            matches.append(f)

    if not matches:
        return [], notes

    main, unknown = main_chain(root, network)
    candidates = []
    held = undecided_files(root, network)
    for f in matches:
        rel = f"{f.parent.name}/{f.name}"
        if f.relative_to(root).as_posix() in held:
            notes.append(f"{network}: kept {rel}: held by chainpick (undecided siblings)")
            continue
        if unknown:
            notes.append(f"{network}: kept {rel}: cannot tell recopied fork from main-chain file ({unknown})")
            continue
        hashes = hashes_in(f)
        if hashes is None:
            notes.append(f"{network}: kept {rel}: cannot tell recopied fork from main-chain file (unreadable records)")
            continue
        if any(h in main for h in hashes):
            notes.append(f"{network}: kept {rel}: on the continuing main chain")
            continue
        candidates.append(f)

    # A candidate may drop only if every minute it covers is still present in a file we will keep.
    keep = [p for p in runs_root.glob("*/*.jsonl") if p not in candidates]
    keep_minutes = set()
    for p in keep:
        mins = minutes_in(p)
        if mins:
            keep_minutes |= mins

    drops = []
    for f in candidates:
        rel = f"{f.parent.name}/{f.name}"
        mins = minutes_in(f)
        if mins is None:
            notes.append(f"{network}: kept {rel}: cannot read minutes for the daily coverage check")
            continue
        missing = sorted(m for m in mins if m not in keep_minutes)
        if missing:
            notes.append(f"{network}: kept {rel}: only runs/ file for covered minute(s) {', '.join(missing)}")
            keep_minutes |= mins
            continue
        drops.append(f)
    return drops, notes


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--store", default="store")
    ap.add_argument("--network", default="aws")
    ap.add_argument("--dry-run", action="store_true", help="report drops without removing files")
    a = ap.parse_args(argv)
    root = Path(a.store)
    drops, notes = plan(root, a.network)
    for n in notes:
        print(n)
    for f in drops:
        rel = f"{f.parent.name}/{f.name}"
        if a.dry_run:
            print(f"{a.network}: would drop recopied archive file {rel}")
        else:
            f.unlink()
            print(f"{a.network}: dropped recopied archive file {rel}")
    print(f"{a.network}: {len(drops)} recopied archive file(s) {'would be ' if a.dry_run else ''}dropped from runs/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
