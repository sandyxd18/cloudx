"""Commands that empty a compute node (`host drain`) and put it back in service (`host enable`).

They extend the `host` group that compute.py defines."""
import contextlib
import io
import time

import click
import requests

from cloudx_cli.commands.compute import host
from cloudx_cli.common import DEFAULT_URLS, _api, _output

POLL_SECONDS = 5
POLL_FAILURES = 3  # failed status reads in a row before a server's state counts as unknown
# what a call through _api raises when it fails: SystemExit after it printed the HTTP error or the refused connection,
# a requests error (a read timeout, for one) otherwise
API_ERRORS = (SystemExit, requests.RequestException)
SERVER_PAGE = 1000  # the API's largest `limit`


def _all_servers(compute: str, profile: str) -> list[dict]:
    """Every server the caller can see, page by page: `limit` applies to the whole cloud, so one page could miss
    servers on the node. GET /servers pages with `marker` (the id of the last server of the previous page); a page
    shorter than the limit is the last one. GET /volumes has no paging and is read in one call."""
    servers, marker = [], None
    while True:
        url = f"{compute}/servers?limit={SERVER_PAGE}" + (f"&marker={marker}" if marker else "")
        page = _api("get", url, profile).get("items", [])
        servers += page
        if len(page) < SERVER_PAGE:
            return servers
        marker = page[-1]["id"]


def _is_local(volume: dict, node: str) -> bool:
    """A volume whose data is on `node` itself (an RBD image is on no node)."""
    return volume.get("host") == node and volume.get("backend") != "ceph"


def _cannot_move(volume: dict) -> str | None:
    """Why the volume cannot be copied to another node while its server runs, or None. Snapshots are not in the volume
    list: the API refuses those, and the drain reports it."""
    if volume.get("backend") != "lvm":
        return f"is on {volume.get('backend')}"
    if volume.get("status") != "in-use":
        return f"is {volume.get('status')}"
    for flag, what in (("encrypted", "encrypted"), ("multiattach", "multi-attach")):
        if volume.get(flag):
            return f"is {what}"
    if (volume.get("replication_status") or "disabled") != "disabled":
        return "is replicated"
    return None


def _cold_movable(volume: dict) -> bool:
    """A volume of a stopped server that goes with it (migrate with move_volumes): LVM, not multi-attach or replicated.
    Snapshots are not in the volume list: block-store refuses those and the volume stays."""
    return (volume.get("backend") == "lvm" and not volume.get("multiattach")
            and (volume.get("replication_status") or "disabled") == "disabled")


def _detached_movable(volume: dict, node: str) -> bool:
    """A detached LVM volume of `node` that block-store can copy to another node (os-migrate_volume with `node`)."""
    return (_is_local(volume, node) and volume.get("backend") == "lvm" and not volume.get("attached_to_server_id")
            and volume.get("status") == "available" and not volume.get("multiattach")
            and (volume.get("replication_status") or "disabled") == "disabled")


def _label(volume: dict) -> str:
    return volume.get("name") or volume["id"]


def _listed(volumes: list[dict]) -> str:
    return ", ".join(f"{_label(v)} ({v.get('size_gb')} GB)" for v in volumes)


def _volumes_of(server: dict, node: str, volumes: list[dict]) -> list[dict]:
    """The server's volumes (root or attached) that are on `node`, the root one first."""
    mine = [v for v in volumes
            if (v.get("attached_to_server_id") == server["id"] or v.get("id") == server.get("root_volume_id")) and _is_local(v, node)]
    return sorted(mine, key=lambda v: v.get("id") != server.get("root_volume_id"))


