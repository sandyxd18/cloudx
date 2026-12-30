"""
cloudx central policy engine
============================
One rule per action (`DEFAULT_RULES`), optionally overridden by a YAML file (`CLOUDX_POLICY_FILE`,
default /etc/cloudx/policy.yaml). Rules are written in the language of shared.policy_rules.

The file is read on first use and re-read when it changes (mtime, ctime, size or inode) (checked at most every 2 seconds), so
an edit needs no restart. A bad file or a bad rule never stops a service: the affected rule keeps its
default (or, for a file that cannot be read at all, the last good rules), and one ERROR line per
(re)load of a changed file goes to the `cloudx-policy` logger.

All rules are validated when the file is loaded (references exist, no cycles, bounded nesting), so
evaluating a request never has to cope with a broken rule.
"""

from __future__ import annotations

import functools
import logging
import os
import stat
import threading
import time
from types import MappingProxyType
from typing import Callable, Mapping, NamedTuple

import yaml
from fastapi import Depends, HTTPException

from .policy_rules import Expr, RuleError, evaluate, parse, references

_log = logging.getLogger("cloudx-policy")

_ADMIN_OR_DOMAIN_ADMIN = "role:admin or domain_admin:True"
_ADMIN = "role:admin"
_ANYONE = "@"

_NEW_ADMIN_ACTIONS = (
    # compute
    "compute:flavor:create",
    "compute:flavor:delete",
    "compute:flavor-extra-spec:set",
    "compute:flavor-extra-spec:delete",
    "compute:aggregate:create",
    "compute:aggregate:update",
    "compute:aggregate:delete",
    "compute:aggregate:action",
    "compute:quota:set",
    "compute:service:update",
    "compute:server:migrate",
    "compute:server:live_migrate",
    "compute:server:evacuate",
    # block-store
    "block-store:volume-type:create",
    "block-store:volume-type:update",
    "block-store:volume-type:delete",
    "block-store:quota:set",
    "block-store:quota:clear",
    "block-store:group-type:create",
    "block-store:group-type:update",
    "block-store:group-type:delete",
    "block-store:volume:force-detach",
    "block-store:volume:force-delete",
    "block-store:volume:reset-status",
    # placement
    "placement:resource-provider:create",
    "placement:resource-provider:delete",
    "placement:inventory:set",
    "placement:allocation:create",
    "placement:allocation:delete",
    "placement:resource-provider:list",
    "placement:resource-provider:show",
    "placement:resource-provider:heartbeat",
    "placement:compute-node:list",
    "placement:inventory:list",
    "placement:trait:list",
    "placement:trait:set",
    "placement:aggregate:list",
    "placement:aggregate:set",
    "placement:resource-class:list",
    "placement:resource-class:set",
    "placement:resource-class:delete",
    "placement:allocation:list",
    "placement:allocation-candidate:list",
    "placement:scheduler:select",
    "placement:reshaper:reshape",
    # billing
    "billing:rating-sheet:create",
    "billing:rating-sheet:update",
    "billing:rate:delete",
    "billing:settings:update",
    "billing:usage-record:create",
    "billing:invoice:create",
    "billing:invoice:issue",
    "billing:invoice:pay",
    "billing:invoice:void",
    # networking
    "networking:qos-policy:delete",
    "networking:subnet-pool:delete",
    # object-store
    "object-store:bucket-type:create",
    "object-store:bucket-type:update",
    "object-store:bucket-type:delete",
    # telemetry
    "telemetry:metric:create",
    "telemetry:alarm:evaluate",
    # ha
    "ha:host:list",
    "ha:host:reset",
    "ha:host:update",
    "ha:segment:list",
    "ha:segment:show",
    "ha:segment:create",
    "ha:segment:update",
    "ha:segment:delete",
    "ha:notification:list",
    "ha:notification:create",
    "ha:recovery:retry",
    # load-balancer: which node has the address
    "load-balancer:load-balancer:failover",
    # file-store: which node has the shares
    "file-store:share-network:move",
    "file-store:node:list",
    "file-store:node:update",
    # dns: whose a name is, and which names no project can take
    "dns:zone:trust",
    "dns:blacklist:list",
    "dns:blacklist:create",
    "dns:blacklist:delete",
    # key-manager: delete something that still has consumers
    "key-manager:secret:force-delete",
    "key-manager:container:force-delete",
)

