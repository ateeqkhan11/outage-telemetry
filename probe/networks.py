"""Explicit network roles and operator mapping (voter vs shadow vs reference).

A network only votes on outage states and readiness when it is listed in `voting_networks`.
Shadow networks (such as gcp, oracle-a, oracle-b) are recorded, verified, and reported in coverage,
but do not vote until promoted via a dated change-log entry (after 14 days at >=95% coverage).
Reference networks (aws) are inside AWS and never vote.

Oracle runs two Always Free VMs as separate network IDs (`oracle-a` and `oracle-b`), each with its
own Ed25519 key and hash chain so they can never fork each other's chain; both map to company
`oracle`, so scoring pools their usable calls into one company vote once promoted.
"""
from __future__ import annotations

from typing import Dict, Optional, Set, Tuple

VOTING_NETWORKS: Tuple[str, ...] = ("github", "cloudflare")
REFERENCE_NETWORKS: Tuple[str, ...] = ("aws",)
SHADOW_NETWORKS: Tuple[str, ...] = ("gcp", "oracle", "oracle-a", "oracle-b")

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


def voting_set(cfg: dict) -> Optional[Set[str]]:
    """Explicit set of voting networks when configured, or None for legacy configs without the key."""
    if "voting_networks" in cfg and cfg["voting_networks"] is not None:
        return set(cfg["voting_networks"])
    return None


def network_role(network: str, cfg: dict) -> str:
    """Return 'reference', 'voter', or 'shadow' for a probe network under `cfg`."""
    reference = set(cfg.get("reference_networks", []))
    if network in reference:
        return "reference"
    voters = voting_set(cfg)
    if voters is not None:
        return "voter" if network in voters else "shadow"
    shadow = set(cfg.get("shadow_networks", []))
    if network in shadow:
        return "shadow"
    return "voter"


def is_voting_network(network: str, cfg: dict) -> bool:
    return network_role(network, cfg) == "voter"
