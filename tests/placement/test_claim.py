import importlib

from fastapi.testclient import TestClient


def test_claim_picks_fitting_node_honours_filters_and_releases(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'claim.sqlite'}")
    import services.placement.app.main as m

    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    from shared.auth_middleware import require_internal
    m.app.dependency_overrides[require_internal] = lambda: None
    c = TestClient(m.app)

    for name, ram in (("small", 2048), ("big", 16384)):
        assert c.post("/internal/resource_providers", json={"name": name}).status_code == 201
        inv = {"VCPU": {"total": 4, "max_unit": 4, "allocation_ratio": 2.0},
               "MEMORY_MB": {"total": ram, "max_unit": ram, "allocation_ratio": 1.0}}
        assert c.put(f"/internal/resource_providers/{name}/inventories", json={"inventories": inv}).status_code == 200

    def claim(cid, **kw):
        return c.post("/internal/claim", json={"consumer_uuid": cid, "project_id": "p", "resources": {"VCPU": 2, "MEMORY_MB": 1024}, **kw})

    assert claim("a").json()["host"] == "big"                                  # most free RAM
    assert claim("b", exclude_hosts=["big"]).json()["host"] == "small"         # anti-affinity
    assert claim("c", only_hosts=["small"]).json()["host"] == "small"          # affinity
    assert claim("d", only_hosts=["small"]).status_code == 409                 # small RAM exhausted
    assert c.delete("/internal/allocations/b").status_code == 204
    assert claim("d", only_hosts=["small"]).json()["host"] == "small"          # freed capacity is reusable


def test_claim_answers_409_when_every_node_is_filtered_out_and_503_only_without_inventory(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'claim409.sqlite'}")
    import services.placement.app.main as m

    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    from shared.auth_middleware import require_internal
    m.app.dependency_overrides[require_internal] = lambda: None
    c = TestClient(m.app)
    body = {"consumer_uuid": "x", "project_id": "p", "resources": {"VCPU": 1, "MEMORY_MB": 256}}

    assert c.post("/internal/resource_providers", json={"name": "n1"}).status_code == 201
    assert c.post("/internal/claim", json=body).status_code == 503              # nothing reports inventory yet

    inv = {"VCPU": {"total": 4, "max_unit": 4, "allocation_ratio": 1.0},
           "MEMORY_MB": {"total": 4096, "max_unit": 4096, "allocation_ratio": 1.0}}
    assert c.put("/internal/resource_providers/n1/inventories", json={"inventories": inv}).status_code == 200
    # anti-affinity excluded the only node: that is "no valid host", not "no inventory"
    assert c.post("/internal/claim", json={**body, "exclude_hosts": ["n1"]}).status_code == 409
    assert c.post("/internal/claim", json={**body, "only_hosts": ["elsewhere"]}).status_code == 409


def test_whoever_claims_waits_for_the_one_before_it(monkeypatch, tmp_path):
    """Servers that are made at the same moment were all given the same free memory. SQLite has no row locks, so this looks at what is
    asked: the nodes are locked before anything is read of what is free on them."""
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'lock.sqlite'}")
    import services.placement.app.main as m
    from sqlalchemy import event

    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    from shared.auth_middleware import require_internal
    m.app.dependency_overrides[require_internal] = lambda: None
    c = TestClient(m.app)
    c.post("/internal/resource_providers", json={"name": "n1"})
    c.put("/internal/resource_providers/n1/inventories", json={"inventories": {"MEMORY_MB": {"total": 4096, "max_unit": 4096, "allocation_ratio": 1.0}}})
    asked = []

    @event.listens_for(m.SessionLocal, "do_orm_execute")
    def note(state):
        asked.append((str(state.statement).split("FROM ")[1].split()[0], state.statement._for_update_arg is not None))

    assert c.post("/internal/claim", json={"consumer_uuid": "a", "project_id": "p", "resources": {"MEMORY_MB": 1024}}).status_code == 200
    assert asked[0] == ("placement_resource_providers", True), asked

    asked.clear()
    with m.SessionLocal() as db:
        rp = db.scalar(m.select(m.ResourceProvider)).uuid
        asked.clear()
        m.create_allocations(m.AllocationIn(consumer_uuid="b", project_id="p", allocations={rp: {"resources": {"MEMORY_MB": 1024}}}), None, db)
    assert asked[0] == ("placement_resource_providers", True), asked


def test_a_server_that_changes_its_size_where_it_is_needs_room_for_the_difference_only(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'size.sqlite'}")
    import services.placement.app.main as m

    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    from shared.auth_middleware import require_internal
    m.app.dependency_overrides[require_internal] = lambda: None
    c = TestClient(m.app)
    c.post("/internal/resource_providers", json={"name": "n1"})

    def node(vcpus, ram):
        inv = {"VCPU": {"total": vcpus, "max_unit": vcpus, "allocation_ratio": 1.0}, "MEMORY_MB": {"total": ram, "max_unit": ram, "allocation_ratio": 1.0}}
        assert c.put("/internal/resource_providers/n1/inventories", json={"inventories": inv}).status_code == 200

    def size(cid, vcpus, ram):
        return c.post("/internal/claim", json={"consumer_uuid": cid, "project_id": "p", "only_hosts": ["n1"],
                                               "resources": {"VCPU": vcpus, "MEMORY_MB": ram}}).status_code
    node(8, 2048)
    assert size("a", 2, 1024) == size("b", 1, 512) == 200
    assert size("a", 2, 1536) == 200                                           # 512 were free
    assert size("a", 2, 1600) == 409
    node(2, 1024)                                                              # there is more on the node than it has now
    assert size("a", 2, 1537) == 409
    assert size("a", 1, 512) == 200
