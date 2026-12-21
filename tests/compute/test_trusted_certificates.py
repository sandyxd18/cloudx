"""trusted_image_certificates (as in Nova): the key-manager certificates a server trusts for its image. compute-api
checks that the caller may read each, keeps the list on the server and hands it to whoever reads the image: block-store
for the root volume, compute-worker for rebuild and rescue. Without a list the cloud's default_trusted_certificate_ids
apply."""
import pytest

from shared import key_client
from tests.compute.test_multi_create import cloud, env  # noqa: F401  (fixtures)
from tests.compute.test_server_group_ownership import OTHER, OWNER

CERTS = {"mine": "p-owner", "theirs": "p-other"}


@pytest.fixture
def km(monkeypatch, cloud):  # noqa: F811
    read = []

    def read_certificate(cert_id):
        read.append(cert_id)
        if cert_id == "down":
            raise key_client.CertificateError("key-manager unreachable while reading certificate down", unavailable=True)
        if cert_id not in CERTS:
            raise key_client.CertificateError(f"certificate {cert_id} not found")
        return {"id": cert_id, "pem": "PEM", "project_id": CERTS[cert_id]}

    monkeypatch.setattr(key_client, "read_certificate", read_certificate)
    CERTS["mine"] = OWNER["project_id"]
    CERTS["theirs"] = OTHER["project_id"]
    sent = []
    from services.compute.app import clients
    original = clients.block_post
    monkeypatch.setattr(clients, "block_post", lambda path, payload: sent.append(payload) or original(path, payload))
    return type("Km", (), {"read": read, "sent": sent})()


def server_row(env, name="web"):  # noqa: F811
    with env.svc.SessionLocal() as db:
        return db.query(env.svc.Server).filter_by(name=name).one()


def test_the_list_goes_with_the_root_volume_and_stays_on_the_server(cloud, km, env):  # noqa: F811
    r = cloud.create(trusted_image_certificates=["mine"])

    assert r.status_code == 201, r.text
    assert r.json()["trusted_image_certificates"] == ["mine"]
    assert km.sent[0]["trusted_image_certificates"] == ["mine"]
    assert server_row(env).trusted_image_certificates == ["mine"]


def test_several_servers_share_the_list(cloud, km):  # noqa: F811
    r = cloud.create(trusted_image_certificates=["mine"], min_count=2)

    assert r.status_code == 201, r.text
    assert [p["trusted_image_certificates"] for p in km.sent] == [["mine"], ["mine"]]
    assert km.read == ["mine"]   # checked once per request


@pytest.mark.parametrize("cert, code, word", [("theirs", 400, "not found"), ("nope", 400, "not found"),
                                              ("down", 503, "unreachable")])
def test_a_certificate_the_caller_cannot_read_is_refused(cloud, km, cert, code, word):  # noqa: F811
    r = cloud.create(trusted_image_certificates=["mine", cert])

    assert r.status_code == code, r.text
    assert word in r.json()["detail"]
    assert cloud.rows() == {} and km.sent == [] and cloud.claims == set()


def test_at_most_50(cloud, km):  # noqa: F811
    assert cloud.create(trusted_image_certificates=[f"c{i}" for i in range(51)]).status_code == 422


