"""Heat-like stack engine: HOT template parsing, dependency order, resource handlers.

No database here. `create`/`destroy` report progress through a `record(name, type, status, reason, pid, props, attrs)`
callback, and talk to the other services only through `Api.call`, so tests can fake both.
"""
from __future__ import annotations

import graphlib
import ipaddress
import json
import re
import secrets
import string
import sys
import time
import uuid
from dataclasses import dataclass, field

import requests
import yaml
from fastapi import HTTPException
from shared import catalog, proc
from shared.refs import path_ref

POLL = 3  # seconds between status polls (tests set 0)
SERVICES = {"net": "network", "compute": "compute", "block": "volume", "lb": "load-balancer", "dns": "dns", "messaging": "messaging", "object": "object-store",
            "share": "file-store", "container": "container", "reservation": "reservation", "scaling": "orchestration"}


class TemplateError(ValueError):
    pass


class ResourceFailure(RuntimeError):
    pass


def caller_authorization(headers) -> str | None:
    """The caller's credentials as an Authorization header value. The shared middleware accepts either
    `Authorization: Bearer <jwt>` or `X-Auth-Token: <jwt>` (the cloudx CLI sends the latter)."""
    if auth := headers.get("Authorization"):
        return auth
    token = headers.get("X-Auth-Token", "").strip()
    return f"Bearer {token}" if token else None


class Api:
    """The caller's own token is forwarded, so stacks obey the caller's project and quota."""

    def __init__(self, authorization: str):
        self.headers = {"Authorization": authorization}

    def call(self, svc, method, path, body=None, ok=(200, 201, 202, 204)):
        r = requests.request(method, catalog.url(SERVICES[svc]) + path, headers=self.headers, json=body, timeout=60)
        if r.status_code == 404 and 404 in ok:
            return None
        if r.status_code not in ok:
            raise ResourceFailure(f"{method} {path} -> {r.status_code} {r.text[:150]}")
        return r.json() if r.content else {}


# ---- template -------------------------------------------------------------------------------------------------

MAX_TEXT = 512 * 1024
MAX_SIZE = 4 * MAX_TEXT   # with every YAML alias written out, which is how a template is stored
MAX_DEPTH = 50


def _bounded(template) -> None:
    size, todo = 0, [(template, 1)]
    while todo:
        v, depth = todo.pop()
        size += 8 + (len(v) if isinstance(v, str) else 0)
        if size > MAX_SIZE or depth > MAX_DEPTH:
            raise TemplateError("the template is too large")
        if isinstance(v, dict):
            todo += [(x, depth + 1) for kv in v.items() for x in kv]
        elif isinstance(v, list):
            todo += [(x, depth + 1) for x in v]


UNSUPPORTED = {"get_file", "repeat", "digest", "str_split", "str_replace_strict", "str_replace_vstrict", "map_merge", "map_replace", "yaql", "resource_facade",
               "list_concat", "list_concat_unique", "filter", "make_url", "contains", "Ref"}


def _check_refs(v, where: str) -> None:
    """The functions of the template have the shape that they need, and there is none that we do not have."""
    if isinstance(v, list):
        for x in v:
            _check_refs(x, where)
    elif isinstance(v, dict):
        if len(v) == 1 and (f := str(next(iter(v)))) and (f in UNSUPPORTED or f.startswith("Fn::")):
            raise TemplateError(f"{where}: the function {f} is not supported")
        if "get_resource" in v and not isinstance(v["get_resource"], str):
            raise TemplateError(f"{where}: get_resource needs a name")
        if "get_param" in v and not (isinstance(v["get_param"], str) or (isinstance(v["get_param"], list) and v["get_param"] and isinstance(v["get_param"][0], str))):
            raise TemplateError(f"{where}: get_param needs a name, or [name, key, ...]")
        a = v.get("get_attr")
        if "get_attr" in v and not (isinstance(a, list) and len(a) > 1 and all(isinstance(x, (str, int)) for x in a)):
            raise TemplateError(f"{where}: get_attr needs [resource, attribute]")
        r = v.get("str_replace")
        if "str_replace" in v and not (isinstance(r, dict) and isinstance(r.get("params"), dict) and "template" in r):
            raise TemplateError(f"{where}: str_replace needs a template and params")
        if "list_join" in v and not (isinstance(v["list_join"], list) and len(v["list_join"]) > 1 and isinstance(v["list_join"][0], str)):
            raise TemplateError(f"{where}: list_join needs [delimiter, list, ...]")
        if "if" in v and len(v) == 1 and not (isinstance(v["if"], list) and len(v["if"]) == 3):
            raise TemplateError(f"{where}: if needs [condition, value, value]")
        for x in v.values():
            _check_refs(x, where)


def _true(c, conditions: dict, params: dict, seen: tuple = ()) -> bool:
    if isinstance(c, bool):
        return c
    if isinstance(c, str):
        if c not in conditions or c in seen:
            raise TemplateError(f"condition '{c}' " + ("refers to itself" if c in seen else "is unknown"))
        return _true(conditions[c], conditions, params, (*seen, c))
    if isinstance(c, dict) and len(c) == 1:
        [(f, a)] = c.items()
        if f == "equals" and isinstance(a, list) and len(a) == 2:
            return resolve(a[0], params, {}) == resolve(a[1], params, {})
        if f == "not":
            return not _true(a[0] if isinstance(a, list) and len(a) == 1 else a, conditions, params, seen)
        if f in ("and", "or") and isinstance(a, list) and a:
            return (all if f == "and" else any)([_true(x, conditions, params, seen) for x in a])
        if f == "get_param":
            return bool(resolve(c, params, {}))
    raise TemplateError(f"not a condition: {str(c)[:80]}")


def effective(template: dict, params: dict) -> dict:
    """The template with its conditions decided: without the resources and outputs that they leave out."""
    conditions = _mapping(template.get("conditions"), "conditions")

    def decide(v):
        if isinstance(v, list):
            return [decide(x) for x in v]
        if not isinstance(v, dict):
            return v
        if len(v) == 1 and "if" in v:
            c, yes, no = v["if"]
            return decide(yes if _true(c, conditions, params) else no)
        if "get_param" in v:
            resolve(v, params, {})   # says now that there is none
        return {k: decide(x) for k, x in v.items()}

    def kept(section):
        return {n: {k: decide(x) for k, x in (r or {}).items() if k != "condition"} for n, r in (template.get(section) or {}).items()
                if _true((r or {}).get("condition", True), conditions, params)}
    out = {**{k: v for k, v in template.items() if k != "conditions"}, "resources": kept("resources"), "outputs": kept("outputs")}
    for r in out["resources"].values():
        after = r.get("depends_on") or []
        r["depends_on"] = [n for n in ([after] if isinstance(after, str) else after) if n in out["resources"] or n not in template["resources"]]
    return out


def _mapping(v, where: str) -> dict:
    if v is not None and not isinstance(v, dict):
        raise TemplateError(f"{where} must be a mapping")
    return v or {}


def load(template) -> dict:
    if isinstance(template, str):
        if len(template) > MAX_TEXT:
            raise TemplateError("the template is too large")
        try:
            template = yaml.safe_load(template)  # JSON is valid YAML
        except yaml.YAMLError as exc:
            raise TemplateError(f"template is not valid YAML/JSON: {exc}") from exc
    if not isinstance(template, dict) or not isinstance(template.get("resources"), dict) or not template["resources"]:
        raise TemplateError("template needs a non-empty 'resources' mapping")
    _bounded(template)
    for name, res in template["resources"].items():
        if not isinstance(res, dict) or res.get("type") not in TYPES:
            raise TemplateError(f"resource '{name}': unsupported type {res.get('type') if isinstance(res, dict) else res!r}")
        props = _mapping(res.get("properties"), f"resource '{name}': properties")
        if res["type"] in NESTED and isinstance(props.get("template"), dict):   # its references are its own
            props = {**props, "template": dumps(props["template"])}
            template = {**template, "resources": {**template["resources"], name: {**res, "properties": props}}}
        _check_refs(props, f"resource '{name}'")
        if wrong := _fits(res["type"], props):
            raise TemplateError(f"resource '{name}': {wrong}")
        after = res.get("depends_on") or []
        if not isinstance(after, (str, list)) or not all(isinstance(x, str) for x in after):
            raise TemplateError(f"resource '{name}': depends_on must be a name or a list of names")
    _mapping(template.get("conditions"), "conditions")
    for section in ("parameters", "outputs"):
        for name, spec in _mapping(template.get(section), section).items():
            _check_refs(_mapping(spec, f"{section}: '{name}'"), f"{section}: '{name}'")
    return template


