import json
from pathlib import Path

import pytest

from probe.detect import minute_states, minute_voters

M = "2026-12-29T12:00Z"
CFG = {
    "region": "us-east-1", "services": ["s3"], "operators_required": 2,
    "operators": {"github": "microsoft", "cloudflare": "cloudflare",
                  "oracle-a": "oracle", "oracle-b": "oracle"},
    "voting_networks": ["github", "cloudflare", "oracle-a", "oracle-b"],
}


def calls(net, n, ok, minute=M):
    out = []
    for k in range(n):
        at = f"{minute[:-1]}:{k * 10:02d}.000Z"
        clk = {"clock_synced": True, "clock_offset_ms": 0}
        out += [
            {"network": net, "minute": minute, "at": at, "service": "control", "ok": True, **clk},
            {"network": net, "minute": minute, "at": at, "service": "s3", "ok": ok,
             "kind": "ok" if ok else "timeout"},
        ]
    return out


@pytest.mark.parametrize("n", [4, 5, 6])
@pytest.mark.parametrize("reverse", [False, True])
def test_oracle_server_counts_only_with_five_usable_calls(n, reverse):
    first, second = ("oracle-b", "oracle-a") if reverse else ("oracle-a", "oracle-b")
    # One server: 5 failed calls. The other: n good calls.
    rs = calls(first, 5, False) + calls(second, n, True)
    with_github_fail = rs + calls("github", 1, False) + calls("cloudflare", 1, True)
    with_github_ok = rs + calls("github", 1, True)
    if n < 5:
        assert minute_states(with_github_fail, CFG)[M]["s3"] == "down"       # qualified Oracle server fails
    else:
        assert minute_states(with_github_fail, CFG)[M]["s3"] == "up"         # github fails, cloudflare ok, Oracle unknown
        assert minute_states(with_github_ok, CFG)[M]["s3"] == "unknown"

    single = calls(second, n, True) + calls("github", 1, True)
    assert minute_states(single, CFG)[M]["s3"] == ("unknown" if n < 5 else "up")
    assert ("oracle" in minute_voters(single, CFG)[M]) == (n >= 5)


def test_oracle_servers_below_threshold_are_not_pooled_together():
    rs = calls("oracle-a", 4, False) + calls("oracle-b", 4, False) + calls("github", 1, True)
    assert minute_states(rs, CFG)[M]["s3"] == "unknown"
    assert minute_voters(rs, CFG)[M] == ["microsoft"]


@pytest.mark.parametrize("n", [4, 5, 6])
def test_oracle_threshold_ignores_unusable_calls(n):
    rs = calls("oracle-a", 6, False)
    other = calls("oracle-b", n, True)
    extra = calls("oracle-b", 6, True)
    # A round whose control check failed contributes no usable calls.
    for r in extra[n * 2:]:
        if r["service"] == "control":
            r["ok"] = False
        other.append(r)
    state = minute_states(rs + other + calls("github", 1, False), CFG)[M]["s3"]
    assert state == ("down" if n < 5 else "unknown")


def test_oracle_rolling_window_drops_each_insufficient_minute():
    cfg = {**CFG, "window_minutes": 3, "window_fail_share": 0.9}
    m1 = "2026-12-29T12:01Z"
    rs = (calls("oracle-a", 6, False) + calls("oracle-a", 4, True, m1)
          + calls("oracle-b", 4, True) + calls("oracle-b", 4, True, m1)
          + calls("github", 1, False, m1))
    assert minute_states(rs, cfg)[m1]["s3"] == "down"


@pytest.mark.parametrize("n", [1, 4, 5, 6])
def test_github_and_cloudflare_keep_counting_single_calls(n):
    raw = json.loads((Path(__file__).parent.parent / "trigger_v1.json").read_text())
    cfg = {**raw, "services": ["s3"]}
    assert minute_states(calls("github", n, False) + calls("cloudflare", 1, False), cfg)[M]["s3"] == "down"
    assert minute_states(calls("github", 1, True) + calls("cloudflare", n, True), cfg)[M]["s3"] == "up"
    rs = calls("github", n, True) + calls("cloudflare", 1, True)
    assert minute_voters(rs, cfg)[M] == ["cloudflare", "microsoft"]
