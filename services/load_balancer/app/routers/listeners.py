"""Listeners, and their L7 policies and rules."""
from fastapi import APIRouter, HTTPException
from sqlalchemy import delete, func, select

from .. import checks, quota, state
from ..access import Caller, Service, changes, lb_of, listener_of, policy_of, rule_of, save, valid, visible
from ..db import DB
from ..models import L7Policy, L7Rule, Listener, LoadBalancer, Pool
from ..schemas import L7PolicyIn, L7PolicyUpdate, L7RuleIn, L7RuleUpdate, ListenerIn, ListenerUpdate, check_ca, check_crl

router = APIRouter()
CLIENT = ("client_authentication", "client_ca_pem", "client_crl_pem")


def _own_certificates(db, lb: LoadBalancer, given: dict) -> None:
    for cert_id in [given.get("certificate_id"), *(given.get("sni_certificate_ids") or [])]:
        if cert_id and not state.certificate(db, lb.id, cert_id):
            raise HTTPException(404, "certificate not found on this load balancer")


@router.post("/load-balancers/{ref}/listeners", status_code=201)
def create_listener(ref: str, payload: ListenerIn, current: Service("listener:create"), db: DB):
    lb = lb_of(db, current, ref, change=True)
    values = payload.model_dump()
    _own_certificates(db, lb, values)
    checks.listener(lb, values)
    others = db.scalars(select(Listener).where(Listener.load_balancer_id == lb.id)).all()
    quota.check_room(len(others), 1, quota.LISTENERS, "listeners in a load balancer")
    ls = Listener(load_balancer_id=lb.id, **values)
    if taken := next((o for o in others if checks.serves(o) == checks.serves(ls)), None):
        raise HTTPException(409, f"port {ls.protocol_port} belongs to the listener {taken.name}")
    db.add(ls)
    save(db, lb, current)
    return state.listener_view(ls)


@router.get("/listeners")
def find_listeners(current: Caller("listener:list"), db: DB, name: str | None = None, load_balancer: str | None = None):
    rows = select(Listener).join(LoadBalancer, LoadBalancer.id == Listener.load_balancer_id).where(visible(current)).order_by(Listener.created_at, Listener.id)
    if load_balancer:
        rows = rows.where(Listener.load_balancer_id == lb_of(db, current, load_balancer).id)
    return {"listeners": [state.listener_view(r) for r in db.scalars(rows.where(Listener.name == name) if name else rows)]}


@router.get("/load-balancers/{ref}/listeners")
def list_listeners(ref: str, current: Service("listener:list"), db: DB):
    lb = lb_of(db, current, ref)
    return {"listeners": [state.listener_view(r) for r in db.scalars(select(Listener).where(Listener.load_balancer_id == lb.id).order_by(Listener.created_at, Listener.id))]}


@router.get("/listeners/{ref}")
def show_listener(ref: str, current: Caller("listener:show"), db: DB):
    return state.listener_view(listener_of(db, current, ref)[0])


def _client_certificates(db, ls: Listener, new: dict, given: dict) -> None:
    """`new`: the listener as it will be. NONE drops the CA and the CRL, any other mode keeps what is not in the request."""
    if new["client_authentication"] == "NONE":
        if given.get("client_ca_pem") or given.get("client_crl_pem"):
            raise checks.bad("client_ca_pem and client_crl_pem need client_authentication OPTIONAL or MANDATORY")
        if ls.client_authentication != "NONE" and db.scalar(select(L7Rule.id).join(L7Policy, L7Rule.policy_id == L7Policy.id)
                                                            .where(L7Policy.listener_id == ls.id, L7Rule.type.like("SSL\\_%", escape="\\")).limit(1)):
            raise HTTPException(409, "delete the listener's SSL_* L7 rules first")
        new.update(client_ca_pem=None, client_crl_pem=None)
        return
    if not new["client_ca_pem"]:
        raise checks.bad("client_authentication OPTIONAL and MANDATORY need client_ca_pem")
    if ls.protocol != "HTTPS" or not new["certificate_id"]:
        raise checks.bad("client certificates need an HTTPS listener with a server certificate")
    try:
        if given.get("client_ca_pem"):
            check_ca(new["client_ca_pem"])
        if given.get("client_crl_pem"):
            check_crl(new["client_crl_pem"])
    except ValueError as exc:
        raise checks.bad(str(exc)) from None