def _matches(pattern: str, text: str) -> bool:
    """In a process of its own: a pattern can take for ever, and would hold every thread of this one."""
    code = "import re,sys; sys.exit(0 if re.fullmatch(sys.argv[1], sys.stdin.read()) else 1)"
    try:
        return proc.run([sys.executable, "-I", "-c", code, pattern], input=text, timeout=2, check=False).returncode == 0
    except ValueError:   # a NUL in it
        return False


def _constrain(name: str, v, spec: dict) -> None:
    rules = spec.get("constraints") or []
    if not isinstance(rules, list) or not all(isinstance(r, dict) for r in rules):
        raise TemplateError(f"parameter '{name}': constraints must be a list")
    if spec.get("allowed_values"):
        rules = [*rules, {"allowed_values": spec["allowed_values"]}]
    for rule in rules:
        why = None
        for kind, value in (("length", len(v) if hasattr(v, "__len__") else 0), ("range", v if isinstance(v, (int, float)) else 0)):
            limits = _mapping(rule.get(kind), f"parameter '{name}': {kind}")
            if (limits.get("min") is not None and value < limits["min"]) or (limits.get("max") is not None and value > limits["max"]):
                why = f"must have a {kind} from {limits.get('min', 'any')} to {limits.get('max', 'any')}"
        if "allowed_values" in rule and v not in rule["allowed_values"]:
            why = f"must be one of {rule['allowed_values']}"
        if "allowed_pattern" in rule and not _matches(str(rule["allowed_pattern"]), str(v)):
            why = f"must match {rule['allowed_pattern']}"
        if why:
            raise TemplateError(f"parameter '{name}' {rule.get('description') or why}")


def _typed(name: str, v, kind: str):
    try:
        if kind == "number":
            v = float(v)
            return int(v) if v == int(v) else v
        if kind == "boolean":
            return v if isinstance(v, bool) else str(v).lower() == "true"
        if kind == "json":
            v = json.loads(v) if isinstance(v, str) else v
            if isinstance(v, (dict, list)):
                return v
            raise ValueError
        if kind == "comma_delimited_list":
            if isinstance(v, str):
                return [x.strip() for x in v.split(",")] if v else []
            if isinstance(v, list):
                return v
            raise ValueError
    except (TypeError, ValueError, OverflowError) as exc:
        raise TemplateError(f"parameter '{name}' must be {kind}") from exc
    return v


def merge_params(template: dict, given: dict | None) -> dict:
    given, out = given or {}, {}
    for name, spec in (template.get("parameters") or {}).items():
        spec = spec or {}
        if name not in given and "default" not in spec:
            raise TemplateError(f"parameter '{name}' is required")
        out[name] = _typed(name, given[name] if name in given else spec["default"], spec.get("type", "string"))
        try:
            _constrain(name, out[name], spec)
        except TypeError as exc:
            raise TemplateError(f"parameter '{name}': the constraints do not fit its type") from exc
    unknown = set(given) - set(out)
    if unknown:
        raise TemplateError(f"unknown parameter(s): {sorted(unknown)}")
    return out


def hidden(template: dict) -> set[str]:
    return {n for n, spec in (template.get("parameters") or {}).items() if str((spec or {}).get("hidden", "")).lower() == "true"}


def pseudo(params: dict, name: str, stack_id: str, project_id: str) -> dict:
    """The parameters that every template has."""
    return {**params, "OS::stack_name": name, "OS::stack_id": stack_id, "OS::project_id": project_id}


def _refs(v) -> set[str]:
    if isinstance(v, dict):
        if "get_resource" in v:
            return {v["get_resource"]}
        if "get_attr" in v:
            return {v["get_attr"][0]}
        return set().union(*map(_refs, v.values())) if v else set()
    if isinstance(v, list):
        return set().union(*map(_refs, v)) if v else set()
    return set()


def order(template: dict) -> list[str]:
    res = template["resources"]
    deps = {}
    for name, r in res.items():
        after = r.get("depends_on") or []
        d = _refs(r.get("properties")) | set([after] if isinstance(after, str) else after)
        if d - set(res):
            raise TemplateError(f"resource '{name}' refers to unknown resource(s) {sorted(d - set(res))}")
        deps[name] = d
    try:
        return list(graphlib.TopologicalSorter(deps).static_order())
    except graphlib.CycleError as exc:
        raise TemplateError(f"dependency cycle: {exc.args[1]}") from exc


def _text(v) -> str:
    return v if isinstance(v, str) else "" if v is None else dumps(v)


def resolve(v, params: dict, state: dict, preview: bool = False):
    if isinstance(v, dict):
        if "get_param" in v:
            name, *path = v["get_param"] if isinstance(v["get_param"], list) else [v["get_param"]]
            if name not in params:
                raise TemplateError(f"get_param: unknown parameter '{name}'")
            got = params[name]
            for step in path:
                try:
                    got = got[int(step) if isinstance(got, list) else step]
                except (KeyError, IndexError, TypeError, ValueError) as exc:
                    raise TemplateError(f"get_param: parameter '{name}' has no '{step}'") from exc
            return got
        if "str_replace" in v:
            text = _text(resolve(v["str_replace"]["template"], params, state, preview))
            new = {str(k): _text(resolve(x, params, state, preview)) for k, x in v["str_replace"]["params"].items() if str(k)}
            return re.sub("|".join(re.escape(k) for k in sorted(new, key=len, reverse=True)), lambda m: new[m[0]], text) if new else text
        if "list_join" in v:
            parts = [resolve(x, params, state, preview) for x in v["list_join"][1:]]
            return v["list_join"][0].join(_text(x) for part in parts for x in (part if isinstance(part, list) else [part]))
        if "get_resource" in v:
            return f"<{v['get_resource']}>" if preview else state[v["get_resource"]]["id"]
        if "get_attr" in v:
            attr_path = v["get_attr"]
            if isinstance(attr_path, list):
                n = attr_path[0]
                if preview:
                    return f"<{n}.{'.'.join(map(str, attr_path[1:]))}>"
                if n not in state:
                    raise ResourceFailure(f"resource '{n}' not found in state")
                if len(attr_path) > 2 and attr_path[1] == "outputs":
                    out_name = attr_path[2]
                    outs = state[n].get("outputs", {})
                    if isinstance(outs, str):
                        try:
                            outs = json.loads(outs)
                        except ValueError:  # best-effort: outputs that are not JSON simply have no named attribute
                            outs = {}
                    if isinstance(outs, dict) and out_name in outs:
                        return outs[out_name]
                    if out_name in state[n]:
                        return state[n][out_name]
                    raise ResourceFailure(f"resource '{n}' has no output attribute '{out_name}'")
                attr = attr_path[1]
                if attr in state[n]:
                    return state[n][attr]
                outs = state[n].get("outputs", {})
                if isinstance(outs, str):
                    try:
                        outs = json.loads(outs)
                    except ValueError:  # best-effort: outputs that are not JSON simply have no named attribute
                        outs = {}
                if isinstance(outs, dict) and attr in outs:
                    return outs[attr]
                raise ResourceFailure(f"resource '{n}' has no attribute '{attr}'")
        return {k: resolve(x, params, state, preview) for k, x in v.items()}
    if isinstance(v, list):
        return [resolve(x, params, state, preview) for x in v]
    return v


def outputs(template: dict, params: dict, state: dict) -> dict:
    out = {}
    for name, spec in effective(template, params)["outputs"].items():
        try:
            out[name] = resolve((spec or {}).get("value"), params, state)
        except (KeyError, ResourceFailure, TemplateError) as exc:
            out[name] = f"<error: {exc}>"
    return out


def preview(template: dict, params: dict) -> list[dict]:
    template = effective(template, params)
    return [{"name": n, "type": template["resources"][n]["type"],
             "properties": resolve(template["resources"][n].get("properties") or {}, params, {}, preview=True)}
            for n in order(template)]


