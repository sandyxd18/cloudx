"""A SAML identity provider for the tests: pysaml2's own IdP with a fresh key, its metadata served at METADATA_URL,
and signed answers to the AuthnRequests auth-api sends (needs the xmlsec1 tool, like auth-api itself)."""
import base64
import datetime
import tempfile
import urllib.parse
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from saml2 import BINDING_HTTP_REDIRECT
from saml2.config import IdPConfig
from saml2.metadata import entity_descriptor
from saml2.saml import NAMEID_FORMAT_PERSISTENT, NAMEID_FORMAT_TRANSIENT, NameID
from saml2.server import Server

ENTITY = "https://saml.idp.test/realms/lab"
SSO_URL = "https://saml.idp.test/realms/lab/protocol/saml"
METADATA_URL = "https://saml.idp.test/realms/lab/protocol/saml/descriptor"
PASSWORD = "urn:oasis:names:tc:SAML:2.0:ac:classes:Password"


def _key_pair(folder: Path) -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "saml-idp-test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30)).sign(key, hashes.SHA256()))
    (folder / "key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
    (folder / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return str(folder / "key.pem"), str(folder / "cert.pem")


class Resp:
    def __init__(self, status_code, text):
        self.status_code, self.text = status_code, text


class FakeSamlIdP:
    def __init__(self, entity: str = ENTITY):
        self.entity = entity
        self.folder = Path(tempfile.mkdtemp(prefix="fake-saml-idp-"))
        self.key_file, self.cert_file = _key_pair(self.folder)
        self.down = False
        self.metadata_override: str | None = None

    def _config(self, sp_metadata: str | None = None) -> IdPConfig:
        conf = IdPConfig()
        conf.load({
            "entityid": self.entity, "key_file": self.key_file, "cert_file": self.cert_file,
            **({"metadata": {"inline": [sp_metadata]}} if sp_metadata else {}),
            "service": {"idp": {"endpoints": {"single_sign_on_service": [(SSO_URL, BINDING_HTTP_REDIRECT)]},
                                "policy": {"default": {"lifetime": {"minutes": 5}, "attribute_restrictions": None,
                                                       "name_form": "urn:oasis:names:tc:SAML:2.0:attrname-format:basic"}}}},
        })
        return conf

    def metadata(self) -> str:
        return str(entity_descriptor(self._config()))

    def get(self, url, **kw):
        if self.down:
            import requests
            raise requests.ConnectionError("down")
        if url != METADATA_URL:
            return Resp(404, "not found")
        return Resp(200, self.metadata_override if self.metadata_override is not None else self.metadata())

    def request_of(self, authorization_url: str, sp_metadata: str) -> tuple[str, str, str]:
        """(AuthnRequest ID, AssertionConsumerServiceURL, RelayState) of the browser redirect auth-api built."""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(authorization_url).query)
        parsed = Server(config=self._config(sp_metadata)).parse_authn_request(query["SAMLRequest"][0], BINDING_HTTP_REDIRECT)
        return parsed.message.id, parsed.message.assertion_consumer_service_url, query["RelayState"][0]

    def answer(self, authorization_url: str, sp_metadata: str, sp_entity: str, attributes: dict | None = None,
               name_id: str = "sub-alice", name_format: str = NAMEID_FORMAT_PERSISTENT, sign_response: bool = True,
               sign_assertion: bool = False, in_response_to: str | None = None, signer: "FakeSamlIdP | None" = None) -> str:
        """The base64 SAMLResponse the browser would POST to the ACS."""
        request_id, acs, _ = self.request_of(authorization_url, sp_metadata)
        attributes = {"preferred_username": ["alice"], "email": ["alice@idp.test"], "groups": ["team-a"]} \
            if attributes is None else attributes
        conf = self._config(sp_metadata)
        if signer is not None:   # same entity, another key: the signature does not match the metadata
            conf.key_file, conf.cert_file = signer.key_file, signer.cert_file
        server = Server(config=conf)
        fmt = NAMEID_FORMAT_TRANSIENT if name_format == "transient" else name_format
        resp = server.create_authn_response(attributes, in_response_to or request_id, acs, sp_entity,
                                            name_id=NameID(format=fmt, text=name_id), sign_response=sign_response,
                                            sign_assertion=sign_assertion, authn={"class_ref": PASSWORD})
        return base64.b64encode(str(resp).encode()).decode()
