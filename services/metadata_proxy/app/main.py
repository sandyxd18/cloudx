from shared.config import load_service_config
load_service_config("metadata-proxy")

from urllib.parse import quote

import requests
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from shared import catalog
from shared.internal import internal_headers

from .paths import allowed_path

app = FastAPI(title="CloudX metadata-proxy", version="1.0.0")


@app.get("/health")
def health():
    return {"status": "ok", "service": "metadata-proxy"}


def source_ip(request: Request) -> str | None:
    peer = request.client.host if request.client else None
    forwarded = request.headers.get("X-Forwarded-For")
    # only a local forwarder (haproxy/ns-proxy) may speak for the VM; take its last hop
    if forwarded and peer and (peer.startswith("127.") or peer == "::1"):
        return forwarded.split(",")[-1].strip()
    return peer


def lookup_ports(ip: str | None) -> list[dict]:
    """The ports of instances that hold this address (more than one when projects reuse an address range)."""
    if not ip:
        return []
    try:
        response = requests.get(f"{catalog.url('network').rstrip('/')}/ports", headers=internal_headers(), timeout=5)
        response.raise_for_status()
        return [port for port in response.json().get("items", [])
                if ip in {port.get("fixed_ip"), port.get("ip_address")} and port.get("device_id")]
    except (requests.RequestException, catalog.CatalogError):
        return []


def lookup_port(ip: str | None) -> dict:
    ports = lookup_ports(ip)
    return ports[0] if len(ports) == 1 else {}


def forward(path: str, request: Request) -> Response:
    try:
        upstream_url = catalog.url("metadata").rstrip("/")
    except catalog.CatalogError as exc:
        return JSONResponse({"detail": f"metadata proxy upstream failed: {exc}"}, status_code=502)
    ip = source_ip(request)
    ports = lookup_ports(ip)
    if len(ports) > 1:
        # The address alone does not say which VM is asking: nothing is served.
        return JSONResponse({"detail": "metadata path not found"}, status_code=404)
    port = ports[0] if ports else {}
    headers = {"X-Forwarded-For": ip or "", **internal_headers()}
    if port.get("id"):
        headers["X-Port-ID"] = port["id"]
    if port.get("device_id"):
        headers["X-Instance-ID"] = port["device_id"]
    try:
        # No query string: who the VM is comes from its source address and port, never from what the VM sends.
        upstream = requests.get(f"{upstream_url}/{quote(path, safe='/')}", headers=headers, timeout=10)
    except requests.RequestException as exc:
        return JSONResponse({"detail": f"metadata proxy upstream failed: {exc}"}, status_code=502)
    return Response(content=upstream.content, status_code=upstream.status_code, media_type=upstream.headers.get("content-type"))


@app.api_route("/{path:path}", methods=["GET"])
def proxy(path: str, request: Request):
    if not allowed_path(path):
        return JSONResponse({"detail": "metadata path not found"}, status_code=404)
    return forward(path, request)