# ---- resource handlers: create(api, props) -> (physical_id, attrs); delete(api, physical_id) -----------------

def _made(api, pid: str) -> None:
    """A handler says what it has made as soon as it exists, before anything can go wrong with it: the driver keeps the id
    with the resource, so a rollback, the next update or the end of the stack removes it."""
    tell = getattr(api, "made", None)
    if tell:
        tell(pid)


def _wait(api, svc, path, want, bad=("ERROR", "error"), key="status"):
    for _ in range(100):
        r = api.call(svc, "GET", path)
        if r.get(key) in want:
            return r
        if r.get(key) in bad:
            raise ResourceFailure(f"{path} went to {r.get(key)}: {r.get('error_message') or r.get('status_reason') or r.get('error') or ''}".strip())
        time.sleep(POLL)
    raise ResourceFailure(f"timed out waiting for {path}")


def _gone(api, svc, path):
    for _ in range(100):
        r = api.call(svc, "GET", path, ok=(200, 404))
        if r is None or str(r.get("status", "")).lower() == "deleted":  # compute soft-deletes
            return
        time.sleep(POLL)
    raise ResourceFailure(f"timed out waiting for {path} to be deleted")


def _seg(ref) -> str:
    """A template value as one URL path segment; a refused value fails the resource like any other handler error."""
    try:
        return path_ref(str(ref))
    except HTTPException as exc:
        raise ResourceFailure(str(exc.detail)) from None


def _pick(p, *keys):
    return {k: p[k] for k in keys if p.get(k) is not None}


def _net_c(api, p):
    r = api.call("net", "POST", "/networks", _pick(p, "name", "mtu"))
    return r["id"], {"name": r.get("name")}


def _subnet_c(api, p):
    gw = p.get("gateway_ip") or str(next(ipaddress.ip_network(p["cidr"]).hosts()))
    r = api.call("net", "POST", "/subnets", {**_pick(p, "name", "network", "cidr", "enable_dhcp", "dns_nameservers"), "gateway_ip": gw})
    return r["id"], {"cidr": p["cidr"], "gateway_ip": gw}


def _router_c(api, p):
    r = api.call("net", "POST", "/routers", _pick(p, "name"))
    _made(api, r["id"])
    gw = (p.get("external_gateway_info") or {}).get("network")
    if gw:
        api.call("net", "POST", f"/routers/{r['id']}/gateway", {"external_network": gw})
    return r["id"], {}


def _router_d(api, rid):
    api.call("net", "DELETE", f"/routers/{rid}", ok=(200, 202, 204, 404))


def _iface_c(api, p):
    router, subnet = _seg(p["router"]), _seg(p["subnet"])
    api.call("net", "POST", f"/routers/{router}/interfaces", {"subnet": p["subnet"]})
    return f"{router}/{subnet}", {}


def _iface_d(api, pid):
    api.call("net", "DELETE", f"/routers/{pid.split('/')[0]}/interfaces/{pid.split('/')[1]}", ok=(200, 202, 204, 404))


def _fip_c(api, p):
    r = api.call("net", "POST", "/floating-ips", {"external_network": p["floating_network"], **_pick(p, "name")})
    return r["id"], {"floating_ip_address": r.get("floating_ip_address")}


def _fipassoc_c(api, p):
    key = "server" if p.get("server_id") else "port"
    api.call("net", "POST", f"/floating-ips/{_seg(p['floatingip_id'])}/associate", {key: p.get("server_id") or p["port_id"]})
    return p["floatingip_id"], {}


def _fipassoc_d(api, fid):
    api.call("net", "POST", f"/floating-ips/{_seg(fid)}/disassociate", {}, ok=(200, 202, 204, 404))


def _fipassoc_u(api, pid, old_p, new_p):
    key = "server" if new_p.get("server_id") else "port"
    api.call("net", "POST", f"/floating-ips/{_seg(new_p['floatingip_id'])}/associate", {key: new_p.get("server_id") or new_p["port_id"]})
    return new_p["floatingip_id"], {}


def _sg_c(api, p):
    r = api.call("net", "POST", "/security-groups", _pick(p, "name", "description"))
    _made(api, r["id"])
    for rule in p.get("rules") or []:
        body = {"direction": rule.get("direction", "ingress"), "ethertype": rule.get("ethertype", "IPv4"),
                "protocol": rule.get("protocol", "any"), "port_min": rule.get("port_range_min"),
                "port_max": rule.get("port_range_max"), "remote_ip_prefix": rule.get("remote_ip_prefix"),
                "remote_group_id": rule.get("remote_group_id")}
        api.call("net", "POST", f"/security-groups/{r['id']}/rules", {k: v for k, v in body.items() if v is not None})
    return r["id"], {"name": r.get("name")}


def _sg_u(api, pid, old_p, new_p):
    if old_p.get("rules") != new_p.get("rules"):
        curr = api.call("net", "GET", f"/security-groups/{pid}/rules") or {}
        curr_rules = curr.get("items", [])
        for r in curr_rules:
            if "id" in r:
                api.call("net", "DELETE", f"/security-group-rules/{r['id']}", ok=(200, 202, 204, 404))
        for rule in new_p.get("rules") or []:
            body = {"direction": rule.get("direction", "ingress"), "ethertype": rule.get("ethertype", "IPv4"),
                    "protocol": rule.get("protocol", "any"), "port_min": rule.get("port_range_min"),
                    "port_max": rule.get("port_range_max"), "remote_ip_prefix": rule.get("remote_ip_prefix"),
                    "remote_group_id": rule.get("remote_group_id")}
            api.call("net", "POST", f"/security-groups/{pid}/rules", {k: v for k, v in body.items() if v is not None})
    return pid, {}


def _vol_c(api, p):
    r = api.call("block", "POST", "/volumes", {"name": p["name"], "size_gb": p["size"], **_pick(p, "image")})
    _made(api, r["id"])
    _wait(api, "block", f"/volumes/{r['id']}", ("available",))
    return r["id"], {"size": p["size"]}


def _vol_d(api, vid):
    api.call("block", "DELETE", f"/volumes/{vid}", ok=(200, 202, 204, 404))
    _gone(api, "block", f"/volumes/{vid}")


def _vol_u(api, pid, old_p, new_p):
    if old_p.get("size") != new_p.get("size"):
        old_size, new_size = _gb(old_p), _gb(new_p)
        if new_size > old_size and _gb(api.call("block", "GET", f"/volumes/{pid}") or {}) < new_size:   # a run that died may have done it
            api.call("block", "POST", f"/volumes/{pid}/extend", {"new_size": new_size})
            _wait(api, "block", f"/volumes/{pid}", ("available",))
            return pid, {"size": new_size}
    return pid, {}


def _server_c(api, p):
    nets = [n.get("network") if isinstance(n, dict) else n for n in p.get("networks") or [] if n]
    nets = nets or ([p["network"]] if p.get("network") else [])
    if not nets:
        raise ResourceFailure("OS::Nova::Server needs 'networks' (or 'network')")
    body = {**_pick(p, "name", "image", "flavor", "key_name", "user_data", "security_groups", "availability_zone",
                    "volume_size", "server_group", "lease_id"), "network": nets[0], "networks": nets[1:]}
    if group := (p.get("scheduler_hints") or {}).get("group"):
        body.setdefault("server_group", group)
    if lease := (p.get("scheduler_hints") or {}).get("reservation"):   # as with Blazar
        body.setdefault("lease_id", lease)
    r = api.call("compute", "POST", "/servers", body)
    _made(api, r["id"])
    s = _wait(api, "compute", f"/servers/{r['id']}", ("ACTIVE",))
    return r["id"], {"name": s.get("name"), "ip_address": s.get("ip_address"), "first_address": s.get("ip_address")}


def _server_d(api, sid):
    api.call("compute", "DELETE", f"/servers/{sid}", ok=(200, 202, 204, 404))
    _gone(api, "compute", f"/servers/{sid}")


def _del(svc, path):
    return lambda api, pid: api.call(svc, "DELETE", f"{path}/{pid}", ok=(200, 202, 204, 404))


