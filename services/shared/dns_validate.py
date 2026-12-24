"""DNS input validation shared by dns-api and the tests. Everything here is a trust boundary: the values end up in zone files."""
import ipaddress
import re

LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)\Z")
REC_LABEL = re.compile(r"^(\*|_?[a-z0-9]([a-z0-9_-]{0,61}[a-z0-9])?)\Z")
HOST = re.compile(r"^_?[a-z0-9]([a-z0-9_-]{0,61}[a-z0-9])?\Z")   # what a record may point to: _x1.acm-validations.aws is common
EMAIL = re.compile(r"^[A-Za-z0-9._%+-]{1,63}@[^@]+\Z")
STRUCTURED = ("CAA", "SSHFP", "NAPTR", "TLSA", "SVCB", "HTTPS", "DS")   # read and written by dnspython
TYPES = ("A", "AAAA", "CNAME", "MX", "TXT", "SRV", "NS", "PTR", *STRUCTURED)
MAX_RECORDS = 100   # of one name and type: BIND does not load a zone with more
TTL_MIN, TTL_MAX = 60, 604800


def normalize_zone_name(name: str) -> str:
    n = (name or "").strip().lower().rstrip(".")
    if not n or len(n) > 253 or "." not in n or not all(LABEL.match(x) for x in n.split(".")):
        raise ValueError("invalid zone name")
    return n


def normalize_name(name: str) -> str:
    """Record name relative to its zone: '@' for the apex, no trailing dot."""
    n = (name or "").strip().lower()
    if n == "@":
        return n
    if not n or len(n) > 253 or not all(REC_LABEL.match(x) for x in n.split(".")):
        raise ValueError("invalid record name")
    return n


def normalize_email(v: str) -> str:
    """An address that can stand in the SOA record, where its part before the @ is one label."""
    v = (v or "").strip()
    if not EMAIL.match(v) or v.startswith(".") or ".." in v or ".@" in v:
        raise ValueError("invalid email")
    try:
        normalize_zone_name(v.partition("@")[2])
    except ValueError:
        raise ValueError("invalid email") from None
    return v


def _fqdn(v: str, none: bool = False) -> str:
    """A host name with a dot at the end. `none`: "." may stand for no host."""
    v = v.strip().lower()
    if none and v == ".":
        return v
    if not v or len(v) > 254 or not all(HOST.match(x) for x in v.removesuffix(".").split(".")):
        raise ValueError(f"invalid host name: {v[:40]!r}")
    return v if v.endswith(".") else v + "."


def _int(v: str, hi: int) -> int:
    if not v.isdigit() or not 0 <= int(v) <= hi:
        raise ValueError(f"invalid number: {v[:20]!r}")
    return int(v)


def _one(rtype: str, v: str) -> str:
    if rtype == "A":
        return str(ipaddress.IPv4Address(v.strip()))
    if rtype == "AAAA":
        return str(ipaddress.IPv6Address(v.strip()))
    if rtype in ("CNAME", "NS", "PTR"):
        return _fqdn(v)
    if rtype == "MX":
        p = v.split()
        if len(p) != 2:
            raise ValueError("MX needs '<priority> <host>'")
        return f"{_int(p[0], 65535)} {_fqdn(p[1], none=True)}"
    if rtype == "SRV":
        p = v.split()
        if len(p) != 4:
            raise ValueError("SRV needs '<priority> <weight> <port> <host>'")
        return f"{_int(p[0], 65535)} {_int(p[1], 65535)} {_int(p[2], 65535)} {_fqdn(p[3], none=True)}"
    if rtype == "TXT":
        if not v or len(v) > 4000 or not all(32 <= ord(c) < 127 for c in v):
            raise ValueError("TXT must be 1-4000 printable ASCII characters")
        return v  # quotes, ';' and '\' are escaped by the renderer
    if rtype in STRUCTURED:
        return _structured(rtype, v)
    raise ValueError(f"unsupported record type {rtype}")


