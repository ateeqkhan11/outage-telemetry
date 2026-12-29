import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import drop_recopied_forks  # noqa: E402
import prune_forks  # noqa: E402

GENESIS = drop_recopied_forks.GENESIS


def rec(seq, prev, tag="", minute=None):
    hhmm = f"{seq:02d}"
    return {"seq": seq, "hash": f"h{seq}{tag}", "prev": prev,
            "at": f"2026-11-28T00:{hhmm}:00Z",
            "minute": minute or f"2026-11-28T00:{hhmm}Z"}


def write_run(root, net, day, name, recs):
    p = root / "runs" / net / day / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in recs))
    return p


def write_archive(root, net, day, name, recs):
    p = root / "archive" / "forks" / net / day / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in recs))
    return p


def set_head(root, net, h):
    p = root / "chains" / net / "head.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"hash": h}))


def chain(n, start_prev=GENESIS):
    out, prev = [], start_prev
    for i in range(1, n + 1):
        r = rec(i, prev)
        out.append(r)
        prev = r["hash"]
    return out


def test_drops_recopied_archive_file_and_keeps_main_chain(tmp_path):
    """S3 sync recopied an archived fork; the continuing main-chain file stays."""
    main = chain(6)
    write_run(tmp_path, "aws", "2026-11-27", "0001.jsonl", main[:3])
    write_run(tmp_path, "aws", "2026-11-28", "0002.jsonl", main[3:])
    fork = [rec(4, main[2]["hash"], "x", "2026-11-28T00:04Z"),
            rec(5, "h4x", "x", "2026-11-28T00:05Z")]
    write_archive(tmp_path, "aws", "2026-11-28", "0002b.jsonl", fork)
    write_run(tmp_path, "aws", "2026-11-28", "0002b.jsonl", fork)   # recopied by sync
    # A later file continues from the main branch, so the sibling is decided rather than held.
    write_run(tmp_path, "aws", "2026-11-28", "0003.jsonl", [rec(7, main[-1]["hash"]), rec(8, "h7")])
    # A main-chain file that also exists in archive (mistaken earlier archive) must stay.
    write_archive(tmp_path, "aws", "2026-11-28", "0002.jsonl", main[3:])
    set_head(tmp_path, "aws", main[-1]["hash"])

    drops, notes = drop_recopied_forks.plan(tmp_path, "aws")
    assert [p.name for p in drops] == ["0002b.jsonl"]
    assert any("0002.jsonl" in n and "main chain" in n for n in notes)

    assert drop_recopied_forks.main(["--store", str(tmp_path), "--network", "aws"]) == 0
    assert not (tmp_path / "runs/aws/2026-11-28/0002b.jsonl").exists()
    assert (tmp_path / "archive/forks/aws/2026-11-28/0002b.jsonl").exists()
    assert (tmp_path / "runs/aws/2026-11-28/0002.jsonl").exists()
    assert (tmp_path / "archive/forks/aws/2026-11-28/0002.jsonl").exists()
    assert (tmp_path / "runs/aws/2026-11-27/0001.jsonl").exists()


def test_dry_run_reports_without_deleting(tmp_path, capsys):
    main = chain(4)
    write_run(tmp_path, "aws", "2026-11-28", "0001.jsonl", main)
    fork = [rec(3, main[1]["hash"], "x", "2026-11-28T00:03Z")]
    write_archive(tmp_path, "aws", "2026-11-28", "0003x.jsonl", fork)
    write_run(tmp_path, "aws", "2026-11-28", "0003x.jsonl", fork)
    set_head(tmp_path, "aws", main[-1]["hash"])
    assert drop_recopied_forks.main(["--store", str(tmp_path), "--network", "aws", "--dry-run"]) == 0
    assert (tmp_path / "runs/aws/2026-11-28/0003x.jsonl").exists()
    out = capsys.readouterr().out
    assert "would drop recopied archive file 2026-11-28/0003x.jsonl" in out


def test_keeps_file_when_main_chain_cannot_be_determined(tmp_path):
    main = chain(3)
    write_run(tmp_path, "aws", "2026-11-28", "0001.jsonl", main)
    fork = [rec(2, main[0]["hash"], "x", "2026-11-28T00:02Z")]
    write_archive(tmp_path, "aws", "2026-11-28", "0002x.jsonl", fork)
    write_run(tmp_path, "aws", "2026-11-28", "0002x.jsonl", fork)
    set_head(tmp_path, "aws", "missing-head")
    drops, notes = drop_recopied_forks.plan(tmp_path, "aws")
    assert drops == []
    assert any("cannot tell" in n for n in notes)
    drop_recopied_forks.main(["--store", str(tmp_path), "--network", "aws"])
    assert (tmp_path / "runs/aws/2026-11-28/0002x.jsonl").exists()
    assert (tmp_path / "archive/forks/aws/2026-11-28/0002x.jsonl").exists()


