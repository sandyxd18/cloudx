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
from typing import Annotated, Optional
import requests
from fastapi import FastAPI, HTTPException, Depends, Request, Response
from pydantic import BaseModel, Field, field_validator
from shared.db import make_engine
from sqlalchemy import Column, String, Integer, DateTime, ForeignKey, Boolean, Text, func, select, update
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from shared import catalog, key_client, policy
from shared.auth_middleware import AUTH_API_URL, InternalAuth, _internal_token_matches
from shared.domain import check_domain_caps, lock_domain, owns, visible_projects
from shared.events import about
from shared.internal import internal_headers, token_matches
from shared.refs import path_ref
from shared.schema import require_schema

log = logging.getLogger("k8s-engine-api")
AGENT = (Path(__file__).parent / "agent.py").read_bytes()   # the program that runs on the master of every cluster
AGENT_VERSION = hashlib.sha256(AGENT).hexdigest()
SILENT = datetime.timedelta(seconds=60)   # an agent that says nothing for so long: how its nodes are is not known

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
    k8s_version = Column(String, default="v1.30.2+k3s1")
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
    drained = Column(Boolean)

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
    k8s_version: Optional[str] = "v1.30.2+k3s1"
    master_flavor: Optional[str] = "m1.medium"
    worker_flavor: Optional[str] = "m1.small"
    image_id: str
    network_driver: Optional[str] = "ovn"
    volume_driver: Optional[str] = "cloudx-csi"

class ClusterCreate(BaseModel):
    # part of the names of its servers, which are host names: `<name>-<6 of the id>-worker-<number>`
    name: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$", description="lower case letters, digits and `-`, at most 40")
    template_id: str
    master_count: Optional[int] = Field(1, ge=1, le=1, description="one master is made")
    worker_count: int = Field(2, ge=0, le=100)
    network_id: str

class ClusterScale(BaseModel):
    worker_count: int = Field(ge=0, le=100)

def _nodes(db: Session, cls_id: str) -> list[K8sNode]:
    """Oldest first."""
    nodes = db.scalars(select(K8sNode).where(K8sNode.cluster_id == cls_id)).all()
    return sorted(nodes, key=lambda n: (n.created_at or datetime.datetime.min, n.id))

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
        "ready_at": cls.ready_at.isoformat() if cls.ready_at else None,
    }

