from dataclasses import dataclass, field
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Query
from shared.domain import can_see, visible_projects
from shared import dns_names, policy
from shared.auth_middleware import CurrentUser, InternalAuth, UserOrInternal, require_user_or_internal
from shared.events import about
from shared.refs import path_ref
from sqlalchemy import and_, false, or_, select

from .. import clients
from ..config import block_store_api_url, image_api_url, networking_api_url, reservation_api_url, log
from ..db import DB
from ..lookups import (
    free_deleted_server_name,
    get_active_server_by_name,
    require_flavor,
    require_keypair,
    require_server,
    require_server_group,
    server_port_name,
)
from ..models import Keypair, Server, ServerTag, new_id
from ..schemas import ServerIn, ServerUserDataIn
from ..serializers import obj_to_dict, server_to_dict
from ..service import (
    Apart,
    bind_port,
    free_port,
    segment_hosts,
    _check_project_quota,
    claim_host,
    default_user_data,
    flavor_snapshot,
    comma_list,
    format_comma_list,
    release_allocation,
    fallback_host,
    record_action,
    selected_backend,
    server_metadata_payload,
    trusted_certificates,
    server_worker_payload,
)

router = APIRouter()


def ipv6_fixed_ips_of(networking_url: str, net: dict) -> list[dict]:
    """`fixed_ips` for a port that wants the IPv6 address of the network too. Its IPv4 address, if the network has an
    IPv4 subnet, still comes from the first IPv4 subnet."""
    for subnet_id in net.get("subnets") or []:
        if clients.api_get(f"{networking_url}/subnets/{subnet_id}").get("ip_version") == 6:
            return [{"subnet_id": subnet_id}]
    raise HTTPException(status_code=400, detail=f"network {net.get('name') or net['id']} has no IPv6 subnet")


@dataclass
class _Launch:
    """What the servers of one create request have in common."""
    payload: ServerIn
    current: dict
    reservation_id: str
    backend: str
    flavor: object
    keypair: object | None
    group: object | None
    nics: list[tuple[str, dict]]           # ("network" or "port", what networking says of it); the first one is the primary interface
    ipv6_fixed_ips: dict[str, list[dict]]  # by network id
    reach: set[str] | None
    trusted: list[str] | None = None       # trusted image certificates, for the worker that makes the root volume
    lease: str | None = None               # id of the reservation lease


@dataclass
class _Made:
    """What exists for one server so far, so that all of it can be removed again."""
    server_id: str
    claimed: bool = False
    ports: list[dict] = field(default_factory=list)
    root_volume: dict | None = None
    own_root: bool = False                 # the root volume was made for this server
    server: Server | None = None


def _remove_resources(made: _Made) -> None:
    if made.claimed:
        release_allocation(made.server_id)
    for port in made.ports:   # one that was there before stays
        clients.api_delete(f"{networking_api_url()}/internal/ports/{port['id']}?device_id={made.server_id}")
    if made.own_root and made.root_volume:
        clients.block_delete(f"/volumes/{made.root_volume['id']}")


def _out_of_room(exc: Exception) -> bool:
    """A quota or the nodes allow no further server, as opposed to something being wrong."""
    return isinstance(exc, HTTPException) and (
        exc.status_code == 413 or (exc.status_code == 409 and "No valid host" in str(exc.detail)))


def _lease_for(ref: str, current: dict, flavor) -> str:
    """The id of a lease that runs, belongs to the project of the new server and is for its flavor."""
    lease = clients.api_get(f"{reservation_api_url()}/leases/{path_ref(ref)}", caller=current)
    if lease.get("project_id") != current["project_id"]:
        raise HTTPException(status_code=404, detail=f"lease '{ref}' not found")
    if lease["flavor"] != flavor.name:
        raise HTTPException(status_code=400, detail=f"lease '{ref}' is for servers of flavor {lease['flavor']}, not {flavor.name}")
    if lease["status"] == "pending":
        raise HTTPException(status_code=409, detail=f"lease '{ref}' starts at {lease['start_at']} (UTC)")
    if lease["status"] == "expired":
        raise HTTPException(status_code=409, detail=f"lease '{ref}' has ended")
    return lease["id"]


