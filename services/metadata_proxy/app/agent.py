"""cloudx-metadata-agent: metadata on the compute node the guest runs on (metadata_mode = localport).

networking-api gives every network a metadata port, an OVN `localport` named `meta-<network id>`, and its subnet a DHCP
route to 169.254.169.254 through that port's address. A localport exists on every chassis and its traffic stays on the
node. This agent, every few seconds:

1. reads the `iface-id` of the interfaces on br-int (the logical ports ovn-controller binds on this node);
2. asks networking-api for the metadata ports of their networks;
3. for each such network keeps a namespace `cxmeta-<id>` holding the inner end of a veth pair whose outer end is on
   br-int with `iface-id = meta-<network id>`: the port's MAC and address inside, and 169.254.169.254/32 on `lo`;
4. listens on 169.254.169.254:80 inside each namespace and answers from metadata-api.

Who is asking comes from the socket's network and the packet's source address (OVN port security stops a guest from
sending with another port's address); nothing the guest sends names the VM. The namespace has no route out: the guest
cannot reach the node through it.
"""
import json
import logging
import os
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlsplit

import requests

try:
    from .paths import allowed_path
except ImportError:   # run as `python -m app.agent` from the service directory
    from app.paths import allowed_path

log = logging.getLogger("metadata-agent")

METADATA_IP = "169.254.169.254"
NETNS_PREFIX = "cxmeta-"
BRIDGE = os.getenv("OVS_INTEGRATION_BRIDGE", "br-int")


def run(cmd: list[str], check: bool = True) -> str:
    return subprocess.run(cmd, check=check, capture_output=True, text=True).stdout


def local_iface_ids(run=run) -> list[str]:
    """The logical ports bound on this node, our own metadata ports left out."""
    out = json.loads(run(["ovs-vsctl", "--format=json", "--columns=external_ids", "list", "Interface"]) or "{}")
    ids = []
    for (external_ids,) in out.get("data", []):
        value = dict(external_ids[1]).get("iface-id") if external_ids and external_ids[0] == "map" else None
        if value and not value.startswith("meta-"):
            ids.append(value)
    return ids


def names(network_id: str) -> tuple[str, str, str]:
    """Namespace, outer and inner veth of a network (an interface name has at most 15 characters)."""
    short = network_id.replace("-", "")[:11]
    return f"{NETNS_PREFIX}{short}", f"mo-{short}", f"mi-{short}"


def plan(wanted: dict, present: dict) -> tuple[list[str], list[str]]:
    """Networks to plug and to unplug; a metadata port that changed is unplugged and plugged again."""
    add = [nid for nid, desc in wanted.items() if present.get(nid) != desc]
    remove = [nid for nid, desc in present.items() if wanted.get(nid) != desc]
    return add, remove


def setup_commands(desc: dict) -> list[list[str]]:
    netns, outer, inner = names(desc["network_id"])
    inside = ["ip", "netns", "exec", netns]
    return [
        ["ip", "netns", "add", netns],
        ["ip", "link", "add", outer, "type", "veth", "peer", "name", inner],
        ["ip", "link", "set", inner, "netns", netns],
        ["ovs-vsctl", "--may-exist", "add-port", BRIDGE, outer, "--", "set", "Interface", outer,
         f"external_ids:iface-id={desc['name']}"],
        ["ip", "link", "set", outer, "up"],
        inside + ["ip", "link", "set", inner, "address", desc["mac"]],
        inside + ["ip", "addr", "add", f"{desc['ip']}/{desc['prefixlen']}", "dev", inner],
        inside + ["ip", "link", "set", inner, "up"],
        inside + ["ip", "link", "set", "lo", "up"],
        inside + ["ip", "addr", "add", f"{METADATA_IP}/32", "dev", "lo"],
    ]


def teardown_commands(network_id: str) -> list[list[str]]:
    netns, outer, _ = names(network_id)
    return [["ovs-vsctl", "--if-exists", "del-port", BRIDGE, outer], ["ip", "link", "del", outer],
            ["ip", "netns", "del", netns]]


def internal_headers() -> dict:
    from shared.internal import internal_headers as headers
    return headers()


def answer(network_id: str, source_ip: str, raw_path: str, lookup, fetch) -> tuple[int, str, bytes]:
    """(status, content type, body) for a guest's GET. `lookup(network_id, ip)` gives the port or None, `fetch(path,
    headers)` asks metadata-api. The query string is dropped: who the VM is never comes from what it sends."""
    path = urlsplit(raw_path).path.lstrip("/")
    if not allowed_path(path):
        return 404, "text/plain", b"metadata path not found\n"
    port = lookup(network_id, source_ip)
    if not port:
        return 404, "text/plain", b"metadata path not found\n"
    headers = {"X-Forwarded-For": source_ip, "X-Port-ID": port["id"], "X-Instance-ID": port["device_id"],
               **internal_headers()}
    return fetch(path, headers)


