import json
import logging
import os
import shutil
from collections import Counter
from dataclasses import dataclass
from shared.domain import check_domain_caps, lock_domain
from datetime import datetime
from urllib.parse import urlencode

import requests
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from . import clients
from .clients import response_detail
from shared import key_client
from shared.catalog import CatalogError
from shared.domain import can_see
from shared.internal import internal_headers
from shared.refs import path_ref
from .config import (
    AUTH_API_URL,
    COMPUTE_BACKEND,
    COMPUTE_HOSTS,
    networking_api_url,
    ONLY_BACKEND,
    placement_api_url,
    log,
)
from .models import Aggregate, AggregateHost, ComputeService, Flavor, Server, ServerAction, ServerGroup
from .serializers import obj_to_dict


def comma_list(value: str | None) -> list[str]:
    return [item for item in (value or "").split(",") if item]


def format_comma_list(values: list[str]) -> str | None:
    return ",".join(dict.fromkeys([item for item in values if item])) or None


def placement_inventory(db: Session) -> dict:
    active = db.scalars(select(Server).where(Server.status.in_({"BUILD", "ACTIVE", "SHUTOFF", "REBOOT"}))).all()
    default_disk = shutil.disk_usage("/").total // (1024 ** 3)
    total_vcpu = int(os.getenv("PLACEMENT_TOTAL_VCPU", str(os.cpu_count() or 1)))
    total_ram = int(os.getenv("PLACEMENT_TOTAL_RAM_MB", "8192"))
    total_disk = int(os.getenv("PLACEMENT_TOTAL_DISK_GB", str(default_disk)))
    used_vcpu = sum(server.vcpus or 0 for server in active)
    used_ram = sum(server.ram_mb or 0 for server in active)
    used_disk = sum(server.disk_gb or 0 for server in active)
    return {
        "total_vcpu": total_vcpu,
        "used_vcpu": used_vcpu,
        "free_vcpu": max(total_vcpu - used_vcpu, 0),
        "total_ram_mb": total_ram,
        "used_ram_mb": used_ram,
        "free_ram_mb": max(total_ram - used_ram, 0),
        "total_disk_gb": total_disk,
        "used_disk_gb": used_disk,
        "free_disk_gb": max(total_disk - used_disk, 0),
    }


def compute_hosts() -> list[str]:
    """Compute nodes that can take a new server: COMPUTE_HOSTS, else the providers registered in placement."""
    if COMPUTE_HOSTS:
        return COMPUTE_HOSTS
    try:
        response = requests.get(f"{placement_api_url()}/internal/resource_providers", headers=internal_headers(), timeout=5)
        response.raise_for_status()
        body = response.json()
        return [rp["name"] for rp in (body.get("resource_providers", body) if isinstance(body, dict) else body)]
    except (requests.RequestException, CatalogError, ValueError, KeyError) as exc:
        log.warning("cannot list compute nodes from placement (%s): new servers go to any worker", exc)
        return []


def schedule_host(db: Session, hosts: list[str] | None = None) -> str | None:
    """Compute node with the fewest servers (None = no node known, the shared queue picks one)."""
    hosts = compute_hosts() if hosts is None else hosts
    if not hosts:
        return None
    counts = dict(db.execute(
        select(Server.host, func.count()).where(Server.host.in_(hosts), Server.status != "DELETED").group_by(Server.host)
    ).all())
    return min(hosts, key=lambda h: counts.get(h, 0))  # min() keeps the first host on ties


def segment_hosts(network_ids=(), port_ids=()) -> set[str] | None:
    """Compute hosts that reach the segments of these networks (for new ports) and of these ports, or None when none of
    them is routed. A server must not be placed blindly: no answer from networking-api is a 503."""
    query = urlencode([("network", n) for n in network_ids] + [("port", p) for p in port_ids])
    try:
        body = clients.api_get(f"{networking_api_url()}/internal/segment-hosts?{query}")
    except HTTPException as exc:
        if exc.status_code == 404:   # a networking-api from before routed networks: there are none
            return None
        raise HTTPException(status_code=503, detail=f"cannot ask networking-api which nodes reach the network segments: {exc.detail}") from exc
    if body.get("hosts") is None:
        return None
    reached = {h.split(".")[0] for h in body["hosts"]}   # chassis and compute host names may differ in the domain part
    return {h for h in compute_hosts() if h.split(".")[0] in reached}


