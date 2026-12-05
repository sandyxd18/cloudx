"""Routed networks, for services that place a port on a node of their own choice (containers, ALBs, file shares).

networking-api answers GET /internal/segment-hosts with the nodes that reach a segment of the networks, subnets and ports
asked about, or null when none of them is routed. Node names are compared by their short name, as networking-api does."""


def short(host: str) -> str:
    return host.split(".")[0]


def reaching(candidates: list[str], hosts: list[str] | None) -> list[str]:
    """The candidates that reach the segments: all of them when `hosts` is None (nothing routed)."""
    if hosts is None:
        return list(candidates)
    wanted = {short(h) for h in hosts}
    return [c for c in candidates if short(c) in wanted]
