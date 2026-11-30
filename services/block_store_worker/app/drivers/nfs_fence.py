"""Cut a node off the NFS server this worker runs on (instance HA, servers on NFS volumes).

A node that stopped answering ha-api may still be alive and writing to its guests' qcow2 files. Before the guest is
started elsewhere, the node is blocked at the server and its NFSv4 client state is expired:

  1. its IPv4 address goes into an nftables set whose rule drops `tcp dport 2049` from it (it keeps its mount, but
     every request stalls, as on a hard mount with the link down; it cannot take a lock back);
  2. only then is every NFSv4 client of that address expired through /proc/fs/nfsd/clients/<id>/ctl, which frees its
     locks at once instead of after the lease (about 90 s).

The order is the point: expiring first would release the lock of a node that is alive and writing. Needs root and
nftables on the NFS server, and knfsd 5.3+ for the clients directory. `cloudx ha reset` calls `unfence`.
"""
import ipaddress
import logging
import os
import re
from pathlib import Path

from shared.proc import run

log = logging.getLogger(__name__)

NFSD_CLIENTS_DIR = Path(os.getenv("NFSD_CLIENTS_DIR", "/proc/fs/nfsd/clients"))
TABLE = "inet cloudx_ha_fence"
_ADDRESS_LINE = re.compile(r'^address: "(\d{1,3}(?:\.\d{1,3}){3}):\d+"', re.MULTILINE)  # info: address: "172.20.0.171:813"

_ENSURE = f"""add table {TABLE}
add set {TABLE} blocked {{ type ipv4_addr; }}
add chain {TABLE} input {{ type filter hook input priority -10; policy accept; }}
flush chain {TABLE} input
add rule {TABLE} input ip saddr @blocked tcp dport 2049 drop
"""


def valid_address(address: str) -> str:
    """The address as a canonical IPv4 string; ValueError for anything else (a name, IPv6, a network, extra text)."""
    return str(ipaddress.IPv4Address(address))


def _nft(script: str) -> None:
    """Apply an nft script in one transaction."""
    run(["nft", "-f", "-"], input=script)


def block(address: str) -> None:
    """Drop NFS traffic from the address. Idempotent."""
    address = valid_address(address)
    _nft(_ENSURE + f"add element {TABLE} blocked {{ {address} }}\n")


def unblock(address: str) -> None:
    """Let the address reach the NFS server again. Harmless when it was not blocked (the element is ensured first)."""
    address = valid_address(address)
    _nft(_ENSURE + f"add element {TABLE} blocked {{ {address} }}\ndelete element {TABLE} blocked {{ {address} }}\n")


def expire_clients(address: str) -> int:
    """Expire every NFSv4 client whose address is `address`; returns how many."""
    address, count = valid_address(address), 0
    for client in sorted(NFSD_CLIENTS_DIR.iterdir()):
        try:
            match = _ADDRESS_LINE.search((client / "info").read_text())
            if match and match.group(1) == address:
                (client / "ctl").write_text("expire\n")
                count += 1
        except FileNotFoundError:  # the client expired by itself while we looked
            continue
    return count


def fence(address: str) -> str:
    """Block, then expire. `ok` when a client was expired, `no-client` when none was there (it is blocked anyway)."""
    address = valid_address(address)
    block(address)
    expired = expire_clients(address)
    log.info("NFS fence: %s blocked, %d client(s) expired", address, expired)
    return "ok" if expired else "no-client"


def unfence(address: str) -> None:
    unblock(address)
    log.info("NFS fence: %s unblocked", address)