def free_port(db: Session, ref: str, current: dict, project_id: str | None, server_id: str | None = None) -> dict:
    """A port that is there already, for a server of this project; 404 or 409 when it cannot have it."""
    port = clients.api_get(f"{networking_api_url()}/ports/{path_ref(ref)}", caller=current)
    if port.get("device_id") and port["device_id"] != server_id:
        raise HTTPException(status_code=409, detail="port is in use")
    if port.get("project_id") and project_id and port["project_id"] != project_id:
        raise HTTPException(status_code=409, detail=f"port {port['id']} belongs to another project than the server")
    # one added to a server by a release before 2.0 carries no device_id: look for it among the ports of the live servers
    for other in db.scalars(select(Server).where(Server.id != (server_id or ""), Server.status != "DELETED", or_(Server.port_id == port["id"], Server.extra_port_ids.contains(port["id"])))):
        if port["id"] in server_port_ids(other):
            raise HTTPException(status_code=409, detail="port is in use")
    return port


def bind_port(port_id: str, server_id: str, project_id: str | None, keep: bool = True) -> dict:
    return clients.api_put(f"{networking_api_url()}/internal/ports/{port_id}/binding", {"device_id": server_id, "project_id": project_id, "keep": keep})


def server_port_ids(server: Server) -> list[str]:
    return [p for p in [server.port_id, *comma_list(server.extra_port_ids)] if p]


def require_reach(reach: set[str] | None, host: str | None) -> None:
    """409 when `host` is named and does not reach the network segments (`reach` from segment_hosts)."""
    if reach is not None and host and host not in reach:
        raise HTTPException(status_code=409, detail=f"host {host} does not reach the network segments of this server")


def _constraints(db: Session, flavor, group=None, az=None, host=None, avoid=(), reach=None) -> tuple[list[str], list[str] | None]:
    """(exclude, only) host lists from disabled services, AZ, flavor extra_specs vs aggregate metadata, server group and
    the nodes that reach the network segments (`reach`)."""
    exclude = set(avoid) | {s.host for s in db.scalars(select(ComputeService)) if s.disabled or s.forced_down}
    only = set(COMPUTE_HOSTS) if COMPUTE_HOSTS else None
    wanted = {k.split(":", 1)[1]: v for k, v in json.loads(flavor.extra_specs or "{}").items()
              if k.startswith("aggregate_instance_extra_specs:")}
    if az or wanted:
        aggs = db.scalars(select(Aggregate)).all()
        if az:
            aggs = [a for a in aggs if a.availability_zone == az]
            if not aggs:
                raise HTTPException(status_code=400, detail=f"unknown availability zone {az}")
        for k, v in wanted.items():
            aggs = [a for a in aggs if str(json.loads(a.extra_metadata or "{}").get(k)) == str(v)]
        ids = {a.id for a in aggs}
        in_aggs = {h for (h,) in db.execute(select(AggregateHost.host).where(AggregateHost.aggregate_id.in_(ids)))}
        only = in_aggs if only is None else only & in_aggs
    if group:
        used = _used(db, group)
        if group.policy == "anti-affinity":
            exclude |= set(used)
        elif group.policy == "affinity" and used:
            first = next(iter(used))
            only = {first} if only is None else only & {first}
    if reach is not None:
        only = set(reach) if only is None else only & reach
    if host:
        only = {host} if only is None else only & {host}
    if only is not None:
        only -= exclude
        if not only:
            raise HTTPException(status_code=409, detail="No valid host was found")
    return sorted(exclude), None if only is None else sorted(only)


