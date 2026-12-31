"""The events that the services send on the bus: one list for the event log, webhooks, the dashboard and the docs.

`resource_type` is what the event is about and `id_key` the field of the payload with its id. Every payload says in
`project_id` who owns the resource; who did it is in `user_id` and `actor_project_id` (see about()), if a user did.
"""
from typing import NamedTuple


class EventType(NamedTuple):
    resource_type: str
    id_key: str
    description: str
    ends_resource: bool = False   # the resource is gone from here on; billing stops at the time of this event


def _server(description: str, **kw) -> EventType:
    return EventType("server", "server_id", description, **kw)


def _volume(description: str, **kw) -> EventType:
    return EventType("volume", "volume_id", description, **kw)


def _fip(description: str, **kw) -> EventType:
    return EventType("floating_ip", "floating_ip_id", description, **kw)


def _zone(description: str, **kw) -> EventType:
    return EventType("dns_zone", "zone_id", description, **kw)


def _container(description: str, **kw) -> EventType:
    return EventType("container", "container_id", description, **kw)


def _lease(description: str, **kw) -> EventType:
    return EventType("lease", "lease_id", description, **kw)


def _cluster(description: str, **kw) -> EventType:
    return EventType("cluster", "cluster_id", description, **kw)


def _database(description: str, **kw) -> EventType:
    return EventType("database", "database_id", description, **kw)


def _scaling_group(description: str, **kw) -> EventType:
    return EventType("scaling_group", "scaling_group_id", description, **kw)


def _share(description: str, **kw) -> EventType:
    return EventType("share", "share_id", description, **kw)


