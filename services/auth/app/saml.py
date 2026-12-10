"""The SAML side of SSO (pysaml2): the provider's metadata, the AuthnRequest, and the checks on its answer.

auth-api is the service provider. It does not sign requests and takes no encrypted assertions (no SP key to keep);
the answer must carry the provider's signature on the Response or on the Assertion, checked by the xmlsec1 tool
against the certificate in the provider's metadata. sso.py decides who the user is and what they get."""
import logging
import os
import shutil
import time

import requests
from fastapi import HTTPException
from saml2 import BINDING_HTTP_POST, BINDING_HTTP_REDIRECT
from saml2.client import Saml2Client
from saml2.config import SPConfig
from saml2.metadata import entity_descriptor
from saml2.saml import NAMEID_FORMAT_PERSISTENT, NAMEID_FORMAT_TRANSIENT

from . import sso
from .models import IdentityProvider

log = logging.getLogger(__name__)

TIMEOUT = 10
CACHE_SECONDS = 300
MAX_METADATA = 1024 * 1024

_metadata: dict[str, tuple[float, str]] = {}
_monotonic = time.monotonic


def _http_get(url, **kw):   # tests replace this
    return requests.get(url, **kw)


def reset() -> None:
    _metadata.clear()


def xmlsec_binary() -> str:
    path = os.getenv("AUTH_SAML_XMLSEC_BINARY", "").strip() or shutil.which("xmlsec1")
    if not path or not os.access(path, os.X_OK):
        raise HTTPException(status_code=503, detail="SAML sign-in needs the xmlsec1 tool on the auth-api hosts (apt install xmlsec1)")
    return path


def metadata_xml(idp: IdentityProvider) -> str:
    url = idp.discovery_url or ""
    hit = _metadata.get(url)
    if hit and hit[0] > _monotonic():
        return hit[1]
    try:
        r = _http_get(url, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"identity provider unreachable: {exc}") from exc
    if r.status_code != 200:
        raise HTTPException(status_code=502, detail=f"identity provider answered {r.status_code} for {url}")
    if len(r.text) > MAX_METADATA:
        raise HTTPException(status_code=502, detail="identity provider metadata is too large")
    _metadata[url] = (_monotonic() + CACHE_SECONDS, r.text)
    return r.text


def _config(idp: IdentityProvider, acs_urls: list[str], with_metadata: bool = True) -> SPConfig:
    conf = SPConfig()
    try:
        conf.load({
            "entityid": idp.client_id,
            "xmlsec_binary": xmlsec_binary(),
            **({"metadata": {"inline": [metadata_xml(idp)]}} if with_metadata else {}),
            "allow_unknown_attributes": True,
            "accepted_time_diff": 60,
            "service": {"sp": {
                "endpoints": {"assertion_consumer_service": [(u, BINDING_HTTP_POST) for u in acs_urls]},
                "allow_unsolicited": False,
                "authn_requests_signed": False,
                "want_response_signed": False,
                "want_assertions_signed": False,
                "want_assertions_or_response_signed": True,
                "name_id_format": [NAMEID_FORMAT_PERSISTENT],
                "name_id_format_allow_create": True,
            }},
        })
    except HTTPException:
        raise
    except Exception as exc:   # metadata pysaml2 cannot read
        raise HTTPException(status_code=502, detail=f"identity provider metadata unusable: {exc}") from exc
    return conf


def _client(idp: IdentityProvider, acs_urls: list[str]) -> Saml2Client:
    client = Saml2Client(_config(idp, acs_urls))
    try:
        services = client.metadata.single_sign_on_service(idp.issuer, BINDING_HTTP_REDIRECT)
    except Exception:  # best-effort: an entity missing from the metadata raises; it is the 502 just below
        services = []
    if not services:
        raise HTTPException(status_code=502, detail="the metadata does not describe this identity provider (issuer) "
                                                    "with a redirect sign-on service")
    return client


def sp_metadata(idp: IdentityProvider) -> str:
    """What the provider needs to know about CloudX (entity ID and ACS URLs), for import into the provider."""
    return str(entity_descriptor(_config(idp, sso.redirect_uris(idp), with_metadata=False)))


def authorization_url(idp: IdentityProvider, relay_state: str, acs_url: str) -> tuple[str, str]:
    """(URL to send the browser to, the AuthnRequest ID the answer must refer to)."""
    client = _client(idp, [acs_url])
    request_id, info = client.prepare_for_authenticate(entityid=idp.issuer, relay_state=relay_state,
                                                       binding=BINDING_HTTP_REDIRECT, assertion_consumer_service_url=acs_url)
    return dict(info["headers"])["Location"], request_id


def claims(idp: IdentityProvider, saml_response: str, request_id: str, acs_url: str) -> dict:
    """The checked identity: sub = the NameID, plus the attributes (one value -> a string, several -> a list)."""
    client = _client(idp, [acs_url])
    try:
        resp = client.parse_authn_request_response(saml_response, BINDING_HTTP_POST, {request_id: acs_url})
    except HTTPException:
        raise
    except Exception as exc:   # signature, unsolicited answer, audience, time, destination, malformed XML ...
        log.info("SAML answer of %s refused: %s: %s", idp.name, type(exc).__name__, exc)
        raise HTTPException(status_code=401, detail=f"the identity provider's answer was refused ({type(exc).__name__})") from exc
    if resp is None or resp.issuer() != idp.issuer:
        raise HTTPException(status_code=401, detail="the identity provider's answer was refused (issuer)")
    name_id = resp.name_id
    if name_id is None or not (name_id.text or "").strip():
        raise HTTPException(status_code=401, detail="the identity provider's answer has no NameID")
    if name_id.format == NAMEID_FORMAT_TRANSIENT:
        raise HTTPException(status_code=401, detail="the identity provider sent a transient NameID; "
                                                    "configure a persistent (or username) NameID for CloudX")
    out: dict = {k: (v[0] if len(v) == 1 else list(v)) for k, v in (resp.ava or {}).items() if v}
    out["sub"] = name_id.text.strip()
    return out