def _server_u(api, pid, old_p, new_p):
    if old_p.get("user_data") != new_p.get("user_data"):
        api.call("compute", "PUT", f"/servers/{pid}/user-data", {"user_data": new_p.get("user_data", "")})
    if old_p.get("flavor") != new_p.get("flavor") and new_p.get("flavor"):
        server = _wait(api, "compute", f"/servers/{pid}", ("ACTIVE", "VERIFY_RESIZE", "SHUTOFF"))   # a run that died may have done it
        if server["status"] != "VERIFY_RESIZE" and new_p["flavor"] not in (server.get("flavor"), server.get("flavor_id"), server.get("flavor_name")):
            api.call("compute", "POST", f"/servers/{pid}/resize", {"flavor": new_p["flavor"]})
            server = _wait(api, "compute", f"/servers/{pid}", ("ACTIVE", "VERIFY_RESIZE"))
        if server.get("status") == "VERIFY_RESIZE":  # the template asked for this size: nobody else is going to confirm it
            api.call("compute", "POST", f"/servers/{pid}/confirmResize")
    return pid, {}


def _router_u(api, pid, old_p, new_p):
    if old_p.get("routes") != new_p.get("routes"):
        api.call("net", "PUT", f"/routers/{pid}", {"routes": new_p.get("routes", [])})
    return pid, {}


def _asg_grow(api, ids: list[str], p, size: int) -> list[str]:
    """Servers until there are `size`. The one that fails is removed again; the group keeps the others."""
    ids, tell = list(ids), getattr(api, "made", None)
    for i in range(len(ids), size):
        broken = []
        if tell:
            api.made = lambda sid: (broken.append(sid), tell(",".join([*ids, sid])))
        try:
            sid, _ = _server_c(api, {**p, "name": f"{p.get('name', 'asg')}-{i}"})
        except ResourceFailure:
            if broken:
                _server_d(api, broken[0])
                tell(",".join(ids))
            raise
        finally:
            if tell:
                api.made = tell
        ids.append(sid)
    return ids


def _asg_c(api, p):
    size = int(p.get("size", 1))
    ids = _asg_grow(api, [], p, size)
    return ",".join(ids), {"size": size, "server_ids": ids}


def _asg_d(api, pid):
    if not pid:
        return
    for sid in pid.split(","):
        if sid.strip():
            _server_d(api, sid.strip())


def _asg_u(api, pid, old_p, new_p):
    old_ids = [x.strip() for x in (pid or "").split(",") if x.strip()]
    old_size = len(old_ids)
    new_size = int(new_p.get("size", 1))

    if new_size > old_size:
        new_ids = _asg_grow(api, old_ids, new_p, new_size)
        return ",".join(new_ids), {"size": new_size, "server_ids": new_ids}
    elif new_size < old_size:
        keep_ids = old_ids[:new_size]
        drop_ids = old_ids[new_size:]
        for sid in drop_ids:
            _server_d(api, sid)
        return ",".join(keep_ids), {"size": new_size, "server_ids": keep_ids}
    return pid, {"size": new_size, "server_ids": old_ids}


def _nested_stack_c(api, props, depth=1):
    if depth > 3:
        raise ResourceFailure("nested stack depth limit exceeded (max 3)")
    tpl_raw = props.get("template")
    if not tpl_raw:
        raise ResourceFailure("OS::Heat::Stack requires 'template' property")
    t = load(tpl_raw)
    p = merge_params(t, props.get("parameters", {}))
    stack_name = props.get("name", "nested_stack")

    child_id = str(uuid.uuid4())
    db = getattr(api, "db", None)
    parent_id = getattr(api, "parent_id", None)
    project_id = getattr(api, "project_id", "admin")

    full = pseudo(p, stack_name, child_id, project_id)
    child_rec = lambda *a, **k: None
    if db:
        from .stacks import Stack, _recorder
        s = Stack(
            id=child_id,
            parent_id=parent_id,
            project_id=project_id,
            name=stack_name,
            status="CREATE_IN_PROGRESS",
            template=dumps(t),
            parameters=dumps(p),
            disable_rollback=False,
        )
        db.add(s)
        db.commit()
        child_rec = _recorder(db, child_id, api)
        _made(api, child_id)

    orig_parent = getattr(api, "parent_id", None)
    api.parent_id = child_id

    try:
        err, child_state = create(t, full, stack_name, api, child_rec, rollback=True, depth=depth)
    finally:
        api.parent_id = orig_parent

    if err:
        if db:
            from .stacks import Stack
            s = db.get(Stack, child_id)
            if s:
                s.status = "CREATE_FAILED"
                s.status_reason = err[:255]
                db.commit()
        raise ResourceFailure(f"nested stack '{stack_name}' failed: {err}")

    outs = outputs(t, full, child_state)
    if db:
        from .stacks import Stack
        s = db.get(Stack, child_id)
        if s:
            s.status = "CREATE_COMPLETE"
            s.outputs = dumps(outs)
            db.commit()

    if getattr(api, "_nested_stacks", None) is None:
        api._nested_stacks = {}
    api._nested_stacks[child_id] = (t, child_state)

    return child_id, {"outputs": outs, **outs}


def _nested_stack_d(api, pid):
    db = getattr(api, "db", None)
    if db:
        from .stacks import Stack, _forget, _made_by, _recorder
        child_stack = db.get(Stack, pid)
        if child_stack:
            failed = destroy(_made_by(db, child_stack), api, _recorder(db, pid, api))
            if failed:   # it stays, with what is left in it, for the next attempt
                child_stack.status, child_stack.status_reason = "DELETE_FAILED", "; ".join(failed)[:255]
                db.commit()
                raise ResourceFailure("; ".join(failed))
            _forget(db, pid)
            return

    nested_stacks = getattr(api, "_nested_stacks", {})
    if pid in nested_stacks:
        t, child_state = nested_stacks.pop(pid)
        items = [(n, t["resources"][n]["type"], child_state[n]["id"]) for n in reversed(order(t)) if n in child_state and "id" in child_state[n]]
        destroy(items, api, lambda *a, **k: None)


def _nested_stack_u(api, pid, old_p, new_p, depth=1):
    if depth > 3:
        raise ResourceFailure("nested stack depth limit exceeded (max 3)")
    new_raw = new_p.get("template")
    if not new_raw:
        raise ResourceFailure("OS::Heat::Stack requires 'template' property")
    new_t = load(new_raw)
    new_p_merged = merge_params(new_t, new_p.get("parameters", {}))

    db = getattr(api, "db", None)
    child_rec = lambda *a, **k: None
    child_state, made, leftovers = {}, {}, []

    if db:
        from .stacks import Stack, _recorder, _state
        child_rec = _recorder(db, pid, api)
        child_state, made, leftovers = _state(db, pid)
        child = db.get(Stack, pid)
        old_t, old_p_merged = json.loads(child.template), json.loads(child.parameters)
    else:
        old_t = load(old_p.get("template") or new_t)
        old_p_merged = merge_params(old_t, old_p.get("parameters", {}))
        nested_stacks = getattr(api, "_nested_stacks", {})
        if pid in nested_stacks:
            old_t, child_state = nested_stacks[pid]

    stack_name = new_p.get("name", "nested_stack")
    orig_parent = getattr(api, "parent_id", None)
    api.parent_id = pid

    full = pseudo(new_p_merged, stack_name, pid, getattr(api, "project_id", None) or "")
    try:
        err, updated_state = update(old_t, {**full, **old_p_merged}, new_t, full, stack_name, api, child_rec, state=child_state, depth=depth, made=made, leftovers=leftovers)
    finally:
        api.parent_id = orig_parent

    if err:
        raise ResourceFailure(f"nested stack update failed: {err}")

    outs = outputs(new_t, full, updated_state)
    if db:
        from .stacks import Stack
        s = db.get(Stack, pid)
        if s:
            s.template = dumps(new_t)
            s.parameters = dumps(new_p_merged)
            s.outputs = dumps(outs)
            db.commit()

    if getattr(api, "_nested_stacks", None) is None:
        api._nested_stacks = {}
    api._nested_stacks[pid] = (new_t, updated_state)

    return pid, {"outputs": outs, **outs}


# ---- resources that one request makes: what the services call a property, and what can change ----

