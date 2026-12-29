"""k8s-engine-worker: manages lifecycle and VM provisioning for managed Kubernetes clusters."""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("k8s-engine-worker")

import datetime
import hashlib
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
API_PORT = 6443
INTERVAL = int(os.getenv("K8S_ENGINE_WORKER_INTERVAL", "5"))
READY_TIMEOUT = int(os.getenv("READY_TIMEOUT", "900"))
DRAIN_TIMEOUT = 300   # then a worker goes with what still runs on it
TIMEOUT = "timeout waiting for nodes"
AGAIN = 60   # seconds until something that was refused for a Service is asked for again
WORKS = ("ACTIVE", "SCALING", "UPGRADING", "REPLACING")
_unanswered: set[str] = set()   # names of servers that were asked for without an answer: they can exist
_later: dict[str, float] = {}   # Services that something was refused for


def _api() -> str:
    return catalog.url("k8s-engine").rstrip("/")


def _compute() -> str:
    return catalog.url("compute").rstrip("/")


def _networking() -> str:
    return catalog.url("network").rstrip("/")


def _balancers() -> str:
    return catalog.url("load-balancer").rstrip("/")


class _NotYet(Exception):
    """Something that the cluster needs is not there now, such as its tokens or the address of its API."""


def _tokens(cluster: dict) -> dict:
    try:
        return json.loads(fetch_passphrase(cluster["key_id"]))
    except RuntimeError as exc:
        raise _NotYet(str(exc)) from None


def _sg_name(cluster_id: str) -> str:
    """Also the name of its load balancer and its server group."""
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


def _cidrs(cluster: dict) -> list[str]:
    """The IPv4 subnets of the network of the cluster."""
    headers, found = _cluster_headers(cluster), []
    r = requests.get(f"{_networking()}/networks/{cluster['network_id']}", headers=headers, timeout=10)
    r.raise_for_status()
    for ref in r.json().get("subnets") or []:
        sub = requests.get(f"{_networking()}/subnets/{ref}", headers=headers, timeout=10)
        sub.raise_for_status()
        if ":" not in sub.json()["cidr"]:
            found.append(sub.json()["cidr"])
    return found


def _cluster_sg(cluster: dict) -> str:
    """Id of the cluster's security group `k8s-<cluster id>`, made on first use.

    The default group lets only ssh and icmp in, which stops the nodes from reaching each other (the agents join at the
    master's port 6443; kubelet and flannel need more), so a worker never joined. This group lets its own members in on
    every port (a rule that names the group itself) and keeps ssh and icmp as before, so another server on the cluster's
    network stays out, except of the API: the load balancer passes the addresses of its clients on, and checks the masters
    from an address of the subnet. With a floating IP the API is open to everybody."""
    def rules(sg_id: str) -> list[dict]:
        cidrs = [] if not cluster.get("lb_id") else ["0.0.0.0/0"] if cluster.get("floating_network") else _cidrs(cluster)
        return [
            {"direction": "ingress", "protocol": "any", "remote_group_id": sg_id},
            {"direction": "ingress", "protocol": "tcp", "port_min": 22, "port_max": 22, "remote_ip_prefix": "0.0.0.0/0"},
            {"direction": "ingress", "protocol": "icmp", "remote_ip_prefix": "0.0.0.0/0"},
        ] + [{"direction": "ingress", "protocol": "tcp", "port_min": 6443, "port_max": 6443, "remote_ip_prefix": cidr} for cidr in cidrs]
    return _group(cluster, _sg_name(cluster["id"]), f"nodes of Kubernetes cluster {cluster['name']}", rules)["id"]


def _services_sg(cluster: dict) -> dict:
    """The group with what the Services of the cluster open, and nothing else: a rule in it that no Service wants is deleted. Rules that a
    user adds have their place in the other group."""
    return _group(cluster, f"{_sg_name(cluster['id'])}-services", f"Services of Kubernetes cluster {cluster['name']}", lambda _: [])


