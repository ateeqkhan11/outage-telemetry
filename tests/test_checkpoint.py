import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import checkpoint  # noqa: E402


def put(root, rel, recs):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in recs))


def r(seq):
    return {"seq": seq, "hash": f"h{seq}", "prev": f"h{seq - 1}", "at": f"t{seq}"}


def test_copies_finished_files_with_a_matching_head(tmp_path):
    src, dst = tmp_path / "out", tmp_path / "store"
    put(src, "runs/github/2026-11-30/0001.jsonl", [r(11), r(12)])
    put(src, "runs/github/2026-11-30/0002.jsonl", [r(13), r(14)])
    (src / "chains/github").mkdir(parents=True)
    (src / "chains/github/head.json").write_text(json.dumps({"seq": 16, "hash": "h16"}))   # probe is ahead
    assert checkpoint.checkpoint(src, dst, "github") == 2
    head = json.loads((dst / "chains/github/head.json").read_text())
    assert head["seq"] == 14 and head["hash"] == "h14"
    assert checkpoint.checkpoint(src, dst, "github") == 0                                  # idempotent


def test_head_never_moves_backwards(tmp_path):
    src, dst = tmp_path / "out", tmp_path / "store"
    (dst / "chains/github").mkdir(parents=True)
    (dst / "chains/github/head.json").write_text(json.dumps({"seq": 20, "hash": "h20"}))
    put(src, "runs/github/2026-11-30/0001.jsonl", [r(5)])
    checkpoint.checkpoint(src, dst, "github")
    assert json.loads((dst / "chains/github/head.json").read_text())["seq"] == 20


def test_nothing_to_copy(tmp_path):
    assert checkpoint.checkpoint(tmp_path / "out", tmp_path / "store", "github") == 0
    assert not (tmp_path / "store/chains").exists()