# What every authenticated user of a project may do today (ownership is checked by the route itself; the reader role is
# refused earlier, by shared.auth_middleware). Listed so an operator or a project can narrow them.
_PROJECT_USER_ACTIONS = (
    # compute
    "compute:server:create",
    "compute:server:delete",
    "compute:server:start",
    "compute:server:stop",
    "compute:server:reboot",
    "compute:server:resize",
    "compute:server:rebuild",
    "compute:server:rescue",
    "compute:server:trigger-crash-dump",
    "compute:server:shelve",
    "compute:server:snapshot",
    "compute:server:lock",
    "compute:server:set-password",
    "compute:server:add-port",
    "compute:server:remove-port",
    "compute:keypair:create",
    "compute:keypair:delete",
    "compute:server-group:create",
    "compute:server-group:delete",
    # placement: the usage of the own project (the route refuses another project to a non-admin)
    "placement:usage:list",
    # block-store
    "block-store:volume:create",
    "block-store:volume:delete",
    "block-store:volume:extend",
    "block-store:volume:attach",
    "block-store:volume:detach",
    "block-store:backup:create",
    "block-store:backup:delete",
    "block-store:backup:restore",
    "block-store:snapshot:create",
    "block-store:snapshot:delete",
    "block-store:volume:upload-image",
    "block-store:group:create",
    "block-store:group:update",
    "block-store:group:delete",
    "block-store:group-snapshot:create",
    "block-store:group-snapshot:delete",
    "block-store:schedule:create",
    "block-store:schedule:delete",
    "block-store:volume:replicate",
    "block-store:volume:failover",
    # image
    "image:image:create",
    "image:image:delete",
    "image:image:update",
    "image:image:deactivate",
    "image:image:reactivate",
    "image:image:convert",
    "image:member:create",
    "image:member:delete",
    # networking
    "networking:network:create",
    "networking:network:update",
    "networking:network:delete",
    "networking:subnet:create",
    "networking:subnet:delete",
    "networking:port:create",
    "networking:port:update",
    "networking:port:delete",
    "networking:router:create",
    "networking:router:update",
    "networking:router:delete",
    "networking:router:add-interface",
    "networking:router:remove-interface",
    "networking:router:set-gateway",
    "networking:floating-ip:create",
    "networking:floating-ip:delete",
    "networking:floating-ip:associate",
    "networking:security-group:create",
    "networking:security-group:delete",
    "networking:security-group-rule:create",
    "networking:security-group-rule:delete",
    # key-manager
    "key-manager:secret:create",
    "key-manager:secret:list",
    "key-manager:secret:show",
    "key-manager:secret:payload",
    "key-manager:secret:update",
    "key-manager:secret:delete",
    "key-manager:secret:metadata",
    "key-manager:container:create",
    "key-manager:container:list",
    "key-manager:container:show",
    "key-manager:container:delete",
    "key-manager:order:create",
    "key-manager:order:list",
    "key-manager:order:show",
    "key-manager:order:delete",
    "key-manager:acl:show",
    "key-manager:acl:set",
    "key-manager:acl:delete",
    "key-manager:consumer:create",
    "key-manager:consumer:list",
    "key-manager:consumer:delete",
    # object-store
    "object-store:bucket:create",
    "object-store:bucket:list",
    "object-store:bucket:show",
    "object-store:bucket:update",
    "object-store:bucket:delete",
    "object-store:object:list",
    "object-store:object:get",
    "object-store:object:put",
    "object-store:object:update",
    "object-store:object:delete",
    "object-store:acl:show",
    "object-store:acl:set",
    "object-store:signed-url:create",
    "object-store:signed-url:revoke",
    "object-store:version:list",
    "object-store:version:get",
    "object-store:version:restore",
    "object-store:version:delete",
    # load-balancer
    "load-balancer:load-balancer:create",
    "load-balancer:load-balancer:list",
    "load-balancer:load-balancer:show",
    "load-balancer:load-balancer:update",
    "load-balancer:load-balancer:delete",
    "load-balancer:load-balancer:stats",
    "load-balancer:listener:create",
    "load-balancer:listener:list",
    "load-balancer:listener:show",
    "load-balancer:listener:update",
    "load-balancer:listener:delete",
    "load-balancer:pool:create",
    "load-balancer:pool:list",
    "load-balancer:pool:show",
    "load-balancer:pool:update",
    "load-balancer:pool:delete",
    "load-balancer:pool:sync",
    "load-balancer:member:create",
    "load-balancer:member:list",
    "load-balancer:member:show",
    "load-balancer:member:update",
    "load-balancer:member:delete",
    "load-balancer:health-monitor:create",
    "load-balancer:health-monitor:show",
    "load-balancer:health-monitor:update",
    "load-balancer:health-monitor:delete",
    "load-balancer:l7policy:create",
    "load-balancer:l7policy:list",
    "load-balancer:l7policy:show",
    "load-balancer:l7policy:update",
    "load-balancer:l7policy:delete",
    "load-balancer:l7rule:create",
    "load-balancer:l7rule:list",
    "load-balancer:l7rule:show",
    "load-balancer:l7rule:update",
    "load-balancer:l7rule:delete",
    "load-balancer:certificate:create",
    "load-balancer:certificate:list",
    "load-balancer:certificate:show",
    "load-balancer:certificate:update",
    "load-balancer:certificate:delete",
    # dns
    "dns:zone:create",
    "dns:zone:list",
    "dns:zone:show",
    "dns:zone:update",
    "dns:zone:delete",
    "dns:zone:verify",
    "dns:zone:import",
    "dns:zone:export",
    "dns:zone:refresh",
    "dns:dnssec:create",
    "dns:dnssec:delete",
    "dns:recordset:create",
    "dns:recordset:list",
    "dns:recordset:update",
    "dns:recordset:delete",
    "dns:secondary:create",
    "dns:secondary:list",
    "dns:secondary:delete",
    "dns:transfer:create",
    "dns:transfer:list",
    "dns:transfer:delete",
    "dns:transfer:accept",
    # file-store
    "file-store:share-network:create",
    "file-store:share-network:list",
    "file-store:share-network:show",
    "file-store:share-network:update",
    "file-store:share-network:delete",
    "file-store:share-network:reset-password",
    "file-store:share-type:list",
    "file-store:share:create",
    "file-store:share:list",
    "file-store:share:show",
    "file-store:share:update",
    "file-store:share:extend",
    "file-store:share:shrink",
    "file-store:share:revert",
    "file-store:share:delete",
    "file-store:snapshot:create",
    "file-store:snapshot:list",
    "file-store:snapshot:show",
    "file-store:snapshot:update",
    "file-store:snapshot:delete",
    "file-store:access:create",
    "file-store:access:list",
    "file-store:access:delete",
    # container
    "container:container:create",
    "container:container:list",
    "container:container:show",
    "container:container:update",
    "container:container:start",
    "container:container:stop",
    "container:container:restart",
    "container:container:logs",
    "container:container:exec",
    "container:container:delete",
    "container:registry:create",
    "container:registry:list",
    "container:registry:show",
    "container:registry:update",
    "container:registry:delete",
    # reservation
    "reservation:lease:create",
    "reservation:lease:list",
    "reservation:lease:show",
    "reservation:lease:update",
    "reservation:lease:delete",
    "reservation:capacity:show",
    # orchestration
    "scaling-group:group:create",
    "scaling-group:group:list",
    "scaling-group:group:show",
    "scaling-group:group:update",
    "scaling-group:group:scale",
    "scaling-group:group:refresh",
    "scaling-group:group:delete",
    "scaling-group:template:list",
    "scaling-group:server:list",
    "scaling-group:server:protect",
    "scaling-group:server:attach",
    "scaling-group:server:detach",
    "scaling-group:schedule:list",
    "scaling-group:schedule:create",
    "scaling-group:schedule:delete",
    "scaling-group:webhook:list",
    "scaling-group:webhook:create",
    "scaling-group:webhook:delete",
    "scaling-group:history:list",
    # k8s-engine
    "k8s:template:create",
    "k8s:template:list",
    "k8s:template:show",
    "k8s:template:delete",
    "k8s:cluster:create",
    "k8s:cluster:list",
    "k8s:cluster:show",
    "k8s:cluster:update",
    "k8s:cluster:upgrade",
    "k8s:cluster:delete",
    "k8s:cluster:kubeconfig",
    # database
    "database:instance:create",
    "database:instance:list",
    "database:instance:show",
    "database:instance:update",
    "database:instance:start",
    "database:instance:stop",
    "database:instance:restart",
    "database:instance:reset_password",
    "database:instance:delete",
    "database:setting:show",
    "database:setting:update",
    "database:database:create",
    "database:database:list",
    "database:database:delete",
    "database:user:create",
    "database:user:list",
    "database:user:update",
    "database:user:delete",
    "database:backup:create",
    "database:backup:list",
    "database:backup:show",
    "database:backup:schedule",
    "database:backup:restore",
    "database:backup:delete",
    "database:pitr:enable",
    "database:pitr:disable",
    "database:pitr:show",
    "database:pitr:restore",
    "database:replica:create",
    "database:replica:list",
    "database:replica:promote",
    "database:replica:rebuild",
    # messaging
    "messaging:queue:create",
    "messaging:queue:list",
    "messaging:queue:show",
    "messaging:queue:update",
    "messaging:queue:delete",
    "messaging:message:post",
    "messaging:message:list",
    "messaging:message:show",
    "messaging:message:delete",
    "messaging:message:pop",
    "messaging:message:purge",
    "messaging:claim:create",
    "messaging:claim:show",
    "messaging:claim:renew",
    "messaging:claim:release",
    "messaging:topic:create",
    "messaging:topic:list",
    "messaging:topic:show",
    "messaging:topic:update",
    "messaging:topic:delete",
    "messaging:topic:publish",
    "messaging:subscription:create",
    "messaging:subscription:list",
    "messaging:subscription:show",
    "messaging:subscription:update",
    "messaging:subscription:delete",
    "messaging:delivery:list",
    # event
    "ha:protected:list",
    "ha:protected:create",
    "ha:protected:delete",
    "ha:recovery:list",
    "event:log:list",
    "event:log:show",
    "event:log:emit",
    "event:subscription:create",
    "event:subscription:list",
    "event:subscription:show",
    "event:subscription:update",
    "event:subscription:delete",
    "event:delivery:list",
    "event:delivery:retry",
    # billing
    "billing:cost:show",
    "billing:budget:create",
    "billing:budget:list",
    "billing:budget:show",
    "billing:budget:update",
    "billing:budget:delete",
    # telemetry
    "telemetry:metric:list",
    "telemetry:alarm:create",
    "telemetry:alarm:list",
    "telemetry:alarm:show",
    "telemetry:alarm:update",
    "telemetry:alarm:delete",
)

