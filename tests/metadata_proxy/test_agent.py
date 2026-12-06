"""cloudx-metadata-agent: plugs the metadata port of every network with a guest on this node into a namespace of its
own and answers 169.254.169.254 there, finding the VM by (network of the socket, source address)."""
import json

import pytest

import services.metadata_proxy.app.agent as agent

NET = "3f1c2a9b-7d4e-4f00-8a11-0123456789ab"
DESC = {"network_id": NET, "name": f"meta-{NET}", "mac": "02:cc:00:00:00:fa", "ip": "10.10.0.250", "prefixlen": 24}


def ovs_list(*ids):
    rows = [[["map", [["iface-id", i], ["attached-mac", "02:00:00:00:00:01"]]]] for i in ids]
    rows.append([["map", []]])   # br-int itself has no iface-id
    return json.dumps({"headings": ["external_ids"], "data": rows})


def test_the_bound_logical_ports_are_read_from_ovs_without_our_own():
    out = ovs_list("vm-a-port", f"meta-{NET}", "port-123")

    assert agent.local_iface_ids(lambda cmd, check=True: out) == ["vm-a-port", "port-123"]


def test_names_fit_linux_interface_names():
    netns, outer, inner = agent.names(NET)

    assert (netns, outer, inner) == ("cxmeta-3f1c2a9b7d4", "mo-3f1c2a9b7d4", "mi-3f1c2a9b7d4")
    assert max(len(outer), len(inner)) <= 15
    assert agent.names("3f1c2a9b7d4") == (netns, outer, inner)   # a namespace found on disk names the same


def test_plan_adds_removes_and_replaces_a_changed_port():
    other = dict(DESC, network_id="n2")
    moved = dict(DESC, ip="10.10.0.251")

    assert agent.plan({NET: DESC}, {}) == ([NET], [])
    assert agent.plan({}, {NET: DESC}) == ([], [NET])
    assert agent.plan({NET: moved, "n2": other}, {NET: DESC, "n2": other}) == ([NET], [NET])


def test_setup_plugs_the_port_into_a_namespace_with_the_metadata_address():
    commands = agent.setup_commands(DESC)
    flat = [" ".join(c) for c in commands]
    netns, outer, inner = agent.names(NET)

    assert flat[0] == f"ip netns add {netns}"
    assert f"ovs-vsctl --may-exist add-port br-int {outer} -- set Interface {outer} external_ids:iface-id=meta-{NET}" in flat
    assert f"ip netns exec {netns} ip link set {inner} address 02:cc:00:00:00:fa" in flat
    assert f"ip netns exec {netns} ip addr add 10.10.0.250/24 dev {inner}" in flat
    assert f"ip netns exec {netns} ip addr add 169.254.169.254/32 dev lo" in flat
    assert not any("route" in c for c in flat)   # the namespace reaches nothing but the guests' subnet


def test_teardown_removes_port_link_and_namespace():
    netns, outer, _ = agent.names(NET)

    assert agent.teardown_commands(NET) == [["ovs-vsctl", "--if-exists", "del-port", "br-int", outer],
                                            ["ip", "link", "del", outer], ["ip", "netns", "del", netns]]


class Lookup:
    def __init__(self, ports):
        self.ports, self.asked = ports, []

    def __call__(self, network_id, ip):
        self.asked.append((network_id, ip))
        return self.ports.get((network_id, ip))


class Upstream:
    def __init__(self):
        self.calls = []

    def __call__(self, path, headers):
        self.calls.append((path, headers))
        return 200, "text/plain", b"i-1"


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")


def test_the_vm_is_named_by_the_sockets_network_and_its_address(token):
    lookup, upstream = Lookup({(NET, "10.10.0.5"): {"id": "p1", "device_id": "i1"}}), Upstream()

    status, _, body = agent.answer(NET, "10.10.0.5", "/latest/meta-data/instance-id?instance_id=other", lookup, upstream)

    assert (status, body) == (200, b"i-1")
    path, headers = upstream.calls[-1]
    assert path == "latest/meta-data/instance-id"
    assert headers["X-Port-ID"] == "p1" and headers["X-Instance-ID"] == "i1" and headers["X-Forwarded-For"] == "10.10.0.5"
    assert headers["X-Internal-Token"] == "s3cret"
    assert lookup.asked == [(NET, "10.10.0.5")]