def plan_drain(node: str, servers: list[dict], volumes: list[dict], target: str | None = None) -> list[dict]:
    """What a drain does with each server: {"server", "id", "action", "reason"}, where action is live-migrate, cold-migrate,
    move-volumes or skip. A server on `node` is held back (skip) when it is not ACTIVE or SHUTOFF, or when it is ACTIVE and
    one of its volumes is local to `node`. With a `target` those volumes are moved there first (the entry carries them in
    "volumes"), a stopped server takes its movable LVM volumes on `node` along (cold-migrate with "volumes"), a running
    server of another node that uses a volume of `node` gets a move-volumes entry, and so does each detached LVM volume of
    `node` that can move (named "volume <name>", after the servers)."""
    plan = []
    for s in servers:
        here, status = s.get("host") == node, s.get("status")
        local = _volumes_of(s, node, volumes)
        entry = {"server": s.get("name") or s["id"], "id": s["id"]}
        if not here and not (target and local and status == "ACTIVE"):
            continue
        if status == "SHUTOFF":
            cold = [v for v in local if _cold_movable(v)] if here and target else []
            if cold:   # migrate with move_volumes: the volumes are copied to the target while the server is stopped
                plan.append({**entry, "action": "cold-migrate", "volumes": cold,
                             "reason": f"stopped: moved cold with {_listed(cold)} to {target}"})
            else:
                plan.append({**entry, "action": "cold-migrate", "reason": "stopped: moved cold"})
            continue
        if status != "ACTIVE":
            plan.append({**entry, "action": "skip", "reason": f"status is {status}, only ACTIVE and SHUTOFF servers are moved"})
            continue
        action = "live-migrate" if here else "move-volumes"
        if not local:
            plan.append({**entry, "action": action, "reason": "running, no local volume on the node"})
            continue
        names = ", ".join(_label(v) for v in local)
        if not target:
            plan.append({**entry, "action": "skip", "reason": f"volume {names} is a local LV on {node}"})
            continue
        stuck = [f"volume {_label(v)} {why}" for v in local if (why := _cannot_move(v))]
        if stuck:
            plan.append({**entry, "action": "skip", "reason": f"{'; '.join(stuck)}: it cannot be moved while the server runs"})
            continue
        plan.append({**entry, "action": action, "volumes": local,
                     "reason": f"moves {_listed(local)} to {target}" + (" first" if here else "")})
    if target:   # after the servers, so that they come first when the target's space runs short
        plan += [{"server": f"volume {_label(v)}", "id": v["id"], "action": "move-volumes", "volumes": [v], "detached": True,
                  "reason": f"detached: moves {_listed([v])} to {target}"} for v in volumes if _detached_movable(v, node)]
    return plan


def _snapshots(profile: str) -> list[dict]:
    return _api("get", f"{DEFAULT_URLS['volume']}/snapshots", profile).get("items", [])


def left_behind(node: str, plan: list[dict], volumes: list[dict], snapshots: list[dict] | None = None) -> list[dict]:
    """The volumes of `node` that the plan does not move: {"volume", "size_gb", "reason"}. Among them the old volumes of those
    that moved, kept there for their snapshots: whoever empties the node loses these snapshots."""
    names: dict[tuple, list[dict]] = {}
    for snap in snapshots or []:
        if snap.get("host") == node:
            names.setdefault((snap.get("kept_volume") or "", snap["volume_id"]), []).append(snap)
    kept = [{"volume": name or f"the old volume of {vid}", "size_gb": max(x.get("size_gb") or 0 for x in group),
             "reason": f"kept for {len(group)} snapshot(s): {', '.join(x['name'] for x in group)}"} for (name, vid), group in names.items()]
    moving = {v["id"] for entry in plan for v in entry.get("volumes", [])}
    return [{"volume": _label(v), "size_gb": v.get("size_gb"),
             "reason": "attached to a server that is not moved" if v.get("attached_to_server_id") else "not attached to a server"}
            for v in volumes if _is_local(v, node) and v["id"] not in moving] + kept


def _short(host: str) -> str:
    return host.split(".")[0]


def _free_space(profile: str) -> dict[str, float | None]:
    """Free GB of each LVM storage node, from block-store's pools (None for a node that did not answer)."""
    pools = _api("get", f"{DEFAULT_URLS['volume']}/scheduler-stats/get_pools", profile).get("pools", [])
    return {p["capabilities"]["host"]: p["capabilities"].get("free_capacity_gb") for p in pools}


def pick_target(node: str, free: dict[str, float | None], services: list[dict]) -> str | None:
    """The node that takes the volumes and servers when no --target is given: an enabled compute node (not forced down)
    that is also an LVM storage node, other than `node`, with the most free space. A node whose free space is unknown
    is not picked."""
    usable = {_short(s["host"]) for s in services if s.get("status") == "enabled" and not s.get("forced_down")}
    fits = [(gb, host) for host, gb in free.items()
            if gb is not None and _short(host) != _short(node) and _short(host) in usable]
    return max(fits)[1] if fits else None