@dataclass
class Apart:
    """The wish to be on another node than these servers, in the place of a server group."""
    servers: list[str]
    project_id: str
    id: None = None
    policy: str = "soft-anti-affinity"


def _used(db: Session, group) -> Counter:
    """How many servers of the group each node has."""
    which = and_(Server.id.in_(group.servers), Server.project_id == group.project_id) if isinstance(group, Apart) else Server.server_group_id == group.id
    return Counter(h for (h,) in db.execute(select(Server.host).where(
        which, Server.status != "DELETED", Server.host.is_not(None)).order_by(Server.created_at)))


def _soft(db: Session, group, choose, avoid: tuple, none_is_full: bool = False):
    """`choose(group, avoid)`. A soft policy is a wish: first the nodes with the fewest servers of the group (affinity: the most), then
    the others, and at last any node. None is an answer too (placement is away), or with `none_is_full` a reason to go on."""
    if group is None or not group.policy.startswith("soft-"):
        return choose(group, avoid)
    used = _used(db, group)
    # soft-affinity: what has fewer than n is out, from the highest n down. The nodes without any are known only to compute_hosts.
    if group.policy == "soft-affinity":
        every = set(used) | set(compute_hosts())
        outs = [{h for h in every if used[h] < n} for n in sorted(set(used.values()), reverse=True)]
    else:
        outs = [{h for h, there in used.items() if there > n} for n in sorted({0, *used.values()})]
    for out in outs:
        try:
            found = choose(None, (*avoid, *out))
            if found or not none_is_full:
                return found
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
    return choose(None, avoid)


def fallback_host(db: Session, flavor, group=None, **kw) -> str | None:
    """Least-servers choice that still honours the filters (used when placement cannot decide)."""
    return _soft(db, group, lambda g, out: _fallback_host(db, flavor, group=g, avoid=out, **kw), tuple(kw.pop("avoid", ())), none_is_full=True)


def _fallback_host(db: Session, flavor, **kw) -> str | None:
    exclude, only = _constraints(db, flavor, **kw)
    hosts = [h for h in (only if only is not None else compute_hosts()) if h not in exclude]
    return schedule_host(db, hosts) if hosts else None


def claim_host(db: Session, server_id: str, project_id: str, flavor: Flavor, disk_gb: int = 0,
               group: "ServerGroup | None" = None, az: str | None = None, host: str | None = None,
               avoid: tuple = (), reach: set[str] | None = None, lease: str | None = None, lease_only: bool = False) -> str | None:
    """Placement picks a node and records the allocation. Returns the host, or None to use the legacy
    least-servers path (placement down, or no node has reported inventory yet). With `lease` the server takes a place of that lease if
    there is one; with `lease_only` nothing else will do."""
    return _soft(db, group, lambda g, out: _claim_host(db, server_id, project_id, flavor, g, az, host, out, reach, lease, lease_only), tuple(avoid))


def _claim_host(db: Session, server_id: str, project_id: str, flavor: Flavor, group, az, host, avoid, reach, lease, lease_only) -> str | None:
    exclude, only = _constraints(db, flavor, group, az, host, avoid, reach)
    resources = {"VCPU": flavor.vcpus, "MEMORY_MB": flavor.ram_mb}
    try:
        r = requests.post(f"{placement_api_url()}/internal/claim", headers=internal_headers(), timeout=10, json={
            "consumer_uuid": server_id, "project_id": project_id, "resources": resources,
            "exclude_hosts": exclude, "only_hosts": only, **({"lease_id": lease, "lease_only": lease_only} if lease else {})})
    except (requests.RequestException, CatalogError) as exc:
        if lease_only:
            raise HTTPException(status_code=503, detail=f"placement does not answer, so the lease cannot be used: {exc}") from exc
        log.warning("placement unreachable (%s): falling back to least-servers scheduling", exc)
        return None
    if r.status_code == 503:
        if lease_only:
            raise HTTPException(status_code=503, detail="placement knows no node yet, so the lease cannot be used")
        return None
    if r.status_code == 409:
        raise HTTPException(status_code=409, detail={"message": "No valid host was found", "detail": response_detail(r)})
    r.raise_for_status()
    return r.json()["host"]