@dataclass(frozen=True)
class Kind:
    svc: str
    path: str                       # where it is made; {name} is a property: the id of what it belongs to
    props: dict[str, str]           # property of the template -> field of the service
    needs: tuple[str, ...] = ()
    one: str = ""                   # where it is afterwards; `path`/{id} when empty
    by: str = "id"                  # the field of the answer that names it
    make: str = "POST"
    change: tuple[str, ...] = ()    # the properties that change in place, with `how`
    how: str = "PUT"
    always: tuple[str, ...] = ()    # the properties that such a request needs in any case
    unset: dict = field(default_factory=dict)   # what such a property goes back to when the template does not have it any more; null when it is not here
    stays: tuple[str, ...] = ()     # those that stay as they are then
    preset: tuple = ()              # fields with a value that the service has no default for
    shows: tuple[str, ...] = ()     # fields that become attributes besides those of `props`
    ready: tuple = ()               # (field, values...) to wait for
    data: str = ""                  # what is lost when it is replaced, so that it is not done unasked
    also: dict[str, str] = field(default_factory=dict)   # other names of properties, as Heat has them

    def parents(self) -> list[str]:
        return re.findall(r"{(\w+)}", self.path)

    def where(self, ids: str | None = None):
        """The path of one that exists. Its id in the stack is what this path has between slashes, such as zone/record."""
        path = self.one or f"{self.path}/{{id}}"
        names = re.findall(r"{(\w+)}", path)
        return names if ids is None else path.format(**dict(zip(names, ids.split("/"), strict=True)))


def _same_name(*names) -> dict[str, str]:
    return {n: n for n in names}


_TIMES = ("connection_limit", "timeout_client", "timeout_connect", "timeout_server")
_TLS = ("certificate_id", "sni_certificate_ids", "tls_min_version", "tls_ciphers", "http2", "insert_headers", "allowed_cidrs")
_MEMBER = ("weight", "backup", "monitor_address", "monitor_port")
_MONITOR = ("type", "delay", "timeout", "max_retries", "url_path", "http_method", "expected_codes")
_QUEUE = ("description", "metadata", "default_ttl", "default_delay", "max_message_bytes", "dead_letter_queue", "max_claims")
KINDS = {
    "OS::Nova::KeyPair": Kind("compute", "/keypairs/import", _same_name("name", "public_key"), ("public_key",), one="/keypairs/{id}", by="name", shows=("fingerprint",)),
    "OS::Nova::ServerGroup": Kind("compute", "/server-groups", _same_name("name", "policy")),
    "OS::Octavia::LoadBalancer": Kind(
        "lb", "/load-balancers", {**_same_name("name", "lb_type", "floating_network", "topology"), "vip_network": "vip_network_id", "vip_subnet": "vip_subnet_id"},
        ("vip_network",), change=("name", "topology"), stays=("topology",), preset=(("lb_type", "ALB"),), shows=("vip_address", "vip_port_id", "vip_floating_ip"),
        ready=("provisioning_status", "ACTIVE"), also={"vip_network_id": "vip_network", "vip_subnet_id": "vip_subnet"}),
    "OS::Octavia::Listener": Kind("lb", "/load-balancers/{loadbalancer}/listeners", _same_name("name", "protocol", "protocol_port", *_TIMES, *_TLS),
                                  ("loadbalancer", "protocol", "protocol_port"), one="/listeners/{id}", change=("name", *_TIMES, *_TLS)),
    "OS::Octavia::Pool": Kind("lb", "/listeners/{listener}/pools", _same_name("name", "protocol_port", "lb_algorithm", "session_persistence"),
                              ("listener", "protocol_port"), one="/pools/{id}", change=("name", "protocol_port", "lb_algorithm", "session_persistence"),
                              unset={"lb_algorithm": "ROUND_ROBIN"}),
    "OS::Octavia::PoolMember": Kind("lb", "/pools/{pool}/members", _same_name("name", "address", "protocol_port", *_MEMBER), ("pool", "address"), change=("name", *_MEMBER),
                                    unset={"weight": 1, "backup": False}),
    "OS::Octavia::HealthMonitor": Kind("lb", "/pools/{pool}/health-monitors", _same_name(*_MONITOR), ("pool", "type"), one="/pools/{pool}/health-monitors", change=_MONITOR,
                                       unset={"delay": 5, "timeout": 5, "max_retries": 3, "url_path": "/", "http_method": "GET"}),
    "OS::Designate::Zone": Kind("dns", "/zones", _same_name("name", "email", "ttl", "description", "scope"), ("name",), change=("email", "ttl", "description"), how="PATCH",
                                unset={"ttl": 300},
                                shows=("name_servers",), data="the records in it"),
    "OS::Designate::RecordSet": Kind("dns", "/zones/{zone}/recordsets", _same_name("name", "type", "records", "ttl", "description"), ("zone", "name", "type", "records"),
                                     change=("records", "ttl", "description"), always=("records",)),
    "OS::Zaqar::Queue": Kind("messaging", "/queues", _same_name("name", *_QUEUE), make="PUT", change=_QUEUE, how="PATCH",
                             unset={"description": "", "metadata": {}, "default_ttl": 3600, "default_delay": 0, "max_message_bytes": 65536}, data="its messages"),
    "OS::Swift::Container": Kind("object", "/buckets", {**_same_name("name", "visibility"), "bucket_type": "bucket_type_id"}, change=("visibility",), how="PATCH", unset={"visibility": "private"},
                                 shows=("endpoint_url",), data="its objects"),
    "OS::Manila::Share": Kind("share", "/shares", {"name": "name", "share_network": "share_network_id", "size": "size_gb", "snapshot": "snapshot_id"}, ("share_network", "size"),
                              shows=("export_location",), ready=("status", "available"), data="its files"),
    # it waits for a lease that is due, not for one that starts later
    "OS::Blazar::Lease": Kind("reservation", "/leases", {**_same_name("name", "flavor", "amount", "on_end"), "start_date": "start_at", "end_date": "end_at"}, ("flavor", "end_date"),
                              change=("name", "amount", "end_date", "on_end"), how="PATCH", unset={"amount": 1, "on_end": "keep"},
                              shows=("status", "held"), ready=("status", "active", "partial", "pending")),
    # `stopped`: one that ends by itself. What it writes goes with it in any case, so it can be replaced
    "OS::Zun::Container": Kind("container", "/containers", {**_same_name("name", "image", "command", "cpu", "restart_policy", "registry", "mounts"), "network": "network_id", "subnet": "subnet_id", "memory": "memory_mb",
                                                            "environment": "env", "security_groups": "security_group_ids"},
                               ("name", "image", "network"), change=("name", "cpu", "memory", "restart_policy"), how="PATCH", unset={"cpu": 0.5, "memory": 128, "restart_policy": "always"},
                               shows=("ip", "host"), ready=("status", "running", "stopped")),
}


_GROUP_UNSET = {"description": None, "min_size": 1, "max_size": 10, "target_cpu": None, "cooldown": 300, "scale_in_cooldown": 600, "drain_seconds": 30, "extra_networks": [],
                "security_groups": [], "key_name": None, "user_data": None, "volume_size": None, "volume_type": None, "zones": [], "replace_broken": True,
                "health_check": "server", "grace_seconds": 300}
KINDS["Cloudx::ScalingGroup"] = Kind(
    "scaling", "/scaling-groups", {**_same_name("name", "description", "key_name", "user_data", "volume_size", "volume_type", "security_groups", "zones", "drain_seconds", "replace_broken", "health_check",
                                                "grace_seconds"),
                                   "image": "image_id", "flavor": "flavor_id", "network": "network_id", "extra_networks": "extra_network_ids", "min_size": "min_instances", "max_size": "max_instances",
                                   "size": "desired_instances", "target_cpu": "target_cpu_percent", "cooldown": "cooldown_seconds", "scale_in_cooldown": "scale_in_cooldown_seconds",
                                   "pool": "load_balancer_pool_id", "port": "load_balancer_port"},
    ("image", "flavor", "network"), change=("name", "image", "flavor", "network", *_GROUP_UNSET), how="PATCH", unset=_GROUP_UNSET, preset=(("target_cpu_percent", None),), data="its servers")
KINDS["Cloudx::ScalingGroupSchedule"] = Kind(
    "scaling", "/scaling-groups/{group}/schedules", {**_same_name("cron", "timezone"), "min_size": "min_instances", "max_size": "max_instances", "size": "desired_instances"}, ("group", "cron"))


