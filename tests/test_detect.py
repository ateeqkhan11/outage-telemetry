import json
from pathlib import Path

from probe.detect import detect, minute_states

RAW_CFG = json.loads((Path(__file__).parent.parent / "trigger_v1.json").read_text())
CFG = {**RAW_CFG, "voting_networks": ["github", "azure", "cloudflare", "gcp"]}


def recs(network, minute, control=True, **svc):
    clk = {"clock_synced": True, "clock_offset_ms": 0} if (network == "gcp" or network == "oracle" or network.startswith("oracle-")) else {}
    out = [{"network": network, "minute": minute, "service": "control", "ok": control, **clk}]
    for s in CFG["services"]:
        out.append({"network": network, "minute": minute, "service": s, "ok": svc.get(s, True)})
    return out


def m(i):
    return f"2026-11-03T14:{i:02d}Z"


def test_two_operators_failing_is_down():
    rs = recs("github", m(0), s3=False) + recs("cloudflare", m(0), s3=False) + recs("gcp", m(0))
    assert minute_states(rs, CFG)[m(0)]["s3"] == "down"


def test_github_and_azure_count_as_one_operator():
    # both Microsoft networks fail, Cloudflare is fine: not an AWS outage
    rs = recs("github", m(0), s3=False) + recs("azure", m(0), s3=False) + recs("cloudflare", m(0))
    assert minute_states(rs, CFG)[m(0)]["s3"] == "up"


def test_probe_with_broken_internet_is_not_counted():
    # github's own connection is down (control fails, so everything fails); only cloudflare is usable
    rs = recs("github", m(0), control=False, s3=False, dynamodb=False) + recs("cloudflare", m(0), s3=False)
    assert minute_states(rs, CFG)[m(0)]["s3"] == "unknown"


def test_outage_duration_and_waiting_periods():
    rs = []
    for i in range(0, 59):
        bad = 5 <= i < 5 + 50 and i != 30          # a 50-minute outage with one "up" blip that must not split it
        rs += recs("cloudflare", m(i), lambda_=True, **({"lambda": False} if bad else {}))
        rs += recs("gcp", m(i), **({"lambda": False} if bad else {}))
    out = detect(rs, CFG)
    ev = out["by_service"]["lambda"]
    assert len(ev) == 1 and ev[0]["start"] == m(5) and ev[0]["end"] == m(54) and ev[0]["duration_min"] == 50
    assert ev[0]["meets_waiting_period"] == {"60": False, "120": False}
    assert out["region"][0]["services"] == ["lambda"]


def test_auth_errors_prove_the_service_was_up():
    rs = recs("github", m(0)) + recs("cloudflare", m(0)) + recs("gcp", m(0))
    for r in rs:
        if r["network"] in ("github", "cloudflare") and r["service"] == "s3":
            r.update(ok=False, kind="client_error")          # e.g. our credentials expired on two networks
    assert minute_states(rs, CFG)[m(0)]["s3"] == "unknown"   # only gcp is usable: not enough to call it either way


def test_rolling_rule_catches_a_partial_outage_the_minute_rule_misses():
    import random
    rolling = {**json.loads((Path(__file__).parent.parent / "trigger_v1_rolling.json").read_text()), "voting_networks": ["cloudflare", "gcp"]}
    rng = random.Random(1)
    rs = []
    for i in range(150):
        t = f"2026-11-03T{12 + i // 60:02d}:{i % 60:02d}Z"
        bad = 10 <= i < 140                                   # 130 minutes where half of all calls fail
        for net in ("cloudflare", "gcp"):
            for k in range(6):                                # 6 checks a minute, as the probes run
                for r in recs(net, t, **({"lambda": rng.random() >= 0.5} if bad else {})):
                    rs.append(dict(r, at=f"{t}{k}"))
    longest = lambda cfg: max([e["duration_min"] for e in detect(rs, cfg)["region"]], default=0)
    assert longest(CFG) < 60                                  # flickers: never reaches a 1-hour wait
    assert longest(rolling) >= 120                            # seen as one outage


def test_a_minute_nobody_probed_is_unknown_not_up():
    # fix 3: if a network's run never started, its missing minute can't vote "up"
    rs = recs("github", m(0)) + recs("cloudflare", m(0)) + recs("cloudflare", m(1))
    st = minute_states(rs, CFG)
    assert st[m(0)]["s3"] == "up"
    assert st[m(1)]["s3"] == "unknown"


