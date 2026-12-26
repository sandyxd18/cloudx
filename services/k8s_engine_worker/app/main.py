"""k8s-engine-worker: manages lifecycle and VM provisioning for managed Kubernetes clusters."""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("k8s-engine-worker")

import datetime
import json
import logging
import os
import time

import requests
from shared import catalog
from shared.internal import internal_headers, on_behalf_headers
from shared.k8s_cfg import render_master, render_worker
from shared.key_client import fetch_passphrase

log = logging.getLogger("k8s-engine-worker")
CALLBACK_URL = os.getenv("CALLBACK_URL", "http://127.0.0.1:8015")
# These three are for the workers of clusters made before 2.0: the others follow their template.
VM_IMAGE = os.getenv("VM_IMAGE", "img-k3s-default")
MASTER_FLAVOR = os.getenv("MASTER_FLAVOR", "m1.medium")
WORKER_FLAVOR = os.getenv("WORKER_FLAVOR", "m1.small")
INTERVAL = int(os.getenv("K8S_ENGINE_WORKER_INTERVAL", "5"))
READY_TIMEOUT = int(os.getenv("READY_TIMEOUT", "900"))
DRAIN_TIMEOUT = 300   # then a worker goes with what still runs on it
TIMEOUT = "timeout waiting for nodes"
_unanswered: set[str] = set()   # names of servers that were asked for without an answer: they can exist


def _api() -> str:
    return catalog.url("k8s-engine").rstrip("/")


def _compute() -> str:
    return catalog.url("compute").rstrip("/")


def _networking() -> str:
    return catalog.url("network").rstrip("/")


class _NoKey(Exception):
    """key-manager does not give the tokens of the cluster now."""


def _tokens(cluster: dict) -> dict:
    try:
        return json.loads(fetch_passphrase(cluster["key_id"]))
    except RuntimeError as exc:
        raise _NoKey(str(exc)) from None


def _sg_name(cluster_id: str) -> str:
    return f"k8s-{cluster_id}"


def _cluster_headers(cluster: dict) -> dict:
    """Headers for a VM call made for a cluster: the worker states the cluster's identity, a member of its project."""
    project_id = cluster.get("project_id")
    if not isinstance(project_id, str) or not project_id:
        raise ValueError(f"cluster {cluster.get('id')} has no project")
    identity = {
        "sub": f"k8s-cluster:{cluster['id']}",
        "username": "k8s-engine",
        "role": "member",
        "roles": ["member"],
        "project_id": project_id,
        "scope_type": "project",
    }
    return on_behalf_headers(identity)


def _cluster_sg(cluster: dict) -> str:
    """Id of the cluster's security group `k8s-<cluster id>`, made on first use.

    The default group lets only ssh and icmp in, which stops the nodes from reaching each other (the agents join at the
    master's port 6443; kubelet and flannel need more), so a worker never joined. This group lets its own members in on
    every port (a rule that names the group itself) and keeps ssh and icmp as before, so another server on the cluster's
    network stays out. Reaching the API from outside the group (kubectl) is not opened: add a rule to this group for it."""
    name, headers = _sg_name(cluster["id"]), _cluster_headers(cluster)
    r = requests.get(f"{_networking()}/security-groups/{name}", headers=headers, timeout=10)
    if r.status_code == 200:
        return r.json()["id"]
    if r.status_code != 404:
        r.raise_for_status()
    r = requests.post(f"{_networking()}/security-groups", headers=headers, timeout=10,
                      json={"name": name, "description": f"nodes of Kubernetes cluster {cluster['name']}"})
    r.raise_for_status()
    sg_id = r.json()["id"]
    rules = [
        {"direction": "ingress", "protocol": "any", "remote_group_id": sg_id},
        {"direction": "ingress", "protocol": "tcp", "port_min": 22, "port_max": 22, "remote_ip_prefix": "0.0.0.0/0"},
        {"direction": "ingress", "protocol": "icmp", "remote_ip_prefix": "0.0.0.0/0"},
    ]
    try:
        for rule in rules:
            requests.post(f"{_networking()}/security-groups/{sg_id}/rules", json=rule, headers=headers, timeout=10).raise_for_status()
    except Exception:
        # a group without its rules would be reused as it is by the next pass: remove it and report the original error
        requests.delete(f"{_networking()}/security-groups/{sg_id}", headers=headers, timeout=10)
        raise
    return sg_id


