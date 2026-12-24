"""For lb-worker, which runs haproxy for the ALBs of its node."""
from fastapi import APIRouter, HTTPException
from shared.auth_middleware import InternalAuth
from sqlalchemy import select, update

from .. import apply, keys, state
from ..db import DB
from ..models import LBAgentHost, LBCertificate, LoadBalancer, Member, now
from ..schemas import Applied, MemberStatusIn, ReportIn

router = APIRouter(prefix="/internal/lb-agent", dependencies=[InternalAuth])


@router.get("/{host}")
def lb_agent_state(host: str, db: DB, reports: bool = False, chassis: str | None = None, certificates: str | None = None):
    """Everything lb-worker on `host` must be running, and what it has to say something about. `reports`: it will say what it runs;
    one that is older than this service does not, and is taken at its word. `certificates=fetch`: it asks for the files it does not have."""
    agent = db.get(LBAgentHost, host) or LBAgentHost(host=host)
    agent.last_seen = now()
    if chassis:
        agent.chassis = chassis
    db.add(agent)
    db.commit()
    out, deleting = [], []
    for lb in db.scalars(select(LoadBalancer).where(LoadBalancer.lb_type == "ALB", LoadBalancer.host == host)).all():
        if lb.provisioning_status == "PENDING_DELETE":
            deleting.append(lb.id)
        elif lb.vip_port_id:
            out.append({"lb": state.lb_view(lb), "listeners": state.tree(db, lb, with_pem=True, with_keys=certificates != "fetch")})   # a change in between comes again with its own revision
    if not reports:
        apply.reported(host, {x["lb"]["id"]: Applied(revision=x["lb"]["revision"]) for x in out}, deleting)
    return {"load_balancers": out, "deleting": deleting}


@router.get("/{host}/certificates/{cert_id}")
def lb_agent_certificate(host: str, cert_id: str, db: DB):
    """The file that haproxy loads, for the node that runs its load balancer."""
    cert = db.scalar(select(LBCertificate).join(LoadBalancer, LoadBalancer.id == LBCertificate.load_balancer_id).where(LBCertificate.id == cert_id, LoadBalancer.host == host))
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