@router.post("/servers", status_code=201)
def create_server(payload: ServerIn, current: Annotated[dict, Depends(policy.require("compute:server:create", require_user_or_internal))], db: DB):
    """One server is answered as the server itself; with max_count > 1 the answer is {reservation_id, servers}."""
    project_id = current["project_id"]
    several = payload.max_count > 1
    names = [f"{payload.name}-{n}" for n in range(1, payload.max_count + 1)] if several else [payload.name]
    for name in names:
        if get_active_server_by_name(db, name, project_id):
            raise HTTPException(status_code=409, detail=f"server '{name}' already exists")
    if bool(payload.image) == bool(payload.boot_volume):
        raise HTTPException(status_code=400, detail="create server requires exactly one boot source: --image or --boot-volume")
    if several and payload.boot_volume:
        raise HTTPException(status_code=400, detail="several servers cannot share one boot volume; create them from an image")
    if payload.encrypted_root and payload.boot_volume:
        raise HTTPException(status_code=400, detail="encrypted_root is for a root volume made from an image; a boot volume "
                                                    "keeps the encryption it has")
    if payload.trusted_image_certificates and payload.boot_volume:
        raise HTTPException(status_code=400, detail="trusted image certificates are checked when a root volume is made from "
                                                    "an image; a boot volume was made already")
    trusted = trusted_certificates(payload.trusted_image_certificates, current) if payload.image else None
    backend = selected_backend(payload.backend)
    keypair_ref = payload.key_name or payload.keypair
    keypair = Keypair(name=keypair_ref, public_key=payload.public_key) if payload.public_key else require_keypair(db, keypair_ref, current) if keypair_ref else None
    flavor = require_flavor(db, payload.flavor, current)
    _check_project_quota(db, project_id, flavor.vcpus, flavor.ram_mb, count=payload.min_count)
    db.commit()  # lets go of the domain quota lock: block-store and networking take the same one for the volume and the ports
    if payload.server_group and payload.apart_from:
        raise HTTPException(status_code=400, detail="name a server group, or the servers to be apart from")
    group = require_server_group(db, payload.server_group, current) if payload.server_group else Apart(payload.apart_from, project_id) if payload.apart_from else None
    lease = _lease_for(payload.lease_id, current, flavor) if payload.lease_id else None
    networking_url = networking_api_url()
    block_store_api_url()
    if payload.image:
        image_api_url()
    for ref in (*(ref for _, ref in payload.nics), payload.image, payload.boot_volume):
        if ref:
            path_ref(ref)  # refused here, before a host is claimed or anything is created
    # Every network and port is looked up first: on a routed network only some nodes will do, and that is asked before a claim.
    nics: list[tuple[str, dict]] = []
    for kind, ref in payload.nics:
        nics.append((kind, free_port(db, ref, current, project_id) if kind == "port"
                     else clients.api_get(f"{networking_url}/networks/{path_ref(ref)}", caller=current)))
    ports = [p["id"] for kind, p in nics if kind == "port"]
    if len(set(ports)) < len(ports):
        raise HTTPException(status_code=400, detail="a port is named twice")
    network_ids = list(dict.fromkeys(n["id"] for kind, n in nics if kind == "network"))
    # IPv6 is opt-in on a dual-stack network. Look the subnets up now, before a root volume is created from the image.
    ipv6_fixed_ips = {n["id"]: ipv6_fixed_ips_of(networking_url, n) for kind, n in nics if kind == "network"} if payload.ipv6 else {}
    reach = segment_hosts(network_ids=network_ids, port_ids=ports)
    launch = _Launch(payload=payload, current=current, reservation_id=f"r-{new_id()[:8]}", backend=backend, flavor=flavor,
                     keypair=keypair, group=group, nics=nics, ipv6_fixed_ips=ipv6_fixed_ips, reach=reach,
                     trusted=trusted, lease=lease)

    # First make everything the servers need, and tell the compute workers only when there are enough of them: until then
    # all of it can be taken back.
    ready: list[_Made] = []
    for index, name in enumerate(names):
        try:
            if index:
                _check_project_quota(db, project_id, flavor.vcpus, flavor.ram_mb)
                db.commit()
            ready.append(_prepare_server(db, launch, name, index))
        except Exception as exc:
            db.rollback()
            if len(ready) >= payload.min_count and _out_of_room(exc):
                log.info("reservation %s: %d of %d servers fit: %s", launch.reservation_id, len(ready), len(names), exc)
                break
            for made in ready:
                db.delete(made.server)
                db.commit()
                _remove_resources(made)
            raise
    sent = [(made.server, _send_to_worker(db, made, current)) for made in ready]
    servers = [server_to_dict(server) if ok else obj_to_dict(server) for server, ok in sent]
    return {"reservation_id": launch.reservation_id, "servers": servers} if several else servers[0]