@router.put("/listeners/{ref}")
def update_listener(ref: str, payload: ListenerUpdate, current: Caller("listener:update"), db: DB):
    given = changes(payload, "name", "client_authentication")
    ls, lb = listener_of(db, current, ref, change=True)
    fields = ("name", "protocol", "default_pool_id", "certificate_id", *CLIENT, *state.LISTENER_OPTIONS)
    new = {**{f: getattr(ls, f) for f in fields}, **given}
    _own_certificates(db, lb, given)
    checks.listener(lb, new)
    if set(CLIENT) & set(given):
        _client_certificates(db, ls, new, given)
    if new["client_authentication"] != "NONE" and not new["certificate_id"]:
        raise checks.bad("client certificates need an HTTPS listener with a server certificate")
    if given.get("default_pool_id"):
        pool = _target(db, lb, ls, given["default_pool_id"], "default_pool_id")
        checks.pool(lb, ls.protocol, state.pool_view(pool))
    for field, value in new.items():
        setattr(ls, field, value)
    save(db, lb, current)
    return state.listener_view(ls)


def _target(db, lb: LoadBalancer, ls: Listener, pool_id: str, field: str) -> Pool:
    """A pool that this listener can lead to: a frontend and a backend of haproxy speak the same."""
    pool = db.scalar(select(Pool).where(Pool.id == pool_id, Pool.load_balancer_id == lb.id))
    if not pool:
        raise checks.bad(f"{field} must be a pool of this load balancer")
    if (pool.protocol in checks.HTTP) != (ls.protocol in checks.HTTP) or (pool.protocol == "UDP") != (ls.protocol == "UDP"):
        raise checks.bad(f"{field}: a {ls.protocol} listener cannot lead to a {pool.protocol} pool")
    return pool


@router.delete("/listeners/{ref}", status_code=204)
def delete_listener(ref: str, current: Service("listener:delete"), db: DB):
    ls, lb = listener_of(db, current, ref, change=True)
    if db.scalar(select(func.count()).select_from(Pool).where(Pool.listener_id == ls.id)):
        raise HTTPException(409, "delete the listener's pools first")
    db.execute(delete(L7Rule).where(L7Rule.policy_id.in_(select(L7Policy.id).where(L7Policy.listener_id == ls.id))).execution_options(synchronize_session=False))
    db.execute(delete(L7Policy).where(L7Policy.listener_id == ls.id).execution_options(synchronize_session=False))
    db.delete(ls)
    save(db, lb, current)


# ── L7 policies ───────────────────────────────────────────────────────────────

def _fill(db, lb: LoadBalancer, ls: Listener, pol: L7Policy, new: L7PolicyIn) -> None:
    if new.action == "REDIRECT_TO_POOL":
        _target(db, lb, ls, new.redirect_pool_id, "redirect_pool_id")
    for field in state.POLICY_FIELDS:
        setattr(pol, field, getattr(new, field))
    if new.action in ("REDIRECT_TO_URL", "REDIRECT_PREFIX"):
        pol.redirect_http_code = new.redirect_http_code or 302


@router.post("/listeners/{ref}/l7policies", status_code=201)
def create_l7policy(ref: str, payload: L7PolicyIn, current: Caller("l7policy:create"), db: DB):
    ls, lb = listener_of(db, current, ref, change=True)
    if lb.lb_type != "ALB" or ls.protocol not in checks.HTTP:
        raise checks.bad("L7 policies need an ALB with an HTTP/HTTPS listener")
    pol = L7Policy(listener_id=ls.id)
    _fill(db, lb, ls, pol, payload)
    db.add(pol)
    save(db, lb, current)
    return state.policy_view(db, pol)


