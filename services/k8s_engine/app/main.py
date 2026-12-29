from shared.config import load_service_config
load_service_config("k8s-engine-api")
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import datetime
from pathlib import Path
from typing import Annotated, Literal, Optional
import requests
from fastapi import FastAPI, HTTPException, Depends, Request, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from shared.db import make_engine
from sqlalchemy import Column, String, Integer, DateTime, ForeignKey, Boolean, Text, UniqueConstraint, func, or_, select, update
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from shared import catalog, key_client, policy
from shared.auth_middleware import AUTH_API_URL, InternalAuth, _internal_token_matches
from shared.domain import check_domain_caps, lock_domain, owns, visible_projects
from shared.events import about
from shared.internal import internal_headers, on_behalf_headers, token_matches
from shared.refs import path_ref
from shared.schema import require_schema

log = logging.getLogger("k8s-engine-api")
AGENT = (Path(__file__).parent / "agent.py").read_bytes()   # the program that runs on the master of every cluster
AGENT_VERSION = hashlib.sha256(AGENT).hexdigest()
CSI = (Path(__file__).parent / "csi.py").read_bytes()       # the driver of the volumes, on every node
ROLLING = ("UPGRADING", "REPLACING")   # nodes are replaced one at a time
K3S_VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)\+k3s(\d+)")
EMPTY = datetime.timedelta(seconds=300)   # for the pods of a master to move, no matter how many agents take turns at it; then it leaves etcd
SILENT = datetime.timedelta(seconds=60)   # an agent that says nothing for so long: how its nodes are is not known
HOLD = datetime.timedelta(minutes=10)     # until the autoscaler tries again what did not work, such as more servers than the quota has

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx_k8s_engine")
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)
engine = make_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

class ClusterTemplate(Base):
    __tablename__ = "k8s_cluster_templates"
    id = Column(String, primary_key=True, default=lambda: f"tpl-{uuid_hex(12)}")
    name = Column(String, nullable=False)
    k8s_version = Column(String)   # what its image says; empty: not known, and no cluster is upgraded to it
    master_flavor = Column(String, default="m1.medium")
    worker_flavor = Column(String, default="m1.small")
    image_id = Column(String, nullable=False)
    network_driver = Column(String, default="ovn")
    volume_driver = Column(String, default="cloudx-csi")
    project_id = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

def uuid_hex(n: int) -> str:
    import uuid
    return uuid.uuid4().hex[:n]

class K8sCluster(Base):
    __tablename__ = "k8s_clusters"
    id = Column(String, primary_key=True, default=lambda: f"cls-{uuid_hex(12)}")
    name = Column(String, nullable=False)
    template_id = Column(String, ForeignKey("k8s_cluster_templates.id"), nullable=False)
    master_count = Column(Integer, default=1)
    worker_count = Column(Integer, default=2)
    network_id = Column(String, nullable=False)
    status = Column(String, default="CREATING")
    project_id = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    key_id = Column(String)       # the tokens, in key-manager; empty: a cluster of before, until the worker moves them there
    join_hash = Column(String)
    agent_hash = Column(String)   # empty: a cluster of before, without an agent
    join_token = Column(String)
    admin_token = Column(String)
    ca = Column(Text)             # base64 of the PEM
    agent_seen_at = Column(DateTime)
    status_reason = Column(String)
    master_ip = Column(String)
    ready_at = Column(DateTime)
    scaling_since = Column(DateTime)
    worker_serial = Column(Integer, default=0)   # the highest number that a worker ever had
    master_serial = Column(Integer, default=0)
    lb_id = Column(String)            # the network load balancer in front of the masters; empty: a cluster of before
    pool_id = Column(String)
    api_address = Column(String)      # of the load balancer
    public_address = Column(String)   # its floating IP
    floating_network = Column(String)
    next_template_id = Column(String)   # an upgrade goes there; it is the template once every master is new
    agent_node = Column(String)       # the master whose agent does the work
    service_lb = Column(Boolean)      # its Services get load balancers of CloudX; empty: it has the ServiceLB and the Traefik of K3s, as it was made
    min_workers = Column(Integer)     # the number of workers follows the pods between these two; empty: it does not
    max_workers = Column(Integer)
    worker_size = Column(String)      # JSON: the room of a new worker, as the agent saw it on one
    scale_hold = Column(DateTime)     # the autoscaler waits until then
    drop_volumes = Column(Boolean)    # its volumes are deleted with it

class K8sNode(Base):
    __tablename__ = "k8s_nodes"
    id = Column(String, primary_key=True, default=lambda: f"node-{uuid_hex(12)}")
    cluster_id = Column(String, ForeignKey("k8s_clusters.id"), nullable=False)
    server_id = Column(String, nullable=False)
    role = Column(String, nullable=False)
    ip = Column(String)
    ready = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)   # empty: made before 1.0.42
    name = Column(String)          # of the server and of the node in Kubernetes; empty: a node of before
    version = Column(String)       # these two as the agent sees them
    kube_ready = Column(Boolean)
    drain_since = Column(DateTime)
    emptied = Column(Boolean)      # a master: its drain is over, and it can leave etcd
    drained = Column(Boolean)      # it can go; a master: it is out of etcd too
    template_id = Column(String)   # it was made from this one
    replace = Column(Boolean)
    local_volumes = Column(Integer)   # volumes that are on the disk of the node, and go with it
    surplus = Column(Boolean)      # the autoscaler does not need this one: it goes first

class K8sService(Base):
    """A Service of the type LoadBalancer in a cluster, and the load balancer that it has in CloudX."""
    __tablename__ = "k8s_services"
    id = Column(String, primary_key=True, default=lambda: f"svc-{uuid_hex(12)}")
    cluster_id = Column(String, ForeignKey("k8s_clusters.id"), nullable=False, index=True)
    uid = Column(String, nullable=False)   # in Kubernetes
    namespace = Column(String, nullable=False)
    name = Column(String, nullable=False)
    floating_network = Column(String)      # a load balancer gets its public address when it is made: another network is another one
    spec = Column(Text, nullable=False)    # JSON: ports, sources, sticky, on
    gone = Column(Boolean, nullable=False, default=False)   # the worker deletes its load balancer, and then the row
    lb_id = Column(String)
    address = Column(String)               # what the agent writes into the Service
    applied = Column(String)               # the worker's word for what it has made of `spec` and the nodes
    rules = Column(Text)                   # JSON: what the worker has opened for it in the security group
    reason = Column(String)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