def _delete_cluster_sg(cluster: dict) -> bool:
    """Delete the cluster's security group. False when networking-api answers 409 (a port still uses it, because the
    last VM is not fully gone yet): the caller keeps the cluster row and the next pass tries again. A cluster made
    before security groups existed has none (404), and one without a project cannot name its group: both are fine."""
    try:
        headers = _cluster_headers(cluster)
    except ValueError:
        return True
    r = requests.delete(f"{_networking()}/security-groups/{_sg_name(cluster['id'])}", headers=headers, timeout=10)
    if r.status_code == 409:
        log.warning("security group of cluster %s is still in use; retrying on the next reconcile", cluster["id"])
        return False
    if r.status_code != 404:
        r.raise_for_status()
    return True


def _passes(exc: Exception) -> bool:
    """A service that is away for a moment, for example while a controller goes: tried again until READY_TIMEOUT."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return exc.response.status_code in (502, 503, 504)
    return isinstance(exc, (requests.ConnectionError, requests.Timeout, catalog.CatalogError, _NoKey))


def _made_before(cluster: dict, name: str) -> str | None:
    """A server that compute-api made for this cluster although its answer did not arrive."""
    r = requests.get(f"{_compute()}/servers/{name}", headers=_cluster_headers(cluster), timeout=10)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    s = r.json()
    known = {n["server_id"] for n in cluster.get("nodes", [])}
    return s["id"] if s["id"] not in known and s["status"] not in ("ERROR", "DELETING", "DELETED") else None


def _create_vm(cluster: dict, name: str, flavor: str, user_data: str, security_groups: list[str] | None = None) -> str:
    """Create a VM on the cluster's network, as a member of the cluster's project."""
    payload = {"name": name, "image": cluster.get("image") or VM_IMAGE, "flavor": flavor, "network": cluster["network_id"], "user_data": user_data}
    if security_groups:
        payload["security_groups"] = security_groups
    if name in _unanswered and (there := _made_before(cluster, name)):
        _unanswered.discard(name)
        return there
    _unanswered.add(name)
    r = requests.post(f"{_compute()}/servers", json=payload, headers=_cluster_headers(cluster), timeout=30)
    if r.status_code not in (502, 504):   # those can come from the load balancer, while compute-api goes on
        _unanswered.discard(name)
    if 400 <= r.status_code < 500:   # say what is wrong, such as a quota
        raise requests.HTTPError(f"{r.status_code} {(r.json() or {}).get('detail', '')}"[:200], response=r)
    r.raise_for_status()
    return r.json()["id"]


def _delete_vm(server_id: str) -> bool:
    """Delete a VM the worker recorded, with the internal identity: the ids come from its own records and clusters
    created earlier keep their VMs in the admin project. False when compute-api answers 409 (the VM is busy, e.g.
    MIGRATING during `cloudx host drain`): the caller keeps its record and the next reconcile tries again."""
    r = requests.delete(f"{_compute()}/servers/{server_id}", headers=internal_headers(), timeout=30)
    if r.status_code == 409:
        log.warning("VM %s cannot be deleted yet (409, e.g. a migration is in progress); retrying on the next reconcile",
                    server_id)
        return False
    if r.status_code != 404:  # already gone is fine
        r.raise_for_status()
    return True


def _record_node(cluster_id: str, server_id: str, role: str, name: str, number: int | None = None) -> None:
    payload = {"server_id": server_id, "role": role, "name": name} | ({"number": number} if number else {})
    r = requests.post(f"{_api()}/internal/k8s-engine/clusters/{cluster_id}/nodes",
                      json=payload, headers=internal_headers(), timeout=10)
    r.raise_for_status()


def _delete_node_record(cluster_id: str, node_id: str) -> None:
    r = requests.delete(f"{_api()}/internal/k8s-engine/clusters/{cluster_id}/nodes/{node_id}", headers=internal_headers(), timeout=10)
    if r.status_code != 404:
        r.raise_for_status()


def _set_status(cluster_id: str, status: str, reason: str | None = None, **more) -> None:
    payload = {"status": status, **more}
    if reason is not None:
        payload["status_reason"] = reason
    r = requests.post(f"{_api()}/internal/k8s-engine/clusters/{cluster_id}/status", json=payload, headers=internal_headers(), timeout=10)
    r.raise_for_status()


def _spawn(cluster: dict, role: str, name: str, flavor: str, user_data: str, number: int | None = None) -> None:
    """Create the VM, then record it; a VM that cannot be recorded would be invisible to cleanup, so drop it."""
    server_id = _create_vm(cluster, name, flavor, user_data, [_cluster_sg(cluster)])
    try:
        _record_node(cluster["id"], server_id, role, name, number)
    except Exception:  # best-effort: the original error is re-raised after the orphan VM is removed
        _delete_vm(server_id)
        raise


def _spawn_workers(cluster: dict, master_ip: str, have: int, want: int) -> None:
    """Every worker gets a number that none had before: K3s keeps the password of a node under the node's name, so
    another server with the name of a deleted one is refused and never joins."""
    last = max(cluster.get("worker_serial") or 0, have)
    ud = render_worker(cluster["id"], master_ip, _tokens(cluster)["join"], CALLBACK_URL)
    for n in range(last + 1, last + 1 + want - have):
        _spawn(cluster, "worker", f"{cluster['name']}-{cluster['id'][-6:]}-worker-{n}", cluster.get("worker_flavor") or WORKER_FLAVOR, ud, n)


def _expired(since: str | None, limit: int | None = None) -> bool:
    if not since:   # an API service before 1.0.42 does not say when a scale began
        return False
    at = datetime.datetime.fromisoformat(since.replace("Z", "+00:00"))
    if at.tzinfo is None:  # the API stores naive UTC
        at = at.replace(tzinfo=datetime.timezone.utc)
    return (datetime.datetime.now(datetime.timezone.utc) - at).total_seconds() > (limit or READY_TIMEOUT)


def _emptied(cluster: dict, node: dict) -> bool:
    """Whether a worker can go. The first time, the agent of the cluster is asked to move its pods to other nodes."""
    if not cluster.get("agent") or not node["ready"] or node.get("drained"):
        return True
    if not node.get("drain_since"):
        requests.post(f"{_api()}/internal/k8s-engine/clusters/{cluster['id']}/nodes/{node['id']}/drain", headers=internal_headers(), timeout=10).raise_for_status()
        return False
    return _expired(node["drain_since"], DRAIN_TIMEOUT)


def _remove_nodes(cluster_id: str, nodes: list[dict]) -> bool:
    """False when a VM is busy: it keeps its record, and the next tick tries again."""
    gone = [n for n in nodes if _delete_vm(n["server_id"])]
    for n in gone:
        _delete_node_record(cluster_id, n["id"])
    return len(gone) == len(nodes)


def reconcile_cluster(cluster: dict) -> None:
    cid, status, nodes = cluster["id"], cluster["status"], cluster.get("nodes", [])
    masters = [n for n in nodes if n["role"] == "master"]
    workers = [n for n in nodes if n["role"] == "worker"]
    want = cluster.get("worker_count", 0)
    if not cluster["key_id"] and status != "DELETING":   # a cluster of before: its tokens leave the database
        requests.post(f"{_api()}/internal/k8s-engine/clusters/{cid}/seal", headers=internal_headers(), timeout=20).raise_for_status()
        return
    master_ip = cluster.get("master_ip") or next((n["ip"] for n in masters if n["ip"]), None)

    if status == "DELETING":
        # a failure keeps the row so the next tick retries; a busy VM (409) does too, after the others have gone
        busy = [n["server_id"] for n in nodes if not _delete_vm(n["server_id"])]
        if busy or not _delete_cluster_sg(cluster):
            return
        r = requests.delete(f"{_api()}/internal/k8s-engine/clusters/{cid}", headers=internal_headers(), timeout=10)
        if r.status_code != 404:
            r.raise_for_status()
        return

    if status == "CREATING":
        if _expired(cluster["created_at"]):
            _set_status(cid, "ERROR", TIMEOUT)
            return
        if not masters:
            t = _tokens(cluster)
            _spawn(cluster, "master", f"{cluster['name']}-{cid[-6:]}-master", cluster["master_flavor"] or MASTER_FLAVOR,
                   render_master(cid, t["join"], t["admin"], t["agent"], CALLBACK_URL))
            return
        if not (any(n["ready"] for n in masters) and master_ip):
            return
        if len(workers) < want:
            _spawn_workers(cluster, master_ip, len(workers), want)
            return
        if len(workers) == want and all(n["ready"] for n in nodes):
            _set_status(cid, "ACTIVE", "")

    elif status == "SCALING":
        if not master_ip:
            return
        late = [n for n in workers if not n["ready"]]
        if len(workers) > want:
            _remove_nodes(cid, [n for n in workers[want:] if _emptied(cluster, n)])  # newest last
        elif len(workers) == want and not late:
            _set_status(cid, "ACTIVE", "")
        elif _expired(cluster.get("scaling_since")):   # the cluster works with those that joined, and can be scaled again
            if _remove_nodes(cid, late):
                _set_status(cid, "ACTIVE", f"scaling failed: {TIMEOUT}", count_workers=True)
        elif len(workers) < want:
            _spawn_workers(cluster, master_ip, len(workers), want)

    elif status == "ERROR" and cluster.get("status_reason") == TIMEOUT:   # its nodes are still there, and can be ready by now
        if masters and all(n["ready"] for n in nodes):
            _set_status(cid, "ACTIVE" if len(workers) == want else "SCALING", "")

def tick() -> None:
    try:
        r = requests.get(f"{_api()}/internal/k8s-engine/clusters", headers=internal_headers(), timeout=10)
        r.raise_for_status()
        clusters = r.json()
        for cls in clusters:
            if "key_id" not in cls:   # the API service is still of the release before
                log.warning("k8s-engine-api is older than this worker: waiting")
                return
            try:
                reconcile_cluster(cls)
            except Exception as exc:  # best-effort: one cluster failing must not block the others
                log.error("reconcile failed for cluster %s: %s", cls.get("id"), exc)
                if _passes(exc):
                    continue
                if cls.get("status") == "SCALING":   # the cluster works as it was: it can be used and scaled again
                    try:
                        _set_status(cls["id"], "ACTIVE", f"scaling failed: {exc}"[:200], count_workers=True)
                    except Exception:  # best-effort: tried again at the next pass
                        pass
                if cls.get("status") == "CREATING":
                    try:
                        _set_status(cls["id"], "ERROR", str(exc)[:200])
                        for n in cls.get("nodes", []):
                            _delete_vm(n["server_id"])
                    except Exception:  # best-effort: the cluster stays ERROR; deleting it retries every VM
                        pass
    except Exception as exc:  # best-effort: fetch clusters failure
        log.warning("failed to fetch clusters for reconciliation: %s", exc)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s  %(message)s")
    while True:
        try:
            tick()
        except Exception as exc:  # best-effort: main loop exception safety
            log.warning("tick failed: %s", exc)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
