"""Decide which minute files form a probe network's canonical chain, by following prev/seq links.

Shared by the spool uploader (`server/uploader.py`) and `scripts/pull_r2.py`.

Rules:
  - File names do not decide anything. Suffixed files (`HHMM-<seq>.jsonl`, `-dup-` names) are treated
    exactly like canonical `HHMM.jsonl` names; the probe writes a suffixed name when a minute file
    already exists, and either copy can be the real continuation.
  - The chain is followed from a start point (the current head, or GENESIS) along `prev`/`seq` links.
  - When two or more sibling files continue from the same point, the real one is the sibling that a
    later file links back to. If no later file links back to any sibling yet, nothing is decided:
    the siblings are reported as `held` and the walk stops there.
  - A file is never treated as abandoned just because a sibling was seen first.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .chain import GENESIS


@dataclass
class Segment:
    rel: str                      # path relative to the store/spool root, e.g. runs/gcp/2026-12-29/1200-5.jsonl
    path: Path
    records: List[dict] = field(default_factory=list)
    error: Optional[str] = None   # structural problem (bad JSON, missing fields, broken internal links)

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.records)

    @property
    def first(self) -> dict:
        return self.records[0]

    @property
    def last(self) -> dict:
        return self.records[-1]

    @property
    def start(self) -> Tuple[str, int]:
        return (self.first["prev"], int(self.first["seq"]))

    @property
    def next_start(self) -> Tuple[str, int]:
        """The (prev, seq) a following file must have to continue this segment."""
        return (self.last["hash"], int(self.last["seq"]) + 1)

    def head(self) -> dict:
        return {"seq": int(self.last["seq"]), "hash": self.last["hash"], "at": self.first["at"]}


def parse_segment(path: Path, rel: str) -> Segment:
    seg = Segment(rel=rel, path=path)
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        seg.error = f"unreadable: {e}"
        return seg
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        seg.error = "empty file"
        return seg
    recs = []
    for i, ln in enumerate(lines):
        try:
            r = json.loads(ln)
        except json.JSONDecodeError as e:
            seg.error = f"line {i + 1} invalid JSON: {e}"
            return seg
        if not isinstance(r, dict) or any(k not in r for k in ("seq", "hash", "prev", "at")):
            seg.error = f"line {i + 1} is not a record with seq/hash/prev/at"
            return seg
        if isinstance(r["seq"], bool) or not isinstance(r["seq"], int):
            seg.error = f"line {i + 1} seq is not an integer"
            return seg
        recs.append(r)
    for i in range(1, len(recs)):
        if recs[i]["prev"] != recs[i - 1]["hash"] or recs[i]["seq"] != recs[i - 1]["seq"] + 1:
            seg.error = f"broken internal link at seq {recs[i]['seq']}"
            return seg
    seg.records = recs
    return seg


def load_segments(root: Path, network: str, min_day: Optional[str] = None) -> List[Segment]:
    """Parse every `runs/<network>/<day>/*.jsonl` file (optionally only days >= min_day)."""
    root = Path(root)
    out: List[Segment] = []
    base = root / "runs" / network
    if not base.exists():
        return out
    for f in sorted(base.glob("*/*.jsonl")):
        if min_day is not None and f.parent.name < min_day:
            continue
        out.append(parse_segment(f, f.relative_to(root).as_posix()))
    return out


@dataclass
class ChainWalk:
    chain: List[Segment]                  # canonical segments in chain order after the start point
    held: List[Segment]                   # undecided siblings (no later file links back yet)
    abandoned: List[Segment]              # siblings a later file did not link back to
    tip: dict                             # {"seq", "hash", "at"} of the last canonical segment (or the start)
    unlinked: List[Segment] = field(default_factory=list)   # valid files not reachable on the chain
    corrupt: List[Segment] = field(default_factory=list)


def _continued_by_later_file(seg: Segment, by_start: Dict[Tuple[str, int], List[Segment]]) -> bool:
    return any(s is not seg for s in by_start.get(seg.next_start, []))


def walk_chain(segments: List[Segment], start_hash: str = GENESIS, start_seq: int = 0,
               start_at: Optional[str] = None) -> ChainWalk:
    """Follow prev/seq links from (start_hash, start_seq) and return the canonical chain."""
    valid = [s for s in segments if s.ok]
    corrupt = [s for s in segments if not s.ok]
    by_start: Dict[Tuple[str, int], List[Segment]] = {}
    for s in valid:
        by_start.setdefault(s.start, []).append(s)

    chain: List[Segment] = []
    held: List[Segment] = []
    abandoned: List[Segment] = []
    used = set()
    cur_hash, cur_seq, cur_at = start_hash, int(start_seq), start_at
    while True:
        cands = [s for s in by_start.get((cur_hash, cur_seq + 1), []) if id(s) not in used]
        if not cands:
            break
        if len(cands) == 1:
            chosen = cands[0]
        else:
            linked = [c for c in cands if _continued_by_later_file(c, by_start)]
            if len(linked) != 1:
                # Not known yet (none linked back), or contradictory (several linked back): decide nothing.
                held = sorted(cands, key=lambda s: s.rel)
                break
            chosen = linked[0]
            abandoned.extend(c for c in cands if c is not chosen)
        used.add(id(chosen))
        chain.append(chosen)
        cur_hash, cur_seq, cur_at = chosen.last["hash"], int(chosen.last["seq"]), chosen.first["at"]

    on_chain = {id(s) for s in chain} | {id(s) for s in held} | {id(s) for s in abandoned}
    unlinked = [s for s in valid if id(s) not in on_chain]
    return ChainWalk(chain=chain, held=held, abandoned=abandoned,
                     tip={"seq": cur_seq, "hash": cur_hash, "at": cur_at},
                     unlinked=unlinked, corrupt=corrupt)


def undecided_files(root: Path, network: str) -> set:
    """Relative paths of files chainpick is still holding, plus every file that follows a held point.

    prune_forks and drop_recopied_forks must leave these in runs/: until a later minute links back to one
    sibling, no sibling (and nothing continuing from one) may be archived or dropped.
    """
    segments = load_segments(Path(root), network)
    ok = [s for s in segments if s.ok]
    if not ok:
        return set()
    walk = walk_chain(segments)
    if not walk.chain and not walk.held:
        first = min(ok, key=lambda s: int(s.first["seq"]))
        walk = walk_chain(segments, first.first["prev"], int(first.first["seq"]) - 1)
    if not walk.held:
        return set()
    protected = {id(s) for s in walk.held}
    frontier = list(walk.held)
    while frontier:
        cur = frontier.pop()
        for s in ok:
            if id(s) not in protected and s.start == cur.next_start:
                protected.add(id(s))
                frontier.append(s)
    return {s.rel for s in ok if id(s) in protected}