# Read-only: no caller can add or change an action at runtime.
DEFAULT_RULES: Mapping[str, str] = MappingProxyType({
    **{
        action: _ADMIN_OR_DOMAIN_ADMIN
        for action in (
            "identity:user:create",
            "identity:user:list",
            "identity:user:delete",
            "identity:domain:list",
            "identity:domain:show",
            "identity:domain:quota-show",
            "identity:project:create",
            "identity:project:update",
            "identity:project:delete",
            "identity:role-assignment:create",
            "identity:role-assignment:delete",
            "identity:project-policy:set",
            "identity:project-policy:delete",
            "identity:idp:list",
            "identity:idp:mapping-create",
            "identity:idp:mapping-delete",
        )
    },
    **{
        action: _ADMIN
        for action in (
            "identity:domain:create",
            "identity:domain:update",
            "identity:idp:create",
            "identity:idp:update",
            "identity:idp:delete",
            "identity:domain:delete",
            "identity:domain:quota-set",
            "identity:domain:quota-clear",
            "identity:service:create",
            "identity:service:delete",
            "identity:endpoint:create",
            "identity:endpoint:delete",
            "identity:project:quota-set",
            "identity:audit-log:list",
        )
    },
    **{action: _ADMIN for action in _NEW_ADMIN_ACTIONS},
    **{action: _ANYONE for action in _PROJECT_USER_ACTIONS},
})

