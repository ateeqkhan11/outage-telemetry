"""Explicit network roles and operator mapping (voter vs shadow vs reference).

A network only votes on outage states and readiness when it is listed in `voting_networks`.
When a config omits `voting_networks` (such as the frozen `trigger_v1_rolling.json`), ONLY
`VOTING_NETWORKS` (`github`, `cloudflare`) vote; `SHADOW_NETWORKS` and any unknown network
never vote, and `aws` stays `reference`.

Oracle runs two Always Free VMs as separate network IDs (`oracle-a` and `oracle-b`), each with its
own Ed25519 key and hash chain so they can never fork each other's chain; both map to company
`oracle`, so scoring pools their usable calls into one company vote once promoted.
"""
from __future__ import annotations

from typing import Dict, Set, Tuple

VOTING_NETWORKS: Tuple[str, ...] = ("github", "cloudflare")
REFERENCE_NETWORKS: Tuple[str, ...] = ("aws",)
SHADOW_NETWORKS: Tuple[str, ...] = ("gcp", "oracle", "oracle-a", "oracle-b")
SERVER_NETWORKS: Tuple[str, ...] = ("gcp", "oracle", "oracle-a", "oracle-b")

OPERATORS: Dict[str, str] = {
    "github": "microsoft",
    "azure": "microsoft",
    "cloudflare": "cloudflare",
    "gcp": "google",
    "oracle": "oracle",
    "oracle-a": "oracle",
    "oracle-b": "oracle",
    "vps": "independent-vps",
    "local": "local",
    "aws": "aws",
}


def operator_map(cfg: dict) -> Dict[str, str]:
    """Effective network -> company map (config overrides defaults)."""
    return {**OPERATORS, **cfg.get("operators", {})}


def operator_of(network: str, cfg: dict) -> str:
    return operator_map(cfg).get(network, network)


def voting_set(cfg: dict) -> Set[str]:
    """Effective set of voting networks (defaults to github + cloudflare when omitted)."""
    if "voting_networks" in cfg and cfg["voting_networks"] is not None:
        return set(cfg["voting_networks"])
    return set(VOTING_NETWORKS)


def network_role(network: str, cfg: dict) -> str:
    """Return 'reference', 'voter', or 'shadow' for a probe network under `cfg`.

    When `voting_networks` is omitted, only `VOTING_NETWORKS` (github, cloudflare) vote.
    `aws` (or any `reference_networks`) is reference; shadow and unknown networks never vote.
    """
    reference = set(cfg.get("reference_networks", REFERENCE_NETWORKS))
    if network in reference:
        return "reference"
    return "voter" if network in voting_set(cfg) else "shadow"


def is_voting_network(network: str, cfg: dict) -> bool:
    return network_role(network, cfg) == "voter"


def is_server_network(network: str) -> bool:
    """Return True for always-on VM networks (gcp, oracle, oracle-*) that require chrony clock metadata."""
    return network == "gcp" or network == "oracle" or network.startswith("oracle-")
