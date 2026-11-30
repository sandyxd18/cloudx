"""Subnet pools: which block a new subnet gets, and what a pool in an address scope may hold."""
import ipaddress

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Subnet, SubnetPool


def parse_prefixes(prefixes: list[str]) -> list:
    """CIDRs as networks, all of one IP version; HTTP 400 for anything else."""
    nets = []
    for text in prefixes:
        try:
            nets.append(ipaddress.ip_network(text, strict=False))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"{text!r} is not a CIDR") from exc
    if not nets:
        raise HTTPException(status_code=400, detail="a subnet pool needs at least one prefix")
    if len({n.version for n in nets}) > 1:
        raise HTTPException(status_code=400, detail="the prefixes of a pool must all be IPv4 or all IPv6")
    return nets


def pool_prefixes(pool: SubnetPool) -> list:
    return [ipaddress.ip_network(p, strict=False) for p in pool.prefixes.split(",") if p]


def pool_ip_version(pool: SubnetPool) -> int:
    nets = pool_prefixes(pool)
    return nets[0].version if nets else 4


def overlapping(a: list, b: list) -> bool:
    return any(x.overlaps(y) for x in a for y in b)


def used_blocks(db: Session, pool: SubnetPool) -> list:
    return [ipaddress.ip_network(c, strict=False) for c in db.scalars(select(Subnet.cidr).where(Subnet.subnetpool_id == pool.id))]


def allocate(db: Session, pool: SubnetPool, cidr: str | None, prefixlen: int | None) -> str:
    """The CIDR for a new subnet of `pool`: `cidr` after checking it fits, else the first free block of `prefixlen`."""
    prefixes, used = pool_prefixes(pool), used_blocks(db, pool)
    if cidr:
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if net.version != pool_ip_version(pool) or not any(net.version == p.version and net.subnet_of(p) for p in prefixes):
            raise HTTPException(status_code=400, detail=f"{cidr} is outside the prefixes of the subnet pool")
        _check_length(pool, net.prefixlen)
        if any(net.overlaps(u) for u in used):
            raise HTTPException(status_code=409, detail=f"{cidr} overlaps a subnet already taken from this pool")
        return str(net)
    length = prefixlen or pool.default_prefixlen
    _check_length(pool, length)
    fitting = [p for p in prefixes if p.prefixlen <= length]
    if not fitting:
        raise HTTPException(status_code=400, detail=f"a /{length} is larger than every prefix of the pool")
    for prefix in fitting:
        for candidate in prefix.subnets(new_prefix=length):
            if not any(candidate.overlaps(u) for u in used):
                return str(candidate)
    raise HTTPException(status_code=409, detail=f"the subnet pool has no free /{length} left")


def _check_length(pool: SubnetPool, length: int) -> None:
    if not pool.min_prefixlen <= length <= pool.max_prefixlen:
        raise HTTPException(status_code=400, detail=f"prefix length /{length} is outside the pool's /{pool.min_prefixlen} to /{pool.max_prefixlen}")


def check_scope_membership(db: Session, scope, prefixes: list, exclude_pool_id: str | None = None) -> None:
    """A pool may join `scope` when its prefixes are of the scope's IP version and overlap no other pool in the scope."""
    if prefixes[0].version != scope.ip_version:
        raise HTTPException(status_code=400, detail=f"the address scope is IPv{scope.ip_version}, the prefixes are IPv{prefixes[0].version}")
    for other in db.scalars(select(SubnetPool).where(SubnetPool.address_scope_id == scope.id)):
        if other.id != exclude_pool_id and overlapping(prefixes, pool_prefixes(other)):
            raise HTTPException(status_code=409, detail=f"the prefixes overlap subnet pool {other.name!r} of the same address scope")