CHECK_INTERVAL = 2.0  # seconds between two stat() calls of the policy file
MAX_REFERENCE_DEPTH = 10  # rule:NAME hops in a row
MAX_EVAL_DEPTH = 500  # evaluator frames, summed over those hops; keeps evaluate() far from the recursion limit
MAX_FILE_BYTES = 1024 * 1024  # a larger policy file is refused without being parsed

_monotonic = time.monotonic  # tests patch this name

_DEFAULT_EXPRS: dict[str, Expr] = {action: parse(rule) for action, rule in DEFAULT_RULES.items()}


def POLICY_FILE() -> str:
    return os.environ.get("CLOUDX_POLICY_FILE", "/etc/cloudx/policy.yaml")


class _Snapshot(NamedTuple):
    rules: dict[str, str]  # action -> effective rule text
    sources: dict[str, str]  # action -> "default" | "file"
    exprs: dict[str, Expr]  # every effective rule by name: the actions and the file's named rules


_DEFAULTS = _Snapshot(
    rules=dict(DEFAULT_RULES),
    sources={action: "default" for action in DEFAULT_RULES},
    exprs=dict(_DEFAULT_EXPRS),
)


class _Cache(NamedTuple):
    snapshot: _Snapshot
    path: str
    stamp: tuple | None  # _stat() of the file when it was last (re)loaded; None: no file
    checked: float  # _monotonic() of the last stat()