def _group(cluster: dict, name: str, description: str, rules_of) -> dict:
    headers = _cluster_headers(cluster)
    r = requests.get(f"{_networking()}/security-groups/{name}", headers=headers, timeout=10)
    if r.status_code == 200:
        return r.json()
    if r.status_code != 404:
        r.raise_for_status()
    r = requests.post(f"{_networking()}/security-groups", headers=headers, timeout=10, json={"name": name, "description": description})
    r.raise_for_status()
    sg_id = r.json()["id"]
    try:
        rules = rules_of(sg_id)
        for rule in rules:
            requests.post(f"{_networking()}/security-groups/{sg_id}/rules", json=rule, headers=headers, timeout=10).raise_for_status()
    except Exception:
        # a group without its rules would be reused as it is by the next pass: remove it and report the original error
        requests.delete(f"{_networking()}/security-groups/{sg_id}", headers=headers, timeout=10)
        raise
    return r.json()


def _delete_cluster_sg(cluster: dict) -> bool:
    """Delete the cluster's security groups. False when networking-api answers 409 (a port still uses it, because the
    last VM is not fully gone yet): the caller keeps the cluster row and the next pass tries again. A cluster made
    before security groups existed has none (404), and one without a project cannot name its group: both are fine."""
    try:
        headers = _cluster_headers(cluster)
    except ValueError:
        return True
    for more in ("-services", "") if cluster.get("service_lb") else ("",):
        r = requests.delete(f"{_networking()}/security-groups/{_sg_name(cluster['id'])}{more}", headers=headers, timeout=10)
        if r.status_code == 409:
            log.warning("security group of cluster %s is still in use; retrying on the next reconcile", cluster["id"])
            return False
        if r.status_code != 404:
            r.raise_for_status()
    return True


def _lb(cluster: dict, method: str, path: str, **kw):
    """The answer of the load balancer service, asked as the cluster. None: not there."""
    r = getattr(requests, method)(f"{_balancers()}{path}", headers=_cluster_headers(cluster), timeout=60, **kw)
    if r.status_code == 404:
        return None
    if 400 <= r.status_code < 500:
        raise requests.HTTPError(f"load balancer: {r.status_code} {(r.json() or {}).get('detail', '')}"[:200], response=r)
    r.raise_for_status()
    return r.json() if r.status_code != 204 else {}


def _balancer(cluster: dict) -> None:
    """The address of the API of a new cluster: a network load balancer in front of its masters. Every part is made once, so an
    answer that did not arrive does no harm."""
    if cluster.get("lb_id"):
        return
    name = _sg_name(cluster["id"])
    lb = next(iter(_lb(cluster, "get", f"/load-balancers?name={name}")["load_balancers"]), None)
    if not lb:
        lb = _lb(cluster, "post", "/load-balancers", json={"name": name, "lb_type": "NLB", "vip_network_id": cluster["network_id"],
                                                           "floating_network": cluster.get("floating_network")})
    if not lb.get("vip_address") or lb["provisioning_status"].startswith("PENDING"):
        raise _NotYet("the load balancer is still being made")
    ls = next(iter(_lb(cluster, "get", f"/load-balancers/{lb['id']}/listeners")["listeners"]), None) \
        or _lb(cluster, "post", f"/load-balancers/{lb['id']}/listeners", json={"name": "api", "protocol": "TCP", "protocol_port": API_PORT})
    pool = next(iter(_lb(cluster, "get", f"/pools?load_balancer={lb['id']}")["pools"]), None) \
        or _lb(cluster, "post", f"/listeners/{ls['id']}/pools", json={"name": "masters", "protocol_port": API_PORT})
    _checked(cluster, pool["id"])
    found = {"lb_id": lb["id"], "pool_id": pool["id"], "api_address": lb["vip_address"], "public_address": lb.get("vip_floating_ip")}
    _tell(cluster["id"], {k: v for k, v in found.items() if v})
    cluster.update(found)


