"""billing-worker: tells billing-api every few minutes which resources there are, and asks for the invoices.

It keeps nothing: billing-api finds out what changed. So it can run on every controller, and one that finds a kind
freshly collected by another leaves it alone. A round that fails loses nothing either, the next one covers its time.
"""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("billing-worker")

import logging
import os
import random
import time
from datetime import datetime, timezone
from typing import Callable, NamedTuple

import requests
from shared import catalog, servers
from shared.internal import internal_headers

log = logging.getLogger("billing-worker")

INTERVAL = max(int(os.getenv("BILLING_INTERVAL", "300")), 60)   # seconds between two collections
BUCKET_INTERVAL = max(3600, INTERVAL)   # a bucket in use changes all the time, and each change is a row
INVOICE_GENERATION_DAY = int(os.getenv("INVOICE_GENERATION_DAY", "1"))  # from this day on the last month is invoiced
CLEANUP_DAYS = int(os.getenv("CLEANUP_DAYS", "90"))
GIB = 2 ** 30

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


def _billing_api() -> str:
    return catalog.url("billing").rstrip("/")


def _request(method: str, url: str, **kw) -> requests.Response:
    return requests.request(method, url, headers=internal_headers(), **kw)


# ── what a resource uses ──────────────────────────────────────────────────────
# {type: amount}; {} = nothing now; None = its state does not tell, so it stays as it was

def _server(s: dict) -> dict:
    """CPU and memory of the host. PAUSED, MIGRATING, RESIZE, REBOOT and the like hold them; the volumes count for themselves."""
    if s["status"] in ("BUILD", "SHUTOFF", "SUSPENDED", "SHELVED", "SHELVED_OFFLOADED", "ERROR", "DELETING", "DELETED"):
        return {}
    return {"vcpu": s["vcpus"], "ram": s["ram_mb"] / 1024}


def _sized(rtype: str) -> Callable[[dict], dict | None]:
    def usage(r: dict) -> dict | None:
        if r["status"].startswith("error"):   # a volume that failed to grow is there, one that failed to be made is not
            return None
        return {} if r["status"] in ("creating", "deleting") else {rtype: r["size_gb"]}
    return usage


_volume = _sized("volume")


def _floating_ip(f: dict) -> dict:
    return {"floating_ip": 1} if f.get("port_id") else {}


def _load_balancer(lb: dict) -> dict | None:
    if lb.get("provisioning_status") != "ACTIVE":
        return None if lb.get("provisioning_status") in ("PENDING_UPDATE", "ERROR") else {}
    kind = str(lb.get("lb_type") or "").lower()
    return {f"load_balancer_{kind}" if kind in ("alb", "nlb") else "load_balancer": 1}


def _image(i: dict) -> dict | None:
    return {"image": round(i["size"] / GIB, 4)} if i["status"] == "ACTIVE" else None


def _bucket(b: dict) -> dict:
    return {"object_storage": round(b["bytes"] / GIB, 2)}


def _container(c: dict) -> dict:
    return {"container_vcpu": c["cpu"], "container_ram": c["memory_mb"] / 1024} if c["status"] == "running" else {}


def _lease(x: dict) -> dict:
    """The places that no server has: nobody else can use them. They cost what a server there would."""
    return {"vcpu": x["vcpus"], "ram": x["ram_mb"] / 1024}


class Kind(NamedTuple):
    service: str
    path: str
    usage: Callable[[dict], dict | None]
    interval: int = INTERVAL


KINDS = {
    "server": Kind("compute", "", _server),
    "volume": Kind("volume", "/volumes?all_tenants=true", _volume),
    "snapshot": Kind("volume", "/internal/snapshots", _sized("snapshot")),
    "backup": Kind("volume", "/internal/backups", _sized("backup")),
    "floating_ip": Kind("network", "/floating-ips?all_tenants=true", _floating_ip),
    "load_balancer": Kind("load-balancer", "/load-balancers?all_tenants=true", _load_balancer),
    "image": Kind("image", "/internal/images", _image),
    "bucket": Kind("object-store", "/internal/buckets", _bucket, BUCKET_INTERVAL),
    "share": Kind("file-store", "/internal/shares", _sized("share")),
    "container": Kind("container", "/internal/containers", _container),
    "lease": Kind("reservation", "/internal/leases", _lease),
}


# ── collections ──────────────────────────────────────────────────────────────

def _listing(kind: Kind) -> list[dict]:
    """Every resource of a kind. Raises when the answer is not a complete list: what is missing would count as deleted."""
    url = catalog.url(kind.service).rstrip("/")
    if kind.service == "compute":
        return servers.all_servers(url)
    r = _request("GET", url + kind.path, timeout=60)
    r.raise_for_status()
    data = r.json()
    items = data.get("items", data.get("load_balancers")) if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError(f"no list in the answer of {kind.path}")
    return items


