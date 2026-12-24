"""For lb-worker, which runs haproxy for the ALBs of its node."""
from fastapi import APIRouter, HTTPException
from shared.auth_middleware import InternalAuth
from sqlalchemy import select, update

from .. import apply, keys, nodes, state
from ..db import DB
from ..models import LBAgentHost, LBCertificate, LBStatistic, Listener, LoadBalancer, Member, Pool, now
from ..schemas import Applied, MemberStatusIn, ReportIn, StatisticsIn

router = APIRouter(prefix="/internal/lb-agent", dependencies=[InternalAuth])


@router.get("/{host}")
def lb_agent_state(host: str, db: DB, reports: bool = False, chassis: str | None = None, certificates: str | None = None, standby: bool = False):
    """Everything lb-worker on `host` must be running, and what it has to say something about. `reports`: it will say what it runs;
    one that is older than this service does not, and is taken at its word. `certificates=fetch`: it asks for the files it does not have.
    `standby`: it can run one of two sides."""
    agent = db.get(LBAgentHost, host) or LBAgentHost(host=host)
    agent.last_seen = now()
    if chassis:
        agent.chassis = chassis
    agent.standby = standby
    db.add(agent)
    db.commit()
    out, deleting = [], []
    for lb in db.scalars(select(LoadBalancer).where(LoadBalancer.lb_type == "ALB", nodes.on(host))).all():
        if lb.provisioning_status == "PENDING_DELETE":
            deleting.append(lb.id)
        elif lb.vip_port_id and (view := state.node_view(lb, host, nodes.give_away(lb, host))):
            out.append({"lb": view, "listeners": state.tree(db, lb, with_pem=True, with_keys=certificates != "fetch")})   # a change in between comes again with its own revision
    if not reports:
        apply.reported(host, {x["lb"]["id"]: Applied(revision=x["lb"]["revision"]) for x in out}, deleting)
    return {"load_balancers": out, "deleting": deleting}


@router.get("/{host}/certificates/{cert_id}")
def lb_agent_certificate(host: str, cert_id: str, db: DB):
    """The file that haproxy loads, for the node that runs its load balancer."""
    cert = db.scalar(select(LBCertificate).join(LoadBalancer, LoadBalancer.id == LBCertificate.load_balancer_id).where(LBCertificate.id == cert_id, nodes.on(host)))
    if not cert:
        raise HTTPException(404, "certificate not found on this node")
    return {"pem": keys.file_of(cert)}


@router.post("/{host}/report")
def lb_agent_report(host: str, payload: ReportIn):
    apply.reported(host, payload.applied, payload.running)
    return {"status": "ok"}


@router.post("/{host}/members")
def lb_agent_members(host: str, payload: MemberStatusIn, db: DB):
    for member_id, status in payload.statuses.items():
        if status in ("ONLINE", "OFFLINE"):
            db.execute(update(Member).where(Member.id == member_id).values(operating_status=status))
    db.commit()
    return {"updated": len(payload.statuses)}


@router.post("/{host}/statistics")
def lb_agent_statistics(host: str, payload: StatisticsIn, db: DB):
    """What was counted since the last time."""
    known = set(db.scalars(select(LoadBalancer.id).where(LoadBalancer.id.in_(payload.load_balancers))))
    for lb_id in sorted(known):
        objects = {lb_id, *db.scalars(select(Listener.id).where(Listener.load_balancer_id == lb_id)),
                   *db.scalars(select(Member.id).join(Pool, Pool.id == Member.pool_id).where(Pool.load_balancer_id == lb_id))}
        for object_id, new in payload.load_balancers[lb_id].items():
            if object_id not in objects:
                continue   # deleted meanwhile
            row = db.get(LBStatistic, (object_id, host), with_for_update=True)
            if not row:
                row = LBStatistic(object_id=object_id, host=host, load_balancer_id=lb_id, **dict.fromkeys(state.COUNTERS, 0))
                db.add(row)
            for c in state.COUNTERS:
                setattr(row, c, getattr(row, c) + getattr(new, c))
            row.active_connections, row.updated_at = new.active_connections, now()
    db.commit()
    return {"status": "ok"}