def claim_size(server: Server, vcpus: int, ram_mb: int) -> None:
    """Placement counts the server with this size on the node where it is, or 409 when that has no room for it. As for a create, an
    unreachable placement does not stop it. Names no other filter: a disabled node keeps the servers it has."""
    if not server.host:
        return
    try:
        r = requests.post(f"{placement_api_url()}/internal/claim", headers=internal_headers(), timeout=10, json={
            "consumer_uuid": server.id, "project_id": server.project_id, "resources": {"VCPU": vcpus, "MEMORY_MB": ram_mb},
            "exclude_hosts": [], "only_hosts": [server.host], "at_home": True, **({"lease_id": server.lease_id} if server.lease_id else {})})
    except (requests.RequestException, CatalogError) as exc:
        log.warning("placement unreachable (%s): the size of %s there stays as it was", exc, server.id)
        return
    if r.status_code == 409:
        raise HTTPException(status_code=409, detail=f"node {server.host} has no room for {vcpus} vCPU and {ram_mb} MB; "
                                                    "the server has to move to another node first")
    if r.status_code != 503:   # 503: no node has reported what it has
        r.raise_for_status()


def release_allocation(server_id: str) -> None:
    try:
        requests.delete(f"{placement_api_url()}/internal/allocations/{server_id}", headers=internal_headers(), timeout=5)
    except (requests.RequestException, CatalogError) as exc:
        log.warning("could not release placement allocation of %s: %s", server_id, exc)


def selected_backend(requested: str | None) -> str:
    backend = (requested or COMPUTE_BACKEND or ONLY_BACKEND).lower()
    if backend == "simulator":
        raise HTTPException(status_code=400, detail="simulator backend has been removed; only libvirt is supported")
    if backend != ONLY_BACKEND:
        raise HTTPException(status_code=400, detail=f"unsupported compute backend '{backend}'; only libvirt is supported")
    return ONLY_BACKEND


def flavor_snapshot(flavor: Flavor) -> dict:
    return {
        "flavor_name": flavor.name,
        "vcpus": flavor.vcpus,
        "ram_mb": flavor.ram_mb,
        "disk_gb": flavor.disk_gb,
        "ephemeral_gb": flavor.ephemeral_gb,
        "swap_mb": flavor.swap_mb,
        "is_public": flavor.is_public,
    }


def server_worker_payload(server: Server, port: dict | None = None, ports: list[dict] | None = None, root_volume: dict | None = None) -> dict:
    payload = obj_to_dict(server)
    payload["flavor_snapshot"] = {
        "name": server.flavor_name or server.flavor,
        "vcpus": server.vcpus,
        "ram_mb": server.ram_mb,
        "disk_gb": server.disk_gb,
    }
    if port:
        payload["port"] = port
    if ports:
        payload["ports"] = ports
    if root_volume:
        payload["root_volume"] = root_volume
    return jsonable_encoder(payload)


def update_server_from_worker(server: Server, result: dict) -> None:
    for field in (
        "host",
        "instance_dir",
        "disk_path",
        "config_drive_path",
        "libvirt_domain_name",
        "tap_name",
        "mac_address",
        "ip_address",
    ):
        if field in result:
            setattr(server, field, result[field])


def default_user_data(server: Server) -> str:
    lines = ["#cloud-config", "package_update: false", "ssh_pwauth: false"]
    if server.public_key_snapshot:
        lines.extend(["ssh_authorized_keys:", f"  - {server.public_key_snapshot}"])
    return "\n".join(lines) + "\n"