def test_an_address_no_port_of_the_network_holds_gets_404(token):
    upstream = Upstream()

    status, _, _ = agent.answer(NET, "10.10.0.9", "/latest/meta-data/", Lookup({}), upstream)

    assert status == 404 and not upstream.calls


@pytest.mark.parametrize("path", ["/etc/passwd", "/latest/../internal", "/openstack/..\\x"])
def test_paths_outside_the_metadata_tree_get_404(token, path):
    upstream = Upstream()

    status, _, _ = agent.answer(NET, "10.10.0.5", path, Lookup({(NET, "10.10.0.5"): {"id": "p1", "device_id": "i1"}}), upstream)

    assert status == 404 and not upstream.calls


class Host:
    """Fake host: answers ovs-vsctl and `ip netns list`, records every command."""

    def __init__(self, bound=(), namespaces=()):
        self.bound, self.namespaces, self.commands = list(bound), list(namespaces), []

    def __call__(self, cmd, check=True):
        self.commands.append(cmd)
        if cmd[:2] == ["ovs-vsctl", "--format=json"]:
            return ovs_list(*self.bound)
        if cmd == ["ip", "netns", "list"]:
            return "\n".join(f"{n} (id: 0)" for n in self.namespaces)
        return ""


class Server:
    def __init__(self, sock, network_id):
        self.sock, self.network_id, self.stopped = sock, network_id, False

    def stop(self):
        self.stopped = True


def make(host, answer):
    listened = []

    def listen(netns):
        listened.append(netns)
        return f"sock-{netns}"

    a = agent.Agent(run=host, networks=lambda ids: [d for d in answer if ids], listen=listen, serve=Server)
    return a, listened


def test_a_guest_arriving_and_leaving_makes_and_removes_its_namespace():
    host = Host(bound=["vm-a-port"])
    a, listened = make(host, [DESC])
    netns, outer, _ = agent.names(NET)

    a.sync_once()
    assert ["ip", "netns", "add", netns] in host.commands and listened == [netns]
    server = a.servers[NET]
    assert server.network_id == NET and server.sock == f"sock-{netns}"

    host.bound, host.commands = [], []
    a.sync_once()
    assert server.stopped and ["ip", "netns", "del", netns] in host.commands and NET not in a.servers


def test_nothing_is_torn_down_when_networking_api_cannot_be_reached():
    host = Host(bound=["vm-a-port"])
    a, _ = make(host, [DESC])
    a.sync_once()

    def down(ids):
        raise OSError("networking-api unreachable")

    a.networks = down
    host.commands = []
    a.sync_once()

    assert NET in a.servers and not any(c[:3] == ["ip", "netns", "del"] for c in host.commands)


def test_start_clears_namespaces_left_by_an_earlier_run():
    host = Host(namespaces=["cxmeta-3f1c2a9b7d4", "other-ns"])
    a, _ = make(host, [])

    a.start()

    assert ["ip", "netns", "del", "cxmeta-3f1c2a9b7d4"] in host.commands
    assert ["ovs-vsctl", "--if-exists", "del-port", "br-int", "mo-3f1c2a9b7d4"] in host.commands
    assert not any("other-ns" in c for c in host.commands)


def test_a_failed_setup_is_undone_and_tried_again_next_pass():
    host = Host(bound=["vm-a-port"])
    a, _ = make(host, [DESC])

    def broken(cmd, check=True):
        if cmd[:3] == ["ip", "link", "add"]:
            raise RuntimeError("no veth")
        return Host.__call__(host, cmd, check)

    a.run = broken
    a.sync_once()
    assert NET not in a.servers
    assert ["ip", "netns", "del", agent.names(NET)[0]] in host.commands

    a.run = host
    a.sync_once()
    assert NET in a.servers


def test_a_server_on_a_given_socket_answers_with_the_network_it_was_made_for(token, monkeypatch):
    import socket
    import urllib.request

    seen = []
    monkeypatch.setattr(agent, "lookup_port", lambda nid, ip: seen.append((nid, ip)) or {"id": "p1", "device_id": "i1"})
    monkeypatch.setattr(agent, "fetch_metadata", lambda path, headers: (200, "text/plain", f"{path}:{headers['X-Instance-ID']}".encode()))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    server = agent.Server(sock, NET)
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{sock.getsockname()[1]}/latest/meta-data/instance-id", timeout=5).read()
    finally:
        server.stop()

    assert body == b"latest/meta-data/instance-id:i1" and seen == [(NET, "127.0.0.1")]