def _checked(cluster: dict, pool_id: str) -> None:
    try:
        _lb(cluster, "post", f"/pools/{pool_id}/health-monitors", json={"type": "TCP", "delay": 5, "timeout": 5, "max_retries": 3})
    except requests.HTTPError as exc:
        if exc.response is None or exc.response.status_code != 409:   # it has one
            raise


def _in_front(cluster: dict, masters: list[dict]) -> None:
    """The load balancer passes connections on to these masters, and to no others."""
    want = {m["server_id"]: m["ip"] for m in masters if m["ready"] and m["ip"] and not m.get("drain_since")}
    if not cluster.get("lb_id") or not want:   # not even the last one is taken away
        return
    _members(cluster, cluster["pool_id"], want, API_PORT)


def _members(cluster: dict, pool_id: str, want: dict[str, str], port: int) -> None:
    """`want`: the servers, by id, and their addresses."""
    pool = f"/pools/{pool_id}/members"
    have = {(m["instance_id"], m["protocol_port"]): m["id"] for m in _lb(cluster, "get", pool)["members"]}
    for sid in want:
        if (sid, port) not in have:
            _lb(cluster, "post", pool, json={"address": want[sid], "protocol_port": port, "instance_id": sid})
    for (sid, at), member in have.items():
        if sid not in want or at != port:
            _lb(cluster, "delete", f"{pool}/{member}")


def _delete_balancer(cluster: dict, ref: str | None = None) -> bool:
    """False while it is still being made. A cluster of before has none. `ref`: that of a Service."""
    if not cluster.get("agent") or not cluster.get("project_id"):
        return True
    try:
        _lb(cluster, "delete", f"/load-balancers/{ref or cluster.get('lb_id') or _sg_name(cluster['id'])}")
    except requests.HTTPError as exc:
        if exc.response is None or exc.response.status_code != 409:
            raise
        return False
    return True


# ── Services of the type LoadBalancer ─────────────────────────────────────────

def _service_name(cluster: dict, s: dict) -> str:
    return f"{_sg_name(cluster['id'])}-{s['id']}"


def _services(cluster: dict) -> None:
    """Each Service that the agent sees gets a network load balancer in the project, whose connections go to the port of the Service on
    the nodes. Only what changed since the last time is looked at."""
    nodes = [n for n in cluster["nodes"] if n["ready"] and n["ip"]]
    if cluster["status"] not in WORKS or not cluster.get("services") or any(n["kube_ready"] is None for n in nodes):
        return   # the last: the agent is silent, so all stays as it is
    done = []
    for s in cluster["services"]:
        if time.monotonic() < _later.get(s["id"], 0):
            continue
        on = s["spec"]["on"]
        members = {n["server_id"]: n["ip"] for n in nodes if n["kube_ready"] and not n["drain_since"] and (on is None or n["name"] in on)}
        applied = hashlib.sha256(json.dumps([{**s["spec"], "on": None}, sorted(members.items())], sort_keys=True).encode()).hexdigest()
        try:
            if s["gone"]:
                if _delete_balancer(cluster, s["lb_id"] or _service_name(cluster, s)):
                    s["rules"] = []
                    done.append((s, None))
            elif s["applied"] != applied:
                made = _serve(cluster, s, members)
                s["rules"] = made["rules"]
                done.append((s, {**made, "applied": applied, "reason": ""}))
        except Exception as exc:
            log.warning("service %s of cluster %s: %s", s["id"], cluster["id"], exc)
            if not _passes(exc):
                _later[s["id"]] = time.monotonic() + AGAIN
                _tell_service(cluster, s, {"reason": str(exc)[:300]})
    if done:
        _open(cluster, {tuple(rule) for s in cluster["services"] for rule in s["rules"]})
    for s, made in done:   # not sooner: it would not be tried again when `_open` fails
        _tell_service(cluster, s, made)