def _named(kind: Kind, p: dict) -> dict:
    return {kind.also.get(k, k): v for k, v in p.items()}


def _fits(rtype: str, raw: dict) -> str | None:
    """What is wrong with the names of the properties, or None."""
    needs, known = NEEDS.get(rtype, ((), None))
    if known is None:
        return None
    have = set(_named(KINDS[rtype], raw) if rtype in KINDS else raw)
    if missing := [n for n in needs if n not in have]:
        return f"{rtype} needs {', '.join(missing)}"
    if odd := sorted(have - known):
        return f"{rtype} has no {', '.join(odd)}; it has {', '.join(sorted(known))}"
    return None


def _seen(kind: Kind, r: dict) -> dict:
    """What the service says of the properties, as attributes. Also what a later check compares with."""
    return {**{k: r[f] for k, f in kind.props.items() if f in r}, **{k: r[k] for k in kind.shows if k in r}}


def _kind_c(kind: Kind):
    def make(api, p):
        p = _named(kind, p)
        above = {n: _seg(p[n]) for n in kind.parents()}
        body = {**dict(kind.preset), **{f: p[k] for k, f in kind.props.items() if p.get(k) is not None}}
        path = kind.path.format(**above)
        if kind.make == "PUT":
            path = f"{path}/{_seg(body.pop('name'))}"
        r = api.call(kind.svc, kind.make, path, body)
        pid = "/".join({**above, "id": _seg(r[kind.by])}[n] for n in kind.where())
        _made(api, pid)
        if kind.ready:
            r = _wait(api, kind.svc, kind.where(pid), kind.ready[1:], key=kind.ready[0])
        return pid, _seen(kind, r)
    return make


def _kind_d(kind: Kind):
    def drop(api, pid):
        api.call(kind.svc, "DELETE", kind.where(pid), ok=(200, 202, 204, 404))
        if kind.ready:
            _gone(api, kind.svc, kind.where(pid))
    return drop


def _kind_u(kind: Kind):
    def change(api, pid, old_p, new_p):
        old_p, new_p = _named(kind, old_p), _named(kind, new_p)
        body = {kind.props[k]: kind.unset.get(k) if new_p.get(k) is None else new_p[k] for k in kind.change
                if old_p.get(k) != new_p.get(k) and not (new_p.get(k) is None and k in kind.stays)}
        body.update({kind.props[k]: new_p.get(k) for k in kind.always if body})
        r = api.call(kind.svc, kind.how, kind.where(pid), body) if body else {}
        return pid, _seen(kind, r or {})
    return change


def _share_u(api, pid, old_p, new_p):
    path = f"/shares/{pid}"
    share = _wait(api, "share", path, ("available",))
    if _gb(new_p) > int(share.get("size_gb") or 0):   # a run that died may have done it
        api.call("share", "POST", f"{path}/extend", {"size_gb": _gb(new_p)})
        share = _wait(api, "share", path, ("available",))
    return pid, _seen(KINDS["OS::Manila::Share"], share)


def _group_servers(api, pid: str) -> None:
    """Wait until a scaling group has the servers that it is to have. It is given up when it says for a while that it cannot, or when none comes for long."""
    most, still, wrong = -1, 0, 0
    while still < 100:
        g = api.call("scaling", "GET", f"/scaling-groups/{pid}")
        have, want = g["active_count"], g["desired_instances"]
        if have >= want:
            return
        still, most = (0, have) if have > most else (still + 1, most)
        wrong = wrong + 1 if g.get("problem") else 0
        if wrong > 10:   # one from before a change is gone by then
            raise ResourceFailure(f"the scaling group has {have} of {want} servers: {g['problem']}")
        time.sleep(POLL)
    raise ResourceFailure(f"timed out: the scaling group has {most} of {want} servers")


def _without_size(attrs: dict) -> dict:
    return {k: v for k, v in attrs.items() if k != "size"}   # it changes by itself, which is no difference from the template


def _group_c(api, p):
    pid, attrs = _kind_c(KINDS["Cloudx::ScalingGroup"])(api, p)
    _group_servers(api, pid)
    return pid, _without_size(attrs)


def _group_d(api, pid):
    path = f"/scaling-groups/{pid}"
    api.call("scaling", "DELETE", path, ok=(200, 202, 204, 404))
    _gone(api, "scaling", path)


def _group_u(api, pid, old_p, new_p):
    _, attrs = _kind_u(KINDS["Cloudx::ScalingGroup"])(api, pid, old_p, new_p)
    if new_p.get("size") not in (None, old_p.get("size")):
        attrs = {**attrs, **_seen(KINDS["Cloudx::ScalingGroup"], api.call("scaling", "POST", f"/scaling-groups/{pid}/scale", {"desired_instances": new_p["size"]}))}
    _group_servers(api, pid)
    return pid, _without_size(attrs)


def _attach_c(api, p):
    vol = _seg(p["volume_id"])
    api.call("block", "POST", f"/volumes/{vol}/attach", {"server": p["instance_uuid"]})
    return f"{vol}/{_seg(p['instance_uuid'])}", {}


def _attach_d(api, pid):
    vol, server = pid.split("/")
    v = api.call("block", "GET", f"/volumes/{vol}", ok=(200, 404))
    if v and v.get("attached_to_server_id") == server:   # not when it is somewhere else by now
        api.call("block", "POST", f"/volumes/{vol}/detach", {})


_LETTERS = {"lettersdigits": string.ascii_letters + string.digits, "letters": string.ascii_letters, "lowercase": string.ascii_lowercase,
            "uppercase": string.ascii_uppercase, "digits": string.digits, "hexdigits": "0123456789abcdef"}


def _random_c(api, p):
    letters, length = _LETTERS.get(p.get("sequence", "lettersdigits")), p.get("length", 32)
    if not letters or not str(length).isdigit() or not 0 < int(length) <= 512:
        raise ResourceFailure(f"OS::Heat::RandomString: length is 1 to 512, sequence is one of {', '.join(_LETTERS)}")
    return str(uuid.uuid4()), {"value": "".join(secrets.choice(letters) for _ in range(int(length)))}


TYPES = {
    "OS::Neutron::Net": (_net_c, _del("net", "/networks"), None),
    "OS::Neutron::Subnet": (_subnet_c, _del("net", "/subnets"), None),
    "OS::Neutron::Router": (_router_c, _router_d, _router_u),
    "OS::Neutron::RouterInterface": (_iface_c, _iface_d, None),
    "OS::Neutron::FloatingIP": (_fip_c, _del("net", "/floating-ips"), None),
    "OS::Neutron::FloatingIPAssociation": (_fipassoc_c, _fipassoc_d, _fipassoc_u),
    "OS::Neutron::SecurityGroup": (_sg_c, _del("net", "/security-groups"), _sg_u),
    "OS::Cinder::Volume": (_vol_c, _vol_d, _vol_u),
    "OS::Nova::Server": (_server_c, _server_d, _server_u),
    "Cloudx::AutoScalingGroup": (_asg_c, _asg_d, _asg_u),
    "OS::Heat::Stack": (_nested_stack_c, _nested_stack_d, _nested_stack_u),
    "Cloudx::Stack": (_nested_stack_c, _nested_stack_d, _nested_stack_u),
    "OS::Cinder::VolumeAttachment": (_attach_c, _attach_d, None),
    "OS::Heat::RandomString": (_random_c, lambda api, pid: None, None),
    **{t: (_kind_c(k), _kind_d(k), _kind_u(k)) for t, k in KINDS.items()},
}
TYPES["OS::Manila::Share"] = (*TYPES["OS::Manila::Share"][:2], _share_u)
TYPES["Cloudx::ScalingGroup"] = (_group_c, _group_d, _group_u)
NEEDS = {   # (properties that must be there, all that there are). Of the other types nothing is said beforehand
    **{t: (k.needs, {*k.props, *k.parents(), "name"}) for t, k in KINDS.items()},
    "OS::Cinder::VolumeAttachment": (("volume_id", "instance_uuid"), {"volume_id", "instance_uuid", "name"}),
    "OS::Heat::RandomString": ((), {"length", "sequence", "salt", "name"}),
}


