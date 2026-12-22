import logging
import os

RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://cloudx:cloudx@127.0.0.1:5672/")
log = logging.getLogger("networking-api")

OVN_NB_DB = os.getenv("OVN_NB_DB", "tcp:127.0.0.1:6641")
PROVIDER_BRIDGE = os.getenv("PROVIDER_BRIDGE", "br-ex")
PROVIDER_PHYSNET = os.getenv("PROVIDER_PHYSNET", "physnet1")
PROVIDER_INTERFACE = os.getenv("PROVIDER_INTERFACE", "enp0s9")
INTERNAL_VIP_ADDRESS = os.getenv("INTERNAL_VIP_ADDRESS", "172.24.4.2/24")
# Host IP for the metadata route: only set when INTERNAL_VIP_ADDRESS is given explicitly (no default here).
# Strip CIDR notation if present (e.g. "192.168.10.102/24" → "192.168.10.102")
_vip_env = os.getenv("INTERNAL_VIP_ADDRESS", "")
PROVIDER_HOST_IP_RAW = _vip_env.split("/")[0].strip() if _vip_env else ""
METADATA_LINK_LOCAL = "169.254.169.254"


def metadata_mode() -> str:
    """`localport` (default since 1.0.24 was released): guests reach metadata through a metadata port on every network,
    served on each compute node by cloudx-metadata-agent. `router`: through their router and one host, set explicitly
    with `metadata_mode = router` (docs/metadata-proxy.md). Any other value counts as `router`."""
    mode = os.getenv("METADATA_MODE", "").strip().lower() or "localport"
    return "localport" if mode == "localport" else "router"


DEFAULT_SECURITY_GROUP_ALLOW_SSH = os.getenv("DEFAULT_SECURITY_GROUP_ALLOW_SSH", "true").lower() == "true"
DEFAULT_SECURITY_GROUP_ALLOW_ICMP = os.getenv("DEFAULT_SECURITY_GROUP_ALLOW_ICMP", "true").lower() == "true"


ANTI_SPOOFING_MODES = ("enforce", "audit", "off")
ANTI_SPOOFING_DEFAULT = "off"   # a setting that is missing; 2.0 audits upgraded clouds and enforces on new installs, this release line changes nothing unasked
_bad_anti_spoofing: set[str] = set()


def anti_spoofing() -> str:
    """`anti_spoofing` = enforce | audit | off (docs/anti-spoofing.md): `enforce` sets OVN port_security on every server port
    (it may send only from its own MAC and addresses), `audit` restricts nothing and logs what `enforce` would drop,
    `off` does nothing. A missing, empty or unknown value is the default; an unknown one is reported once."""
    value = os.getenv("ANTI_SPOOFING", "").strip().lower()
    if value in ANTI_SPOOFING_MODES:
        return value
    if value and value not in _bad_anti_spoofing:
        _bad_anti_spoofing.add(value)
        log.warning("anti_spoofing = %r is not one of %s: using %s", value, ", ".join(ANTI_SPOOFING_MODES), ANTI_SPOOFING_DEFAULT)
    return ANTI_SPOOFING_DEFAULT