def _try_services(cluster: dict) -> None:
    try:
        _services(cluster)
    except Exception as exc:  # best-effort: tried again at the next pass, and the cluster goes on
        log.warning("services of cluster %s: %s", cluster.get("id"), exc)


def _tell_service(cluster: dict, s: dict, what: dict | None) -> None:
    """None: nothing of it is left."""
    url = f"{_api()}/internal/k8s-engine/clusters/{cluster['id']}/services/{s['id']}"
    r = requests.delete(url, headers=internal_headers(), timeout=10) if what is None else requests.post(url, json=what, headers=internal_headers(), timeout=10)
    if r.status_code != 404:
        r.raise_for_status()


def _serve(cluster: dict, s: dict, members: dict[str, str]) -> dict:
    """Makes the load balancer what the Service says. Every part is looked for first, so it can stop anywhere and begin again."""
    spec, name = s["spec"], _service_name(cluster, s)
    for kind, port, node_port in spec["ports"]:
        if kind not in ("TCP", "UDP"):
            raise ValueError(f"port {port}: a load balancer cannot do {kind}")
        if not node_port:
            raise ValueError(f"port {port} has no node port: allocateLoadBalancerNodePorts has to be true")
    lb = s["lb_id"] and _lb(cluster, "get", f"/load-balancers/{s['lb_id']}") or next(iter(_lb(cluster, "get", f"/load-balancers?name={name}")["load_balancers"]), None) \
        or _lb(cluster, "post", "/load-balancers", json={"name": name, "lb_type": "NLB", "vip_network_id": cluster["network_id"], "floating_network": s["floating_network"]})
    if not lb.get("vip_address") or lb["provisioning_status"] in ("PENDING_CREATE", "PENDING_DELETE"):
        raise _NotYet("the load balancer is still being made")
    listeners = {(x["protocol"], x["protocol_port"]): x for x in _lb(cluster, "get", f"/load-balancers/{lb['id']}/listeners")["listeners"]}
    pools = {x["listener_id"]: x for x in _lb(cluster, "get", f"/pools?load_balancer={lb['id']}")["pools"]}
    spread = "SOURCE_IP" if spec["sticky"] else "ROUND_ROBIN"
    for kind, port, node_port in spec["ports"]:
        ls = listeners.pop((kind, port), None) \
            or _lb(cluster, "post", f"/load-balancers/{lb['id']}/listeners", json={"name": f"{kind.lower()}-{port}", "protocol": kind, "protocol_port": port})
        pool = pools.get(ls["id"]) or _lb(cluster, "post", f"/listeners/{ls['id']}/pools", json={"name": f"{kind.lower()}-{port}", "protocol_port": node_port, "lb_algorithm": spread})
        if pool["lb_algorithm"] != spread:
            _lb(cluster, "put", f"/pools/{pool['id']}", json={"lb_algorithm": spread})
        if kind == "TCP":   # a port of UDP does not say whether anybody listens
            _checked(cluster, pool["id"])
        _members(cluster, pool["id"], members, node_port)
    for ls in listeners.values():
        if ls["id"] in pools:
            _lb(cluster, "delete", f"/pools/{pools[ls['id']]['id']}")
        _lb(cluster, "delete", f"/listeners/{ls['id']}")
    sources = [c for c in spec["sources"] if ":" not in c]
    if spec["sources"]:
        sources += [f"{a}/32" for a in _lb(cluster, "get", f"/load-balancers/{lb['id']}")["check_addresses"]]
    return {"lb_id": lb["id"], "address": lb.get("vip_floating_ip") or lb["vip_address"],
            "rules": [[kind.lower(), node_port, c] for kind, _, node_port in spec["ports"] for c in (sources if spec["sources"] else ["0.0.0.0/0"])]}