def _prepare_server(db, launch: _Launch, name: str, index: int) -> _Made:
    """Claim a node and make the root volume, the ports and the BUILD row of one server. A failure leaves none of them."""
    payload, current, flavor = launch.payload, launch.current, launch.flavor
    project_id = current["project_id"]
    networking_url = networking_api_url()
    free_deleted_server_name(db, name, project_id)
    server_id = new_id()
    made = _Made(server_id)
    image_id = ""
    try:
        host = claim_host(db, server_id, project_id, flavor, group=launch.group, az=payload.availability_zone, reach=launch.reach,
                          lease=launch.lease, lease_only=bool(launch.lease))
        made.claimed = host is not None
        if host is None:
            host = fallback_host(db, flavor, group=launch.group, az=payload.availability_zone, reach=launch.reach)
        if payload.image:
            image = clients.api_get(f"{image_api_url()}/images/{path_ref(payload.image)}", caller=current)
            image_id = image["id"]
            # EC2-style block device mapping: the root volume size is chosen
            # entirely by the user (default 8 GiB) — flavors are instance-type
            # profiles (vCPU/RAM) and no longer dictate storage size.
            root_size_gb = payload.volume_size if payload.volume_size is not None else 8
            if root_size_gb < 1:
                raise HTTPException(status_code=400, detail="root volume size must be at least 1 GB")
            root_volume = clients.block_post(
                "/internal/volumes",
                {
                    "name": f"{name}-root-{server_id[:8]}",
                    "size_gb": root_size_gb,
                    "image_id": image["id"],
                    "image_ref": image["id"],
                    "bootable": True,
                    "source_type": "image",
                    "volume_type": payload.volume_type,
                    "project_id": project_id,
                    **({"encrypted": True} if payload.encrypted_root else {}),
                    **({"trusted_image_certificates": launch.trusted} if launch.trusted else {}),
                    # an encrypted image (a LUKS container): the root gets a copy of its key
                    **({"image_encryption_key_id": key} if (key := (image.get("properties") or {}).get("cinder_encryption_key_id")) else {}),
                },
            )
            boot_source = "image"
            made.own_root = True
        else:
            # as the caller: volume names are unique per project, so block-store picks the caller's own "data"
            root_volume = clients.block_get(f"/volumes/{path_ref(payload.boot_volume)}", caller=current)
            # checked here as well, before anything about the volume (bootable, status) is reported.
            if "project_id" not in root_volume or (root_volume["project_id"] and not can_see(current, root_volume["project_id"])):
                raise HTTPException(status_code=404, detail=f"volume '{payload.boot_volume}' not found")
            if not root_volume.get("bootable"):
                raise HTTPException(status_code=400, detail="boot volume must be bootable=true")
            if root_volume.get("status") != "available":
                raise HTTPException(status_code=409, detail=f"boot volume must be available; current status is {root_volume.get('status')}")
            image_id = root_volume.get("image_id") or ""
            boot_source = "volume"
        made.root_volume = root_volume

        for nic, (kind, net) in enumerate(launch.nics):
            if kind == "port":   # with the addresses and the security groups that it has
                made.ports.append(bind_port(net["id"], server_id, project_id))
                continue
            made.ports.append(clients.api_post(
                f"{networking_url}/ports",
                {
                    "name": server_port_name(name, server_id) if nic == 0 else f"{name}-{server_id[:8]}-port{nic}",
                    "network": net["id"],
                    "device_id": server_id,
                    "device_owner": "compute:instance",
                    "security_group_ids": payload.security_groups,
                    **({"host": host} if host else {}),   # a routed network picks the subnet by it
                    **({"fixed_ips": launch.ipv6_fixed_ips[net["id"]]} if payload.ipv6 else {}),
                    # as Nova: on a network with a DNS domain the server is known by its name
                    **({"dns_name": label} if net.get("dns_domain") and (label := dns_names.host_label(name)) else {}),
                },
                caller=current,
            ))
        port = made.ports[0]
        snapshot = flavor_snapshot(flavor)
        server = Server(
            id=server_id,
            host=host,
            server_group_id=launch.group.id if launch.group else None,
            name=name,
            image_id=image_id,
            root_volume_id=root_volume["id"],
            boot_source=boot_source,
            bootable=True,
            flavor=flavor.name,
            flavor_name=snapshot["flavor_name"],
            vcpus=snapshot["vcpus"],
            ram_mb=snapshot["ram_mb"],
            disk_gb=root_volume.get("size_gb") or snapshot["disk_gb"],
            network_id=port.get("network_id") or launch.nics[0][1]["id"],
            port_id=port["id"],
            extra_port_ids=format_comma_list([p["id"] for p in made.ports[1:]]),
            hostname=name,
            user_data=payload.user_data,
            vendor_data="{}",
            keypair_name=launch.keypair.name if launch.keypair else None,
            public_key_snapshot=launch.keypair.public_key if launch.keypair else None,
            project_id=project_id,
            backend=launch.backend,
            mac_address=port.get("mac_address"),
            ip_address=port.get("fixed_ip") or port.get("ip_address") or port.get("ipv6_address"),
            reservation_id=launch.reservation_id,
            launch_index=index,
            lease_id=launch.lease,
            trusted_image_certificates=launch.trusted,
            status="BUILD",
        )
        _check_project_quota(db, project_id, flavor.vcpus, flavor.ram_mb)  # again, under the domain lock the commit below releases
        db.add(server)
        db.commit()
        made.server = server
        return made
    except Exception:
        db.rollback()
        _remove_resources(made)
        raise