def fit_to_space(plan: list[dict], free_gb: float, target: str) -> list[dict]:
    """Hold back, in plan order, the servers whose volumes no longer fit in the target's free space."""
    left, checked = free_gb, []
    for entry in plan:
        volumes = entry.get("volumes")
        if volumes:
            need = sum(v.get("size_gb") or 0 for v in volumes)
            if need > left:
                entry = {"server": entry["server"], "id": entry["id"], "action": "skip",
                         "reason": f"does not fit: {_listed(volumes)} take {need:g} GB, {left:g} GB left of the "
                                   f"{free_gb:g} GB free on {target}"}
            else:
                left -= need
        checked.append(entry)
    return checked


def _report_left(ctx, node: str, left: list[dict]) -> None:
    for v in left:
        _say(ctx, f"stays on {node}: volume {v['volume']} ({v['size_gb']} GB): {v['reason']}")


def _say(ctx, message: str) -> None:
    # keep stdout parseable when the output is json
    click.echo(message, err=ctx.obj["fmt"] == "json")


def _wait_for_move(ctx, node: str, entry: dict, timeout: int) -> tuple[str, str]:
    """Poll the server until the migration is over. Returns (result, reason), result being "migrated", "failed" or
    "unknown": POLL_FAILURES reads in a row failed, so the migration may still be running."""
    want = "SHUTOFF" if entry["action"] == "cold-migrate" else "ACTIVE"
    url = f"{DEFAULT_URLS['compute']}/servers/{entry['id']}"
    started, waited, failures = time.monotonic(), 0, 0
    while True:
        time.sleep(POLL_SECONDS)
        waited += POLL_SECONDS
        try:
            current = _api("get", url, ctx.obj["profile"])
        except API_ERRORS as exc:
            failures += 1
            if failures >= POLL_FAILURES:
                why = "see the message above" if isinstance(exc, SystemExit) else str(exc)
                return "unknown", f"could not read the server status {failures} times in a row ({why})"
            continue
        failures = 0
        status, where = current.get("status"), current.get("host")
        if status == "ERROR":
            return "failed", f"status is ERROR (host {where})"
        if status == want:
            if where and where != node:
                return "migrated", f"moved to {where}"
            return "failed", f"came back {status} on {node}: the migration was cancelled or rolled back"
        if max(waited, time.monotonic() - started) >= timeout:
            return "failed", f"timed out after {timeout}s, status {status}"


def _wait_for_volume(ctx, target: str, volume: dict, timeout: int) -> tuple[str, str]:
    """Poll the volume until its online migration is over: ("moved"|"failed"|"unknown", why). "unknown" means the copy may
    still be running."""
    url = f"{DEFAULT_URLS['volume']}/volumes/{volume['id']}"
    started, waited, failures = time.monotonic(), 0, 0
    while True:
        time.sleep(POLL_SECONDS)
        waited += POLL_SECONDS
        try:
            current = _api("get", url, ctx.obj["profile"])
        except API_ERRORS as exc:
            failures += 1
            if failures >= POLL_FAILURES:
                why = "see the message above" if isinstance(exc, SystemExit) else str(exc)
                return "unknown", f"could not read volume {_label(volume)} {failures} times in a row ({why})"
            continue
        failures = 0
        status, where, error = current.get("status"), current.get("host"), current.get("error_message")
        if status == "migrating":
            if max(waited, time.monotonic() - started) >= timeout:
                return "unknown", f"volume {_label(volume)} is still migrating after {timeout}s"
            continue
        if status in ("in-use", "available") and where == target:   # available: a detached volume, copied cold
            if error:
                _say(ctx, f"warning: volume {_label(volume)}: {error}")
            return "moved", ""
        return "failed", f"volume {_label(volume)} did not move: {error or f'it is {status} on {where}'}"