# ---- driver ----------------------------------------------------------------------------------------------------

def destroy(items, api, record) -> list[str]:
    """Delete (name, type, physical_id) items in the order given. Keeps going on failure, and tries what failed once more when
    something else went away, which may have been in its way; returns the failures."""
    items = list(items)
    while True:
        failed = []
        for name, rtype, pid in items:
            record(name, rtype, "DELETE_IN_PROGRESS")
            try:
                TYPES[rtype][1](api, pid)
                record(name, rtype, "DELETE_COMPLETE")
            except Exception as exc:  # best-effort: report each failure, keep tearing down the rest
                record(name, rtype, "DELETE_FAILED", str(exc)[:250])
                failed.append(((name, rtype, pid), f"{name}: {exc}"))
        if not failed or len(failed) == len(items):
            return [text for _, text in failed]
        items = [item for item, _ in failed]


def _attempt(api, name, rtype, record, verb: str, fn, done):
    """Run a handler, and `done(id, attributes)` after it; (physical id, error). The id is known from the moment that the thing exists, also when the
    handler fails after that."""
    seen, outer = [], getattr(api, "made", None)

    def tell(pid):
        seen.append(pid)
        record(name, rtype, f"{verb}_IN_PROGRESS", pid=pid)
    api.made = tell
    try:
        pid, attrs = fn()
        seen.append(pid)
        done(pid, attrs)
        return pid, None
    except Exception as exc:  # best-effort: any handler failure fails the stack, never the worker
        pid = (seen or [None])[-1]
        record(name, rtype, f"{verb}_FAILED", str(exc)[:250], pid=pid)
        return pid, f"{name}: {exc}"
    finally:
        api.made = outer


def _properties(res: dict, params: dict, state: dict, stack_name: str, name: str) -> dict:
    props = resolve(res.get("properties") or {}, params, state)
    props.setdefault("name", f"{stack_name}-{name}")
    return props


def _create_one(api, name, res, params, state, stack_name, record, depth):
    rtype = res["type"]

    def make():
        props = _properties(res, params, state, stack_name, name)
        record(name, rtype, "CREATE_IN_PROGRESS", props=props)
        return _nested_stack_c(api, props, depth=depth + 1) if rtype in NESTED else TYPES[rtype][0](api, props)

    def done(pid, attrs):
        record(name, rtype, "CREATE_COMPLETE", pid=pid, attrs={"id": pid, **attrs})
        state[name] = {"id": pid, **attrs}
    return _attempt(api, name, rtype, record, "CREATE", make, done)


def create(template, params, stack_name, api, record, rollback=True, state=None, depth=1):
    """Create resources in dependency order. Returns (error | None, state). On error, rolls back what was built."""
    template = effective(template, params)
    state, done = dict(state or {}), []
    for name in order(template):
        if name in state:
            continue
        res = template["resources"][name]
        pid, err = _create_one(api, name, res, params, state, stack_name, record, depth)
        if pid:
            done.append((name, res["type"], pid))
        if err:
            if rollback:
                destroy(reversed(done), api, record)
            return err, state
    return None, state


def dumps(v) -> str:
    return json.dumps(v, default=str)


NESTED = ("OS::Heat::Stack", "Cloudx::Stack")
IN_PLACE = {   # the properties that change without a new resource; a volume only grows
    "OS::Nova::Server": {"user_data", "flavor"},
    "OS::Cinder::Volume": {"size"},
    "OS::Neutron::Router": {"routes"},
    "OS::Neutron::SecurityGroup": {"rules"},
    "OS::Neutron::FloatingIPAssociation": {"floatingip_id", "server_id", "port_id"},
    "Cloudx::AutoScalingGroup": {"size", "name", "image", "flavor", "network"},
    "OS::Manila::Share": {"size"},
    **{t: set(k.change) for t, k in KINDS.items() if k.change},
}
IN_PLACE["Cloudx::ScalingGroup"].add("size")
GROWS = ("OS::Cinder::Volume", "OS::Manila::Share")
KEEPS = ("OS::Cinder::Volume", "OS::Nova::Server", "OS::Manila::Share", "Cloudx::ScalingGroup")   # when they go, they go last


