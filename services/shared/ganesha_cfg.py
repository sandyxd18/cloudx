"""Render an NFS-Ganesha config for one share network (pure; the worker validates and applies it).

Every export is NFSv4, Root_Squash, and denies everyone except the CLIENT blocks built from the access rules.
"""
import re


GRACE, LEASE = 90, 30   # seconds. A server that starts waits until every client it knew has its locks back, GRACE at most; a client asks within LEASE


def render(bind_ip: str, shares: list[dict], recovery: str, scope: str) -> str:
    """`recovery`: the directory where ganesha writes down its clients. `scope`: the name of the server. A client only takes its locks
    back from a server of the same name, and without this the name is that of the node."""
    out = [
        "NFS_CORE_PARAM {",
        "    Protocols = 4;",
        "    NFS_Port = 2049;",
        f"    Bind_addr = {bind_ip};",
        "    Enable_NLM = false;",
        "    Enable_RQUOTA = false;",
        "}",
        "NFSV4 {",
        f"    Grace_Period = {GRACE};",
        f"    Lease_Lifetime = {LEASE};",
        "    RecoveryBackend = fs;",
        f'    RecoveryRoot = "{recovery}";',
        f'    Server_Scope = "{scope}";',
        f'    Server_Owner = "{scope}";',
        "}",
    ]
    for s in sorted(shares, key=lambda s: s["export_id"]):
        out += [
            "EXPORT {",
            f"    Export_Id = {s['export_id']};",
            f'    Path = "{s["path"]}";',
            f'    Pseudo = "/{s["id"]}";',
            "    Access_Type = None;",
            "    Squash = Root_Squash;",
            "    SecType = sys;",
            "    FSAL { Name = VFS; }",
        ]
        for r in sorted(s["rules"], key=lambda r: (-int(r["to"].split("/")[1]), r["to"])):   # the narrowest first: ganesha takes the first that fits
            out += [
                "    CLIENT {",
                f"        Clients = {r['to']};",
                f"        Access_Type = {'RW' if r['level'] == 'rw' else 'RO'};",
                "    }",
            ]
        out.append("}")
    return "\n".join(out) + "\n"


def refused(cfg: str, log: str) -> set[str]:
    """The ids of the shares ganesha did not export, from what it logged while it read `cfg`: it names a bad block by its line.
    An error outside the exports counts against all of them."""
    at, owner = None, {}  # line number -> share id
    lines = cfg.splitlines()
    for i, line in enumerate(lines, start=1):
        if line == "EXPORT {":
            at = next(ln.split('"/')[1][:-2] for ln in lines[i:] if ln.startswith("    Pseudo = "))
        owner[i] = at
    bad = {owner.get(int(n)) for n in re.findall(r":CRIT :Config File \([^)]*:(\d+)\)", log)}
    return {s for s in owner.values() if s} if None in bad else bad