_cache: _Cache | None = None
_lock = threading.Lock()


def reset() -> None:
    """Forget the loaded rules, the remembered file stamp and the clock (tests)."""
    global _cache
    with _lock:
        _cache = None


# ── validation ────────────────────────────────────────────────────────────────

def _expr_depth(expr: Expr) -> int:
    if expr[0] in ("not", "and", "or"):
        return 1 + max(_expr_depth(child) for child in expr[1:])
    return 1


def _find_problems(exprs: dict[str, Expr], dropped: set[str]) -> dict[str, str]:
    """name -> reason, for every rule that cannot be evaluated safely as it stands.

    Iterative depth-first walk (a hostile file may chain thousands of rules). A rule that only *uses* a
    faulty rule is not reported here: once the faulty one is dropped, the caller runs this again.
    """
    refs = {name: sorted(references(expr)) for name, expr in exprs.items()}
    problems: dict[str, str] = {}
    visiting: set[str] = set()
    done: set[str] = set()
    hops: dict[str, int] = {}
    cost: dict[str, int] = {}
    for root in sorted(exprs):
        if root in done or root in visiting:
            continue
        path = [root]
        iters = [iter(refs[root])]
        visiting.add(root)
        while path:
            name = path[-1]
            descended = False
            for ref in iters[-1]:
                if ref not in exprs:
                    if ref in dropped:
                        problems.setdefault(name, f"uses rule '{ref}', which has an error")
                    else:
                        problems.setdefault(name, f"references unknown rule '{ref}'")
                elif ref in visiting:
                    for member in path[path.index(ref):]:
                        problems.setdefault(member, f"rules reference each other in a cycle (through '{ref}')")
                elif ref not in done:
                    visiting.add(ref)
                    path.append(ref)
                    iters.append(iter(refs[ref]))
                    descended = True
                    break
            if descended:
                continue
            path.pop()
            iters.pop()
            visiting.discard(name)
            done.add(name)
            if name in problems:
                continue
            below = [r for r in refs[name] if r in hops]
            hops[name] = 1 + max(hops[r] for r in below) if below else 0
            cost[name] = _expr_depth(exprs[name]) + (1 + max(cost[r] for r in below) if below else 0)
            if hops[name] > MAX_REFERENCE_DEPTH:
                problems[name] = f"rule references are nested more than {MAX_REFERENCE_DEPTH} deep"
                del hops[name], cost[name]
            elif cost[name] > MAX_EVAL_DEPTH:
                problems[name] = "rule is too deeply nested to evaluate"
                del hops[name], cost[name]
    return problems


def _emit(problems: list[str] | None, level: int, fmt: str, *args, exc_info: bool = False) -> None:
    """Report one problem: to the `cloudx-policy` logger, or, when `problems` is given, only to that list.

    The list gets the line exactly as the logger would print it, so `check_file` and the engine cannot
    drift apart; a check never logs.
    """
    if problems is None:
        _log.log(level, fmt, *args, exc_info=exc_info, stacklevel=2)
    else:
        problems.append(fmt % args)


