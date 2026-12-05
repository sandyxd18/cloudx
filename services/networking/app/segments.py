"""Network segments: a flat or VLAN segment is an OVN localnet port on the network's switch (the physical network needs
an `ovn-bridge-mappings` entry on the chassis that should reach it); a geneve segment is only a record, the overlay is
what every network already uses."""
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ovn_cli
from .models import Network, NetworkSegment

GENEVE_VNI_MAX = 2 ** 24 - 1


def port_name(network: Network, segment: NetworkSegment) -> str:
    return f"{network.ovn_name}-seg-{segment.id[:8]}"


def check_fields(network_type: str, physical_network: str | None, segmentation_id: int | None) -> None:
    """HTTP 400 when the fields do not fit the type."""
    if network_type == "vlan":
        if not physical_network:
            raise HTTPException(status_code=400, detail="a vlan segment needs a physical_network")
        if segmentation_id is None or not 1 <= segmentation_id <= 4094:
            raise HTTPException(status_code=400, detail="a vlan segment needs a segmentation_id from 1 to 4094")
    elif network_type == "flat":
        if not physical_network:
            raise HTTPException(status_code=400, detail="a flat segment needs a physical_network")
        if segmentation_id is not None:
            raise HTTPException(status_code=400, detail="a flat segment has no segmentation_id")
    else:
        if physical_network:
            raise HTTPException(status_code=400, detail="a geneve segment has no physical_network")
        if segmentation_id is not None and not 1 <= segmentation_id <= GENEVE_VNI_MAX:
            raise HTTPException(status_code=400, detail=f"a geneve segmentation_id is from 1 to {GENEVE_VNI_MAX}")


def check_free(db: Session, network_type: str, physical_network: str | None, segmentation_id: int | None) -> None:
    """HTTP 409 when another segment (of any network) holds the same physical slot. Geneve without an id is not a slot."""
    if network_type == "geneve" and segmentation_id is None:
        return
    taken = db.scalar(select(NetworkSegment.id).where(
        NetworkSegment.network_type == network_type,
        NetworkSegment.physical_network == physical_network,
        NetworkSegment.segmentation_id == segmentation_id,
    ).limit(1))
    if taken:
        raise HTTPException(status_code=409, detail="another segment already uses this physical network and segmentation id")


def create_port(network: Network, segment: NetworkSegment) -> None:
    """The localnet port of a flat or vlan segment; a failure removes what was made and re-raises."""
    if segment.network_type == "geneve":
        return
    name = port_name(network, segment)
    sets = ["external_ids:cloudx=true", f"external_ids:cloudx-segment={segment.id}"]
    if segment.segmentation_id is not None:
        sets.insert(0, f"tag_request={segment.segmentation_id}")
    try:
        ovn_cli.ovn("--may-exist", "lsp-add", network.ovn_name, name)
        ovn_cli.ovn("lsp-set-type", name, "localnet")
        ovn_cli.ovn("lsp-set-addresses", name, "unknown")
        ovn_cli.ovn("lsp-set-options", name, f"network_name={segment.physical_network}")
        ovn_cli.ovn("set", "logical_switch_port", name, *sets)
    except HTTPException:
        ovn_cli.ovn("--if-exists", "lsp-del", name, check=False)
        raise


def delete_port(network: Network, segment: NetworkSegment) -> None:
    if segment.network_type != "geneve":
        ovn_cli.ovn("--if-exists", "lsp-del", port_name(network, segment))


def segment_dict(segment: NetworkSegment) -> dict:
    return {"id": segment.id, "name": segment.name, "network_id": segment.network_id, "network_type": segment.network_type,
            "physical_network": segment.physical_network, "segmentation_id": segment.segmentation_id,
            "created_at": segment.created_at.isoformat()}