def test_other_regions_never_affect_us_east_1_states():
    # us-east-1 is completely healthy; us-west-2 and eu-west-1 are 100% down across all operators.
    east = [dict(r, target="us-east-1") for r in (recs("github", m(0)) + recs("cloudflare", m(0)))]
    west = [dict(r, target="us-west-2") for r in (recs("github", m(0), s3=False, ec2=False) + recs("cloudflare", m(0), s3=False, ec2=False))]
    eu = [dict(r, target="eu-west-1") for r in (recs("github", m(0), s3=False, dynamodb=False) + recs("cloudflare", m(0), s3=False, dynamodb=False))]
    # Also include a minute that ONLY has us-west-2 and eu-west-1 records.
    west_m1 = [dict(r, target="us-west-2") for r in (recs("github", m(1), s3=False) + recs("cloudflare", m(1), s3=False))]
    eu_m1 = [dict(r, target="eu-west-1") for r in (recs("github", m(1), s3=False) + recs("cloudflare", m(1), s3=False))]
    all_recs = east + west + eu + west_m1 + eu_m1

    st_east = minute_states(all_recs, CFG)
    assert list(st_east.keys()) == [m(0)]
    assert all(st_east[m(0)][s] == "up" for s in CFG["services"])
    assert detect(all_recs, CFG)["region"] == []

    # Scoring us-west-2 explicitly sees the failure there, and ignores us-east-1.
    st_west = minute_states(all_recs, CFG, region="us-west-2")
    assert st_west[m(0)]["s3"] == "down"
    assert st_west[m(1)]["s3"] == "down"


def test_missing_target_field_is_us_east_1_only():
    from probe.detect import matches_target
    legacy = {"network": "github", "minute": m(0), "service": "s3", "ok": True}
    assert matches_target(legacy, "us-east-1") is True
    assert matches_target(legacy, "us-west-2") is False
    assert matches_target({"target": None}, "us-east-1") is False
    assert matches_target({"target": ""}, "us-east-1") is False
    assert matches_target({"target": "eu-west-1"}, "us-east-1") is False


def test_shadow_networks_do_not_vote_under_explicit_voting_list():
    from probe.detect import minute_voters
    multi = json.loads((Path(__file__).parent.parent / "trigger_v1_multi_network_draft.json").read_text())
    # github and cloudflare are healthy; gcp, oracle-a, oracle-b all fail.
    rs = (
        recs("github", m(0))
        + recs("cloudflare", m(0))
        + recs("gcp", m(0), s3=False)
        + recs("oracle-a", m(0), s3=False)
        + recs("oracle-b", m(0), s3=False)
    )
    st = minute_states(rs, multi)
    assert st[m(0)]["s3"] == "up"
    assert minute_voters(rs, multi)[m(0)] == ["cloudflare", "microsoft"]

    # If only cloudflare + gcp + oracle-a report (github missing), only 1 voting company is present -> unknown.
    rs_one_voter = recs("cloudflare", m(0), s3=False) + recs("gcp", m(0), s3=False) + recs("oracle-a", m(0), s3=False)
    assert minute_states(rs_one_voter, multi)[m(0)]["s3"] == "unknown"


def test_oracle_a_and_oracle_b_pool_into_one_company_when_promoted():
    multi = json.loads((Path(__file__).parent.parent / "trigger_v1_multi_network_draft.json").read_text())
    promoted = dict(multi, voting_networks=["github", "cloudflare", "oracle-a", "oracle-b"],
                    window_minutes=1, window_fail_share=1.0)
    # oracle-a and oracle-b both fail, but cloudflare is healthy -> still only 1 failing company (oracle) -> up.
    rs = [dict(r, at=f"{m(0)}{k}") for k in range(6)
          for r in recs("oracle-a", m(0), s3=False) + recs("oracle-b", m(0), s3=False) + recs("cloudflare", m(0))]
    assert minute_states(rs, promoted)[m(0)]["s3"] == "up"
    from probe.detect import minute_voters
    assert minute_voters(rs, promoted)[m(0)] == ["cloudflare", "oracle"]


def test_default_voting_list_blocks_shadow_and_unknown_without_voting_networks_key():
    # Frozen trigger_v1.json has no voting_networks key: only github and cloudflare may vote.
    rs = (
        recs("github", m(0))
        + recs("cloudflare", m(0))
        + recs("gcp", m(0), s3=False)
        + recs("oracle-a", m(0), s3=False)
        + recs("unknown-net", m(0), s3=False)
    )
    assert minute_states(rs, RAW_CFG)[m(0)]["s3"] == "up"
    # Without github, cloudflare + failing gcp + failing oracle-a + failing unknown-net is only 1 voter -> unknown.
    rs2 = recs("cloudflare", m(0), s3=False) + recs("gcp", m(0), s3=False) + recs("oracle-a", m(0), s3=False) + recs("unknown-net", m(0), s3=False)
    assert minute_states(rs2, RAW_CFG)[m(0)]["s3"] == "unknown"