def _compile(data: dict, problems: list[str] | None = None) -> _Snapshot:
    """Effective rules from a parsed file; logs every rule error and warning (or appends them to `problems`)."""
    parsed: dict[str, tuple[str, Expr]] = {}  # file entries that parse
    dropped: set[str] = set()

    def reject(name: str, reason: str) -> None:
        dropped.add(name)
        if name in DEFAULT_RULES:
            _emit(problems, logging.ERROR, "policy file: rule for %r ignored, the default applies: %s", name, reason)
        else:
            _emit(problems, logging.ERROR, "policy file: rule %r ignored: %s", name, reason)

    for key, value in data.items():
        if not isinstance(key, str):
            _emit(problems, logging.ERROR, "policy file: entry %r ignored: names must be strings", key)
        elif not isinstance(value, str):
            # never echo the value: it can be arbitrarily large
            reject(key, f"the value is of type {type(value).__name__}, not a string; put the rule in double quotes, for example \"role:admin\"")
        else:
            try:
                parsed[key] = (value, parse(value))
            except RuleError as exc:
                reject(key, str(exc))

    while True:
        exprs = {**_DEFAULT_EXPRS, **{name: expr for name, (_, expr) in parsed.items()}}
        faulty = {name: reason for name, reason in _find_problems(exprs, dropped).items() if name in parsed}
        if not faulty:
            break
        for name, reason in faulty.items():
            reject(name, reason)
            del parsed[name]

    used = set().union(*(references(expr) for expr in exprs.values()))
    for name in parsed:
        if name not in DEFAULT_RULES and name not in used:
            _emit(problems, logging.WARNING, "policy file: %r is not an action and no rule uses it (typo?)", name)

    return _Snapshot(
        rules={action: parsed[action][0] if action in parsed else rule for action, rule in DEFAULT_RULES.items()},
        sources={action: "file" if action in parsed else "default" for action in DEFAULT_RULES},
        exprs=exprs,
    )


# ── file handling ─────────────────────────────────────────────────────────────

class _FileError(Exception):
    """The file as a whole is unusable; the message is the line the engine logs (and `policy check` prints)."""


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses what would silently change a rule, in the same pass that builds the data.

    PyYAML drops a non-specific tag (`! role:member` loads as `role:member`, a bare `!` as null), so a rule
    written without quotes can mean something else than it says; anchors and aliases can multiply a value
    and are of no use in this file; a repeated key silently keeps its last value; a merge key (`<<`) pulls in
    entries that the visible lines do not show.
    """

    def compose_node(self, parent, index):
        event = self.peek_event()  # ScalarEvent, SequenceStartEvent, MappingStartEvent or AliasEvent
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None or getattr(event, "tag", None) is not None:
            raise _FileError(
                f"policy file: line {event.start_mark.line + 1}: tags, anchors and aliases are not allowed; "
                'put the rule in double quotes ("!" or "@" included)'
            )
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        first_line: dict = {}
        for key_node, _ in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                continue  # not a usable name anyway; the base class reports it
            if key_node.tag == "tag:yaml.org,2002:merge":  # an unquoted `<<`; a quoted "<<" is an ordinary name
                raise _FileError(
                    f"policy file: line {key_node.start_mark.line + 1}: merge keys (<<) are not allowed; "
                    "write every entry out"
                )
            key = self.construct_object(key_node, deep=True)
            line = key_node.start_mark.line + 1
            if key in first_line:
                raise _FileError(f"policy file: line {line}: duplicate entry {key!r} (first at line {first_line[key]})")
            first_line[key] = line
        return super().construct_mapping(node, deep)


def _parse(text: str):
    loader = _StrictLoader(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _stat(path: str) -> tuple | None:
    """What identifies the file's current state; None when there is no file.

    ctime moves on chmod/chown (a permission fix must be noticed) and on every write; the inode catches
    an atomic replace that kept the old mtime (install -p, rsync -t); the size catches a truncation.
    """
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return ("unexaminable",)  # differs from every real stamp, so load() reports the cause
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)


def _load(path: str, problems: list[str] | None = None) -> _Snapshot | None:
    """The rules of the file, or None (after logging an ERROR) when the file as a whole is unusable.

    With `problems`, nothing is logged: each line that would have been is appended to the list instead.
    """
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):  # decided before open(): opening a FIFO blocks until a writer comes
            _emit(problems, logging.ERROR, "policy file %s is not a regular file", path)
            return None
        if st.st_size > MAX_FILE_BYTES:
            _emit(problems, logging.ERROR, "policy file %s is too large (%d bytes, the limit is %d)",
                  path, st.st_size, MAX_FILE_BYTES)
            return None
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return _DEFAULTS  # vanished between stat() and open()
    except (OSError, UnicodeError) as exc:
        _emit(problems, logging.ERROR, "policy file %s cannot be read: %s", path, exc)
        return None
    try:
        data = _parse(text)
    except _FileError as exc:
        _emit(problems, logging.ERROR, "%s", exc)
        return None
    except Exception as exc:  # yaml.YAMLError, but also RecursionError and the like on hostile input
        _emit(problems, logging.ERROR, "policy file %s is not valid YAML: %s", path, exc)
        return None
    if data is None:
        return _DEFAULTS
    if not isinstance(data, dict):
        _emit(problems, logging.ERROR, "policy file %s must be a mapping of action to rule, not a %s", path, type(data).__name__)
        return None
    try:
        return _compile(data, problems)
    except Exception as exc:  # a service must never fail because of this file; the cause is logged with its traceback
        _emit(problems, logging.ERROR, "policy file %s could not be applied%s", path,
              "" if problems is None else f": {exc!r}", exc_info=True)
        return None


def _current() -> _Snapshot:
    """The effective rules, re-checking the file when due."""
    global _cache
    path = POLICY_FILE()
    cache = _cache
    if cache is not None and cache.path == path and _monotonic() - cache.checked < CHECK_INTERVAL:
        return cache.snapshot
    with _lock:
        cache = _cache
        now = _monotonic()
        same_file = cache is not None and cache.path == path
        if same_file and now - cache.checked < CHECK_INTERVAL:
            return cache.snapshot
        stamp = _stat(path)
        if same_file and stamp == cache.stamp:
            _cache = cache._replace(checked=now)
            return cache.snapshot
        snapshot = _DEFAULTS if stamp is None else _load(path)
        if snapshot is None:  # unusable file: keep the last good rules (the defaults on a first load)
            snapshot = cache.snapshot if same_file else _DEFAULTS
        # the stamp is remembered even after a failure, so a broken file is not re-parsed and re-logged
        _cache = _Cache(snapshot, path, stamp, now)
        return snapshot


# ── public API ────────────────────────────────────────────────────────────────

def effective() -> tuple[dict[str, str], dict[str, str]]:
    """(rules, sources) of one snapshot, so a caller never sees the two from different loads."""
    snapshot = _current()
    return dict(snapshot.rules), dict(snapshot.sources)


def rules() -> dict[str, str]:
    """Effective rule text for each of the actions."""
    return dict(_current().rules)


def sources() -> dict[str, str]:
    """For each action: 'file' when the policy file's rule is in effect, else 'default'."""
    return dict(_current().sources)


