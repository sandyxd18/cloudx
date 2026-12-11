"""Brief pauses of a guest for a consistent group snapshot: block-store pauses every guest of the group's volumes, snapshots
the volumes, then resumes them. The server's status does not change (the power sync leaves a frozen guest alone), only a
running guest is paused, only a guest paused here is resumed, and one that nobody resumes is resumed after `max_seconds`."""
from __future__ import annotations

import logging
import threading

from . import libvirt_driver

log = logging.getLogger(__name__)

DEFAULT_MAX_SECONDS = 120

_frozen: dict[str, threading.Timer] = {}   # libvirt domain -> the timer that resumes it
_lock = threading.Lock()


def freeze(args: dict) -> dict:
    """RPC call: pause the guest when it runs. {"paused": True} when it was paused here and must be thawed."""
    domain = args["libvirt_domain_name"]
    with _lock:
        if domain in _frozen:
            return {"paused": True}   # the message came twice
        if libvirt_driver.domain_state(domain) != "RUNNING":
            return {"paused": False}
        libvirt_driver.pause(domain)
        timer = threading.Timer(float(args.get("max_seconds") or DEFAULT_MAX_SECONDS), _time_up, args=(domain,))
        timer.name, timer.daemon = f"guest-thaw-{domain}", True
        _frozen[domain] = timer
        timer.start()
    log.info("paused %s for a group snapshot", domain)
    return {"paused": True}


def thaw(args: dict) -> dict:
    """RPC call: resume the guest when it was paused by freeze. {"resumed": False} when there was nothing to resume."""
    domain = args["libvirt_domain_name"]
    with _lock:
        timer = _frozen.pop(domain, None)
        if timer is None:
            return {"resumed": False}
        timer.cancel()
        libvirt_driver.resume(domain)
    log.info("resumed %s after a group snapshot", domain)
    return {"resumed": True}


def _time_up(domain: str) -> None:
    with _lock:
        if _frozen.pop(domain, None) is None:
            return
        try:
            libvirt_driver.resume(domain)
            log.warning("resumed %s: the group snapshot that paused it did not resume it in time", domain)
        except Exception as exc:
            log.error("could not resume %s after a group snapshot: %s", domain, exc)


def frozen() -> set[str]:
    with _lock:
        return set(_frozen)


def reset() -> None:
    """Forget every pause (tests)."""
    with _lock:
        for timer in _frozen.values():
            timer.cancel()
        _frozen.clear()