def _structured(rtype: str, v: str) -> str:
    if not v.strip() or len(v) > 4000 or not all(32 <= ord(c) < 127 for c in v):
        raise ValueError(f"{rtype} must be 1-4000 printable ASCII characters")
    if ";" in re.sub(r'"(\\.|[^"\\])*"|\\.', "", v):   # a comment for the library, which would leave it out without a word
        raise ValueError(f"{rtype}: put a text with ; in quotes")
    import dns.name   # here, because services that only check a name do not need the library
    import dns.rdata
    try:
        return dns.rdata.from_text("IN", rtype, v, origin=dns.name.root, relativize=False).to_text()
    except Exception as exc:   # the library has many kinds; the text says what is wrong
        raise ValueError(f"invalid {rtype} record: {exc}") from None


def _dns_service(value: str) -> None:
    """BIND wants to know which protocol a DNS server under _dns speaks."""
    priority, _, params = value.partition(" ")
    alpn = re.search(r'alpn="?([^" ]*)', params)
    if priority != "0" and not alpn:
        raise ValueError("an SVCB record of _dns needs alpn=")
    if alpn and "h" in {x[:1] for x in alpn[1].split(",")} and "dohpath=" not in params and "key7=" not in params:
        raise ValueError("an SVCB record of _dns with HTTP needs dohpath=")


def check_record(rtype: str, name: str, records: list[str]) -> list[str]:
    """Validated, normalized, de-duplicated record data. Raises ValueError."""
    rtype = rtype.upper()
    if rtype not in TYPES:
        raise ValueError(f"unsupported record type {rtype}")
    if not records:
        raise ValueError("records must not be empty")
    try:
        out = list(dict.fromkeys(_one(rtype, r) for r in records))
    except ipaddress.AddressValueError as exc:
        raise ValueError(str(exc)) from None
    if rtype == "CNAME" and len(out) != 1:
        raise ValueError("a CNAME has exactly one target")
    if len(out) > MAX_RECORDS:
        raise ValueError(f"at most {MAX_RECORDS} records of one name and type")
    if rtype == "NS" and name.startswith("*"):
        raise ValueError("a wildcard cannot have NS records")
    if rtype == "SVCB" and "_dns" in name.split("."):
        for v in out:
            _dns_service(v)
    return out


def _inside(host: str, zone: str) -> str | None:
    """The name of a host relative to a zone, or None when it is elsewhere."""
    host = host.rstrip(".")
    return "@" if host == zone else host.removesuffix("." + zone) if host.endswith("." + zone) else None


def ns_without_address(target: str, zone: str, sets: dict[tuple[str, str], list[str]]) -> bool:
    """Whether a name server at the top of a zone has its name in the zone but no address: BIND then does not load the zone."""
    name = _inside(target, zone)
    return name is not None and not ({(name, "A"), (name, "AAAA")} & sets.keys())


def problems(zone: str, sets: dict[tuple[str, str], list[str]], own_ns: tuple[str, ...] = ()) -> list[str]:
    """What is wrong with the records of a zone together. `sets`: (name, type) -> values; `own_ns`: the platform's name servers."""
    out = []
    for name, rtype in sorted(sets):
        if name != "@" and len(name) + 1 + len(zone) > 253:
            out.append(f"{name[:30]}... is too long together with the zone's name")
        if rtype == "CNAME" and name == "@":
            out.append("a CNAME cannot sit at the zone apex")
        elif rtype == "CNAME" and any(n == name and t != "CNAME" for n, t in sets):
            out.append(f"{name} has a CNAME and so cannot have other records")
        if rtype == "DS" and (name == "@" or (name, "NS") not in sets):
            out.append(f"{name} has a DS record, which belongs to NS records of a name below the zone")
        if rtype == "NS" and name == "@":
            for target in sets[name, rtype]:
                if target in own_ns:
                    out.append(f"{target} is always a name server of the zone and cannot be added")
                elif ns_without_address(target, zone, sets):
                    out.append(f"the name server {target} needs an A or AAAA record in the zone")
    return out