def _move_volumes(ctx, target: str, entry: dict, timeout: int) -> tuple[str, str]:
    """Move the entry's volumes to `target`, one at a time: ("moved"|"failed"|"unknown", why). The first one that does not
    move ends it; those already moved stay on the target, which is a working state."""
    for volume in entry.get("volumes", []):
        body = {"os-migrate_volume": {"host": "block_store@lvm#lvm", "backend": "lvm", "node": target}}
        try:
            _api("post", f"{DEFAULT_URLS['volume']}/volumes/{volume['id']}/action", ctx.obj["profile"], json=body)
        except SystemExit:
            return "failed", f"the API refused to move volume {_label(volume)} (see the message above)"
        except requests.RequestException as exc:
            return "unknown", f"no answer to the request to move volume {_label(volume)} ({exc})"
        click.echo(f"{entry['server']}: moving volume {_label(volume)} ({volume.get('size_gb')} GB) to {target}", err=True)
        result, why = _wait_for_volume(ctx, target, volume, timeout)
        if result != "moved":
            return result, why
    return "moved", ""


def _stayed(ctx, target: str, volumes: list[dict], refused: dict[str, str] | None = None) -> str:
    """After a cold migration with move_volumes: the volumes that are not on `target`, with block-store's reason (its
    refusal before the migration, from `refused`, or the failed copy's error_message)."""
    notes = []
    for volume in volumes:
        try:
            current = _api("get", f"{DEFAULT_URLS['volume']}/volumes/{volume['id']}", ctx.obj["profile"])
        except API_ERRORS:
            notes.append(f"volume {_label(volume)}: could not be read")
            continue
        if current.get("host") != target:
            why = (refused or {}).get(volume["id"]) or current.get("error_message")
            notes.append(f"volume {_label(volume)} stayed on {current.get('host')}" + (f" ({why})" if why else ""))
    return "".join(f"; {n}" for n in notes)


def _maintenance(ctx, node: str, on: bool) -> bool:
    """Tell ha-api whether an empty node may be silent. True as well when ha-api does not know the node."""
    said = io.StringIO()
    try:
        with contextlib.redirect_stderr(said):
            _api("patch", f"{DEFAULT_URLS['ha']}/hosts/{node}", ctx.obj["profile"], json={"maintenance": on})
    except API_ERRORS:
        return "HTTP 404" in said.getvalue()
    return True


@host.command("enable")
@click.argument("node")
@click.pass_context
def host_enable(ctx, node):
    """Let the scheduler place servers on NODE again (after `host drain`), and end its maintenance in ha-api."""
    _api("put", f"{DEFAULT_URLS['compute']}/os-services/{node}", ctx.obj["profile"], json={"disabled": False})
    if not _maintenance(ctx, node, False):
        click.echo(f"ha-api did not answer. If {node} is in maintenance there it is not recovered when it dies: "
                   f"`cloudx ha host set {node} --no-maintenance`", err=True)
    click.echo(f"✓ Host {node} is enabled")


def _check_segments(ctx, plan: list[dict], servers: list[dict], target: str) -> list[dict]:
    """Hold back a server whose volumes would be copied to a target it cannot be live-migrated to: on a routed network the
    target must reach the segments of the server's ports. Asked before anything is copied."""
    ports = {s["id"]: [p for p in [s.get("port_id"), *(s.get("extra_port_ids") or "").split(",")] if p] for s in servers}
    checked = []
    for entry in plan:
        mine = ports.get(entry["id"])
        if entry["action"] == "live-migrate" and entry.get("volumes") and mine:
            why = None
            try:
                hosts = _api("get", f"{DEFAULT_URLS['network']}/internal/segment-hosts", ctx.obj["profile"],
                             params=[("port", p) for p in mine]).get("hosts")
                if hosts is not None and target.split(".")[0] not in {h.split(".")[0] for h in hosts}:
                    why = f"{target} does not reach the network segments of the server"
            except API_ERRORS:
                why = "could not ask which nodes reach the network segments of the server"
            if why:
                entry = {"server": entry["server"], "id": entry["id"], "action": "skip", "reason": why}
        checked.append(entry)
    return checked


@host.command("drain")
@click.argument("node")
@click.option("--dry-run", is_flag=True, help="Only print the plan: nothing is disabled or migrated")
@click.option("--timeout", type=int, default=2400, show_default=True,
              help="Seconds to wait for each migration before it counts as failed")
