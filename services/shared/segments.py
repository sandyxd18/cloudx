"""Routed networks, for services that place a port on a node of their own choice (containers, ALBs, file shares).

networking-api answers GET /internal/segment-hosts with the nodes that reach a segment of the networks, subnets and ports
asked about, or null when none of them is routed. Node names are compared by their short name, as networking-api does."""


def ask(net_call, params: list[tuple[str, str]]) -> list[str] | None:
    """networking-api's answer through the service's own `net_call(method, path, **kw)`. A 404 means a networking-api older
    than the routed networks (during a rolling upgrade): nothing is routed there."""
    try:
        return net_call("GET", "/internal/segment-hosts", params=params).get("hosts")
    except Exception as exc:
        response = getattr(exc, "response", None)
        if response is not None and getattr(response, "status_code", None) == 404:
            return None
        raise


def short(host: str) -> str:
    return host.split(".")[0]


def reaching(candidates: list[str], hosts: list[str] | None) -> list[str]:
    """The candidates that reach the segments: all of them when `hosts` is None (nothing routed)."""
    if hosts is None:
        return list(candidates)
    wanted = {short(h) for h in hosts}
    return [c for c in candidates if short(c) in wanted]