class K8sVolume(Base):
    """A volume that a claim (PVC) in a cluster asked for. The agent of a cluster reaches no other volume of the project."""
    __tablename__ = "k8s_volumes"
    __table_args__ = (UniqueConstraint("cluster_id", "name", name="uq_k8s_volumes_cluster_name"),)
    id = Column(String, primary_key=True)   # of the volume in block-store
    cluster_id = Column(String, ForeignKey("k8s_clusters.id"), nullable=False, index=True)
    name = Column(String, nullable=False)   # of the PersistentVolume
    claim = Column(String)                  # namespace/name
    size_gb = Column(Integer, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

app = FastAPI(title="CloudX Kubernetes Engine Service API", version="1.0.0")

def _visible(q, model, current: dict):
    """Rows of the projects the caller may see: its project, its domain's for a domain admin, all for an admin."""
    ids = visible_projects(current)
    return q if ids is None else q.where(model.project_id.in_(ids))

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

Caller = lambda action: Annotated[dict, Depends(policy.require(f"k8s:{action}"))]   # noqa: E731
_rpc = None

def publish_event(event_type: str, payload: dict) -> None:
    """Never raises: a broker that is away does not fail a cluster."""
    global _rpc
    try:
        if _rpc is None:
            from shared.rpc import RPCClient
            _rpc = RPCClient()
        _rpc.publish_event(event_type, payload)
    except Exception as exc:
        log.warning("event %s not sent: %s", event_type, exc)

def _event(cls: K8sCluster, current: dict | None = None, **more) -> dict:
    """The payload of an event about a cluster; make it before a commit that deletes the cluster."""
    return {"cluster_id": cls.id, "name": cls.name, "worker_count": cls.worker_count, **about(cls.project_id, current), **more}

def _there(request: Request, service: str, kind: str, ref: str) -> dict:
    """The flavor or image that the caller names, asked as the caller: 400 when it is not there for them."""
    headers = {k: v for k, v in request.headers.items() if k.lower() in ("x-auth-token", "authorization")}
    try:
        r = requests.get(f"{catalog.url(service).rstrip('/')}/{kind}s/{path_ref(ref)}", headers=headers, timeout=10)
    except (requests.RequestException, catalog.CatalogError) as exc:
        raise HTTPException(503, f"{service} is not reachable: {type(exc).__name__}") from None
    if r.status_code == 404:
        raise HTTPException(400, f"{kind} {ref} not found")
    if r.status_code != 200:
        raise HTTPException(502, f"{service} answered {r.status_code}")
    return r.json()

def _keep(cls: K8sCluster, tokens: dict) -> None:
    """The tokens of a cluster go to key-manager, as one secret. It is not of the project: its members could delete it. What a
    node shows is compared with a hash."""
    try:
        r = requests.post(f"{catalog.url('key-manager').rstrip('/')}/internal/secrets", headers=internal_headers(), timeout=10,
                          json={"project_id": "service", "name": f"tokens of Kubernetes cluster {cls.id}", "payload": json.dumps(tokens)})
        why = f"answered {r.status_code}" if r.status_code != 201 else None
    except (catalog.CatalogError, requests.RequestException) as exc:
        why = f"is not reachable: {type(exc).__name__}"
    if why:
        raise HTTPException(502, f"key-manager {why}")
    cls.key_id, cls.join_token, cls.admin_token = r.json()["id"], None, None
    cls.join_hash, cls.agent_hash = _hash(tokens["join"]), _hash(tokens["agent"]) if "agent" in tokens else None

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()   # of 24 random bytes: nothing to guess

def _drop(key_id: str | None) -> None:
    if key_id and not key_client.delete_key(key_id):
        log.warning("key %s is left in key-manager", key_id)

def _check_quota(db: Session, project_id: str) -> None:
    """413 when the project, or its domain, has all its clusters. Nobody else gets one in the project until the commit."""
    try:
        r = requests.get(f"{AUTH_API_URL}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        r.raise_for_status()
        limits = r.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("quota check skipped (auth-api): %s", exc)   # fails open like the other services
        return

    def used(ids: list[str]) -> int:
        return db.scalar(select(func.count()).select_from(K8sCluster).where(K8sCluster.project_id.in_(ids)))
    lock_domain(db, f"k8s:{project_id}")
    check_domain_caps(db, limits.get("domain"), {"max_clusters": (used, 1)})
    if (cap := limits.get("max_clusters")) is not None and used([project_id]) >= cap:
        raise HTTPException(413, f"Quota exceeded: max_clusters is {cap}")

@app.on_event("startup")
def startup():
    require_schema(engine, "k8s_engine")

try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "k8s-engine-api")
except Exception:  # best-effort: metrics setup failure is non-fatal
    pass

@app.get("/health")
def health_check():
    return {"status": "ok", "service": "k8s-engine-api"}

class TemplateCreate(BaseModel):
    name: str
    k8s_version: Optional[str] = Field(None, max_length=64, description="left out: what the image says in its property k3s_version")
    master_flavor: Optional[str] = "m1.medium"
    worker_flavor: Optional[str] = "m1.small"
    image_id: str
    network_driver: Optional[str] = "ovn"
    volume_driver: Optional[str] = "cloudx-csi"

class Autoscaler(BaseModel):
    min_workers: int = Field(0, ge=0, le=100)
    max_workers: int = Field(ge=1, le=100)

    @model_validator(mode="after")
    def _in_order(self):
        if self.min_workers > self.max_workers:
            raise ValueError("min_workers is more than max_workers")
        return self

class ClusterCreate(BaseModel):
    # part of the names of its servers, which are host names: `<name>-<6 of the id>-worker-<number>`
    name: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$", description="lower case letters, digits and `-`, at most 40")
    template_id: str
    master_count: Optional[Literal[1, 3]] = 1   # two are worse than one: both have to be there for etcd
    worker_count: int = Field(2, ge=0, le=100)
    network_id: str
    floating_network: Optional[str] = Field(None, description="an external network: the API of the cluster gets a floating IP from it")
    min_workers: Optional[int] = Field(None, description="with max_workers: the number of workers follows the pods; left out: 0")
    max_workers: Optional[int] = None

    @model_validator(mode="after")
    def _limits(self):
        if self.max_workers is None and self.min_workers is None:
            return self
        if self.max_workers is None:
            raise ValueError("min_workers needs max_workers")
        limits = Autoscaler(min_workers=self.min_workers or 0, max_workers=self.max_workers)
        if not limits.min_workers <= self.worker_count <= limits.max_workers:
            raise ValueError("worker_count has to be between min_workers and max_workers")
        self.min_workers = limits.min_workers
        return self

class ClusterScale(BaseModel):
    worker_count: int = Field(ge=0, le=100)

class NodeReplace(BaseModel):
    delete_local_volumes: bool = False   # say so when volumes on the disk of a node may go with it

class ClusterUpgrade(NodeReplace):
    template_id: str

def _nodes(db: Session, cls_id: str) -> list[K8sNode]:
    """Oldest first."""
    nodes = db.scalars(select(K8sNode).where(K8sNode.cluster_id == cls_id)).all()
    return sorted(nodes, key=lambda n: (n.created_at or datetime.datetime.min, n.id))

def _heard(cls: K8sCluster) -> bool:
    return bool(cls.agent_seen_at and datetime.datetime.utcnow() - cls.agent_seen_at < SILENT)

def _state(cls: K8sCluster, n: K8sNode) -> str:
    if not n.ready:
        return "BUILDING"
    if n.drain_since:
        return "DRAINING"
    return "UNKNOWN" if not _heard(cls) or n.kube_ready is None else "READY" if n.kube_ready else "NOT_READY"

def cluster_out(cls: K8sCluster) -> dict:
    return {
        "id": cls.id,
        "name": cls.name,
        "template_id": cls.template_id,
        "master_count": cls.master_count,
        "worker_count": cls.worker_count,
        "network_id": cls.network_id,
        "status": cls.status,
        "project_id": cls.project_id,
        "created_at": cls.created_at.isoformat() if cls.created_at else None,
        "status_reason": cls.status_reason,
        "master_ip": cls.master_ip,
        "api_address": cls.api_address,
        "public_address": cls.public_address,
        "next_template_id": cls.next_template_id,
        "min_workers": cls.min_workers,
        "max_workers": cls.max_workers,
        "ready_at": cls.ready_at.isoformat() if cls.ready_at else None,
    }

@app.post("/cluster-templates", status_code=201)
def create_cluster_template(body: TemplateCreate, request: Request, current: Caller("template:create"), db: Session = Depends(get_db)):
    for flavor in dict.fromkeys((body.master_flavor, body.worker_flavor)):
        _there(request, "compute", "flavor", flavor)
    image = _there(request, "image", "image", body.image_id)
    says = (image.get("properties") or {}).get("k3s_version")
    if says and body.k8s_version and says != body.k8s_version:
        raise HTTPException(400, f"the image has {says}")
    tpl = ClusterTemplate(
        name=body.name,
        k8s_version=says or body.k8s_version,
        master_flavor=body.master_flavor,
        worker_flavor=body.worker_flavor,
        image_id=image["id"],
        network_driver=body.network_driver,
        volume_driver=body.volume_driver,
        project_id=current["project_id"]
    )
    db.add(tpl)
    db.commit()
    db.refresh(tpl)
    return tpl

@app.get("/cluster-templates")
def list_cluster_templates(current: Caller("template:list"), db: Session = Depends(get_db)):
    return db.scalars(_visible(select(ClusterTemplate), ClusterTemplate, current)).all()

@app.get("/cluster-templates/{tpl_id}")
def get_cluster_template(tpl_id: str, current: Caller("template:show"), db: Session = Depends(get_db)):
    tpl = db.get(ClusterTemplate, tpl_id)
    if not tpl or not owns(current, tpl.project_id):
        raise HTTPException(status_code=404, detail="Template not found")
    return tpl

@app.delete("/cluster-templates/{tpl_id}", status_code=204)
def delete_cluster_template(tpl_id: str, current: Caller("template:delete"), db: Session = Depends(get_db)):
    tpl = db.get(ClusterTemplate, tpl_id)
    if not tpl or not owns(current, tpl.project_id):
        raise HTTPException(status_code=404, detail="Template not found")
    if db.scalar(select(K8sCluster.id).where(or_(K8sCluster.template_id == tpl_id, K8sCluster.next_template_id == tpl_id)).limit(1)):
        raise HTTPException(status_code=409, detail="The template is used by a cluster")
    db.delete(tpl)
    db.commit()
    return None

def _usable(tpl_id: str, request: Request, current: dict, db: Session) -> ClusterTemplate:
    """A template of the caller whose image and flavors are there: they can be gone by now."""
    tpl = db.get(ClusterTemplate, tpl_id)
    if not tpl or not owns(current, tpl.project_id):
        raise HTTPException(status_code=400, detail="Invalid template_id")
    for flavor in dict.fromkeys((tpl.master_flavor, tpl.worker_flavor)):
        _there(request, "compute", "flavor", flavor)
    _there(request, "image", "image", tpl.image_id)
    return tpl

@app.post("/clusters", status_code=201)
def create_cluster(body: ClusterCreate, request: Request, current: Caller("cluster:create"), db: Session = Depends(get_db)):
    _usable(body.template_id, request, current, db)
    floating = _there(request, "network", "network", body.floating_network)["id"] if body.floating_network else None
    _check_quota(db, current["project_id"])
    cls = K8sCluster(
        id=f"cls-{uuid_hex(12)}",
        name=body.name,
        template_id=body.template_id,
        master_count=body.master_count or 1,
        worker_count=body.worker_count,
        network_id=body.network_id,
        floating_network=floating,
        min_workers=body.min_workers,
        max_workers=body.max_workers,
        service_lb=True,
        status="CREATING",
        project_id=current["project_id"],
    )
    _keep(cls, {name: secrets.token_urlsafe(24) for name in ("join", "admin", "agent")})
    key = cls.key_id
    try:
        db.add(cls)
        db.commit()
    except Exception:  # best-effort: the original error is re-raised after the key is removed
        _drop(key)
        raise
    db.refresh(cls)
    publish_event("cluster.create", _event(cls, current))
    return cluster_out(cls)

@app.get("/clusters")
def list_clusters(current: Caller("cluster:list"), db: Session = Depends(get_db)):
    clusters = db.scalars(_visible(select(K8sCluster), K8sCluster, current)).all()
    return [cluster_out(c) for c in clusters]

@app.get("/clusters/{cls_id}")
def get_cluster(cls_id: str, current: Caller("cluster:show"), db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(status_code=404, detail="Cluster not found")
    return cluster_out(cls)

@app.post("/clusters/{cls_id}/scale")
def scale_cluster(cls_id: str, body: ClusterScale, current: Caller("cluster:update"), db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(status_code=404, detail="Cluster not found")
    if cls.status != "ACTIVE":
        raise HTTPException(status_code=409, detail="Cluster must be ACTIVE to scale")
    if cls.max_workers and not cls.min_workers <= body.worker_count <= cls.max_workers:
        raise HTTPException(409, f"the autoscaler keeps {cls.min_workers} to {cls.max_workers} workers: change its limits, or switch it off")
    cls.worker_count, cls.scale_hold = body.worker_count, None
    cls.status, cls.status_reason, cls.scaling_since = "SCALING", None, datetime.datetime.utcnow()
    db.commit()
    db.refresh(cls)
    publish_event("cluster.update", _event(cls, current, change="workers"))
    return cluster_out(cls)

def _to_autoscale(cls_id: str, current: dict, db: Session) -> K8sCluster:
    cls = db.get(K8sCluster, cls_id, with_for_update=True)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(404, "Cluster not found")
    if not cls.agent_hash:
        raise HTTPException(409, "the cluster was made before clusters had an agent, which looks at the pods: make a new cluster")
    return cls

@app.put("/clusters/{cls_id}/autoscaler")
def set_cluster_autoscaler(cls_id: str, body: Autoscaler, current: Caller("cluster:update"), db: Session = Depends(get_db)):
    """The number of workers follows the pods from now on, between these two."""
    cls = _to_autoscale(cls_id, current, db)
    if not body.min_workers <= cls.worker_count <= body.max_workers:
        raise HTTPException(409, f"the cluster has {cls.worker_count} workers: scale it first, or choose limits around that")
    cls.min_workers, cls.max_workers, cls.scale_hold = body.min_workers, body.max_workers, None
    db.commit()
    return cluster_out(cls)

@app.delete("/clusters/{cls_id}/autoscaler")
def unset_cluster_autoscaler(cls_id: str, current: Caller("cluster:update"), db: Session = Depends(get_db)):
    """The cluster keeps the workers that it has now."""
    cls = _to_autoscale(cls_id, current, db)
    cls.min_workers = cls.max_workers = None
    db.commit()
    return cluster_out(cls)

def _services(db: Session, cls_id: str) -> list[K8sService]:
    return db.scalars(select(K8sService).where(K8sService.cluster_id == cls_id).order_by(K8sService.created_at, K8sService.id)).all()

@app.get("/clusters/{cls_id}/services")
def list_cluster_services(cls_id: str, current: Caller("cluster:show"), db: Session = Depends(get_db)):
    """Its Services of the type LoadBalancer."""
    cls = db.get(K8sCluster, cls_id)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(404, "Cluster not found")
    out = []
    for s in _services(db, cls_id):
        spec = json.loads(s.spec)
        out.append({"id": s.id, "namespace": s.namespace, "name": s.name, "address": s.address, "load_balancer_id": s.lb_id, "floating_network": s.floating_network,
                    "status": "DELETING" if s.gone else "ERROR" if s.reason else "ACTIVE" if s.address else "PENDING", "reason": s.reason or None,
                    "ports": [{"protocol": kind, "port": port, "node_port": node} for kind, port, node in spec["ports"]], "source_ranges": spec["sources"]})
    return out

def _volumes(db: Session, cls_id: str) -> list[K8sVolume]:
    return db.scalars(select(K8sVolume).where(K8sVolume.cluster_id == cls_id).order_by(K8sVolume.created_at, K8sVolume.id)).all()

@app.get("/clusters/{cls_id}/volumes")
def list_cluster_volumes(cls_id: str, current: Caller("cluster:show"), db: Session = Depends(get_db)):
    """The volumes that claims in the cluster asked for."""
    cls = db.get(K8sCluster, cls_id)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(status_code=404, detail="Cluster not found")
    return [{"id": v.id, "name": v.name, "claim": v.claim, "size_gb": v.size_gb, "created_at": v.created_at.isoformat() if v.created_at else None} for v in _volumes(db, cls_id)]

@app.get("/clusters/{cls_id}/nodes")
def list_cluster_nodes(cls_id: str, current: Caller("cluster:show"), db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(status_code=404, detail="Cluster not found")
    return [{"id": n.id, "name": n.name, "role": n.role, "status": _state(cls, n), "ip": n.ip, "version": n.version, "server_id": n.server_id,
             "template_id": n.template_id, "local_volumes": n.local_volumes, "created_at": n.created_at.isoformat() if n.created_at else None}
            for n in _nodes(db, cls_id)]

def _version(text: str | None) -> tuple[int, ...] | None:
    found = K3S_VERSION.fullmatch(text or "")
    return tuple(map(int, found.groups())) if found else None

def _to_roll(cls_id: str, current: dict, db: Session) -> tuple[K8sCluster, list[K8sNode]]:
    """A cluster whose nodes can be replaced now, locked."""
    cls = db.get(K8sCluster, cls_id, with_for_update=True)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(404, "Cluster not found")
    if cls.status != "ACTIVE":
        raise HTTPException(409, f"the cluster is {cls.status}, it has to be ACTIVE")
    if not cls.lb_id:
        raise HTTPException(409, "the cluster was made before its API had an address of its own: its nodes cannot be replaced, make a new cluster")
    return cls, _nodes(db, cls_id)

def _may_go(nodes: list[K8sNode], body: NodeReplace) -> None:
    if (local := [n.name for n in nodes if n.local_volumes]) and not body.delete_local_volumes:
        raise HTTPException(409, f"there are volumes on the disks of {', '.join(local)}, which would be lost: move the data, or say delete_local_volumes")

def _roll(cls: K8sCluster, status: str, change: str, current: dict, db: Session) -> dict:
    cls.status, cls.status_reason, cls.scaling_since = status, None, datetime.datetime.utcnow()
    db.commit()
    db.refresh(cls)
    publish_event("cluster.update", _event(cls, current, change=change))
    return cluster_out(cls)

@app.post("/clusters/{cls_id}/upgrade", status_code=202)
def upgrade_cluster(cls_id: str, body: ClusterUpgrade, request: Request, current: Caller("cluster:upgrade"), db: Session = Depends(get_db)):
    """Every node is replaced by one of another template, the masters first. After a failure the same call goes on where it stopped."""
    tpl = _usable(body.template_id, request, current, db)
    cls, nodes = _to_roll(cls_id, current, db)
    old = [n for n in nodes if n.template_id != tpl.id]
    if not old and cls.template_id == tpl.id:
        raise HTTPException(409, "every node is of this template already")
    if bad := [f"{n.name} is {state}" for n in nodes if (state := _state(cls, n)) not in ("READY", "DRAINING", "BUILDING")]:
        raise HTTPException(409, f"not every node is READY: {', '.join(bad)}")
    to, have = _version(tpl.k8s_version), sorted(v for n in nodes if (v := _version(n.version)))
    if not to or not have:
        raise HTTPException(409, "the K3s version of the template is not known: its image needs the property k3s_version" if not to else "the version of the nodes is not known")
    if to < have[-1]:
        raise HTTPException(409, f"{tpl.k8s_version} is older than what runs now")
    if to[0] != have[0][0] or to[1] > have[0][1] + 1:
        raise HTTPException(409, f"Kubernetes goes one minor version at a time: from {have[0][0]}.{have[0][1]} to {have[0][0]}.{have[0][1] + 1} first")
    _may_go(old, body)
    cls.next_template_id = tpl.id if cls.template_id != tpl.id else None
    return _roll(cls, "UPGRADING", "upgrade", current, db)

@app.post("/clusters/{cls_id}/nodes/{ref}/replace", status_code=202)
def replace_cluster_node(cls_id: str, ref: str, current: Caller("cluster:update"), body: NodeReplace = NodeReplace(), db: Session = Depends(get_db)):
    """A new server in place of this one, from the template of the cluster."""
    cls, nodes = _to_roll(cls_id, current, db)
    node = next((n for n in nodes if ref in (n.id, n.name)), None)
    if not node:
        raise HTTPException(404, "Node not found")
    if (state := _state(cls, node)) == "UNKNOWN":
        raise HTTPException(409, "the cluster does not say how its nodes are, so it could not let this one go")
    if node.role == "master":
        if cls.master_count == 1 and state == "NOT_READY":
            raise HTTPException(409, "it is the only master, and what the cluster knows is on it")
        if bad := [n.name for n in nodes if n.role == "master" and n is not node and _state(cls, n) == "NOT_READY"]:
            raise HTTPException(409, f"another master is not READY: {', '.join(bad)}")
    _may_go([node], body)
    node.replace = True
    return _roll(cls, "REPLACING", "replace", current, db)

@app.get("/clusters/{cls_id}/kubeconfig")
def get_cluster_kubeconfig(cls_id: str, current: Caller("cluster:kubeconfig"), db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(status_code=404, detail="Cluster not found")
    if cls.status not in ("ACTIVE", "SCALING", *ROLLING):
        raise HTTPException(status_code=409, detail="Cluster must be ACTIVE to get kubeconfig")

    master_ip, admin_token = cls.public_address or cls.api_address or cls.master_ip, cls.admin_token
    if cls.key_id:
        try:
            admin_token = json.loads(key_client.fetch_passphrase(cls.key_id))["admin"]
        except RuntimeError as exc:
            raise HTTPException(502, str(exc)) from None
    if not master_ip:
        raise HTTPException(status_code=409, detail="Cluster has no master address yet")
    # The certificate always has this name: with it, any address in front works.
    trust = f"certificate-authority-data: {cls.ca}\n    tls-server-name: kubernetes.default.svc" if cls.ca else "insecure-skip-tls-verify: true"
    yaml_kubeconfig = f"""apiVersion: v1
clusters:
- cluster:
    server: https://{master_ip}:6443
    {trust}
  name: {cls.name}
contexts:
- context:
    cluster: {cls.name}
    user: admin-{cls.name}
  name: {cls.name}-context
current-context: {cls.name}-context
kind: Config
users:
- name: admin-{cls.name}
  user:
    token: {admin_token}
"""
    return {"kubeconfig": yaml_kubeconfig}

@app.delete("/clusters/{cls_id}", status_code=202)
def delete_cluster(cls_id: str, current: Caller("cluster:delete"), volumes: bool = False, db: Session = Depends(get_db)):
    """`volumes`: those of its claims go too, with what is in them. They stay otherwise."""
    cls = db.get(K8sCluster, cls_id)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(status_code=404, detail="Cluster not found")
    cls.status = "DELETING"
    if volumes:
        cls.drop_volumes = True
    db.commit()
    return None

# Internal Endpoints
@app.get("/internal/k8s-engine/clusters", dependencies=[InternalAuth])
def internal_list_clusters(db: Session = Depends(get_db)):
    clusters = db.scalars(select(K8sCluster)).all()
    templates = {t.id: t for t in db.scalars(select(ClusterTemplate))}
    result = []
    for c in clusters:
        d = cluster_out(c)
        d["scaling_since"] = c.scaling_since.isoformat() if c.scaling_since else None
        d["worker_serial"] = c.worker_serial or 0
        d["key_id"] = c.key_id
        d["agent"] = bool(c.agent_hash)
        d |= {k: getattr(c, k) for k in ("lb_id", "pool_id", "floating_network")}
        d["service_lb"] = bool(c.service_lb)
        d["services"] = [{"id": s.id, "lb_id": s.lb_id, "floating_network": s.floating_network, "spec": json.loads(s.spec), "gone": s.gone, "applied": s.applied,
                          "rules": json.loads(s.rules or "[]")} for s in _services(db, c.id)] if c.service_lb else []
        d["drop_volumes"] = [v.id for v in _volumes(db, c.id)] if c.drop_volumes else []
        d["master_serial"] = c.master_serial or 0
        heard = _heard(c)

        def made_from(ref: str | None) -> dict:
            # A cluster of before does not follow its template: nobody checked what that says.
            tpl = templates[ref] if ref and c.agent_hash else None
            return {"image": tpl and tpl.image_id, "master_flavor": tpl and tpl.master_flavor, "worker_flavor": tpl and tpl.worker_flavor}
        d |= made_from(c.template_id)
        d["next"] = {"template_id": c.next_template_id, **made_from(c.next_template_id)} if c.next_template_id else None
        d["nodes"] = [{"id": n.id, "server_id": n.server_id, "role": n.role, "ip": n.ip, "ready": n.ready, "name": n.name, "drained": bool(n.drained),
                       "template_id": n.template_id, "replace": bool(n.replace), "surplus": bool(n.surplus), "kube_ready": n.kube_ready if heard else None,
                       "drain_since": n.drain_since.isoformat() if n.drain_since else None} for n in _nodes(db, c.id)]
        result.append(d)
    return result

class NodeCreateInternal(BaseModel):
    server_id: str
    role: str
    number: Optional[int] = None   # a worker service before 1.0.42 does not send it
    name: Optional[str] = None
    template_id: Optional[str] = None

def _step(cls: K8sCluster) -> None:
    """The time limit of an upgrade is for each step, not for all of it."""
    if cls.status in ROLLING:
        cls.scaling_since = datetime.datetime.utcnow()

@app.post("/internal/k8s-engine/clusters/{cls_id}/nodes", status_code=201, dependencies=[InternalAuth])
def internal_create_node(cls_id: str, body: NodeCreateInternal, db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id, with_for_update=True)
    if not cls:
        raise HTTPException(status_code=404, detail="Cluster not found")
    if body.role == "worker":
        serial = cls.worker_serial or 0
        cls.worker_serial = max(serial, body.number or serial + 1)
    else:
        cls.master_serial = max(cls.master_serial or 0, body.number or 1)
    _step(cls)
    node = K8sNode(cluster_id=cls_id, server_id=body.server_id, role=body.role, name=body.name, template_id=body.template_id, ready=False)
    db.add(node)
    db.commit()
    db.refresh(node)
    return {"id": node.id, "server_id": node.server_id, "role": node.role, "ready": node.ready}

@app.delete("/internal/k8s-engine/clusters/{cls_id}/nodes/{node_id}", status_code=204, dependencies=[InternalAuth])
def internal_delete_node(cls_id: str, node_id: str, db: Session = Depends(get_db)):
    node = db.get(K8sNode, node_id)
    if not node or node.cluster_id != cls_id:
        raise HTTPException(status_code=404, detail="Node not found")
    _step(db.get(K8sCluster, cls_id))
    db.delete(node)
    db.commit()
    return None

@app.post("/internal/k8s-engine/clusters/{cls_id}/nodes/{node_id}/drain", dependencies=[InternalAuth])
def internal_drain_node(cls_id: str, node_id: str, db: Session = Depends(get_db)):
    """The agent of the cluster moves the pods to other nodes; asked for again, the time that it has goes on."""
    node = db.get(K8sNode, node_id)
    if not node or node.cluster_id != cls_id:
        raise HTTPException(status_code=404, detail="Node not found")
    if not node.drain_since:   # how long the node before it took to come does not count
        node.drain_since = datetime.datetime.utcnow()
        if node.ready:   # one that never came goes because the time is up
            _step(db.get(K8sCluster, cls_id))
    db.commit()
    return {"status": "ok"}

@app.post("/internal/k8s-engine/clusters/{cls_id}/seal", dependencies=[InternalAuth])
def internal_seal_cluster(cls_id: str, db: Session = Depends(get_db)):
    """The tokens of a cluster of before go from the database to key-manager. One without a server gets an agent."""
    cls = db.get(K8sCluster, cls_id, with_for_update=True)
    if not cls:
        raise HTTPException(status_code=404, detail="Cluster not found")
    if not cls.key_id:
        tokens = {"join": cls.join_token, "admin": cls.admin_token}
        if not _nodes(db, cls_id):
            tokens["agent"] = secrets.token_urlsafe(24)
        _keep(cls, tokens)
        db.commit()
    return {"status": "ok"}

def _of_agent(cls_id: str, request: Request, db: Session = Depends(get_db)) -> K8sCluster:
    cls = db.get(K8sCluster, cls_id)
    if not (cls and token_matches(_hash(request.headers.get("X-Cluster-Agent", "")), cls.agent_hash or "")):
        raise HTTPException(status_code=401, detail="Invalid or missing token")
    return cls

@app.get("/internal/k8s-engine/clusters/{cls_id}/agent")
def internal_agent_program(cls: K8sCluster = Depends(_of_agent)):
    return Response(AGENT, media_type="text/x-python")

@app.get("/internal/k8s-engine/clusters/{cls_id}/csi")
def internal_csi_program(cls_id: str, request: Request, db: Session = Depends(get_db)):
    """For every node: it has no secret in it."""
    cls = db.get(K8sCluster, cls_id)
    if not cls or not any(token_matches(_hash(request.headers.get(name, "")), known or "") for name, known in (("X-Cluster-Agent", cls.agent_hash), ("X-Cluster-Token", cls.join_hash))):
        raise HTTPException(status_code=401, detail="Invalid or missing token")
    return Response(CSI, media_type="text/x-python")

class AgentNode(BaseModel):
    name: str = Field(max_length=253)
    ready: bool
    version: str = Field("", max_length=64)
    volumes: int = Field(0, ge=0)   # on its own disk

class AgentService(BaseModel):
    uid: str = Field(max_length=64)
    namespace: str = Field(max_length=253)
    name: str = Field(max_length=253)
    ports: list[tuple[str, int, int]] = Field(max_length=1000)   # protocol, port, port on every node
    sources: list[str] = Field([], max_length=1000)
    sticky: bool = False
    floating_network: Optional[str] = Field(None, max_length=255)
    on: Optional[list[str]] = Field(None, max_length=1000)   # only these nodes; null: all

class AgentScale(BaseModel):
    grow: int = Field(ge=0)          # so many workers more would have room for the pods that wait
    spare: Optional[str] = None      # a worker that is not needed
    size: Optional[list[float]] = Field(None, min_length=3, max_length=3)

class AgentReport(BaseModel):
    node: str = Field("", max_length=253)   # where the agent is
    nodes: Optional[list[AgentNode]] = Field(max_length=1000)   # null: the API server there does not answer
    emptied: list[str] = Field([], max_length=1000)
    drained: list[str] = Field([], max_length=1000)
    services: Optional[list[AgentService]] = Field(None, max_length=10000)   # null: an agent of before does not say
    scale: Optional[AgentScale] = None

def _hear_services(db: Session, cls: K8sCluster, said: Optional[list[AgentService]]) -> dict[str, dict]:
    """Writes down what the Services want, and says what they get."""
    if not cls.service_lb or cls.status == "DELETING":
        return {}
    rows = {(s.uid, s.floating_network): s for s in _services(db, cls.id) if not s.gone}
    for one in said or []:
        key, spec = (one.uid, one.floating_network), json.dumps(one.model_dump(include={"ports", "sources", "sticky", "on"}), sort_keys=True)
        if key not in rows:
            rows[key] = K8sService(cluster_id=cls.id, uid=one.uid, namespace=one.namespace, name=one.name, floating_network=one.floating_network, spec=spec, gone=False)
            db.add(rows[key])
        elif rows[key].spec != spec:
            rows[key].spec = spec
    if said is not None:
        for key in rows.keys() - {(one.uid, one.floating_network) for one in said}:
            rows.pop(key).gone = True
    return {uid: {"address": s.address, "reason": s.reason or None} for (uid, _), s in rows.items()}

def _follow_the_pods(db: Session, cls: K8sCluster, says: Optional[AgentScale], nodes: list[K8sNode]) -> Optional[int]:
    """One step of the autoscaler, and only when nothing else changes the cluster. The number that it wants, when that is another one."""
    if says and says.size and (size := json.dumps(says.size)) != cls.worker_size:
        cls.worker_size = size
    have = cls.worker_count
    if not says or cls.status != "ACTIVE" or cls.scale_hold and cls.scale_hold > datetime.datetime.utcnow():
        return None
    want = max(min(have + says.grow, cls.max_workers), have, cls.min_workers)
    if want == have and have > cls.min_workers and (spare := next((n for n in nodes if n.role == "worker" and n.name == says.spare and not n.drain_since), None)):
        spare.surplus, want = True, have - 1
    if want == have:
        return None
    cls.worker_count, cls.status, cls.status_reason, cls.scaling_since = want, "SCALING", None, datetime.datetime.utcnow()
    return want

@app.post("/internal/k8s-engine/clusters/{cls_id}/agent/sync")
def internal_agent_sync(body: AgentReport, cls: K8sCluster = Depends(_of_agent), db: Session = Depends(get_db)):
    """What the agent sees, and what it has to do: empty nodes that go, take masters out of etcd, and delete the nodes whose server is
    gone. Every master has an agent, and one of them has the work: not one on a master that goes, and another when it is silent."""
    if not (cls := db.get(K8sCluster, cls.id, with_for_update=True, populate_existing=True)):
        raise HTTPException(404, "Cluster not found")
    nodes, now = _nodes(db, cls.id), datetime.datetime.utcnow()
    stay = {n.name for n in nodes if n.role == "master" and not n.drain_since}
    if cls.agent_node in stay and cls.agent_node != body.node and cls.agent_seen_at and now - cls.agent_seen_at < SILENT / 2 \
            or body.node not in stay and stay and None not in stay or body.nodes is None:
        # K3s must not start again there once it is out of etcd. Not sooner: until then its vote counts.
        leaving = any(n.name == body.node and n.emptied for n in nodes)
        return {"version": AGENT_VERSION, "drain": [], "masters": [], "leave": [], "forget": [], "leaving": leaving}
    seen, ours, drain, masters, leave = {n.name: n for n in body.nodes}, set(), [], [], []
    for n in nodes:
        ours.add(n.name)
        there = seen.get(n.name)
        done = bool(n.drained or n.drain_since and (n.name in body.drained or not there))
        emptied = n.role == "master" and bool(n.emptied or n.drain_since and (n.name in body.emptied or now - n.drain_since > EMPTY))
        new = {"kube_ready": bool(there and there.ready) if n.ready else None, "version": there.version if there else n.version, "drained": done, "emptied": emptied,
               "local_volumes": there.volumes if there else n.local_volumes}
        if new != {k: getattr(n, k) for k in new}:   # not through the object: the worker can delete the row in the meantime
            db.execute(update(K8sNode).where(K8sNode.id == n.id).values(**new), execution_options={"synchronize_session": False})
        if n.drain_since and not done:
            (leave if emptied else drain).append(n.name)
            if n.role == "master" and not emptied:
                masters.append(n.name)
    cls.agent_seen_at, cls.agent_node = now, body.node
    services, scaled = _hear_services(db, cls, body.services), _follow_the_pods(db, cls, body.scale, nodes) if cls.max_workers else None
    mine = re.compile(rf"{re.escape(cls.name)}-{re.escape(cls.id[-6:])}-(worker|master)-\d+")   # a node that a user added stays
    forget = [name for name in seen if name not in ours and mine.fullmatch(name)]
    scale = {"size": json.loads(cls.worker_size) if cls.worker_size else None} if cls.max_workers else None
    db.commit()
    if scaled is not None:
        publish_event("cluster.update", _event(cls, change="autoscale"))
    return {"version": AGENT_VERSION, "drain": drain, "masters": masters, "leave": leave, "forget": forget, "services": services, "scale": scale}

# --- volumes: the driver on a master asks for what Kubernetes asks of it ---

def _store(cls: K8sCluster, method: str, path: str, body: dict | None = None) -> dict | None:
    """The answer of block-store, asked as a member of the project of the cluster. None: not there."""
    who = {"sub": f"k8s-cluster:{cls.id}", "username": "k8s-engine", "role": "member", "roles": ["member"], "project_id": cls.project_id, "scope_type": "project"}
    try:
        r = requests.request(method, f"{catalog.url('volume').rstrip('/')}/volumes{path}", json=body, headers=on_behalf_headers(who), timeout=70)
        said = r.json()
    except (requests.RequestException, catalog.CatalogError, ValueError) as exc:
        raise HTTPException(503, f"block-store is not reachable: {type(exc).__name__}") from None
    if r.status_code == 404 and method != "POST":
        return None
    if r.status_code >= 400:
        known = r.status_code < 500 and r.status_code not in (401, 403)   # those two are not about the token of the agent
        raise HTTPException(r.status_code if known else 502, str(said.get("detail") or "block-store refused it")[:500])
    return said

def _volume_out(db: Session, row: K8sVolume, v: dict) -> dict:
    on = next((a["server_id"] for a in v.get("attachments") or []), None)
    node = on and db.scalar(select(K8sNode.name).where(K8sNode.cluster_id == row.cluster_id, K8sNode.server_id == on))
    return {"id": row.id, "size_gb": v.get("size") or row.size_gb, "status": v["status"], "node": node}

class VolumeAsked(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    size_gb: int = Field(ge=1, le=1_000_000)
    volume_type: Optional[str] = Field(None, max_length=255)
    claim: Optional[str] = Field(None, max_length=510)

class VolumeNode(BaseModel):
    node: str = Field(max_length=253)

class VolumeSize(BaseModel):
    size_gb: int = Field(ge=1, le=1_000_000)

def _volume_row(vol_id: str, cls: K8sCluster = Depends(_of_agent), db: Session = Depends(get_db)) -> K8sVolume:
    row = db.get(K8sVolume, vol_id)
    if not row or row.cluster_id != cls.id:
        raise HTTPException(404, "Volume not found")
    return row

def _volume_now(cls: K8sCluster, row: K8sVolume) -> dict:
    if not (v := _store(cls, "GET", f"/{row.id}")):
        raise HTTPException(404, "Volume not found")
    return v

def _server_on(db: Session, cls: K8sCluster, name: str) -> str | None:
    return db.scalar(select(K8sNode.server_id).where(K8sNode.cluster_id == cls.id, K8sNode.name == name))

@app.post("/internal/k8s-engine/clusters/{cls_id}/volumes")
def internal_make_volume(body: VolumeAsked, cls: K8sCluster = Depends(_of_agent), db: Session = Depends(get_db)):
    """Asked again until the volume is `available`."""
    if cls.status == "DELETING":
        raise HTTPException(409, "the cluster is being deleted")
    row = db.scalar(select(K8sVolume).where(K8sVolume.cluster_id == cls.id, K8sVolume.name == body.name))
    if row and row.size_gb != body.size_gb:
        raise HTTPException(409, f"{body.name} is there with {row.size_gb} GB")
    v = _store(cls, "GET", f"/{row.id}") if row else None
    if row and not v:
        db.delete(row)
        db.flush()
    if not v:
        name = f"{cls.name}-{body.name}"
        try:
            v = _store(cls, "POST", "", {"name": name, "size_gb": body.size_gb, **({"volume_type": body.volume_type} if body.volume_type else {})})
        except HTTPException as exc:
            if exc.status_code != 409 or not (v := _store(cls, "GET", f"/{name}")) or v["size"] != body.size_gb:
                raise   # else it was made before, and the answer was lost
        row = K8sVolume(id=v["id"], cluster_id=cls.id, name=body.name, claim=body.claim, size_gb=body.size_gb)
        db.add(row)
        db.commit()
    if v["status"] == "error":   # the next time there is a new one
        _store(cls, "DELETE", f"/{row.id}")
    if v["status"] in ("error", "deleting"):
        raise HTTPException(502, f"volume {row.id} could not be made: {v.get('error_message') or v['status']}")
    return _volume_out(db, row, v)

@app.get("/internal/k8s-engine/clusters/{cls_id}/volumes/{vol_id}")
def internal_show_volume(row: K8sVolume = Depends(_volume_row), cls: K8sCluster = Depends(_of_agent), db: Session = Depends(get_db)):
    return _volume_out(db, row, _volume_now(cls, row))

@app.delete("/internal/k8s-engine/clusters/{cls_id}/volumes/{vol_id}")
def internal_drop_volume(vol_id: str, cls: K8sCluster = Depends(_of_agent), db: Session = Depends(get_db)):
    """202 until it is gone: a volume that could not be deleted stays known."""
    row = db.get(K8sVolume, vol_id)
    if not row or row.cluster_id != cls.id:
        return Response(status_code=204)
    if v := _store(cls, "GET", f"/{row.id}"):
        if v["status"] != "deleting":
            _store(cls, "DELETE", f"/{row.id}")
        return Response(status_code=202)
    db.delete(row)
    db.commit()
    return Response(status_code=204)

@app.post("/internal/k8s-engine/clusters/{cls_id}/volumes/{vol_id}/attach")
def internal_attach_volume(body: VolumeNode, row: K8sVolume = Depends(_volume_row), cls: K8sCluster = Depends(_of_agent), db: Session = Depends(get_db)):
    if not (server := _server_on(db, cls, body.node)):
        raise HTTPException(404, "Node not found")
    v = _volume_now(cls, row)
    if server not in [a["server_id"] for a in v.get("attachments") or []]:
        if v["status"] != "available":
            raise HTTPException(409, f"volume {row.id} is {v['status']}")
        _store(cls, "POST", f"/{row.id}/attach", {"server": server})
        v = _volume_now(cls, row)
    return _volume_out(db, row, v)

@app.post("/internal/k8s-engine/clusters/{cls_id}/volumes/{vol_id}/detach")
def internal_detach_volume(body: VolumeNode, row: K8sVolume = Depends(_volume_row), cls: K8sCluster = Depends(_of_agent), db: Session = Depends(get_db)):
    """Only from that node: by now another one can have it."""
    server, v = _server_on(db, cls, body.node), _volume_now(cls, row)
    if server and server in [a["server_id"] for a in v.get("attachments") or []]:
        _store(cls, "POST", f"/{row.id}/detach")
        v = _volume_now(cls, row)
    return _volume_out(db, row, v)

@app.post("/internal/k8s-engine/clusters/{cls_id}/volumes/{vol_id}/extend")
def internal_extend_volume(body: VolumeSize, row: K8sVolume = Depends(_volume_row), cls: K8sCluster = Depends(_of_agent), db: Session = Depends(get_db)):
    v = _volume_now(cls, row)
    if v["size"] < body.size_gb:
        if v["status"] != "available":
            raise HTTPException(409, f"volume {row.id} is {v['status']}: it can grow when no pod uses it")
        _store(cls, "POST", f"/{row.id}/extend", {"new_size": body.size_gb})
        v = _volume_now(cls, row)
    if row.size_gb != v["size"]:
        row.size_gb = v["size"]
        db.commit()
    return _volume_out(db, row, v)

class NodeReadyInternal(BaseModel):
    role: str
    ip: str
    node_name: Optional[str] = None
    ca: Optional[str] = Field(None, max_length=16384)

    @field_validator("ca")
    @classmethod
    def _a_certificate(cls, v: Optional[str]) -> Optional[str]:   # goes into the kubeconfig as it is
        if v is not None and not base64.b64decode(v, validate=True).startswith(b"-----BEGIN CERTIFICATE-----"):
            raise ValueError("not a certificate")
        return v

@app.post("/internal/k8s-engine/clusters/{cls_id}/ready")
def internal_node_ready(cls_id: str, body: NodeReadyInternal, request: Request, db: Session = Depends(get_db)):
    """Called by the VM itself, which only knows its cluster id, role and IP.

    Accepts the internal token (VMs of old clusters send it), the token of the agent, which only a master has, or the
    cluster's own `X-Cluster-Token`, which every node has: with an agent, that one is not enough for a master.
    """
    internal = _internal_token_matches(request, os.getenv("INTERNAL_TOKEN", ""))
    cls = db.get(K8sCluster, cls_id)
    shown, agent = request.headers.get("X-Cluster-Token", ""), request.headers.get("X-Cluster-Agent", "")
    if cls and cls.agent_hash and body.role == "master":
        known = token_matches(_hash(agent), cls.agent_hash)
    else:
        known = bool(cls) and (token_matches(_hash(shown), cls.join_hash) if cls.join_hash else token_matches(shown, cls.join_token or ""))
    if not internal and not known:
        raise HTTPException(status_code=401, detail="Invalid or missing token")
    if not cls:
        raise HTTPException(status_code=404, detail="Cluster not found")
    nodes = db.scalars(select(K8sNode).where(K8sNode.cluster_id == cls_id, K8sNode.role == body.role)).all()
    node = next((n for n in nodes if n.name and n.name == body.node_name), None) or next((n for n in nodes if not n.name and n.ip == body.ip), None) \
        or next((n for n in nodes if not n.name and not n.ready and not n.ip), None)   # a node of before has no name: the first that waits
    if not node:
        raise HTTPException(status_code=404, detail="No matching node")
    if cls.status == "CREATING" and body.role == "master" and not any(n.ready for n in nodes):
        cls.scaling_since = datetime.datetime.utcnow()   # the first one: the others get the full time from now
    node.ready = True
    node.ip = body.ip
    if body.role == "master":
        cls.master_ip = body.ip
        cls.ca = body.ca or cls.ca
    db.commit()
    return {"status": "ok"}

class ClusterStatusInternal(BaseModel):
    status: Optional[str] = None
    status_reason: Optional[str] = None
    master_ip: Optional[str] = None
    count_workers: bool = False   # the scale did not work out: the cluster has the workers that are there
    lb_id: Optional[str] = None
    pool_id: Optional[str] = None
    api_address: Optional[str] = None
    public_address: Optional[str] = None
    waiting: bool = False         # compute still makes a server: the time limit starts when that is done
    masters_done: bool = False    # every master is of the next template, which is that of the cluster from now on

@app.post("/internal/k8s-engine/clusters/{cls_id}/status", dependencies=[InternalAuth])
def internal_update_status(cls_id: str, body: ClusterStatusInternal, db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id, with_for_update=True)
    if not cls:
        raise HTTPException(status_code=404, detail="Cluster not found")
    if cls.status == "DELETING":   # asked for while the worker was at it; it sees that at its next pass
        return {"status": "ok"}
    if body.count_workers:
        cls.worker_count = db.scalar(select(func.count()).select_from(K8sNode).where(K8sNode.cluster_id == cls_id, K8sNode.role == "worker"))
    if body.status:
        cls.status = body.status
        cls.scaling_since = datetime.datetime.utcnow() if body.status in ("SCALING", "CREATING") else None
    if body.status_reason is not None:
        cls.status_reason = body.status_reason
    for field in ("master_ip", "lb_id", "pool_id", "api_address", "public_address"):
        if value := getattr(body, field):
            setattr(cls, field, value)
    if body.waiting and cls.status in ("CREATING", "SCALING", *ROLLING):
        cls.scaling_since = datetime.datetime.utcnow()
    if body.masters_done and cls.next_template_id:
        cls.template_id, cls.next_template_id, cls.worker_size = cls.next_template_id, None, None
        _step(cls)
    if body.status == "ACTIVE":
        db.execute(update(K8sNode).where(K8sNode.cluster_id == cls_id, or_(K8sNode.replace.is_(True), K8sNode.surplus.is_(True))).values(replace=False, surplus=False))
        if body.status_reason:
            cls.scale_hold = datetime.datetime.utcnow() + HOLD
    if body.status == "ACTIVE" and not cls.ready_at:
        cls.ready_at = datetime.datetime.utcnow()
    db.commit()
    if body.status and body.status_reason:
        publish_event("cluster.error", _event(cls, reason=body.status_reason))
    elif body.status == "ACTIVE":
        publish_event("cluster.update", _event(cls, change="active"))
    return {"status": "ok"}

class ServiceStatusInternal(BaseModel):
    lb_id: Optional[str] = None
    address: Optional[str] = None
    applied: Optional[str] = None
    rules: Optional[list[tuple[str, int, str]]] = None
    reason: Optional[str] = None   # "": nothing is wrong any more

def _service(cls_id: str, service_id: str, db: Session = Depends(get_db)) -> K8sService:
    row = db.get(K8sService, service_id)
    if not row or row.cluster_id != cls_id:
        raise HTTPException(404, "Service not found")
    return row

@app.post("/internal/k8s-engine/clusters/{cls_id}/services/{service_id}", dependencies=[InternalAuth])
def internal_update_service(body: ServiceStatusInternal, row: K8sService = Depends(_service), db: Session = Depends(get_db)):
    for field, value in body.model_dump(exclude_none=True).items():
        setattr(row, field, json.dumps(value) if field == "rules" else value)
    db.commit()
    return {"status": "ok"}

@app.delete("/internal/k8s-engine/clusters/{cls_id}/services/{service_id}", status_code=204, dependencies=[InternalAuth])
def internal_delete_service(row: K8sService = Depends(_service), db: Session = Depends(get_db)):
    db.delete(row)
    db.commit()

@app.delete("/internal/k8s-engine/clusters/{cls_id}", status_code=204, dependencies=[InternalAuth])
def internal_delete_cluster(cls_id: str, db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id)
    if not cls:
        raise HTTPException(status_code=404, detail="Cluster not found")
    for part in [*db.scalars(select(K8sNode).where(K8sNode.cluster_id == cls_id)), *_services(db, cls_id), *_volumes(db, cls_id)]:
        db.delete(part)
    db.flush()  # no relationship(): without this the cluster row can be deleted before its nodes (FK violation on Postgres)
    key, gone = cls.key_id, _event(cls)
    db.delete(cls)
    db.commit()
    _drop(key)
    publish_event("cluster.delete", gone)
    return None