# ── per-project rules ─────────────────────────────────────────────────────────
# Stored by auth-api (PUT /projects/{ref}/policy/{action}). A project rule can only narrow: the action is allowed
# when the effective rule (file or default) AND the project rule allow it. check() and require() get the rules of the
# token's project from `project_rules_loader` (shared.project_policy.rules_for: auth-api, cached 30 s; auth-api itself
# reads its database). authorize() takes them as an argument and does no I/O.

PROJECT_POLICY_ACTIONS_EXCLUDED = ("identity:project-policy:",)   # a project cannot lock out who fixes its rules

def _fetch_project_rules(token: dict) -> Mapping[str, str]:
    from . import project_policy   # lazy: it talks HTTP, and this module must import without the service settings
    return project_policy.rules_for(token)


project_rules_loader: Callable[[dict], Mapping[str, str] | None] | None = _fetch_project_rules


@functools.lru_cache(maxsize=1024)
def _project_expr(text: str) -> Expr:
    expr = parse(text)
    if references(expr):
        raise RuleError("a project rule cannot use rule:NAME (named rules live in the policy file)")
    return expr


def validate_project_rule(action: str, rule: str) -> None:
    """RuleError when `rule` cannot be a project rule of `action`; KeyError for an unknown action."""
    if action not in DEFAULT_RULES:
        raise KeyError(action)
    if action.startswith(PROJECT_POLICY_ACTIONS_EXCLUDED):
        raise RuleError(f"{action} cannot have a project rule")
    _project_expr(rule)


def _project_allows(action: str, token: dict, rules: Mapping[str, str] | None) -> bool:
    text = (rules or {}).get(action)
    if text is None:
        return True
    try:
        expr = _project_expr(text)
    except (RuleError, TypeError):
        return False   # a stored rule that no longer parses denies: project rules only ever narrow
    return evaluate(expr, token, lambda name: False)


def authorize(action: str, token: dict, project_rules: Mapping[str, str] | None = None) -> bool:
    """Whether `token` may perform `action`: the effective rule, narrowed by `project_rules` ({action: rule}) if given.

    KeyError for an action that does not exist.
    """
    if action not in DEFAULT_RULES:
        raise KeyError(action)
    return _base_allows(action, token) and _project_allows(action, token, project_rules)


def _base_allows(action: str, token: dict) -> bool:
    exprs = _current().exprs

    memo: dict[str, bool] = {}  # the token is fixed during this call, so a rule has one answer; keeps the work
    # linear in the number of rules however often they refer to each other

    def resolve(name: str) -> bool:
        if name not in memo:
            expr = exprs.get(name)
            memo[name] = False if expr is None else evaluate(expr, token, resolve)
        return memo[name]

    return evaluate(exprs[action], token, resolve)


