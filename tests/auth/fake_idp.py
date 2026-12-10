"""An OpenID Connect provider for tests, served through a patched `requests`: discovery, JWKS, the token endpoint
(authorization code with PKCE, device code) and the device authorization endpoint. Keys are RSA, tokens RS256."""
import base64
import hashlib
import time
import urllib.parse

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwk, jwt

ISSUER = "https://idp.test/realms/cloudx"


class Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body if body is not None else {}
        self.text = str(self._body)

    def json(self):
        return self._body


class FakeIdP:
    def __init__(self, issuer=ISSUER, client_id="cloudx", client_secret="kc-secret"):
        self.issuer, self.client_id, self.client_secret = issuer, client_id, client_secret
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "k1"
        self.codes: dict[str, dict] = {}      # code -> {claims, challenge, redirect_uri, nonce}
        self.devices: dict[str, dict] = {}    # device_code -> {claims or None}
        self.claims = {"sub": "sub-alice", "preferred_username": "alice", "email": "alice@idp.test", "groups": ["team-a"]}
        self.override: dict = {}              # claims forced into the next id_token (tests of bad tokens)
        self.sign_with = None                 # another key: a bad signature
        self.discovery_issuer = None          # a discovery document naming another issuer
        self.down = False
        self.calls: list[tuple[str, str]] = []

    # ── the provider's documents ──
    def discovery(self):
        base = self.issuer
        return {"issuer": self.discovery_issuer or self.issuer, "authorization_endpoint": f"{base}/protocol/openid-connect/auth",
                "token_endpoint": f"{base}/protocol/openid-connect/token", "jwks_uri": f"{base}/protocol/openid-connect/certs",
                "device_authorization_endpoint": f"{base}/protocol/openid-connect/auth/device",
                "id_token_signing_alg_values_supported": ["RS256"]}

    def jwks(self):
        pem = self.key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        k = jwk.construct(pem, "RS256").to_dict()
        k.update({"kid": self.kid, "use": "sig", "alg": "RS256"})
        return {"keys": [{key: (v.decode() if isinstance(v, bytes) else v) for key, v in k.items()}]}

    def id_token(self, nonce=None, **extra):
        now = int(time.time())
        claims = {"iss": self.issuer, "aud": self.client_id, "iat": now, "exp": now + 300, **self.claims, **extra}
        if nonce is not None:
            claims["nonce"] = nonce
        claims.update(self.override)
        key = self.sign_with or self.key
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        return jwt.encode(claims, pem, algorithm="RS256", headers={"kid": self.kid})

    # ── what a browser does at the provider ──
    def approve(self, authorization_url: str, claims: dict | None = None) -> tuple[str, str]:
        """The user signs in at the provider: returns (code, state) as the redirect would carry them."""
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(authorization_url).query))
        assert q["response_type"] == "code" and q["client_id"] == self.client_id and q["code_challenge_method"] == "S256"
        code = f"code-{len(self.codes) + 1}"
        self.codes[code] = {"claims": claims or dict(self.claims), "challenge": q["code_challenge"],
                            "redirect_uri": q["redirect_uri"], "nonce": q.get("nonce")}
        return code, q["state"]

    def approve_device(self, user_code: str, claims: dict | None = None) -> None:
        for d in self.devices.values():
            if d["user_code"] == user_code:
                d["claims"] = claims or dict(self.claims)

    # ── requests ──
    def get(self, url, **kw):
        self.calls.append(("get", url))
        if self.down:
            import requests
            raise requests.ConnectionError("idp down")
        if url.endswith("/.well-known/openid-configuration"):
            return Resp(200, self.discovery())
        if url.endswith("/certs"):
            return Resp(200, self.jwks())
        return Resp(404)

    def post(self, url, data=None, auth=None, **kw):
        self.calls.append(("post", url))
        if self.down:
            import requests
            raise requests.ConnectionError("idp down")
        if auth != (self.client_id, self.client_secret):
            return Resp(401, {"error": "invalid_client"})
        if url.endswith("/auth/device"):
            # like Keycloak with PKCE required on the client: the device request needs a challenge too
            if data.get("code_challenge_method") != "S256" or not data.get("code_challenge"):
                return Resp(400, {"error": "invalid_request", "error_description": "Missing parameter: code_challenge_method"})
            n = len(self.devices) + 1
            self.devices[f"dev-{n}"] = {"user_code": f"ABCD-{n:04d}", "claims": None, "polls": 0, "challenge": data["code_challenge"]}
            return Resp(200, {"device_code": f"dev-{n}", "user_code": f"ABCD-{n:04d}", "verification_uri": f"{self.issuer}/device",
                              "verification_uri_complete": f"{self.issuer}/device?user_code=ABCD-{n:04d}", "expires_in": 600, "interval": 5})
        if url.endswith("/token"):
            grant = data.get("grant_type")
            if grant == "authorization_code":
                c = self.codes.pop(data.get("code"), None)
                if c is None:
                    return Resp(400, {"error": "invalid_grant"})
                verifier = data.get("code_verifier", "")
                digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                if digest != c["challenge"] or data.get("redirect_uri") != c["redirect_uri"]:
                    return Resp(400, {"error": "invalid_grant"})
                saved, self.claims = self.claims, c["claims"]
                try:
                    return Resp(200, {"access_token": "at", "token_type": "Bearer", "id_token": self.id_token(c["nonce"])})
                finally:
                    self.claims = saved
            if grant == "urn:ietf:params:oauth:grant-type:device_code":
                d = self.devices.get(data.get("device_code"))
                if d is None:
                    return Resp(400, {"error": "expired_token"})
                verifier = data.get("code_verifier", "")
                if base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode() != d["challenge"]:
                    return Resp(400, {"error": "invalid_grant", "error_description": "PKCE verification failed"})
                if d["claims"] is None:
                    return Resp(400, {"error": "authorization_pending"})
                saved, self.claims = self.claims, d["claims"]
                try:
                    return Resp(200, {"access_token": "at", "token_type": "Bearer", "id_token": self.id_token()})
                finally:
                    self.claims = saved
        return Resp(404)