@click.option("--move-volumes", is_flag=True, help="Copy the local LVM volumes of running servers to another node while they run (admin)")
@click.option("--target", help="With --move-volumes: the node that receives the volumes and the live-migrated servers "
                               "(default: the enabled LVM node with the most free space)")
@click.option("--volume-timeout", type=int, default=21600, show_default=True,
              help="Seconds to wait for each volume copy before its state counts as unknown")
@click.pass_context
def host_drain(ctx, node, dry_run, timeout, move_volumes, target, volume_timeout):
    """Disable NODE and move its servers away, one at a time.

    Running servers are live-migrated and stopped ones cold-migrated. A server that cannot move (not ACTIVE or
    SHUTOFF, or a local LV on NODE) is skipped. The command exits non-zero when anything was skipped or failed.
    The node stays disabled either way; `cloudx host enable NODE` puts it back in service. An empty node is in maintenance
    in ha-api until then: it can be turned off without being reported as down. Running it again only
    handles the servers still on NODE.

    With --move-volumes, the local LVM volumes of running servers are first copied to a target node (both a compute and
    an LVM storage node), then those servers are live-migrated there; volumes of NODE used by running servers elsewhere
    are copied too, and so are the detached LVM volumes of NODE (after the servers). A stopped server of NODE is
    cold-migrated to the target with its LVM volumes on NODE (copied while it is stopped). The target is --target, or else
    the enabled LVM node with the most free space. Only the volumes that fit in the target's free space are moved; the
    servers of the others are skipped. What is still on NODE at the end is listed."""
    if target and not move_volumes:
        raise click.UsageError("--target goes with --move-volumes")
    if target == node:
        raise click.UsageError("--target must be another node")
    compute, profile = DEFAULT_URLS["compute"], ctx.obj["profile"]
    enable_hint = f"{node} stays disabled. Run `cloudx host enable {node}` to put it back in service."
    free_gb = None
    if move_volumes:   # before the node is disabled: without a target nothing changes
        try:
            free = _free_space(profile)
        except API_ERRORS:
            free = None
        if not target:
            try:
                services = _api("get", f"{compute}/os-services", profile).get("services", []) if free is not None else []
            except API_ERRORS:
                services = []
            target = pick_target(node, free or {}, services)
            if not target:
                _say(ctx, ("could not read the free space of the storage nodes" if free is None else
                           f"no enabled compute node other than {node} is an LVM storage node with known free space") +
                     "; nothing was changed. Name the node that takes the volumes with --target.")
                ctx.exit(1)
            _say(ctx, f"target: {target} ({free[target]:g} GB free), the enabled LVM node with the most free space")
        elif free is not None and target not in free:
            _say(ctx, f"{target} is not an LVM storage node; nothing was changed.")
            ctx.exit(1)
        free_gb = (free or {}).get(target)
        if free_gb is None:
            _say(ctx, f"could not read the free space of {target}: the volumes are moved without checking that they fit")
    if not dry_run:
        _api("put", f"{compute}/os-services/{node}", profile, json={"disabled": True, "disabled_reason": "drain"})
    try:
        servers = _all_servers(compute, profile)
        volumes = _api("get", f"{DEFAULT_URLS['volume']}/volumes", profile).get("items", [])
        snapshots = _snapshots(profile) if target else []
    except API_ERRORS as exc:
        detail = f" ({exc})" if isinstance(exc, requests.RequestException) else ""
        _say(ctx, f"could not list the servers and volumes{detail}; nothing was migrated." +
             ("" if dry_run else f" {enable_hint}"))
        ctx.exit(1)
    plan = plan_drain(node, servers, volumes, target)
    if target:
        plan = _check_segments(ctx, plan, servers, target)
    if target and free_gb is not None:
        plan = fit_to_space(plan, free_gb, target)
    left = left_behind(node, plan, volumes, snapshots) if target else []

    if not plan:
        _report_left(ctx, node, left)
        if not dry_run and not left:
            _maintenance(ctx, node, True)
        _say(ctx, f"no servers on {node}" + ("" if dry_run else f". {enable_hint}"))
        ctx.exit(1 if left else 0)

    if dry_run:
        _output(plan, ctx.obj["fmt"], ["server", "action", "reason"])
        skipped = sum(p["action"] == "skip" for p in plan)
        _report_left(ctx, node, left)
        held = ([f"{skipped} server(s) would be skipped"] if skipped else []) + ([f"{len(left)} volume(s) would stay"] if left else [])
        _say(ctx, f"dry run: nothing was changed. " +
             (f"{' and '.join(held)}, so a real drain would exit non-zero." if held else "Every server can move."))
        ctx.exit(1 if held else 0)

    rows, stopped = [], None
    for entry in plan:
        if stopped:
            rows.append({"server": entry["server"], "result": "not started", "reason": "the drain stopped earlier"})
            continue
        if entry["action"] == "skip":
            rows.append({"server": entry["server"], "result": "skipped", "reason": entry["reason"]})
            continue
        cold = entry["action"] == "cold-migrate"
        if entry.get("volumes") and not cold:
            result, reason = _move_volumes(ctx, target, entry, volume_timeout)
            if result != "moved":
                rows.append({"server": entry["server"], "result": result, "reason": reason})
                if result == "unknown":
                    stopped = entry["server"]
                continue
        if entry["action"] == "move-volumes":
            rows.append({"server": entry["server"], "result": "volumes moved", "reason": f"now on {target}"})
            continue
        path = "live-migrate" if entry["action"] == "live-migrate" else "migrate"
        body = {"json": {"host": target}} if target and path == "live-migrate" else {}
        if cold and entry.get("volumes"):
            body = {"json": {"host": target, "move_volumes": True}}
        try:
            answer = _api("post", f"{compute}/servers/{entry['id']}/{path}", profile, **body) or {}
        except SystemExit:  # _api printed the refusal; go on with the next server
            rows.append({"server": entry["server"], "result": "failed", "reason": "the API refused the request (see the message above)"})
            continue
        except requests.RequestException as exc:  # no answer: the migration may have started
            rows.append({"server": entry["server"], "result": "unknown", "reason": f"no answer to the request ({exc})"})
            stopped = entry["server"]
            continue
        click.echo(f"{entry['server']}: {entry['action']} started", err=True)
        # the build on the target waits for the copies of a stopped server's volumes
        result, reason = _wait_for_move(ctx, node, entry, max(timeout, volume_timeout) if cold and entry.get("volumes") else timeout)
        if result == "migrated" and cold and entry.get("volumes"):
            refused = {s["id"]: s.get("reason") for s in answer.get("staying_volumes") or [] if isinstance(s, dict)}
            reason += _stayed(ctx, target, entry["volumes"], refused)
        rows.append({"server": entry["server"], "result": result, "reason": reason})
        if result == "unknown":  # it may still be migrating: starting the next one would run two at once
            stopped = entry["server"]

    _output(rows, ctx.obj["fmt"], ["server", "result", "reason"])
    if stopped:
        _say(ctx, f"drain stopped: the state of {stopped} is unknown and its migration may still be running, so no "
                  f"further migration was started. Check it with `cloudx server show {stopped}`, then run the drain "
                  f"again. {enable_hint}")
        ctx.exit(1)
    bad = [r for r in rows if r["result"] not in ("migrated", "volumes moved")]
    if bad:
        _say(ctx, f"{len(bad)} of {len(rows)} server(s) were skipped or failed and still depend on {node}. {enable_hint}")
    if target:   # read again: what is on the node now, not what the plan expected
        try:
            left = left_behind(node, [], _api("get", f"{DEFAULT_URLS['volume']}/volumes", profile).get("items", []),
                               _snapshots(profile))
        except API_ERRORS:
            _say(ctx, f"could not check which volumes are still on {node}. {enable_hint}")
            ctx.exit(1)
        _report_left(ctx, node, left)
    if bad:
        ctx.exit(1)
    if target and left:
        _say(ctx, f"The servers moved, but {len(left)} volume(s) are still on {node}. {enable_hint}")
        ctx.exit(1)
    detached = sum(1 for entry in plan if entry.get("detached"))
    _maintenance(ctx, node, True)
    _say(ctx, f"All {len(rows) - detached} server(s)" + (f" and {detached} detached volume(s)" if detached else "") +
         f" moved off {node}. {enable_hint}")
    ctx.exit(0)
