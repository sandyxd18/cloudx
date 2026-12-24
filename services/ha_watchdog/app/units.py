"""The services that a compute node needs. One that has failed is started again, three times; one that does not run after
that, or that somebody stopped, is reported to ha-api, which then places no new servers on the node."""
import logging
import os

from shared.proc import CommandError, run

log = logging.getLogger("ha-watchdog")
UNITS = [u.strip() for u in os.getenv("HA_WATCHDOG_UNITS", "cloudx-compute-worker,libvirtd,ovs-vswitchd,ovn-controller").split(",") if u.strip()]
LIBVIRT_URI = os.getenv("LIBVIRT_URI", "qemu:///system")
INTERVAL = 10
ATTEMPTS = 3
GRACE = 30   # seconds that a unit may be down before it is reported: a restart by hand or an upgrade takes a few


def _state(unit: str) -> str:
    """ok | failed (to be started again) | down (somebody stopped it, or it is still starting)"""
    if unit == "libvirtd":   # inactive is fine with socket activation, and one that hangs is active
        try:
            run(["virsh", "-c", LIBVIRT_URI, "version"], timeout=15)
            return "ok"
        except CommandError:
            pass
    out = run(["systemctl", "show", "-p", "LoadState,ActiveState", unit], check=False, timeout=15).stdout or ""
    said = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if said.get("LoadState") != "loaded":
        return "ok"   # this node has no such unit
    active = said.get("ActiveState")
    if active == "failed" or (active == "active" and unit == "libvirtd"):
        return "failed"
    return "ok" if active in ("active", "reloading") else "down"


class Checks:
    def __init__(self):
        self.since: dict[str, float] = {}     # unit -> when it was first seen down
        self.attempts: dict[str, int] = {}

    def look(self, now: float) -> list[str]:
        """One look at every unit; what to report."""
        down = []
        for unit in UNITS:
            state = _state(unit)
            if state == "ok":
                self.since.pop(unit, None)
                self.attempts.pop(unit, None)
                continue
            self.since.setdefault(unit, now)
            tried = self.attempts.get(unit, 0)
            if state == "failed" and tried < ATTEMPTS:
                self.attempts[unit] = tried + 1
                log.warning("%s does not run: starting it (%d of %d)", unit, tried + 1, ATTEMPTS)
                run(["systemctl", "restart", unit], check=False, timeout=60)
            elif now - self.since[unit] >= GRACE:
                down.append(f"{unit} does not run")
        return down