def _resource(r: dict, usage: Callable[[dict], dict | None]) -> dict:
    created = r.get("created_at")
    return {"id": r["id"], "project_id": r.get("project_id") or r.get("tenant_id") or r.get("os-vol-tenant-attr:tenant_id"),
            "name": r.get("name") or r.get("floating_ip_address"), "created_at": created or None, "usage": usage(r),
            **({"volume_type": r.get("type")} if usage is _volume else {})}


_failing: dict[str, str] = {}


def _outcome(what: str, error: Exception | None) -> bool:
    """Log a failure when it begins or changes and when it is over, not in every round: a service may not be installed."""
    text = f"{type(error).__name__}: {error}" if error else ""
    if text != _failing.get(what, ""):
        log.warning("%s: %s", what, text) if text else log.info("%s: works again", what)
        _failing[what] = text
    return not error


def collect_once() -> dict[str, bool]:
    """Collect every kind that is due. {kind: whether it worked}"""
    try:
        r = _request("GET", f"{_billing_api()}/billing/collections", timeout=30)
        r.raise_for_status()
        seen = {k: datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() for k, v in r.json().items()}
    except Exception as e:
        _outcome("billing-api", e)
        return dict.fromkeys(KINDS, False)
    _outcome("billing-api", None)
    done = {}
    for name, kind in KINDS.items():
        at = time.time()   # before the list is read: what is made meanwhile is new next time
        if at - seen.get(name, 0) < kind.interval - 30:
            continue
        try:
            body = {"taken_at": datetime.fromtimestamp(at, timezone.utc).isoformat(), "resources": [_resource(x, kind.usage) for x in _listing(kind)]}
            r = _request("POST", f"{_billing_api()}/billing/collections/{name}", json=body, timeout=120)
            if r.status_code != 200:
                raise RuntimeError(f"billing-api answered {r.status_code}: {r.text[:200]}")
            done[name] = _outcome(f"collecting {name}", None)
            if (out := r.json()).get("opened") or out.get("closed"):
                log.info("%s: %s began, %s ended", name, out["opened"], out["closed"])
        except Exception as e:
            done[name] = _outcome(f"collecting {name}", e)
    return done


# ── budgets, invoices and cleanup ────────────────────────────────────────────

def _check_budgets() -> bool:
    """Have billing-api compare the costs with the budgets; it sends the warnings."""
    try:
        r = _request("POST", f"{_billing_api()}/billing/budgets/check", timeout=120)
        if r.status_code != 200:
            raise RuntimeError(f"billing-api answered {r.status_code}: {r.text[:200]}")
        if sent := r.json().get("warnings"):
            log.info("Budgets: %s warnings", sent)
        return _outcome("checking the budgets", None)
    except Exception as e:
        return _outcome("checking the budgets", e)


def _make_invoices() -> bool:
    """Ask billing-api for the invoices of all finished months that miss one; before INVOICE_GENERATION_DAY not yet
    those of the last month."""
    now = datetime.fromtimestamp(time.time(), timezone.utc)
    months = now.year * 12 + now.month - 1 - (1 if now.day >= INVOICE_GENERATION_DAY else 2)
    try:
        r = _request("POST", f"{_billing_api()}/billing/invoices/run", params={"year": months // 12, "month": months % 12 + 1}, timeout=300)
        if r.status_code != 200:
            raise RuntimeError(f"billing-api answered {r.status_code}: {r.text[:200]}")
        done = r.json()
        if done.get("created") or done.get("updated"):
            log.info("Invoices: %s created, %s completed", done.get("created"), done.get("updated"))
        return _outcome("making the invoices", None)
    except Exception as e:
        return _outcome("making the invoices", e)


def _cleanup_old_records() -> bool:
    """Forget the usage that is older than the retention and on an invoice."""
    try:
        r = _request("POST", f"{_billing_api()}/billing/cleanup", params={"days": CLEANUP_DAYS}, timeout=300)
        if r.status_code != 200:
            raise RuntimeError(f"billing-api answered {r.status_code}: {r.text[:200]}")
        log.info("Cleaned up old usage: %s", r.json())
        return _outcome("cleanup", None)
    except Exception as e:
        return _outcome("cleanup", e)


def main_loop():
    log.info("Billing Worker started (interval=%ds, invoice_day=%d)", INTERVAL, INVOICE_GENERATION_DAY)
    invoiced = cleaned = 0.0   # when it worked last; one that failed is due again in the next round
    while True:
        try:
            if any(collect_once().values()):   # else another worker did it, and checks them too
                _check_budgets()
            if time.time() - invoiced >= 3600 and _make_invoices():
                invoiced = time.time()
                if invoiced - cleaned > 86400 and _cleanup_old_records():
                    cleaned = time.time()
        except Exception as e:
            log.exception("Error in main loop: %s", e)
        time.sleep(INTERVAL - time.time() % INTERVAL + random.uniform(1, 15))   # soon after 00:00, and not all controllers at once


if __name__ == "__main__":
    main_loop()
