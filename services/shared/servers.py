"""Every server of the cloud, for the services that need all of them."""
import requests

from shared.internal import internal_headers


def all_servers(compute_url: str, timeout: float = 30) -> list[dict]:
    """The servers that are not deleted. Raises when compute-api gives no complete list.

    Not GET /servers: that is one page for a user, the oldest servers first, and it asks other services about each one.
    """
    r = requests.get(f"{compute_url.rstrip('/')}/internal/servers", headers=internal_headers(), timeout=timeout)
    r.raise_for_status()
    servers = r.json().get("servers")
    if not isinstance(servers, list):
        raise ValueError("compute-api did not answer with a list of servers")
    if any("project_id" not in s for s in servers):   # during an upgrade: without names and projects, callers would bill or remove the wrong things
        raise ValueError("compute-api is older than this service and does not give all fields of a server yet")
    return servers