def test_without_a_list_the_clouds_default_applies_unchecked(cloud, km, env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("DEFAULT_TRUSTED_CERTIFICATE_IDS", "root-a, root-b")

    r = cloud.create()

    assert r.status_code == 201, r.text
    assert km.sent[0]["trusted_image_certificates"] == ["root-a", "root-b"] and km.read == []
    assert server_row(env).trusted_image_certificates == ["root-a", "root-b"]


def test_without_any_list_nothing_is_sent(cloud, km, env, monkeypatch):  # noqa: F811
    monkeypatch.delenv("DEFAULT_TRUSTED_CERTIFICATE_IDS", raising=False)

    r = cloud.create()

    assert r.status_code == 201
    assert "trusted_image_certificates" not in km.sent[0]
    assert server_row(env).trusted_image_certificates is None


def test_a_boot_volume_with_a_list_is_refused(cloud, km):  # noqa: F811
    """The volume was made already: nothing would check its image."""
    r = cloud.create(image=None, boot_volume="data", trusted_image_certificates=["mine"])

    assert r.status_code == 400 and "boot volume" in r.json()["detail"]


# ── rebuild and rescue ────────────────────────────────────────────────────────

def _settle(env, name="web"):  # noqa: F811
    with env.svc.SessionLocal() as db:
        db.query(env.svc.Server).filter_by(name=name).one().status = "ACTIVE"
        db.commit()


def test_rescue_uses_the_servers_list(cloud, km, env):  # noqa: F811
    assert cloud.create(trusted_image_certificates=["mine"]).status_code == 201
    _settle(env)
    cloud.casts.clear()

    r = cloud.client.post("/servers/web/rescue", json={})

    assert r.status_code == 200, r.text
    assert cloud.casts[-1][0] == "rescue" and cloud.casts[-1][1]["trusted_image_certificates"] == ["mine"]


def test_a_rebuild_keeps_the_list_unless_it_names_a_new_one(cloud, km, env):  # noqa: F811
    assert cloud.create(trusted_image_certificates=["mine"]).status_code == 201
    _settle(env)

    assert cloud.client.post("/servers/web/rebuild", json={"image": "cirros"}).status_code == 200
    assert cloud.casts[-1][1]["trusted_image_certificates"] == ["mine"]
    _settle(env)
    CERTS["mine2"] = OWNER["project_id"]
    r = cloud.client.post("/servers/web/rebuild", json={"image": "cirros", "trusted_image_certificates": ["mine2"]})

    assert r.status_code == 200, r.text
    assert cloud.casts[-1][1]["trusted_image_certificates"] == ["mine2"]
    assert server_row(env).trusted_image_certificates == ["mine2"]


@pytest.mark.parametrize("empty", [None, []])
def test_a_rebuild_with_an_empty_list_drops_the_servers_list_as_nova_does(cloud, km, env, monkeypatch, empty):  # noqa: F811
    assert cloud.create(trusted_image_certificates=["mine"]).status_code == 201
    _settle(env)

    r = cloud.client.post("/servers/web/rebuild", json={"image": "cirros", "trusted_image_certificates": empty})

    assert r.status_code == 200, r.text
    assert server_row(env).trusted_image_certificates is None
    assert not cloud.casts[-1][1].get("trusted_image_certificates")


def test_a_rebuild_with_an_empty_list_falls_back_to_the_clouds_default(cloud, km, env, monkeypatch):  # noqa: F811
    assert cloud.create(trusted_image_certificates=["mine"]).status_code == 201
    _settle(env)
    monkeypatch.setenv("DEFAULT_TRUSTED_CERTIFICATE_IDS", "cloud-root")

    r = cloud.client.post("/servers/web/rebuild", json={"image": "cirros", "trusted_image_certificates": None})

    assert r.status_code == 200, r.text
    assert server_row(env).trusted_image_certificates == ["cloud-root"]
    assert cloud.casts[-1][1]["trusted_image_certificates"] == ["cloud-root"]


def test_a_rebuild_with_a_certificate_of_another_project_changes_nothing(cloud, km, env):  # noqa: F811
    assert cloud.create(trusted_image_certificates=["mine"]).status_code == 201
    _settle(env)
    casts = len(cloud.casts)

    r = cloud.client.post("/servers/web/rebuild", json={"image": "cirros", "trusted_image_certificates": ["theirs"]})

    assert r.status_code == 400
    assert len(cloud.casts) == casts and server_row(env).status == "ACTIVE"
    assert server_row(env).trusted_image_certificates == ["mine"]