def server_metadata_payload(server: Server) -> dict:
    public_keys = {}
    if server.keypair_name and server.public_key_snapshot:
        public_keys[server.keypair_name] = server.public_key_snapshot
    try:
        port = clients.api_get(f"{networking_api_url()}/ports/{server.port_id}")
    except Exception as exc:
        log.warning("could not fetch the port for server metadata: %s", exc)
        port = {}
    return {
        "uuid": server.id,
        "project_id": server.project_id,
        "hostname": server.hostname or server.name,
        "name": server.name,
        "public_keys": public_keys,
        "meta": {},
        "devices": [],
        "instance_id": server.id,
        "local_hostname": server.hostname or server.name,
        "instance_type": server.flavor_name or server.flavor,
        "reservation_id": server.reservation_id,
        "launch_index": server.launch_index,
        "port_id": server.port_id,
        "fixed_ip": server.ip_address,
        "network_id": server.network_id,
        "mac_address": server.mac_address,
        "created_at": server.created_at.isoformat() if server.created_at else None,
        "user_data": server.user_data,
        "vendor_data": server.vendor_data or "{}",
        "network": port,
    }


# States that count for the quota: all but DELETED, DELETING, ERROR and SHELVED_OFFLOADED (which unshelve checks).
LIVE_STATES = {"BUILD", "ACTIVE", "SHUTOFF", "REBOOT", "PAUSED", "SUSPENDED", "RESCUE", "RESIZE", "VERIFY_RESIZE", "MIGRATING", "REBUILD",
               "STARTING", "STOPPING", "PAUSING", "SUSPENDING", "RESUMING", "UNRESCUING", "SHELVING", "UNSHELVING"}


def _check_project_quota(db: Session, project_id: str, requested_vcpus: int, requested_ram_mb: int, count: int = 1):
    """Enforce per-project limits from auth-api against what this project's live servers already use, for `count` more
    servers of `requested_vcpus` and `requested_ram_mb` each.

    Usage comes from compute's own servers table (placement allocations are not written by compute).
    ponytail: if auth-api is unreachable the check is skipped (logged), not failed.
    It runs twice per create: early (fail fast) and again just before the insert, so the locks (of the project, and of a domain with caps)
    are held until that insert commits. The early check alone would let parallel creates both pass.
    """
    _check_quota(db, project_id, count, requested_vcpus * count, requested_ram_mb * count)


def check_resize_quota(db: Session, server: Server, vcpus: int, ram_mb: int) -> None:
    """The quota for `server` with another size. What does not grow is not looked at: a project over its quota can shrink."""
    counted = server.status in LIVE_STATES
    _check_quota(db, server.project_id, 0 if counted else 1, vcpus - (server.vcpus or 0) * counted, ram_mb - (server.ram_mb or 0) * counted)