@router.get("/listeners/{ref}/l7policies")
def list_l7policies(ref: str, current: Caller("l7policy:list"), db: DB):
    ls, _ = listener_of(db, current, ref)
    return {"l7policies": [state.policy_view(db, p) for p in db.scalars(select(L7Policy).where(L7Policy.listener_id == ls.id).order_by(L7Policy.position))]}


@router.get("/l7policies/{ref}")
def show_l7policy(ref: str, current: Caller("l7policy:show"), db: DB):
    return state.policy_view(db, policy_of(db, current, ref)[0])


@router.put("/l7policies/{ref}")
def update_l7policy(ref: str, payload: L7PolicyUpdate, current: Caller("l7policy:update"), db: DB):
    pol, ls, lb = policy_of(db, current, ref, change=True)
    new, given = {f: getattr(pol, f) for f in state.POLICY_FIELDS}, payload.model_dump(exclude_unset=True)
    if given.get("action", pol.action) != pol.action:   # a new action drops the old target
        new.update(redirect_pool_id=None, redirect_url=None, redirect_prefix=None, redirect_http_code=None)
    new.update({k: v for k, v in given.items() if v is not None or k.startswith("redirect_")})
    _fill(db, lb, ls, pol, valid(L7PolicyIn, new))
    save(db, lb, current)
    return state.policy_view(db, pol)


@router.delete("/l7policies/{ref}", status_code=204)
def delete_l7policy(ref: str, current: Caller("l7policy:delete"), db: DB):
    pol, _, lb = policy_of(db, current, ref, change=True)
    db.execute(delete(L7Rule).where(L7Rule.policy_id == pol.id).execution_options(synchronize_session=False))
    db.delete(pol)
    save(db, lb, current)


# ── L7 rules ──────────────────────────────────────────────────────────────────

def _need_https(ls: Listener, kind: str) -> None:
    if kind.startswith("SSL_") and ls.protocol != "HTTPS":
        raise checks.bad(f"{kind} rules need an HTTPS listener")


@router.post("/l7policies/{ref}/rules", status_code=201)
def create_l7rule(ref: str, payload: L7RuleIn, current: Caller("l7rule:create"), db: DB):
    pol, ls, lb = policy_of(db, current, ref, change=True)
    _need_https(ls, payload.type)
    rule = L7Rule(policy_id=pol.id, **payload.model_dump())
    db.add(rule)
    save(db, lb, current)
    return state.rule_view(rule)


@router.get("/l7policies/{ref}/rules")
def list_l7rules(ref: str, current: Caller("l7rule:list"), db: DB):
    return {"rules": state.policy_view(db, policy_of(db, current, ref)[0])["rules"]}


@router.get("/l7policies/{ref}/rules/{rule_id}")
def show_l7rule(ref: str, rule_id: str, current: Caller("l7rule:show"), db: DB):
    return state.rule_view(rule_of(db, current, ref, rule_id)[0])


@router.put("/l7policies/{ref}/rules/{rule_id}")
def update_l7rule(ref: str, rule_id: str, payload: L7RuleUpdate, current: Caller("l7rule:update"), db: DB):
    rule, ls, lb = rule_of(db, current, ref, rule_id, change=True)
    given = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None or k == "key"}
    new = valid(L7RuleIn, {**{f: getattr(rule, f) for f in state.RULE_FIELDS}, **given})
    _need_https(ls, new.type)
    for field in state.RULE_FIELDS:
        setattr(rule, field, getattr(new, field))
    save(db, lb, current)
    return state.rule_view(rule)


@router.delete("/l7policies/{ref}/rules/{rule_id}", status_code=204)
def delete_l7rule(ref: str, rule_id: str, current: Caller("l7rule:delete"), db: DB):
    rule, _, lb = rule_of(db, current, ref, rule_id, change=True)
    db.delete(rule)
    save(db, lb, current)