def _gb(props: dict) -> int:
    try:
        return int(props.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def _in_place(rtype: str, keys: set[str], old_p: dict, new_p: dict) -> bool:
    if rtype in NESTED:
        return True
    if rtype in GROWS and "size" in keys and _gb(new_p) < _gb(old_p):
        return False
    return keys <= IN_PLACE.get(rtype, set())


def _spare_data(name: str, rtype: str, own: set[str], via: set[str]) -> None:
    """TemplateError when a replacement would delete data and the template did not ask for that. `own`: the properties that the
    template changed, `via`: the resources that it uses and that are replaced."""
    if rtype == "OS::Cinder::Volume":
        raise TemplateError(f"resource '{name}': a change of {', '.join(sorted(own) or sorted(via))} would replace the volume and delete its data. Only its size "
                            "can change, and only grow. To replace it, give the resource another name in the template")
    if rtype in KINDS and KINDS[rtype].data:
        raise TemplateError(f"resource '{name}': a change of {', '.join(sorted(own) or sorted(via))} would replace it and delete {KINDS[rtype].data}. In place it changes: "
                            f"{', '.join(sorted(IN_PLACE[rtype]))}. To replace it, give the resource another name in the template")
    if rtype in ("OS::Nova::Server", "Cloudx::AutoScalingGroup"):
        cause = own - IN_PLACE[rtype]
        if not cause:
            raise TemplateError(f"resource '{name}': it uses {', '.join(repr(x) for x in sorted(via))}, which this update replaces. That would replace the server too "
                                "and delete the data on its disk")
        if cause == {"name"}:
            raise TemplateError(f"resource '{name}': a server is not renamed, and a new one would not have the data on its disk")


UNKNOWN = {"unknown": True}   # what a property may be now, after a change of it that did not end
ONE_STEP = {"size", "flavor"}   # these are changed or not, never in part


def _same(was, new, shown) -> bool:
    """`shown`: the value with a placeholder for every reference, which is what releases before 1.0.39 stored after an update."""
    was = json.loads(dumps(was))
    return was in (json.loads(dumps(new)), json.loads(dumps(shown)))


def plan(old_template: dict, old_params: dict, new_template: dict, new_params: dict, stack_name: str, state: dict, made: dict | None = None,
         back: bool = False):
    """What an update is going to do, before it does anything: ({resource: "keep" | "update" | "replace" | "create"},
    {resource: properties that change}, {resource: its properties until now}). TemplateError when it would throw away data unasked.

    `made`: {name: {"type", "properties"}} of what exists. The new template is compared with that, because after a failed
    update it is not what the old template says. In place: IN_PLACE, and a nested stack. Everything else is replaced. What uses
    a replaced resource changes with it. `back`: this undoes an update that failed; a volume that has grown stays as it is.
    """
    old_template, new_template = effective(old_template, old_params), effective(new_template, new_params)
    made = made or {r["name"]: r for r in preview(old_template, old_params)}
    shown = {r["name"]: r["properties"] for r in preview(new_template, new_params)}
    how, changes, olds, moved = {}, {}, {}, set()
    for n in order(new_template):
        res = new_template["resources"][n]
        rtype, raw = res["type"], res.get("properties") or {}
        if n not in state:
            how[n] = "create"
            moved.add(n)
            continue
        old = made.get(n) or {"type": rtype, "properties": {}}
        was = olds[n] = old["properties"]
        via = {k: _refs(v) & moved for k, v in raw.items()}
        new = shown[n] if any(via.values()) else resolve(raw, new_params, state)
        if "name" in was:
            new = {"name": f"{stack_name}-{n}", **new}
        follows = {k for k, names in via.items() if names}
        own = {k for k in set(was) | set(new) if not _same(was.get(k), new.get(k), shown[n].get(k, new.get(k)))}
        text = (old_template["resources"].get(n) or {}).get("properties") or raw
        own -= {k for k in follows if text.get(k) == raw[k]}   # different only because of what it refers to
        if back and rtype in GROWS and _gb(new) < _gb(was):
            own.discard("size")
        changes[n] = own | follows
        if old["type"] == rtype and not changes[n]:
            how[n] = "keep"
        elif old["type"] == rtype and _in_place(rtype, changes[n], was, new):
            how[n] = "update"
        else:
            if old["type"] == rtype:
                _spare_data(n, rtype, own, set().union(*via.values()))
            how[n] = "replace"
            moved.add(n)
    return how, changes, olds


def update(old_template: dict, old_params: dict, new_template: dict, new_params: dict, stack_name: str, api, record, state=None, depth=1, made=None, leftovers=(), back=False):
    """Do what plan() says: delete what is replaced or gone (newest first), then create and update in dependency order, so that
    every resource gets the ids of those it uses. Servers and volumes that are gone from the template go at the very end, when
    nothing can fail any more. `leftovers`: what an earlier attempt made and did not finish."""
    state = dict(state or {})
    old_template, new_template = effective(old_template, old_params), effective(new_template, new_params)
    how, changes, olds = plan(old_template, old_params, new_template, new_params, stack_name, state, made, back)
    if failed := destroy(leftovers, api, record):
        return "; ".join(failed), state

    old_order = order(old_template)
    was = {n: old_template["resources"][n]["type"] for n in old_order} | {n: r["type"] for n, r in (made or {}).items()}
    old_order = [*old_order, *[n for n in state if n not in old_order]]
    last = _last(old_template, new_template, new_params, stack_name, how, state, was, made or {})
    for n in reversed(old_order):
        if n in state and how.get(n, "replace") == "replace" and n not in last:
            if failed := destroy([(n, was[n], state[n]["id"])], api, record):
                return failed[0], state
            del state[n]

    for n in order(new_template):
        res = new_template["resources"][n]
        rtype = res["type"]
        if n not in state:
            _, err = _create_one(api, n, res, new_params, state, stack_name, record, depth)
            if err:
                return err, state
        elif how[n] == "update":
            pid, props = state[n]["id"], {}

            def change(n=n, res=res, rtype=rtype, pid=pid, was=olds[n]):
                new_p = _properties(res, new_params, state, stack_name, n)
                record(n, rtype, "UPDATE_IN_PROGRESS", props={**was, **{k: UNKNOWN for k in changes[n] - ONE_STEP}})
                props.update(new_p)
                if rtype in NESTED:
                    return _nested_stack_u(api, pid, was, new_p, depth=depth + 1)
                old_p = {**new_p, **{k: was.get(k) for k in changes[n]}}   # only what changed differs for the handler
                return TYPES[rtype][2](api, pid, old_p, new_p)

            def done(new_pid, attrs, n=n, rtype=rtype, pid=pid, props=props):
                state[n] = {**state[n], **attrs, "id": new_pid or pid}
                record(n, rtype, "UPDATE_COMPLETE", pid=state[n]["id"], attrs=state[n], props=props)
            _, err = _attempt(api, n, rtype, record, "UPDATE", change, done)
            if err:
                return err, state
    for n in reversed(old_order):
        if n in last:
            if failed := destroy([(n, was[n], state[n]["id"])], api, record):
                return failed[0], state
            del state[n]
    return None, state


def _last(old_template, new_template, new_params, stack_name, how, state, was, made) -> set[str]:
    """What is deleted at the end of an update: servers and volumes that the template does not have any more, with what they use.
    Not when something new takes the same name, because that must be free first."""
    new = {(new_template["resources"][n]["type"], (p.get("name") if isinstance(p.get("name"), str) else None) or f"{stack_name}-{n}")
           for n, p in ((r["name"], r["properties"]) for r in preview(new_template, new_params)) if how.get(n) in ("create", "replace")}
    old = old_template["resources"]
    todo = [n for n in state if n not in how and n in old and was[n] in KEEPS
            and (was[n], made.get(n, {}).get("properties", {}).get("name") or f"{stack_name}-{n}") not in new]
    last = set()
    while todo:
        n = todo.pop()
        if n in last or n in how or n not in state:
            continue
        last.add(n)
        after = old.get(n, {}).get("depends_on") or []
        todo += [*_refs(old.get(n, {}).get("properties")), *([after] if isinstance(after, str) else after)]
    return last


# ---- what changed outside of the stack ------------------------------------------------------------------------

_SEEN = {   # where a resource is, and the properties that can be compared
    "OS::Neutron::Net": ("net", "/networks/", ("name", "mtu")),
    "OS::Neutron::Subnet": ("net", "/subnets/", ("name", "cidr", "gateway_ip", "enable_dhcp", "dns_nameservers")),
    "OS::Neutron::Router": ("net", "/routers/", ("name", "routes")),
    "OS::Neutron::FloatingIP": ("net", "/floating-ips/", ("name",)),
    "OS::Neutron::FloatingIPAssociation": ("net", "/floating-ips/", ("port_id",)),
    "OS::Neutron::SecurityGroup": ("net", "/security-groups/", ("name", "description")),
    "OS::Cinder::Volume": ("block", "/volumes/", ("name", "size")),
    "OS::Nova::Server": ("compute", "/servers/", ("name",)),
}


def _rules(rules) -> list[str]:
    """Rules as text that can be compared and read: "ingress IPv4 tcp 22-22 10.0.0.0/8"."""
    def text(r):
        low, high = r.get("port_range_min"), r.get("port_range_max")
        ports = "" if low is None and high is None else f"{low}-{high}"
        return " ".join(str(x) for x in (r.get("direction") or "ingress", r.get("ethertype") or "IPv4", r.get("protocol") or "any", ports,
                                         r.get("remote_ip_prefix"), r.get("remote_group_id")) if x)
    return sorted(text(r) for r in rules or [])


def look(api, rtype: str, pid: str, props: dict, attrs: dict | None = None) -> tuple[str, list[dict]]:
    """("IN_SYNC" | "MODIFIED" | "DELETED" | "UNKNOWN", differences) of a resource, compared with what the stack gave it."""
    def differ(k, expected, actual):
        return [] if expected == actual else [{"property": k, "expected": expected, "actual": actual}]

    def get(svc, path):
        r = api.call(svc, "GET", path, ok=(200, 404))
        return None if r is None or str(r.get("status", "")).lower() == "deleted" else r
    try:
        if rtype == "OS::Heat::RandomString":
            diff = []
        elif rtype == "OS::Cinder::VolumeAttachment":
            vol, server = pid.split("/")
            if (get("block", f"/volumes/{vol}") or {}).get("attached_to_server_id") != server:
                return "DELETED", []
            diff = []
        elif rtype in KINDS:
            kind = KINDS[rtype]
            r = get(kind.svc, kind.where(pid))
            if r is None:
                return "DELETED", []
            diff = [d for k, f in kind.props.items() if k in (attrs or {}) and f in r for d in differ(k, attrs[k], r[f])]
        elif rtype == "Cloudx::AutoScalingGroup":
            diff = [d for sid in filter(None, pid.split(",")) for d in differ(f"server {sid}", "exists", "exists" if get("compute", f"/servers/{sid}") else "deleted")]
        elif rtype == "OS::Neutron::RouterInterface":
            router, subnet = pid.split("/")
            r = get("net", f"/routers/{router}")
            if r is None or ("interfaces_info" in r and subnet not in {i.get("subnet_id") for i in r["interfaces_info"]}):
                return "DELETED", []
            diff = []
        else:
            svc, path, keys = _SEEN[rtype]
            r = get(svc, path + pid)
            if r is None or (rtype == "OS::Neutron::FloatingIPAssociation" and "port_id" in r and not r["port_id"]):
                return "DELETED", []
            diff = [d for k in keys if props.get(k) is not None and k in r for d in differ(k, props[k], r[k])]
            if rtype == "OS::Neutron::SecurityGroup" and "security_group_rules" in r and "rules" in props:
                diff += differ("rules", _rules(props["rules"]), _rules(r["security_group_rules"]))
            if rtype == "OS::Nova::Server" and r.get("flavor") and props.get("flavor") not in (r["flavor"], r.get("flavor_name"), r.get("flavor_id")):
                diff += differ("flavor", props.get("flavor"), r.get("flavor_name") or r["flavor"])
    except Exception as exc:  # best-effort: a service that does not answer says nothing about the resource
        return "UNKNOWN", [{"property": "", "expected": "", "actual": str(exc)[:200]}]
    return "MODIFIED" if diff else "IN_SYNC", diff
