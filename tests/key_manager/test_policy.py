"""Every route of key-manager is gated by the central policy; members of a project may use all of them by default."""
from tests.gates import route_actions
from tests.key_manager.conftest import bearer

A = bearer(project="p1", user="u1")

EXPECTED = {
    ("POST", "/secrets"): "key-manager:secret:create",
    ("GET", "/secrets"): "key-manager:secret:list",
    ("GET", "/secrets/{secret_id}"): "key-manager:secret:show",
    ("PUT", "/secrets/{secret_id}"): "key-manager:secret:update",
    ("GET", "/secrets/{secret_id}/payload"): "key-manager:secret:payload",
    ("DELETE", "/secrets/{secret_id}"): "key-manager:secret:delete",
    ("GET", "/secrets/{secret_id}/metadata"): "key-manager:secret:metadata",
    ("PUT", "/secrets/{secret_id}/metadata"): "key-manager:secret:metadata",
    ("POST", "/secrets/{secret_id}/metadata"): "key-manager:secret:metadata",
    ("GET", "/secrets/{secret_id}/metadata/{key}"): "key-manager:secret:metadata",
    ("PUT", "/secrets/{secret_id}/metadata/{key}"): "key-manager:secret:metadata",
    ("DELETE", "/secrets/{secret_id}/metadata/{key}"): "key-manager:secret:metadata",
    ("POST", "/containers"): "key-manager:container:create",
    ("GET", "/containers"): "key-manager:container:list",
    ("GET", "/containers/{container_id}"): "key-manager:container:show",
    ("DELETE", "/containers/{container_id}"): "key-manager:container:delete",
    ("POST", "/orders"): "key-manager:order:create",
    ("GET", "/orders"): "key-manager:order:list",
    ("GET", "/orders/{order_id}"): "key-manager:order:show",
    ("DELETE", "/orders/{order_id}"): "key-manager:order:delete",
    **{(method, f"/{kind}/{{{one}_id}}/acl"): action
       for kind, one in (("secrets", "secret"), ("containers", "container"))
       for method, action in (("GET", "key-manager:acl:show"), ("PUT", "key-manager:acl:set"),
                              ("POST", "key-manager:acl:set"), ("DELETE", "key-manager:acl:delete"))},
    **{(method, f"/{kind}/{{{one}_id}}/consumers"): action
       for kind, one in (("secrets", "secret"), ("containers", "container"))
       for method, action in (("POST", "key-manager:consumer:create"), ("GET", "key-manager:consumer:list"),
                              ("DELETE", "key-manager:consumer:delete"))},
}


def test_each_route_has_its_action(km):
    assert route_actions(km.main.app) == EXPECTED


def test_no_public_route_is_left_without_a_gate(km):
    gated = set(route_actions(km.main.app))
    open_ones = [(m, r.path) for r in km.main.app.routes for m in (getattr(r, "methods", None) or ())
                 if m not in ("HEAD", "OPTIONS") and (m, r.path) not in gated
                 and not r.path.startswith("/internal") and r.path not in ("/health", "/metrics", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc")]
    assert open_ones == []


def test_an_operator_can_take_the_payload_away_from_members(km, pfile):
    sid = km.client.post("/secrets", json={"name": "k", "payload": "x"}, headers=A).json()["id"]
    assert km.client.get(f"/secrets/{sid}/payload", headers=A).status_code == 200

    pfile.write('"key-manager:secret:payload": "role:admin"\n')

    denied = km.client.get(f"/secrets/{sid}/payload", headers=A)
    assert denied.status_code == 403 and denied.json() == {"detail": "Policy does not allow key-manager:secret:payload"}
    shown = km.client.get(f"/secrets/{sid}", headers=A)
    assert shown.status_code == 200 and shown.json()["payload"] is None   # show must not hand out what /payload refuses
    assert km.client.get(f"/secrets/{sid}/payload", headers=bearer(role="admin")).status_code == 200
    assert km.client.get(f"/secrets/{sid}", headers=bearer(role="admin")).json()["payload"] == "x"


def test_the_reader_role_cannot_write(km):
    reader = bearer(role="reader")
    assert km.client.post("/secrets", json={"name": "k", "payload": "x"}, headers=reader).status_code == 403
    assert km.client.post("/orders", json={"type": "key"}, headers=reader).status_code == 403