TYPES: dict[str, EventType] = {
    "compute.instance.create.start": _server("A server is being created"),
    "compute.instance.create.end": _server("A server was created and is active"),
    "compute.instance.delete.start": _server("A server is being deleted"),
    "compute.instance.delete.end": _server("A server was deleted", ends_resource=True),
    "compute.instance.resize": _server("A server is being resized, or its resize waits for a confirmation"),
    "compute.instance.crashed": _server("A server went into the state ERROR"),
    "server.update": _server("The status, the host or another field of a server changed"),
    "server.delete": _server("The record of a server was removed"),
    "volume.create.start": _volume("A volume is being created"),
    "volume.create.end": _volume("A volume was created and is available"),
    "volume.update": _volume("The status, the host or another field of a volume changed"),
    "volume.attach": _volume("A volume was attached to a server or a container"),
    "volume.detach": _volume("A volume was detached from a server or a container"),
    "volume.delete": _volume("The record of a volume was removed"),
    "volume.delete.end": _volume("A volume was deleted", ends_resource=True),
    "backup.update": EventType("backup", "backup_id", "The status of a volume backup changed"),
    "network.create.end": EventType("network", "network_id", "A network was created"),
    "port.create.end": EventType("port", "port_id", "A port was created"),
    "network.router.create": EventType("router", "router_id", "A router was created"),
    "network.router.delete": EventType("router", "router_id", "A router was deleted"),
    "network.floating_ip.create": _fip("A floating IP was allocated"),
    "network.floating_ip.associate": _fip("A floating IP was associated with a port"),
    "network.floating_ip.disassociate": _fip("A floating IP was disassociated"),
    "network.port_forwarding.create": _fip("A port of a floating IP leads to a server"),
    "network.port_forwarding.delete": _fip("A port of a floating IP leads nowhere again"),
    "network.floating_ip.delete": _fip("A floating IP was released", ends_resource=True),
    "image.upload.end": EventType("image", "image_id", "An image was uploaded"),
    "load_balancer.create": EventType("load_balancer", "id", "A load balancer was created"),
    "load_balancer.update": EventType("load_balancer", "id", "A load balancer, or one of its listeners, pools, members, health monitors or L7 policies, was changed"),
    "load_balancer.error": EventType("load_balancer", "id", "A change of a load balancer could not be applied; the reason is in the payload, and it is tried again"),
    "load_balancer.certificate_expiring": EventType("load_balancer", "id", "A certificate that a load balancer serves expires in 30, 7 or 1 days"),
    "load_balancer.failover": EventType("load_balancer", "id", "A load balancer moved to another host"),
    "load_balancer.delete": EventType("load_balancer", "id", "A load balancer was deleted", ends_resource=True),
    "dns.zone.create": _zone("A DNS zone was created"),
    "dns.zone.update": _zone("A DNS zone, or a record or secondary in it, was changed; `change` says what"),
    "dns.zone.error": _zone("The name servers do not take the last version of a DNS zone; the reason is in the payload, and it is tried again"),
    "dns.zone.transfer": _zone("A DNS zone went to another project"),
    "dns.zone.delete": _zone("A DNS zone was deleted", ends_resource=True),
    "container.create": _container("A container was created and is being started on its node"),
    "container.error": _container("A container does not run; the reason is in the payload, and it is tried again unless its restart policy says no"),
    "container.exec": _container("A user opened a command in a container; the command itself is not in the payload"),
    "container.delete": _container("A container was deleted", ends_resource=True),
    "share.create": _share("A file share is being created"),
    "share.update": _share("A file share is being resized or put back to a snapshot; `change` says what"),
    "share.error": _share("A file share does not work; the reason is in the payload, and it is tried again"),
    "share.delete": _share("A file share was deleted", ends_resource=True),
    "share_network.move": EventType("share_network", "share_network_id", "A file share network, with its shares and its address, went to another node"),
    "lease.create": _lease("A lease of places for servers was made"),
    "lease.update": _lease("A lease was changed; `change` says what"),
    "lease.start": _lease("A lease began, and keeps `held` places on the nodes"),
    "lease.error": _lease("The nodes have no room for all places of a lease that runs; the reason is in the payload, and it is tried again"),
    "lease.before_end": _lease("A lease ends within an hour; `on_end` says whether its servers are deleted then"),
    "lease.end": _lease("A lease ended; `servers` are those that run on", ends_resource=True),
    "lease.delete": _lease("A lease was deleted; its servers run on", ends_resource=True),
    "scaling_group.create": _scaling_group("A scaling group was made"),
    "scaling_group.update": _scaling_group("The limits, the template or another setting of a scaling group were changed; `change` says which"),
    "scaling_group.scale": _scaling_group("A scaling group is to have another number of servers: `desired_instances`, `before` and `reason`"),
    "scaling_group.replace": _scaling_group("A scaling group deletes a broken server and makes another one: `server_id` and `reason`"),
    "scaling_group.refresh": _scaling_group("The servers of a scaling group are renewed from its newest template; `status` is running, done, failed or cancelled"),
    "scaling_group.error": _scaling_group("A scaling group is not as it should be, a server cannot be made for example; the reason is in the payload, and it is tried again"),
    "scaling_group.delete": _scaling_group("A scaling group is deleted, with its servers unless `keep_servers` is true", ends_resource=True),
    "cluster.create": _cluster("A Kubernetes cluster is being made"),
    "cluster.update": _cluster("A Kubernetes cluster is ready to use, or its number of workers was changed; `change` says which"),
    "cluster.error": _cluster("A Kubernetes cluster could not be made or scaled; the reason is in the payload"),
    "cluster.delete": _cluster("A Kubernetes cluster and its servers were deleted", ends_resource=True),
    "database.create": _database("A database instance is being made; `backup_id` is there when it comes from a backup"),
    "database.update": _database("A database instance is ready or was changed; `change` says what, and `target` which user or database"),
    "database.error": _database("A database instance could not be made, changed or deleted, or its server is gone; the reason is in the payload"),
    "database.delete": _database("A database instance and what it ran on were deleted", ends_resource=True),
    "database.pitr.error": _database("No log of a database has come for 10 minutes, so a point in time after that cannot be restored; the reason is in the payload"),
    "database.backup.create": _database("A backup of a database instance is being made"),
    "database.backup.error": _database("A backup of a database instance failed; the reason is in the payload"),
    "database.backup.delete": _database("A backup of a database instance was deleted"),
    "host.down": EventType("host", "host", "A compute node is down, and its protected servers are moved; `source` is who said so"),
    "host.degraded": EventType("host", "host", "A service of a compute node does not work, and the node gets no new servers; `reason` says which. Its servers run on"),
    "host.healthy": EventType("host", "host", "The services of a compute node work again, and it gets new servers"),
    "host.recovery_held": EventType("host", "host", "A compute node is silent and is not recovered, because too many of its segment are; `reason` says how many"),
    "host.reserved_used": EventType("host", "host", "A reserved compute node was taken into service for the servers of `for_host`; `left` says how many the segment still has"),
    "host.recovered": EventType("host", "host", "The recovery of a compute node that was down has ended; `done`, `failed` and `skipped` count its servers"),
    "server.auto_restart": _server("A guest that had stopped although nobody asked was started again; `reason` is what the hypervisor says"),
    "server.guest_shutdown": _server("A guest was shut down from inside; the server is `SHUTOFF` and stays so"),
    "server.recover": _server("A protected server was moved off a compute node that was down"),
    "server.recover_error": _server("A protected server could not be moved off a compute node that was down; `reason` says why"),
    "telemetry.alarm.state_changed": EventType("alarm", "alarm_id", "An alarm changed its state"),
}


def resource(event_type: str, payload: dict) -> tuple[str, str | None]:
    """What an event is about: the type and the id of the resource."""
    kind = TYPES.get(event_type)
    if kind:
        name, rid = kind.resource_type, payload.get(kind.id_key)
    else:
        name = event_type.split(".")[0][:32]
        rid = payload.get(f"{name}_id") or payload.get("id")
    return name, None if rid is None else str(rid)[:64]


def about(project_id: str | None, current: dict | None) -> dict:
    """The fields of a payload that say who owns the resource and which user acted on it (none for a service)."""
    c = current or {}
    actor = {} if c.get("sub") == "internal" else {"user_id": c.get("sub"), "actor_project_id": c.get("project_id")}
    return {k: v for k, v in {"project_id": project_id, **actor}.items() if v}
