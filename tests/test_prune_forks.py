import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import prune_forks  # noqa: E402


def rec(seq, prev, tag=""):
    return {"seq": seq, "hash": f"h{seq}{tag}", "prev": prev, "at": f"2026-11-28T00:{seq:02d}:00Z"}


def write(root, net, day, name, recs):
    p = root / "runs" / net / day / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in recs))
    return p


def set_head(root, net, h):
    p = root / "chains" / net / "head.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"hash": h}))


def chain(n, start_prev="genesis"):
    out, prev = [], start_prev
    for i in range(1, n + 1):
        r = rec(i, prev)
        out.append(r)
        prev = r["hash"]
    return out


def test_moves_only_the_abandoned_branch(tmp_path):
    main = chain(6)
    write(tmp_path, "aws", "2026-11-27", "0001.jsonl", main[:3])
    write(tmp_path, "aws", "2026-11-28", "0002.jsonl", main[3:])
    fork = [rec(4, main[2]["hash"], "x"), rec(5, "h4x", "x")]          # second run in the same minute
    write(tmp_path, "aws", "2026-11-28", "0002b.jsonl", fork)
    # A later file continues from the main branch, which is what decides the sibling (chainpick holds
    # siblings until a later file links back to one of them).
    write(tmp_path, "aws", "2026-11-28", "0003.jsonl", [rec(7, main[-1]["hash"]), rec(8, "h7")])
    set_head(tmp_path, "aws", "h8")
    assert prune_forks.main(["--store", str(tmp_path), "--network", "aws"]) == 0
    assert (tmp_path / "archive/forks/aws/2026-11-28/0002b.jsonl").exists()
    assert (tmp_path / "runs/aws/2026-11-27/0001.jsonl").exists()
    assert (tmp_path / "runs/aws/2026-11-28/0002.jsonl").exists()
    logs = list((tmp_path / "archive/forks/log").glob("*.md"))
    assert len(logs) == 1 and "0002b.jsonl" in logs[0].read_text()


def test_head_not_in_runs_moves_nothing(tmp_path):
    """The bug of Nov 2026: head.json copied from S3 is newer than the synced files; every file looked abandoned."""
    main = chain(6)
    write(tmp_path, "aws", "2026-11-27", "0001.jsonl", main[:3])
    write(tmp_path, "aws", "2026-11-28", "0002.jsonl", main[3:])
    set_head(tmp_path, "aws", "h7")
    assert prune_forks.main(["--store", str(tmp_path), "--network", "aws"]) == 0
    assert not (tmp_path / "archive").exists()
    assert len(list((tmp_path / "runs/aws").glob("*/*.jsonl"))) == 2


def test_history_before_a_gap_is_left_in_place(tmp_path):
    """Older files whose link to the main path is missing are not forks; they stay."""
    old = chain(3)
    newer = [rec(10, "missing"), rec(11, "h10")]
    write(tmp_path, "aws", "2026-11-26", "0001.jsonl", old)
    write(tmp_path, "aws", "2026-11-28", "0002.jsonl", newer)
    set_head(tmp_path, "aws", "h11")
    assert prune_forks.main(["--store", str(tmp_path), "--network", "aws"]) == 0
    assert (tmp_path / "runs/aws/2026-11-26/0001.jsonl").exists()


def test_refuses_a_mass_move(tmp_path):
    main = chain(2)
    write(tmp_path, "aws", "2026-11-28", "main.jsonl", main)
    for i in range(5):
        write(tmp_path, "aws", "2026-11-28", f"f{i}.jsonl", [rec(2, main[0]["hash"], f"f{i}")])
    set_head(tmp_path, "aws", main[-1]["hash"])
    assert prune_forks.main(["--store", str(tmp_path), "--network", "aws", "--max-files", "3"]) == 2
    assert not (tmp_path / "archive").exists()