def _service_url(name: str) -> str:
    from shared import catalog
    return catalog.url(name).rstrip("/")


def lookup_port(network_id: str, ip: str) -> dict | None:
    r = requests.get(f"{_service_url('network')}/internal/ports/by-address", params={"network": network_id, "ip": ip},
                     headers=internal_headers(), timeout=5)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def fetch_metadata(path: str, headers: dict) -> tuple[int, str, bytes]:
    r = requests.get(f"{_service_url('metadata')}/{quote(path, safe='/')}", headers=headers, timeout=10)
    return r.status_code, r.headers.get("content-type", "text/plain"), r.content


def metadata_networks(iface_ids: list[str]) -> list[dict]:
    r = requests.post(f"{_service_url('network')}/internal/metadata/networks", json={"ports": iface_ids},
                      headers=internal_headers(), timeout=10)
    r.raise_for_status()
    return r.json().get("items", [])


class Handler(BaseHTTPRequestHandler):
    server_version = "cloudx-metadata"

    def do_GET(self):  # noqa: N802 (http.server's name)
        try:
            status, content_type, body = answer(self.server.network_id, self.client_address[0], self.path,
                                                lookup_port, fetch_metadata)
        except Exception as exc:
            log.warning("metadata request from %s failed: %s", self.client_address[0], exc)
            status, content_type, body = 502, "text/plain", b"metadata service unavailable\n"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.client_address[0], fmt % args)


class Server:
    """An HTTP server on a socket made in a namespace, served from a thread of this process."""

    def __init__(self, sock, network_id: str):
        self.http = ThreadingHTTPServer((METADATA_IP, 80), Handler, bind_and_activate=False)
        self.http.socket.close()
        self.http.socket = sock
        self.http.daemon_threads = True
        self.http.network_id = network_id
        threading.Thread(target=self.http.serve_forever, name=f"metadata-{network_id[:8]}", daemon=True).start()

    def stop(self):
        self.http.shutdown()
        self.http.server_close()


def listen_in(netns: str, port: int = 80) -> socket.socket:
    """A listening socket on 169.254.169.254 inside the namespace: made on a helper thread that enters it (setns
    changes the calling thread only); the socket stays in that namespace, and is served from this process."""
    made: dict = {}

    def inside():
        try:
            with open(f"/run/netns/{netns}") as handle:
                os.setns(handle.fileno(), os.CLONE_NEWNET)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((METADATA_IP, port))
            sock.listen(128)
            made["sock"] = sock
        except Exception as exc:
            made["error"] = exc

    helper = threading.Thread(target=inside)
    helper.start()
    helper.join()
    if "error" in made:
        raise made["error"]
    return made["sock"]


class Agent:
    def __init__(self, run=run, networks=metadata_networks, listen=listen_in, serve=Server):
        self.run, self.networks, self.listen, self.serve = run, networks, listen, serve
        self.present: dict[str, dict] = {}
        self.servers: dict = {}

    def start(self) -> None:
        """Namespaces of an earlier run are removed; the next pass makes what is wanted."""
        for line in self.run(["ip", "netns", "list"], check=False).splitlines():
            netns = line.split()[0] if line.strip() else ""
            if netns.startswith(NETNS_PREFIX):
                self._teardown(netns[len(NETNS_PREFIX):])

    def _teardown(self, network_id: str) -> None:
        for cmd in teardown_commands(network_id):
            self.run(cmd, check=False)

    def sync_once(self) -> None:
        try:
            wanted = {d["network_id"]: d for d in self.networks(local_iface_ids(self.run))}
        except Exception as exc:   # keep serving what is plugged; try again next pass
            log.warning("metadata agent: cannot learn the networks of this node: %s", exc)
            return
        add, remove = plan(wanted, self.present)
        for nid in remove:
            server = self.servers.pop(nid, None)
            if server is not None:
                server.stop()
            self._teardown(nid)
            self.present.pop(nid, None)
            log.info("metadata for network %s removed from this node", nid)
        for nid in add:
            desc = wanted[nid]
            try:
                for cmd in setup_commands(desc):
                    self.run(cmd)
                self.servers[nid] = self.serve(self.listen(names(nid)[0]), nid)
            except Exception as exc:
                log.warning("metadata for network %s not set up (tried again next pass): %s", nid, exc)
                self._teardown(nid)
                continue
            self.present[nid] = desc
            log.info("metadata for network %s served on this node at %s", nid, desc["ip"])


def main() -> None:
    from shared.config import load_service_config

    load_service_config("metadata-proxy")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    interval = float(os.getenv("METADATA_AGENT_INTERVAL", "5"))
    agent = Agent()
    agent.start()
    while True:
        agent.sync_once()
        time.sleep(interval)


if __name__ == "__main__":
    main()
