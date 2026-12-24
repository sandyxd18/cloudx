"""Heat-like stack engine: HOT template parsing, dependency order, resource handlers.

No database here. `create`/`destroy` report progress through a `record(name, type, status, reason, pid, props, attrs)`
callback, and talk to the other services only through `Api.call`, so tests can fake both.
"""
from __future__ import annotations

import graphlib
import ipaddress
import json
import time
import uuid

import requests
import yaml
from fastapi import HTTPException
from shared import catalog
from shared.refs import path_ref

POLL = 3  # seconds between status polls (tests set 0)
SERVICES = {"net": "network", "compute": "compute", "block": "volume"}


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


def _check_refs(v, where: str) -> None:
    if isinstance(v, list):
        for x in v:
            _check_refs(x, where)
    elif isinstance(v, dict):
        for key in ("get_resource", "get_param"):
            if key in v and not isinstance(v[key], str):
                raise TemplateError(f"{where}: {key} needs a name")
        a = v.get("get_attr")
        if "get_attr" in v and not (isinstance(a, list) and len(a) > 1 and all(isinstance(x, (str, int)) for x in a)):
            raise TemplateError(f"{where}: get_attr needs [resource, attribute]")
        for x in v.values():
            _check_refs(x, where)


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
        _check_refs(_mapping(res.get("properties"), f"resource '{name}': properties"), f"resource '{name}'")
        after = res.get("depends_on") or []
        if not isinstance(after, (str, list)) or not all(isinstance(x, str) for x in after):
            raise TemplateError(f"resource '{name}': depends_on must be a name or a list of names")
    for section in ("parameters", "outputs"):
        for name, spec in _mapping(template.get(section), section).items():
            _check_refs(_mapping(spec, f"{section}: '{name}'"), f"{section}: '{name}'")
    return template


def merge_params(template: dict, given: dict | None) -> dict:
    given, out = given or {}, {}
    for name, spec in (template.get("parameters") or {}).items():
        spec = spec or {}
        if name in given:
            v = given[name]
        elif "default" in spec:
            v = spec["default"]
        else:
            raise TemplateError(f"parameter '{name}' is required")
        t = spec.get("type", "string")
        try:
            v = {"number": float, "boolean": lambda x: x if isinstance(x, bool) else str(x).lower() == "true"}.get(t, lambda x: x)(v)
        except (TypeError, ValueError) as exc:
            raise TemplateError(f"parameter '{name}' must be {t}") from exc
        if t == "number" and v == int(v):
            v = int(v)
        if spec.get("allowed_values") and v not in spec["allowed_values"]:
            raise TemplateError(f"parameter '{name}' must be one of {spec['allowed_values']}")
        out[name] = v
    unknown = set(given) - set(out)
    if unknown:
        raise TemplateError(f"unknown parameter(s): {sorted(unknown)}")
    return out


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


def resolve(v, params: dict, state: dict, preview: bool = False):
    if isinstance(v, dict):
        if "get_param" in v:
            name = v["get_param"]
            if name not in params:
                raise TemplateError(f"get_param: unknown parameter '{name}'")
            return params[name]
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
    for name, spec in (template.get("outputs") or {}).items():
        try:
            out[name] = resolve((spec or {}).get("value"), params, state)
        except (KeyError, ResourceFailure, TemplateError) as exc:
            out[name] = f"<error: {exc}>"
    return out


def preview(template: dict, params: dict) -> list[dict]:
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


def _wait(api, svc, path, want, bad=("ERROR", "error")):
    for _ in range(100):
        r = api.call(svc, "GET", path)
        if r.get("status") in want:
            return r
        if r.get("status") in bad:
            raise ResourceFailure(f"{path} went to {r.get('status')}: {r.get('error_message') or ''}".strip())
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
                    "volume_size"), "network": nets[0], "networks": nets[1:]}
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
        err, child_state = create(t, p, stack_name, api, child_rec, rollback=True, depth=depth)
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

    outs = outputs(t, p, child_state)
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

    try:
        err, updated_state = update(old_t, old_p_merged, new_t, new_p_merged, stack_name, api, child_rec, state=child_state, depth=depth, made=made, leftovers=leftovers)
    finally:
        api.parent_id = orig_parent

    if err:
        raise ResourceFailure(f"nested stack update failed: {err}")

    outs = outputs(new_t, new_p_merged, updated_state)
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
}


def _gb(props: dict) -> int:
    try:
        return int(props.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def _in_place(rtype: str, keys: set[str], old_p: dict, new_p: dict) -> bool:
    if rtype in NESTED:
        return True
    if rtype == "OS::Cinder::Volume" and "size" in keys and _gb(new_p) < _gb(old_p):
        return False
    return keys <= IN_PLACE.get(rtype, set())


def _spare_data(name: str, rtype: str, own: set[str], via: set[str]) -> None:
    """TemplateError when a replacement would delete data and the template did not ask for that. `own`: the properties that the
    template changed, `via`: the resources that it uses and that are replaced."""
    if rtype == "OS::Cinder::Volume":
        raise TemplateError(f"resource '{name}': a change of {', '.join(sorted(own) or sorted(via))} would replace the volume and delete its data. Only its size "
                            "can change, and only grow. To replace it, give the resource another name in the template")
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


def plan(old_template: dict, old_params: dict, new_template: dict, new_params: dict, stack_name: str, state: dict, made: dict | None = None):
    """What an update is going to do, before it does anything: ({resource: "keep" | "update" | "replace" | "create"},
    {resource: properties that change}, {resource: its properties until now}). TemplateError when it would throw away data unasked.

    `made`: {name: {"type", "properties"}} of what exists. The new template is compared with that, because after a failed
    update it is not what the old template says. In place: IN_PLACE, and a nested stack. Everything else is replaced. What uses
    a replaced resource changes with it.
    """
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


def update(old_template: dict, old_params: dict, new_template: dict, new_params: dict, stack_name: str, api, record, state=None, depth=1, made=None, leftovers=()):
    """Do what plan() says: delete what is gone or replaced (newest first), then create and update in dependency order, so that
    every resource gets the ids of those it uses. `leftovers`: what an earlier attempt made and did not finish."""
    state = dict(state or {})
    how, changes, olds = plan(old_template, old_params, new_template, new_params, stack_name, state, made)
    if failed := destroy(leftovers, api, record):
        return "; ".join(failed), state

    old_order = order(old_template)
    was = {n: old_template["resources"][n]["type"] for n in old_order} | {n: r["type"] for n, r in (made or {}).items()}
    for n in [*reversed([n for n in state if n not in old_order]), *reversed(old_order)]:
        if n in state and how.get(n, "replace") == "replace":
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
    return None, state
