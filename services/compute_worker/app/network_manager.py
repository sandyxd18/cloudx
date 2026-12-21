from .config import OVS_BRIDGE
from .utils import run, short_id


def tap_name(server_id: str) -> str:
    return f"tap-mini-{short_id(server_id, 6)}"


def port_tap_name(server_id: str, port_id: str) -> str:
    return f"tap-mini-{short_id(server_id, 3)}{short_id(port_id, 3)}"


def create_tap(name: str) -> None:
    delete_tap(name)
    _add_tap(name)


def ensure_tap(name: str) -> None:
    """Recreate a tap that a host reboot removed, keeping its OVS port.

    The OVS port (with the iface-id OVN binds to) lives in the OVS database and survives a reboot; only the kernel
    device is gone, and libvirt will not start a managed='no' interface without it. create_tap would also delete the
    port, so it cannot be used here.
    """
    if run(["ip", "link", "show", "dev", name], check=False).returncode == 0:
        return
    _add_tap(name)


def _add_tap(name: str) -> None:
    created = run(["ip", "tuntap", "add", "dev", name, "mode", "tap"], check=False)
    if created.returncode != 0:
        message = created.stderr.strip() or created.stdout.strip()
        raise RuntimeError(
            f"failed to create tap interface {name}: {message}. "
            "Run compute-worker as privileged with NET_ADMIN, /dev/net/tun mounted, and host network mode."
        )
    verify = run(["ip", "link", "show", "dev", name], check=False)
    if verify.returncode != 0:
        message = verify.stderr.strip() or verify.stdout.strip()
        raise RuntimeError(
            f"tap interface {name} was created but is not visible: {message}. "
            "Check that compute-worker uses the host network namespace."
        )
    run(["ip", "link", "set", name, "up"])


def plug_tap(name: str) -> None:
    """Add the tap to the integration bridge without an iface-id, so OVN does not claim the port yet."""
    run(["ovs-vsctl", "--may-exist", "add-port", OVS_BRIDGE, name])


def set_tap_binding(name: str, logical_port_name: str, mac_address: str, server_id: str) -> None:
    run(["ovs-vsctl", "set", "Interface", name, f"external_ids:iface-id={logical_port_name}"])
    run(["ovs-vsctl", "set", "Interface", name, f"external_ids:attached-mac={mac_address}"])
    run(["ovs-vsctl", "set", "Interface", name, f"external_ids:vm-id={server_id}"])
    run(["ovs-vsctl", "set", "Interface", name, "external_ids:iface-status=active"])


def bind_tap_to_ovs(name: str, logical_port_name: str, mac_address: str, server_id: str) -> None:
    plug_tap(name)
    set_tap_binding(name, logical_port_name, mac_address, server_id)


def chassis_name() -> str:
    """This node's OVN chassis: the system-id ovn-controller registers with (not always the host name)."""
    out = run(["ovs-vsctl", "get", "Open_vSwitch", ".", "external_ids:system-id"]).stdout.strip().strip('"')
    if not out:
        raise RuntimeError("Open_vSwitch has no external_ids:system-id")
    return out


def delete_tap(name: str) -> None:
    run(["ovs-vsctl", "--if-exists", "del-port", name], check=False)
    run(["ip", "link", "delete", name], check=False)