def _check_quota(db: Session, project_id: str, count: int, vcpus: int, ram_mb: int) -> None:
    more = {"max_instances": count, "max_vcpus": vcpus, "max_ram_mb": ram_mb}
    if not any(n > 0 for n in more.values()):
        return
    try:
        resp = requests.get(f"{AUTH_API_URL}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        resp.raise_for_status()
        quota = resp.json()
    except (requests.RequestException, ValueError) as exc:
        logging.getLogger("compute-api").warning("Quota check skipped (auth-api): %s", exc)
        return
    lock_domain(db, f"compute:{project_id}")
    live = db.scalars(select(Server).where(
        Server.project_id == project_id, Server.status.in_(LIVE_STATES))).all()
    checks = (
        ("max_instances", len(live), quota.get("max_instances", 10)),
        ("max_vcpus", sum(s.vcpus or 0 for s in live), quota.get("max_vcpus", 20)),
        ("max_ram_mb", sum(s.ram_mb or 0 for s in live), quota.get("max_ram_mb", 32768)),
    )
    for name, used, limit in checks:
        if more[name] > 0 and used + more[name] > limit:
            raise HTTPException(status_code=413, detail=f"Quota exceeded: {name} ({limit}) reached")
    live_in = lambda ids: Server.project_id.in_(ids) & Server.status.in_(LIVE_STATES)  # noqa: E731
    total = lambda col: lambda ids: db.scalar(select(func.coalesce(func.sum(col), 0)).where(live_in(ids)))  # noqa: E731
    used_in = {"max_instances": lambda ids: db.scalar(select(func.count()).select_from(Server).where(live_in(ids))),
               "max_vcpus": total(Server.vcpus), "max_ram_mb": total(Server.ram_mb)}
    check_domain_caps(db, quota.get("domain"), {name: (used_in[name], n) for name, n in more.items() if n > 0})


# Actions that move a server to another node. A new one supersedes a live_migrate row that is still open (its report
# was lost, or an evacuation closed another row): left open, it would make a restarting worker take a later cold
# migrate for a live one, and its late report could settle the new move.
MOVE_ACTIONS = ("live_migrate", "migrate", "evacuate")


def record_action(db: Session, server_id: str, action: str, current: dict, result: str | None = None, message: str | None = None, finish: bool = False) -> ServerAction:
    now_dt = datetime.utcnow()
    if action in MOVE_ACTIONS:  # closed in the same commit as the new row; no status change, no claim restore
        stale = db.scalars(select(ServerAction).where(
            ServerAction.server_id == server_id, ServerAction.action == "live_migrate",
            ServerAction.finish_time.is_(None))).all()
        for row in stale:
            row.result, row.finish_time = "error", now_dt
            row.message = f"superseded by a later {action} request; the outcome of this live migration was never reported"
    sa_row = ServerAction(
        server_id=server_id,
        action=action,
        user_id=current.get("sub"),
        project_id=current.get("project_id"),
        start_time=now_dt,
        result=result if finish else None,
        message=message if finish else None,
        finish_time=now_dt if finish else None,
    )
    db.add(sa_row)
    db.commit()
    return sa_row


def finish_action(db: Session, server_id: str, result: str = "success", message: str | None = None, action: str | None = None,
                  action_id: str | None = None) -> None:
    """Close the newest open row of the server (of `action`, when given), or exactly the row `action_id` while open."""
    stmt = select(ServerAction).where(ServerAction.server_id == server_id, ServerAction.finish_time.is_(None))
    if action:
        stmt = stmt.where(ServerAction.action == action)
    if action_id:
        stmt = stmt.where(ServerAction.id == action_id)
    stmt = stmt.order_by(ServerAction.start_time.desc())
    row = db.scalar(stmt)
    if row:
        row.result = result
        row.message = message
        row.finish_time = datetime.utcnow()
        db.commit()


def project_limits(db: Session, project_id: str) -> dict:
    """Nova-style absolute limits: quota from auth-api (None if unreachable) + usage from the servers table."""
    try:
        resp = requests.get(f"{AUTH_API_URL}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        resp.raise_for_status()
        quota = resp.json()
    except (requests.RequestException, ValueError):
        quota = {}
    live = db.scalars(select(Server).where(Server.project_id == project_id, Server.status.in_(LIVE_STATES))).all()
    return {"absolute": {
        "maxTotalInstances": quota.get("max_instances"), "totalInstancesUsed": len(live),
        "maxTotalCores": quota.get("max_vcpus"), "totalCoresUsed": sum(s.vcpus or 0 for s in live),
        "maxTotalRAMSize": quota.get("max_ram_mb"), "totalRAMUsed": sum(s.ram_mb or 0 for s in live)}}


def trusted_certificates(ids: list[str] | None, current: dict) -> list[str] | None:
    """The trusted certificates of a server: the ones the caller names, each a key-manager certificate the caller may
    read, or else the cloud's default_trusted_certificate_ids (unchecked: the operator chose them). None: no list."""
    if ids:
        ids = list(dict.fromkeys(ids))
        for cert_id in ids:
            try:
                cert = key_client.read_certificate(cert_id)
            except key_client.CertificateError as exc:
                raise HTTPException(status_code=503 if exc.unavailable else 400, detail=str(exc)) from None
            if not can_see(current, cert.get("project_id")):
                raise HTTPException(status_code=400, detail=f"certificate {cert_id} not found")
        return ids
    default = [i.strip() for i in os.getenv("DEFAULT_TRUSTED_CERTIFICATE_IDS", "").split(",") if i.strip()]
    return default or None