def _open(cluster: dict, want: set[tuple]) -> None:
    """The nodes see the address of the client, so what may reach a Service is a matter of their security group."""
    group, headers = _services_sg(cluster), _cluster_headers(cluster)
    have = {(r["protocol"], r["port_range_min"], r["remote_ip_prefix"]): r["id"] for r in group.get("security_group_rules") or []}
    for kind, port, cidr in sorted(want - have.keys()):
        requests.post(f"{_networking()}/security-groups/{group['id']}/rules", headers=headers, timeout=10,
                      json={"direction": "ingress", "protocol": kind, "port_min": port, "port_max": port, "remote_ip_prefix": cidr}).raise_for_status()
    for rule in have.keys() - want:
        r = requests.delete(f"{_networking()}/security-group-rules/{have[rule]}", headers=headers, timeout=10)
        if r.status_code != 404:
            r.raise_for_status()


def _apart(cluster: dict) -> str | None:
    """The server group of three masters: on different nodes, as far as there are any."""
    if cluster.get("master_count") != 3:
        return None
    name, headers = _sg_name(cluster["id"]), _cluster_headers(cluster)
    r = requests.get(f"{_compute()}/server-groups/{name}", headers=headers, timeout=10)
    if r.status_code == 404:
        r = requests.post(f"{_compute()}/server-groups", json={"name": name, "policy": "soft-anti-affinity"}, headers=headers, timeout=10)
    r.raise_for_status()
    return name


def _delete_group(cluster: dict) -> None:
    if cluster.get("master_count") == 3 and cluster.get("agent") and cluster.get("project_id"):
        r = requests.delete(f"{_compute()}/server-groups/{_sg_name(cluster['id'])}", headers=_cluster_headers(cluster), timeout=10)
        if r.status_code != 404:
            r.raise_for_status()


