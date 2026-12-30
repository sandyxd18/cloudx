"""What alarms ask of other services: the servers of a scaling group, topics, scaling."""
from shared import catalog
from shared.internal import internal_headers, on_behalf_headers

Unavailable = (catalog.CatalogError, catalog.requests.RequestException)


def _member_of(project: str) -> dict:
    """An alarm reaches what a member of its project reaches, and nothing else."""
    return on_behalf_headers({"sub": "alarm", "username": "alarm", "role": "member", "roles": ["member"], "project_id": project, "scope_type": "project"})


def _get(service: str, path: str, project: str):
    """The answer, or None when the project has no such thing."""
    r = catalog.request("GET", service, path, headers=_member_of(project), timeout=10)
    if r.status_code == 404:
        return None
    if not r.ok:
        raise catalog.requests.HTTPError(f"{service} answered {r.status_code}")
    return r.json()


def group_servers(project: str, group_id: str) -> list[str] | None:
    found = _get("orchestration", f"/scaling-groups/{group_id}/instances", project)
    return None if found is None else [i["server_id"] for i in found if i["server_id"]]   # one that is being made has none yet


def group(project: str, ref: str) -> dict | None:
    """By its id or name."""
    return _get("orchestration", f"/scaling-groups/{ref}", project)


def topic(project: str, ref: str) -> dict | None:
    return _get("messaging", f"/topics/{ref}", project)


def publish(project: str, topic_id: str, body: dict):
    return catalog.request("POST", "messaging", f"/topics/{topic_id}/messages", headers=_member_of(project), json={"messages": [{"body": body}]}, timeout=20)


def scale(project: str, group_id: str, action: str, reason: str, amount: int = 1, unit: str = "servers"):
    """`action`: scale_out or scale_in. orchestration-api does it; 409 says why it does not."""
    return catalog.request("POST", "orchestration", f"/internal/scaling-groups/{group_id}/scale", headers=internal_headers(),
                           json={"project_id": project, "action": action, "reason": reason, "amount": amount, "unit": unit}, timeout=20)