def _send_to_worker(db, made: _Made, current: dict) -> bool:
    """Hand a prepared server to its compute worker, which spawns the VM, has block-store attach the root volume and lets
    the conductor set ACTIVE; the API answers with status BUILD. If that fails the server is in ERROR, without resources."""
    server = made.server
    try:
        record_action(db, server.id, "create", current)
        worker_payload = server_worker_payload(server, made.ports[0], made.ports, made.root_volume)
        worker_payload["_root_volume_id"] = made.root_volume["id"]
        worker_payload["_block_store_url"] = block_store_api_url()
        clients.cast_to_worker("build_instance", worker_payload)
    except Exception as exc:
        db.rollback()
        _remove_resources(made)
        server.status = "ERROR"
        server.error_message = str(exc)
        db.commit()
        return False
    # Emit OpenStack-style event so subscribers (dashboard, monitoring) know a build started
    try:
        clients._rpc.publish_event("compute.instance.create.start", {
            "server_id": server.id,
            "name":      server.name,
            "flavor":    server.flavor,
            "status":    "BUILD",
            **about(server.project_id, current),
        })
    except Exception as exc:
        log.warning("compute.instance.create.start event not published: %s", exc)
    return True


@router.get("/servers")
def list_servers(
    current: UserOrInternal, db: DB,
    limit: int = Query(default=200, ge=1, le=1000),
    marker: str | None = None,
    tags: str | None = None,
    server_group_id: str | None = None,
    reservation_id: str | None = None,
):
    q = select(Server).where(Server.status != "DELETED")
    ids = visible_projects(current)
    if ids is not None:
        q = q.where(Server.project_id.in_(ids))
    if server_group_id:
        q = q.where(Server.server_group_id == server_group_id)
    if reservation_id:
        q = q.where(Server.reservation_id == reservation_id)
    if tags:
        tag_list = [t.strip() for t in tags.split(",") if t.strip()]
        for tag in tag_list:
            tagged_server_ids = db.scalars(
                select(ServerTag.server_id).where(ServerTag.tag == tag)
            ).all()
            q = q.where(Server.id.in_(tagged_server_ids))
    if marker:
        ref = db.get(Server, marker)
        if ref:
            q = q.where(or_(Server.created_at > ref.created_at, and_(Server.created_at == ref.created_at, Server.id > ref.id)))
    q = q.order_by(Server.created_at, Server.id).limit(limit)
    return {"items": [server_to_dict(s) for s in db.scalars(q).all()]}


