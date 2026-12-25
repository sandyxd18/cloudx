"""Render the smb.conf of one share network (pure; the worker applies it).

A share is there under two names, because Samba does not tell addresses apart in one: `<share>` for those that may write, and
`<share>-ro`, read only, for all that have a rule. All files belong to nobody, as those that an NFS client makes as root.
"""
import configparser
import ipaddress

USER = "cloudx-smb"   # the only account; each share network has its own password for it, and another name to the outside


def user_of(nid: str) -> str:
    return f"fs-{nid[:8]}"


def _names(nets) -> list[str]:
    return [str(n) for n in ipaddress.collapse_addresses(nets)]


def _writers(rules: list[dict]) -> list[str]:
    """The addresses whose narrowest rule says rw."""
    nets, res = [(ipaddress.ip_network(r["to"]), r["level"]) for r in rules], []
    for net, level in nets:
        if level != "rw":
            continue
        left = [net]
        for ro in (n for n, x in nets if x == "ro" and n != net and n.subnet_of(net)):
            left = [y for x in left for y in (x.address_exclude(ro) if ro.subnet_of(x) else [] if x.subnet_of(ro) else [x])]
        res += left
    return _names(res)


def render(n: dict, shares: list[dict], state: str) -> str:
    """`state`: a directory for this share network alone."""
    out = [
        "[global]",
        "server role = standalone server",
        "netbios name = CLOUDXFS",   # the same on every node
        "disable netbios = yes",
        "smb ports = 445",
        f"interfaces = {n['ip']}/32",
        "bind interfaces only = yes",
        "server min protocol = SMB3_00",
        "smb encrypt = required",
        "server multi channel support = no",
        "map to guest = never",
        "guest account = daemon",   # nobody owns the files, and Samba does not take its guest for the owner of anything
        f"passdb backend = tdbsam:{state}/private/passdb.tdb",
        f"username map = {state}/users",
        f"private dir = {state}/private",
        *(f"{k} = {state}/run" for k in ("lock directory", "state directory", "cache directory", "pid directory")),
        f"ncalrpc dir = {state}/run/nc",
        f"log file = {state}/smb.log",
        "max log size = 10000",
        "max smbd processes = 256",
        "load printers = no",
        "disable spoolss = yes",
        "wide links = no",
        "follow symlinks = no",
        "kernel share modes = no",   # nothing else has these files open; with this and the next, a short break of the line keeps them open
        "posix locking = no",
    ]
    for s in sorted(shares, key=lambda s: s["id"]):
        everyone = _names(ipaddress.ip_network(r["to"]) for r in s["rules"])
        for name, who, ro in ((s["id"], _writers(s["rules"]), "no"), (f"{s['id']}-ro", everyone, "yes")):
            if who:   # an empty list would let everybody in
                out += [f"[{name}]", f"path = {s['path']}", f"read only = {ro}", f"valid users = {USER}", "force user = nobody", "create mask = 0664",
                        "directory mask = 0775", "browseable = no", "veto files = /lost+found/", f"hosts allow = {' '.join(who)}"]
    return "\n".join(out) + "\n"


def _allowed(cfg: str) -> dict[str, list]:
    p = configparser.ConfigParser(delimiters=("=",), interpolation=None)
    p.read_string(cfg)
    return {x: [ipaddress.ip_network(a) for a in p[x]["hosts allow"].split()] for x in p.sections() if x != "global"}


def lost(old: str, new: str, peers: set[str]) -> set[str]:
    """Those of `peers` who could do more under the old config. Samba asks who may come in only when somebody does."""
    before, after = _allowed(old), _allowed(new)
    may = lambda cfg, name, ip: any(ip in n for n in cfg.get(name, ()))   # noqa: E731
    return {x for x in peers for ip in [ipaddress.ip_address(x)] if any(may(before, name, ip) and not may(after, name, ip) for name in before)}
