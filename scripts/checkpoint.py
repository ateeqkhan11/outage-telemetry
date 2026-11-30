"""Copy a running probe's finished minute files into the data-branch store, with a head.json that matches them.

  python scripts/checkpoint.py --src out --dst store --network github

The probe (python -m probe.run --local out) writes each minute file and then its head.json atomically, so every
*.jsonl present under out/ is complete. This copies the ones that are new or changed into store/ and writes
store/chains/<network>/head.json from the highest-seq record copied, never from out/'s head.json: the probe may have
written a newer head than the files listed here, and a head ahead of runs/ would make those files look abandoned.
Run it as often as wanted while the probe runs (the workflow saves every 5 minutes) and once after it exits.
"""
import argparse
import json
import shutil
import sys
from pathlib import Path


def checkpoint(src: Path, dst: Path, network: str) -> int:
    files = sorted((src / "runs" / network).glob("*/*.jsonl"))
    copied, top = 0, None
    for f in files:
        rel = f.relative_to(src)
        data = f.read_bytes()
        lines = [line for line in data.decode().splitlines() if line.strip()]
        first, last = json.loads(lines[0]), json.loads(lines[-1])
        if top is None or last["seq"] > top["seq"]:
            top = dict(last, at=first["at"])     # the probe's head "at" is the minute's first round
        out = dst / rel
        if out.exists() and out.read_bytes() == data:
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".jsonl.tmp")
        shutil.copyfile(f, tmp)
        tmp.replace(out)
        copied += 1
    if top is not None:
        head = dst / "chains" / network / "head.json"
        old = json.loads(head.read_text()) if head.exists() else {"seq": 0}
        if top["seq"] > old.get("seq", 0):
            head.parent.mkdir(parents=True, exist_ok=True)
            head.write_text(json.dumps({"seq": top["seq"], "hash": top["hash"], "at": top["at"]}))
    return copied


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True)
    ap.add_argument("--network", required=True)
    a = ap.parse_args(argv)
    n = checkpoint(Path(a.src), Path(a.dst), a.network)
    print(f"{a.network}: {n} minute file(s) copied to {a.dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