@app.post("/cluster-templates", status_code=201)
def create_cluster_template(body: TemplateCreate, request: Request, current: Caller("template:create"), db: Session = Depends(get_db)):
    for flavor in dict.fromkeys((body.master_flavor, body.worker_flavor)):
        _there(request, "compute", "flavor", flavor)
    tpl = ClusterTemplate(
        name=body.name,
        k8s_version=body.k8s_version,
        master_flavor=body.master_flavor,
        worker_flavor=body.worker_flavor,
        image_id=_there(request, "image", "image", body.image_id)["id"],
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
    if db.scalar(select(K8sCluster.id).where(K8sCluster.template_id == tpl_id).limit(1)):
        raise HTTPException(status_code=409, detail="The template is used by a cluster")
    db.delete(tpl)
    db.commit()
    return None

@app.post("/clusters", status_code=201)
def create_cluster(body: ClusterCreate, request: Request, current: Caller("cluster:create"), db: Session = Depends(get_db)):
    tpl = db.get(ClusterTemplate, body.template_id)
    if not tpl or not owns(current, tpl.project_id):
        raise HTTPException(status_code=400, detail="Invalid template_id")
    for flavor in dict.fromkeys((tpl.master_flavor, tpl.worker_flavor)):   # can be gone by now
        _there(request, "compute", "flavor", flavor)
    _there(request, "image", "image", tpl.image_id)
    _check_quota(db, current["project_id"])
    cls = K8sCluster(
        id=f"cls-{uuid_hex(12)}",
        name=body.name,
        template_id=body.template_id,
        master_count=body.master_count or 1,
        worker_count=body.worker_count,
        network_id=body.network_id,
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
    cls.worker_count = body.worker_count
    cls.status, cls.status_reason, cls.scaling_since = "SCALING", None, datetime.datetime.utcnow()
    db.commit()
    db.refresh(cls)
    publish_event("cluster.update", _event(cls, current, change="workers"))
    return cluster_out(cls)

@app.get("/clusters/{cls_id}/nodes")
def list_cluster_nodes(cls_id: str, current: Caller("cluster:show"), db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(status_code=404, detail="Cluster not found")
    heard = bool(cls.agent_seen_at and datetime.datetime.utcnow() - cls.agent_seen_at < SILENT)

    def state(n: K8sNode) -> str:
        if not n.ready:
            return "BUILDING"
        if n.drain_since:
            return "DRAINING"
        return "UNKNOWN" if not heard or n.kube_ready is None else "READY" if n.kube_ready else "NOT_READY"
    return [{"id": n.id, "name": n.name, "role": n.role, "status": state(n), "ip": n.ip, "version": n.version, "server_id": n.server_id,
             "created_at": n.created_at.isoformat() if n.created_at else None} for n in _nodes(db, cls_id)]

@app.get("/clusters/{cls_id}/kubeconfig")
def get_cluster_kubeconfig(cls_id: str, current: Caller("cluster:kubeconfig"), db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(status_code=404, detail="Cluster not found")
    if cls.status not in ("ACTIVE", "SCALING"):
        raise HTTPException(status_code=409, detail="Cluster must be ACTIVE to get kubeconfig")

    master_ip, admin_token = cls.master_ip, cls.admin_token
    if cls.key_id:
        try:
            admin_token = json.loads(key_client.fetch_passphrase(cls.key_id))["admin"]
        except RuntimeError as exc:
            raise HTTPException(502, str(exc)) from None
    if not master_ip:
        raise HTTPException(status_code=409, detail="Cluster has no master address yet")
    # The certificate has the address of the master and this name: with it, a floating IP in front works too.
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
def delete_cluster(cls_id: str, current: Caller("cluster:delete"), db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id)
    if not cls or not owns(current, cls.project_id):
        raise HTTPException(status_code=404, detail="Cluster not found")
    cls.status = "DELETING"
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
        # A cluster of before does not follow its template: nobody checked what that says.
        tpl = templates[c.template_id] if c.agent_hash else None
        d["image"], d["master_flavor"], d["worker_flavor"] = (tpl.image_id, tpl.master_flavor, tpl.worker_flavor) if tpl else (None, None, None)
        d["nodes"] = [{"id": n.id, "server_id": n.server_id, "role": n.role, "ip": n.ip, "ready": n.ready, "name": n.name, "drained": bool(n.drained),
                       "drain_since": n.drain_since.isoformat() if n.drain_since else None} for n in _nodes(db, c.id)]
        result.append(d)
    return result

class NodeCreateInternal(BaseModel):
    server_id: str
    role: str
    number: Optional[int] = None   # of a worker; a worker service before 1.0.42 does not send it
    name: Optional[str] = None

@app.post("/internal/k8s-engine/clusters/{cls_id}/nodes", status_code=201, dependencies=[InternalAuth])
def internal_create_node(cls_id: str, body: NodeCreateInternal, db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id, with_for_update=True)
    if not cls:
        raise HTTPException(status_code=404, detail="Cluster not found")
    if body.role == "worker":
        serial = cls.worker_serial or 0
        cls.worker_serial = max(serial, body.number or serial + 1)
    node = K8sNode(cluster_id=cls_id, server_id=body.server_id, role=body.role, name=body.name, ready=False)
    db.add(node)
    db.commit()
    db.refresh(node)
    return {"id": node.id, "server_id": node.server_id, "role": node.role, "ready": node.ready}

@app.delete("/internal/k8s-engine/clusters/{cls_id}/nodes/{node_id}", status_code=204, dependencies=[InternalAuth])
def internal_delete_node(cls_id: str, node_id: str, db: Session = Depends(get_db)):
    node = db.get(K8sNode, node_id)
    if not node or node.cluster_id != cls_id:
        raise HTTPException(status_code=404, detail="Node not found")
    db.delete(node)
    db.commit()
    return None

@app.post("/internal/k8s-engine/clusters/{cls_id}/nodes/{node_id}/drain", dependencies=[InternalAuth])
def internal_drain_node(cls_id: str, node_id: str, db: Session = Depends(get_db)):
    """The agent of the cluster moves the pods to other nodes; asked for again, the time that it has goes on."""
    node = db.get(K8sNode, node_id)
    if not node or node.cluster_id != cls_id:
        raise HTTPException(status_code=404, detail="Node not found")
    node.drain_since = node.drain_since or datetime.datetime.utcnow()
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

class AgentNode(BaseModel):
    name: str = Field(max_length=253)
    ready: bool
    version: str = Field("", max_length=64)

class AgentReport(BaseModel):
    nodes: list[AgentNode] = Field(max_length=1000)
    drained: list[str] = Field([], max_length=1000)

@app.post("/internal/k8s-engine/clusters/{cls_id}/agent/sync")
def internal_agent_sync(body: AgentReport, cls: K8sCluster = Depends(_of_agent), db: Session = Depends(get_db)):
    """What the agent sees, and what it has to do: empty nodes that go, and delete those whose server is gone."""
    seen, ours, drain = {n.name: n for n in body.nodes}, set(), []
    for n in _nodes(db, cls.id):
        ours.add(n.name)
        there = seen.get(n.name)
        done = bool(n.drained or n.drain_since and (n.name in body.drained or not there))
        new = {"kube_ready": bool(there and there.ready) if n.ready else None, "version": there.version if there else n.version, "drained": done}
        if new != {k: getattr(n, k) for k in new}:   # not through the object: the worker can delete the row in the meantime
            db.execute(update(K8sNode).where(K8sNode.id == n.id).values(**new), execution_options={"synchronize_session": False})
        if n.drain_since and not done:
            drain.append(n.name)
    db.execute(update(K8sCluster).where(K8sCluster.id == cls.id).values(agent_seen_at=datetime.datetime.utcnow()), execution_options={"synchronize_session": False})
    mine = re.compile(rf"{re.escape(cls.name)}-{re.escape(cls.id[-6:])}-worker-\d+")   # a node that a user added stays
    forget = [name for name in seen if name not in ours and mine.fullmatch(name)]
    db.commit()
    return {"version": AGENT_VERSION, "drain": drain, "forget": forget}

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
        cls.scaling_since = datetime.datetime.utcnow() if body.status == "SCALING" else None
    if body.status_reason is not None:
        cls.status_reason = body.status_reason
    if body.master_ip:
        cls.master_ip = body.master_ip
    if body.status == "ACTIVE" and not cls.ready_at:
        cls.ready_at = datetime.datetime.utcnow()
    db.commit()
    if body.status and body.status_reason:
        publish_event("cluster.error", _event(cls, reason=body.status_reason))
    elif body.status == "ACTIVE":
        publish_event("cluster.update", _event(cls, change="active"))
    return {"status": "ok"}

@app.delete("/internal/k8s-engine/clusters/{cls_id}", status_code=204, dependencies=[InternalAuth])
def internal_delete_cluster(cls_id: str, db: Session = Depends(get_db)):
    cls = db.get(K8sCluster, cls_id)
    if not cls:
        raise HTTPException(status_code=404, detail="Cluster not found")
    for n in db.scalars(select(K8sNode).where(K8sNode.cluster_id == cls_id)).all():
        db.delete(n)
    db.flush()  # no relationship(): without this the cluster row can be deleted before its nodes (FK violation on Postgres)
    key, gone = cls.key_id, _event(cls)
    db.delete(cls)
    db.commit()
    _drop(key)
    publish_event("cluster.delete", gone)
    return None
