"""A certificate of a load balancer: what is taken, who sees the key, and when it can go."""
import datetime as dt

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def pair(name="www"):
    key, who, t = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]), dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(who).issuer_name(who).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(t).not_valid_after(t + dt.timedelta(days=9)).sign(key, hashes.SHA256()))
    return {"certificate_pem": cert.public_bytes(serialization.Encoding.PEM).decode(),
            "private_key_pem": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()}


def test_the_key_goes_to_the_node_only(lbs):
    lb, pem = lbs.alb(), pair()
    cert = lbs.ok("POST", f"/load-balancers/{lb['id']}/certificates", 201, name="c", **pem)
    assert "PRIVATE" not in str(cert)
    ls = lbs.ok("POST", f"/load-balancers/{lb['id']}/listeners", 201, name="s", protocol="HTTPS", protocol_port=443, certificate_id=cert["id"])
    assert ls["certificate_id"] == cert["id"] and "PRIVATE" not in str(ls) and "/var/lib" not in str(ls)
    (got,) = lbs.works()[0]["listeners"]
    assert got["ssl_cert_path"] == f"/var/lib/cloudx/lb/{lb['id']}/{cert['id']}.pem" and got["ssl_pem"] == f"{pem['certificate_pem']}\n{pem['private_key_pem']}"


def test_a_pair_that_haproxy_cannot_load_is_refused(lbs):
    lb, one, two = lbs.alb(), pair(), pair()
    for bad in ({**one, "certificate_pem": "x"}, {**one, "private_key_pem": "x"}, {**one, "private_key_pem": two["private_key_pem"]}):
        lbs.ok("POST", f"/load-balancers/{lb['id']}/certificates", 422, name="c", **bad)
    assert lbs.ok("GET", f"/load-balancers/{lb['id']}/certificates") == {"certificates": []}


def test_a_certificate_in_use_stays_and_a_listener_can_take_another(lbs):
    lb = lbs.alb()
    old, new = (lbs.ok("POST", f"/load-balancers/{lb['id']}/certificates", 201, name=n, **pair())["id"] for n in "ab")
    ls = lbs.ok("POST", f"/load-balancers/{lb['id']}/listeners", 201, name="s", protocol="HTTPS", protocol_port=443, certificate_id=old)
    lbs.ok("DELETE", f"/load-balancers/{lb['id']}/certificates/{old}", 409)
    lbs.ok("PUT", f"/listeners/{ls['id']}", 400, certificate_id=None)
    lbs.ok("PUT", f"/listeners/{ls['id']}", certificate_id=new)
    lbs.ok("DELETE", f"/load-balancers/{lb['id']}/certificates/{old}", 204)
    lbs.ok("DELETE", f"/load-balancers/{lb['id']}/certificates/{old}", 404)