def test_keeps_only_file_covering_a_minute(tmp_path):
    """A recopied fork that is the sole coverage for a minute stays in runs/."""
    main = chain(3)
    write_run(tmp_path, "aws", "2026-11-28", "0001.jsonl", main)
    fork = [rec(2, main[0]["hash"], "x", "2026-11-28T00:09Z")]
    write_archive(tmp_path, "aws", "2026-11-28", "0009x.jsonl", fork)
    write_run(tmp_path, "aws", "2026-11-28", "0009x.jsonl", fork)
    set_head(tmp_path, "aws", main[-1]["hash"])
    drops, notes = drop_recopied_forks.plan(tmp_path, "aws")
    assert drops == []
    assert any("only runs/ file" in n for n in notes)
    drop_recopied_forks.main(["--store", str(tmp_path), "--network", "aws"])
    assert (tmp_path / "runs/aws/2026-11-28/0009x.jsonl").exists()


def test_different_bytes_are_not_dropped(tmp_path):
    main = chain(3)
    write_run(tmp_path, "aws", "2026-11-28", "0001.jsonl", main)
    archived = [rec(2, main[0]["hash"], "x", "2026-11-28T00:02Z")]
    recopied = [rec(2, main[0]["hash"], "y", "2026-11-28T00:02Z")]
    write_archive(tmp_path, "aws", "2026-11-28", "0002x.jsonl", archived)
    write_run(tmp_path, "aws", "2026-11-28", "0002x.jsonl", recopied)
    set_head(tmp_path, "aws", main[-1]["hash"])
    drops, _ = drop_recopied_forks.plan(tmp_path, "aws")
    assert drops == []
    drop_recopied_forks.main(["--store", str(tmp_path), "--network", "aws"])
    assert (tmp_path / "runs/aws/2026-11-28/0002x.jsonl").exists()


def test_keeps_recopied_main_chain_file_when_walk_stops_at_a_gap(tmp_path):
    """Older main-chain file missing from runs/; recopied pre-gap main file must stay."""
    main = chain(8)
    before_gap = main[:2]
    write_archive(tmp_path, "aws", "2026-11-27", "0001.jsonl", before_gap)
    write_run(tmp_path, "aws", "2026-11-27", "0001.jsonl", before_gap)  # recopied by sync
    # main[2:4] (the older main-chain file that continues the walk) is missing from runs/
    write_run(tmp_path, "aws", "2026-11-28", "0005.jsonl", main[4:])
    # Another runs/ file already covers the recopied file's minutes, so a complete walk
    # would otherwise allow a drop.
    coverage = [rec(2, "other", "c", before_gap[0]["minute"]),
                rec(3, "h2c", "c", before_gap[1]["minute"])]
    write_run(tmp_path, "aws", "2026-11-27", "cover.jsonl", coverage)
    set_head(tmp_path, "aws", main[-1]["hash"])

    drops, notes = drop_recopied_forks.plan(tmp_path, "aws")
    assert drops == []
    assert any("could not be fully determined" in n for n in notes)

    drop_recopied_forks.main(["--store", str(tmp_path), "--network", "aws"])
    assert (tmp_path / "runs/aws/2026-11-27/0001.jsonl").exists()
    assert (tmp_path / "archive/forks/aws/2026-11-27/0001.jsonl").exists()
    assert (tmp_path / "runs/aws/2026-11-27/cover.jsonl").exists()
    assert (tmp_path / "runs/aws/2026-11-28/0005.jsonl").exists()


def test_prune_does_not_rearchive_after_drop(tmp_path):
    main = chain(6)
    write_run(tmp_path, "aws", "2026-11-27", "0001.jsonl", main[:3])
    write_run(tmp_path, "aws", "2026-11-28", "0002.jsonl", main[3:])
    fork = [rec(4, main[2]["hash"], "x", "2026-11-28T00:04Z"),
            rec(5, "h4x", "x", "2026-11-28T00:05Z")]
    write_archive(tmp_path, "aws", "2026-11-28", "0002b.jsonl", fork)
    write_run(tmp_path, "aws", "2026-11-28", "0002b.jsonl", fork)
    set_head(tmp_path, "aws", main[-1]["hash"])
    drop_recopied_forks.main(["--store", str(tmp_path), "--network", "aws"])
    assert prune_forks.main(["--store", str(tmp_path), "--network", "aws"]) == 0
    logs = list((tmp_path / "archive/forks/log").glob("*.md"))
    assert logs == []
    assert (tmp_path / "archive/forks/aws/2026-11-28/0002b.jsonl").exists()