def _server_with_one_of(db, port_ids: list[str]) -> Server:
    """The one live server that has one of these ports, first or added; 404 when none or more than one has. The ports
    are every port that may have sent a metadata request, so a port of no server is no rival."""
    wanted = set(port_ids)
    candidates = or_(Server.port_id.in_(wanted), *(Server.extra_port_ids.contains(p) for p in wanted)) if wanted else false()
    servers = [s for s in db.scalars(select(Server).where(Server.status != "DELETED", candidates))
               if s.port_id in wanted or wanted & set(comma_list(s.extra_port_ids))]
    if len(servers) != 1:
        raise HTTPException(status_code=404, detail="server metadata not found")
    return servers[0]


@router.get("/servers/metadata-lookup", dependencies=[InternalAuth])
def metadata_lookup(
    db: DB,
    instance_id: str | None = None,
    fixed_ip: str | None = None,
    port_id: str | None = None,
):
    query = select(Server).where(Server.status != "DELETED")
    if port_id and not instance_id and not fixed_ip:
        return server_metadata_payload(_server_with_one_of(db, comma_list(port_id)))
    if instance_id:
        query = query.where(Server.id == instance_id)
    elif fixed_ip:
        query = query.where(Server.ip_address == fixed_ip)
    else:
        raise HTTPException(status_code=400, detail="instance_id, fixed_ip, or port_id is required")
    # Order by most recently created to ensure deterministic results when multiple
    # servers share the same IP (e.g. after repeated lab cleanup/create cycles).
    query = query.order_by(Server.created_at.desc())
    servers = db.scalars(query.limit(2)).all()
    # An address does not identify a server when projects reuse an address range: answer nothing.
    if not servers or (fixed_ip and not instance_id and len(servers) > 1):
        raise HTTPException(status_code=404, detail="server metadata not found")
    return server_metadata_payload(servers[0])


@router.get("/internal/servers/by-instance/{instance_id}", dependencies=[InternalAuth])
def internal_server_by_instance(instance_id: str, db: DB):
    server = db.scalar(select(Server).where(Server.id == instance_id, Server.status != "DELETED").order_by(Server.created_at.desc()))
    if not server:
        raise HTTPException(status_code=404, detail="server metadata not found")
    return server_metadata_payload(server)


@router.get("/internal/servers/by-port/{port_id}", dependencies=[InternalAuth])
def internal_server_by_port(port_id: str, db: DB):
    server = db.scalar(select(Server).where(Server.port_id == port_id, Server.status != "DELETED").order_by(Server.created_at.desc()))
    if not server:
        raise HTTPException(status_code=404, detail="server metadata not found")
    return server_metadata_payload(server)


@router.get("/internal/servers/by-ip/{fixed_ip}", dependencies=[InternalAuth])
def internal_server_by_ip(fixed_ip: str, db: DB):
    server = db.scalar(select(Server).where(Server.ip_address == fixed_ip, Server.status != "DELETED").order_by(Server.created_at.desc()))
    if not server:
        raise HTTPException(status_code=404, detail="server metadata not found")
    return server_metadata_payload(server)


@router.get("/servers/{ref}")
def show_server(ref: str, current: UserOrInternal, db: DB):
    return server_to_dict(require_server(db, ref, current))


@router.get("/servers/{ref}/metadata")
def server_metadata(ref: str, current: CurrentUser, db: DB):
    return server_metadata_payload(require_server(db, ref, current))


@router.get("/servers/{ref}/user-data")
def server_user_data(ref: str, current: CurrentUser, db: DB):
    server = require_server(db, ref, current)
    return {"server": server.name, "user_data": server.user_data or default_user_data(server)}


@router.put("/servers/{ref}/user-data")
def set_server_user_data(ref: str, payload: ServerUserDataIn, current: CurrentUser, db: DB):
    server = require_server(db, ref, current)
    server.user_data = payload.user_data
    db.commit()
    db.refresh(server)
    return {"server": server.name, "user_data": server.user_data}
