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


def lookup_ports(ip: str | None) -> list[str]:
    """The ids of the ports that may have sent from this address, in any network (networking-api decides which); compute
    then names the one server that has one of them. [] when nothing is known."""
    if not ip:
        return []
    try:
        response = requests.get(f"{catalog.url('network').rstrip('/')}/internal/ports/by-address", params={"ip": ip},
                                headers=internal_headers(), timeout=5)
        if response.status_code == 404:
            return []
        response.raise_for_status()
        return list(response.json().get("ports", []))
    except (requests.RequestException, catalog.CatalogError, ValueError):
        return []


def forward(path: str, request: Request) -> Response:
    try:
        upstream_url = catalog.url("metadata").rstrip("/")
    except catalog.CatalogError as exc:
        return JSONResponse({"detail": f"metadata proxy upstream failed: {exc}"}, status_code=502)
    ip = source_ip(request)
    ports = lookup_ports(ip)
    headers = {"X-Forwarded-For": ip or "", **internal_headers()}
    if ports:   # compute answers only when exactly one live server has one of them
        headers["X-Port-ID"] = ",".join(ports)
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