def _passes(exc: Exception) -> bool:
    """A service that is away for a moment, for example while a controller goes: tried again until READY_TIMEOUT."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return exc.response.status_code in (502, 503, 504)
    return isinstance(exc, (requests.ConnectionError, requests.Timeout, catalog.CatalogError, _NotYet))


def _made_before(cluster: dict, name: str) -> str | None:
    """A server that compute-api made for this cluster although its answer did not arrive."""
    r = requests.get(f"{_compute()}/servers/{name}", headers=_cluster_headers(cluster), timeout=10)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    s = r.json()
    known = {n["server_id"] for n in cluster.get("nodes", [])}
    return s["id"] if s["id"] not in known and s["status"] not in ("ERROR", "DELETING", "DELETED") else None


def _create_vm(cluster: dict, name: str, image: str, flavor: str, user_data: str, **more) -> str:
    """Create a VM on the cluster's network, as a member of the cluster's project."""
    payload = {"name": name, "image": image, "flavor": flavor, "network": cluster["network_id"], "user_data": user_data, **more}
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


def _drop_volumes(cluster: dict) -> bool:
    """Delete the volumes that its claims made, when that was asked for. False while a server of the cluster still has one. One that
    block-store keeps for another reason (it has snapshots, or the user gave it to another server) stays, and does not hold the cluster."""
    servers, done = {n["server_id"] for n in cluster.get("nodes", [])}, True
    for vid in cluster.get("drop_volumes") or []:
        url, headers = f"{catalog.url('volume').rstrip('/')}/volumes/{vid}", _cluster_headers(cluster)
        r = requests.delete(url, headers=headers, timeout=30)
        if r.status_code == 409:
            v = requests.get(url, headers=headers, timeout=10).json() or {}
            if servers & {a["server_id"] for a in v.get("attachments") or []}:
                done = False
            else:
                log.warning("volume %s of cluster %s stays: %s", vid, cluster["id"], (r.json() or {}).get("detail"))
        elif r.status_code != 404:
            r.raise_for_status()
    return done


def _record_node(cluster_id: str, server_id: str, role: str, name: str, number: int, template_id: str) -> None:
    payload = {"server_id": server_id, "role": role, "name": name, "number": number, "template_id": template_id}
    r = requests.post(f"{_api()}/internal/k8s-engine/clusters/{cluster_id}/nodes",
                      json=payload, headers=internal_headers(), timeout=10)
    r.raise_for_status()


def _delete_node_record(cluster_id: str, node_id: str) -> None:
    r = requests.delete(f"{_api()}/internal/k8s-engine/clusters/{cluster_id}/nodes/{node_id}", headers=internal_headers(), timeout=10)
    if r.status_code != 404:
        r.raise_for_status()


def _set_status(cluster_id: str, status: str, reason: str | None = None, **more) -> None:
    _tell(cluster_id, {"status": status, **({"status_reason": reason} if reason is not None else {}), **more})


def _tell(cluster_id: str, payload: dict) -> None:
    r = requests.post(f"{_api()}/internal/k8s-engine/clusters/{cluster_id}/status", json=payload, headers=internal_headers(), timeout=10)
    r.raise_for_status()


def _spawn(cluster: dict, role: str, number: int, user_data: str, tpl: dict) -> None:
    """Create the VM, then record it; a VM that cannot be recorded would be invisible to cleanup, so drop it."""
    name = f"{cluster['name']}-{cluster['id'][-6:]}-{role}-{number}"
    more = {"security_groups": [_cluster_sg(cluster), *([_services_sg(cluster)["id"]] if cluster.get("service_lb") else [])]}
    if role == "master" and (group := _apart(cluster)):
        more["server_group"] = group
    flavor = tpl.get(f"{role}_flavor") or (MASTER_FLAVOR if role == "master" else WORKER_FLAVOR)
    server_id = _create_vm(cluster, name, tpl.get("image") or VM_IMAGE, flavor, user_data, **more)
    try:
        _record_node(cluster["id"], server_id, role, name, number, tpl["template_id"])
    except Exception:  # best-effort: the original error is re-raised after the orphan VM is removed
        _delete_vm(server_id)
        raise


def _spawn_masters(cluster: dict, count: int, tpl: dict, first: bool = False) -> None:
    t, last = _tokens(cluster), cluster.get("master_serial") or 0
    addresses = [a for a in (cluster["api_address"], cluster.get("public_address")) if a]
    ud = render_master(cluster["id"], t["join"], t["admin"], t["agent"], CALLBACK_URL, addresses, first, bool(cluster.get("service_lb")))
    for n in range(last + 1, last + 1 + count):
        _spawn(cluster, "master", n, ud, tpl)


def _spawn_workers(cluster: dict, master_ip: str, have: int, count: int, tpl: dict) -> None:
    """Every node gets a number that none had before: K3s keeps the password of a node under the node's name, so
    another server with the name of a deleted one is refused and never joins."""
    last = max(cluster.get("worker_serial") or 0, have)
    ud = render_worker(cluster["id"], cluster.get("api_address") or master_ip, _tokens(cluster)["join"], CALLBACK_URL)
    for n in range(last + 1, last + 1 + count):
        _spawn(cluster, "worker", n, ud, tpl)


def _expired(since: str | None, limit: int | None = None) -> bool:
    if not since:   # an API service before 1.0.42 does not say when a scale began
        return False
    at = datetime.datetime.fromisoformat(since.replace("Z", "+00:00"))
    if at.tzinfo is None:  # the API stores naive UTC
        at = at.replace(tzinfo=datetime.timezone.utc)
    return (datetime.datetime.now(datetime.timezone.utc) - at).total_seconds() > (limit or READY_TIMEOUT)


def _being_made(cluster: dict, nodes: list[dict]) -> bool:
    """Whether compute still makes a server. The first volume of a new image is a copy of the image, which can take longer than
    a node to start: READY_TIMEOUT begins after that. Compute gives up by itself."""
    since = cluster.get("scaling_since") or cluster["created_at"]
    if not _expired(since, 20) or all(n["ready"] for n in nodes):   # no need to ask at every pass
        return False
    for n in nodes:
        if not n["ready"]:
            r = requests.get(f"{_compute()}/servers/{n['server_id']}", headers=_cluster_headers(cluster), timeout=10)
            if r.status_code == 200 and r.json().get("status") == "BUILD":
                _tell(cluster["id"], {"waiting": True})
                return True
    return False


def _emptied(cluster: dict, node: dict) -> bool:
    """Whether a node can go. The first time, the agent of the cluster is asked to move its pods to other nodes, and to take a master out
    of etcd: with a member that is gone, the others can be too few to go on. So a master never goes before that."""
    master = node["role"] == "master"
    if not cluster.get("agent") or node.get("drained") or not node["ready"] and not master:
        return True
    if not node.get("drain_since"):
        node["drain_since"] = datetime.datetime.utcnow().isoformat()
        _try_services(cluster)   # first: the node gets no more connections when its pods go
        requests.post(f"{_api()}/internal/k8s-engine/clusters/{cluster['id']}/nodes/{node['id']}/drain", headers=internal_headers(), timeout=10).raise_for_status()
        return False
    return not master and _expired(node["drain_since"], DRAIN_TIMEOUT)


def _remove_nodes(cluster_id: str, nodes: list[dict]) -> bool:
    """False when a VM is busy: it keeps its record, and the next tick tries again."""
    gone = [n for n in nodes if _delete_vm(n["server_id"])]
    for n in gone:
        _delete_node_record(cluster_id, n["id"])
    return len(gone) == len(nodes)


def _roll(cluster: dict, masters: list[dict], workers: list[dict]) -> None:
    """One step of an upgrade, or of the replacement of a node: a new node comes, then an old one goes. Masters first, since a
    worker must not be newer than they are."""
    cid, upgrade = cluster["id"], cluster["status"] == "UPGRADING"
    tpl = upgrade and cluster["next"] or cluster
    if _expired(cluster["scaling_since"]):
        failed = [n for n in masters + workers if not n["ready"]]
        gone = [n for n in failed if _emptied(cluster, n)]
        if _remove_nodes(cid, gone) and (gone == failed or _expired(cluster["scaling_since"], 2 * READY_TIMEOUT)):
            _set_status(cid, "ACTIVE", f"{'upgrade' if upgrade else 'replacement'} failed: {TIMEOUT}")
        return
    if any(not n["ready"] or n["kube_ready"] is None for n in masters + workers if not n["drain_since"]):
        return   # one is coming, or the agent does not say how they are
    for role, nodes, want in (("master", masters, cluster["master_count"]), ("worker", workers, cluster["worker_count"])):
        old = [n for n in nodes if n["replace"] or upgrade and n["template_id"] != tpl["template_id"]]
        # Every other master has to be well before one goes. Of the workers only the one that came: another can be broken too.
        others = [n for n in (nodes if role == "master" else nodes[want:]) if n not in old and not n["drain_since"]]
        if not all(n["kube_ready"] for n in others):
            return
        # A broken one of three masters goes first: four with one that is dead would be worse. Of two that are left, both are there.
        broken = [n for n in old if not n["kube_ready"]] if role == "master" and want > 1 else []
        if len(nodes) > want or broken and len(nodes) == want or any(n["drain_since"] for n in nodes):
            goes = next((n for n in nodes if n["drain_since"]), None) or (broken or old or nodes[::-1])[0]
            _in_front(cluster, [m for m in masters if m is not goes])
            if _emptied(cluster, goes):
                _remove_nodes(cid, [goes])
            return
        if old or len(nodes) < want:
            if role == "master":
                _spawn_masters(cluster, 1, tpl)
            else:
                _spawn_workers(cluster, cluster["master_ip"], len(nodes), 1, tpl)
            return
        if role == "master":
            _in_front(cluster, masters)
            if upgrade and cluster["next"]:
                _tell(cid, {"masters_done": True})
                return
    _set_status(cid, "ACTIVE", "")


def reconcile_cluster(cluster: dict) -> None:
    cid, status, nodes = cluster["id"], cluster["status"], cluster.get("nodes", [])
    masters = [n for n in nodes if n["role"] == "master"]
    workers = sorted((n for n in nodes if n["role"] == "worker"), key=lambda n: bool(n.get("surplus")))   # the last ones go first
    want = cluster.get("worker_count", 0)
    if not cluster["key_id"] and status != "DELETING":   # a cluster of before: its tokens leave the database
        requests.post(f"{_api()}/internal/k8s-engine/clusters/{cid}/seal", headers=internal_headers(), timeout=20).raise_for_status()
        return
    master_ip = cluster.get("master_ip") or next((n["ip"] for n in masters if n["ip"]), None)

    if status == "DELETING":
        # a failure keeps the row so the next tick retries; a busy VM (409) does too, after the others have gone
        busy = [n["server_id"] for n in nodes if not _delete_vm(n["server_id"])]
        if busy or not all([_delete_balancer(cluster, s["lb_id"] or _service_name(cluster, s)) for s in cluster.get("services") or []]) \
                or not _delete_balancer(cluster) or not _delete_cluster_sg(cluster) or not _drop_volumes(cluster):
            return
        _delete_group(cluster)
        r = requests.delete(f"{_api()}/internal/k8s-engine/clusters/{cid}", headers=internal_headers(), timeout=10)
        if r.status_code != 404:
            r.raise_for_status()
        return

    if status in ("CREATING", "SCALING", "UPGRADING", "REPLACING") and cluster.get("agent") and _being_made(cluster, nodes):
        return

    if status == "CREATING":
        if _expired(cluster.get("scaling_since") or cluster["created_at"]):   # the first master, and then the others
            _set_status(cid, "ERROR", TIMEOUT)
            return
        if not masters:
            _balancer(cluster)
            _spawn_masters(cluster, 1, cluster, first=True)
            return
        if not (any(n["ready"] for n in masters) and master_ip):
            return
        _in_front(cluster, masters)
        more = cluster["master_count"] - len(masters) if cluster.get("lb_id") else 0   # one of before has the master that it has
        if more > 0 or len(workers) < want:
            if more > 0:
                _spawn_masters(cluster, more, cluster)
            _spawn_workers(cluster, master_ip, len(workers), want - len(workers), cluster)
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
            _spawn_workers(cluster, master_ip, len(workers), want - len(workers), cluster)

    elif status in ("UPGRADING", "REPLACING"):
        _roll(cluster, masters, workers)

    elif status == "ERROR" and cluster.get("status_reason") == TIMEOUT:   # its nodes are still there, and can be ready by now
        if masters and all(n["ready"] for n in nodes):
            few = cluster.get("lb_id") and len(masters) < cluster["master_count"]
            _set_status(cid, "CREATING" if few else "ACTIVE" if len(workers) == want else "SCALING", "")

def tick() -> None:
    try:
        r = requests.get(f"{_api()}/internal/k8s-engine/clusters", headers=internal_headers(), timeout=10)
        r.raise_for_status()
        clusters = r.json()
        for cls in clusters:
            if "key_id" not in cls:   # the API service is still of the release before
                log.warning("k8s-engine-api is older than this worker: waiting")
                return
            _try_services(cls)
            try:
                reconcile_cluster(cls)
            except Exception as exc:  # best-effort: one cluster failing must not block the others
                log.error("reconcile failed for cluster %s: %s", cls.get("id"), exc)
                if _passes(exc):
                    continue
                if what := {"SCALING": "scaling", "UPGRADING": "upgrade", "REPLACING": "replacement"}.get(cls.get("status")):
                    try:   # the cluster works as it was: it can be used, and the same asked for again
                        _set_status(cls["id"], "ACTIVE", f"{what} failed: {exc}"[:200], **({"count_workers": True} if what == "scaling" else {}))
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