# ── operator tools (cloudx-manage policy) ─────────────────────────────────────

def check_file(path: str | None = None) -> list[str]:
    """One line per problem the engine would log when loading `path` (default: the configured file).

    A missing, empty or comment-only file has none. Pure: the live rules and the log are left alone.
    """
    problems: list[str] = []
    _load(path or POLICY_FILE(), problems)
    return problems


def overrides(path: str | None = None) -> dict[str, str]:
    """action -> rule text, for the actions whose rule in the file is in effect and differs from the default.

    An action whose rule had an error keeps its default and is not listed.
    """
    snapshot = _load(path or POLICY_FILE(), [])
    if snapshot is None:
        return {}
    return {action: rule for action, rule in snapshot.rules.items() if rule != DEFAULT_RULES[action]}


def differing(path: str | None = None) -> list[str]:
    """The actions whose rule in the file differs from the default."""
    return list(overrides(path))


_HEADER = """\
# CloudX policy file. Install it as /etc/cloudx/policy.yaml (mode 640, owner root, group cloudx).
#
# Everything below is commented out: the built-in rules apply. List only the actions you want to
# change, as "action: rule" lines. Copy a line, remove the "# " and edit the rule. Quote every rule,
# and quote "!" and "@" (and any rule that starts with a YAML indicator character). An unquoted ! or @
# (and any YAML tag, anchor or alias) makes the whole file invalid, so the file is ignored: on the
# first load every default applies, on a reload the previous rules stay in force.
# "cloudx-manage policy check" finds it. A key that appears twice is invalid in the same way.
#
# A rule is a boolean expression:
#
#   role:NAME                      the token's role is NAME
#   domain_admin:True              the token carries the domain-admin flag (False: it does not)
#   rule:NAME                      the result of another rule of this file
#   @                              always true
#   !                              always false
#   and, or, not, ( )              combine them; not binds tightest, then and, then or
#
# An entry whose name is not an action is a named rule that other rules can use as rule:NAME.
# A named rule that nothing uses is reported as a probable typo.
#
# A bad rule is ignored and the action keeps its default; a bad file never stops a service. The
# file is re-read when it changes, no restart needed. It must exist, identical, on every node that
# runs the service. Check it before you deploy it:
#
#   cloudx-manage policy check FILE
#
# The built-in rules:
#
"""


def defaults_yaml() -> str:
    """The built-in table as a commented YAML file: the header, then one `# action: "rule"` line per action."""
    return _HEADER + "".join(f'# {action}: "{rule}"\n' for action, rule in DEFAULT_RULES.items())


def check(action: str, token: dict, project_rules: Callable[[dict], Mapping[str, str] | None] | None = None) -> None:
    """For a gate that cannot be a route dependency: 403 "Policy does not allow <action>" unless the policy allows it.

    `project_rules` gives the rules of the token's project (default: project_rules_loader). KeyError for an action
    that does not exist, like authorize().
    """
    loader = project_rules or project_rules_loader
    if not authorize(action, token, loader(token) if loader else None):
        raise HTTPException(status_code=403, detail=f"Policy does not allow {action}")


_required: set[str] = set()


def require(action: str, authenticate: Callable | None = None,
            project_rules: Callable[[dict], Mapping[str, str] | None] | None = None) -> Callable:
    """FastAPI dependency that lets a request through only when the policy allows `action`.

    `authenticate` is the dependency that yields the token payload (default: shared.auth_middleware.
    require_auth). It runs first, so its 401 is never turned into a 403. The dependency returns the payload.
    `project_rules` replaces project_rules_loader (auth-api reads its own database).
    KeyError at once (not at request time) for an action that does not exist.
    """
    if action not in DEFAULT_RULES:
        raise KeyError(action)
    if authenticate is None:
        # lazy: auth_middleware reads AUTH_SECRET_KEY at import, and this module must import without it
        from .auth_middleware import require_auth as authenticate
    _required.add(action)

    def dependency(token: dict = Depends(authenticate)) -> dict:
        check(action, token, project_rules)
        return token

    dependency.action = action  # lets a test read which action gates a route without calling it
    return dependency


def required_actions() -> set[str]:
    """Every action passed to require() in this process (a copy)."""
    return set(_required)

