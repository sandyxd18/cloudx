"""Reads what the audit ACLs of `anti_spoofing = audit` logged (docs/anti-spoofing.md).

Each logging ACL is named `spoof_<port id>`; ovn-controller writes an `acl_log` line with the packet it saw to its own log, on
the compute node that hosts the port. So the command is run on each compute node."""
import re
from collections import Counter

DEFAULT_LOG = "/var/log/ovn/ovn-controller.log"
_NAME = re.compile(r'name="spoof_([0-9a-fA-F-]{36})"')
_MAC = re.compile(r"dl_src=([0-9a-fA-F:]{17})")
_SOURCE = re.compile(r"(?:nw_src|ipv6_src|arp_spa)=([0-9a-fA-F:.]+)")


def summarize(lines) -> list[dict]:
    """[{"port", "mac", "address", "packets"}], the most packets first. A packet with no IP source (L2 only) has address "-"."""
    seen: Counter = Counter()
    for line in lines:
        name = _NAME.search(line)
        if not name or "acl_log" not in line:
            continue
        mac, source = _MAC.search(line), _SOURCE.search(line)
        seen[(name.group(1), mac.group(1) if mac else "-", source.group(1) if source else "-")] += 1
    ranked = sorted(seen.items(), key=lambda item: -item[1])   # sorted() is stable: equal counts keep the order they were first seen
    return [{"port": port, "mac": mac, "address": address, "packets": count} for (port, mac, address), count in ranked]


def render(rows: list[dict]) -> str:
    if not rows:
        return "no packets were logged by the audit ACLs on this node"
    table = [("PORT", "MAC", "ADDRESS", "PACKETS")] + [(r["port"], r["mac"], r["address"], str(r["packets"])) for r in rows]
    widths = [max(len(row[i]) for row in table) for i in range(4)]
    return "\n".join("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in table)
