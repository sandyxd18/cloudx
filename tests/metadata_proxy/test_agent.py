"""cloudx-metadata-agent: plugs the metadata port of every network with a guest on this node into a namespace of its
own and answers 169.254.169.254 there, finding the VM by (network of the socket, source address)."""
import json

import pytest

import services.metadata_proxy.app.agent as agent

NET = "3f1c2a9b-7d4e-4f00-8a11-0123456789ab"
SUB1, SUB2 = "aa11bb22-cc33-4d44-8e55-666677778888", "bb22cc33-dd44-4e55-8f66-777788889999"
DESC = {"network_id": NET, "name": f"meta-{SUB1}", "mac": "02:cc:00:00:00:fa", "ip": "10.10.0.250", "prefixlen": 24}
DESC2 = {"network_id": NET, "name": f"meta-{SUB2}", "mac": "02:cc:00:00:00:fb", "ip": "10.20.0.250", "prefixlen": 24}
NETNS = "cxmeta-3f1c2a9b7d4"


def ovs_list(*ids, tagged=None):
    """`ovs-vsctl --format=json --columns=name,external_ids list Interface`: VM taps with an iface-id, br-int without,
    and (tagged) our own veths named -> namespace."""
    rows = [[f"tap{n}", ["map", [["iface-id", i], ["attached-mac", "02:00:00:00:00:01"]]]] for n, i in enumerate(ids)]
    rows.append(["br-int", ["map", []]])
    for name, netns in (tagged or {}).items():
        rows.append([name, ["map", [["iface-id", "meta-x"], ["cloudx-metadata", netns]]]])
    return json.dumps({"headings": ["name", "external_ids"], "data": rows})


def test_the_bound_logical_ports_are_read_from_ovs_without_our_own():
    out = ovs_list("vm-a-port", f"meta-{NET}", "port-123", tagged={"mo-x": NETNS})

    assert agent.local_iface_ids(lambda cmd, check=True: out) == ["vm-a-port", "port-123"]


def test_names_fit_linux_interface_names():
    outer, inner = agent.veth_names(f"meta-{SUB1}")

    assert agent.netns_name(NET) == NETNS
    assert (outer, inner) == ("mo-aa11bb22cc3", "mi-aa11bb22cc3")
    assert agent.veth_names(f"meta-{NET}") == ("mo-3f1c2a9b7d4", "mi-3f1c2a9b7d4")   # a port of the first release keeps its veth


def test_the_ports_of_a_network_are_grouped_in_a_stable_order():
    other = dict(DESC, network_id="n2")

    assert agent.group([DESC2, other, DESC]) == {NET: [DESC, DESC2], "n2": [other]}


def test_plan_adds_removes_and_replaces_a_changed_network():
    assert agent.plan({NET: [DESC]}, {}) == ([NET], [])
    assert agent.plan({}, {NET: [DESC]}) == ([], [NET])
    assert agent.plan({NET: [DESC, DESC2], "n2": [DESC]}, {NET: [DESC], "n2": [DESC]}) == ([NET], [NET])


def test_setup_plugs_every_port_into_the_networks_namespace():
    flat = [" ".join(c) for c in agent.setup_commands(NET, [DESC, DESC2])]

    assert flat[0] == f"ip netns add {NETNS}"
    for desc in (DESC, DESC2):
        outer, inner = agent.veth_names(desc["name"])
        assert (f"ovs-vsctl --may-exist add-port br-int {outer} -- set Interface {outer} "
                f"external_ids:iface-id={desc['name']} external_ids:cloudx-metadata={NETNS}") in flat
        assert f"ip netns exec {NETNS} ip link set {inner} address {desc['mac']}" in flat
        assert f"ip netns exec {NETNS} ip addr add {desc['ip']}/24 dev {inner}" in flat
    assert flat.count(f"ip netns exec {NETNS} ip addr add 169.254.169.254/32 dev lo") == 1
    assert not any("route" in c for c in flat)   # the namespace reaches nothing but the guests' subnets


def test_teardown_removes_the_given_ovs_ports_and_the_namespace():
    assert agent.teardown_commands(NETNS, ["mo-a", "mo-b"]) == [
        ["ovs-vsctl", "--if-exists", "del-port", "br-int", "mo-a"], ["ip", "link", "del", "mo-a"],
        ["ovs-vsctl", "--if-exists", "del-port", "br-int", "mo-b"], ["ip", "link", "del", "mo-b"],
        ["ip", "netns", "del", NETNS]]


class Lookup:
    def __init__(self, ports):
        self.ports, self.asked = ports, []

    def __call__(self, network_id, ip):
        self.asked.append((network_id, ip))
        return self.ports.get((network_id, ip), [])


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
    lookup, upstream = Lookup({(NET, "10.10.0.5"): ["p1"]}), Upstream()

    status, _, body = agent.answer(NET, "10.10.0.5", "/latest/meta-data/instance-id?instance_id=other", lookup, upstream)

    assert (status, body) == (200, b"i-1")
    path, headers = upstream.calls[-1]
    assert path == "latest/meta-data/instance-id"
    assert headers["X-Port-ID"] == "p1" and headers["X-Forwarded-For"] == "10.10.0.5"
    assert "X-Instance-ID" not in headers   # compute decides from its own records which server has the port
    assert headers["X-Internal-Token"] == "s3cret"
    assert lookup.asked == [(NET, "10.10.0.5")]


def test_every_port_that_may_have_sent_the_request_is_named(token):
    lookup, upstream = Lookup({(NET, "10.10.0.5"): ["p1", "p2"]}), Upstream()

    agent.answer(NET, "10.10.0.5", "/latest/meta-data/", lookup, upstream)

    assert upstream.calls[-1][1]["X-Port-ID"] == "p1,p2"


def test_an_address_no_port_of_the_network_holds_gets_404(token):
    upstream = Upstream()

    status, _, _ = agent.answer(NET, "10.10.0.9", "/latest/meta-data/", Lookup({}), upstream)

    assert status == 404 and not upstream.calls


@pytest.mark.parametrize("path", ["/etc/passwd", "/latest/../internal", "/openstack/..\\x"])
def test_paths_outside_the_metadata_tree_get_404(token, path):
    upstream = Upstream()

    status, _, _ = agent.answer(NET, "10.10.0.5", path, Lookup({(NET, "10.10.0.5"): ["p1"]}), upstream)

    assert status == 404 and not upstream.calls


class Host:
    """Fake host: answers ovs-vsctl and `ip netns list` from its state, records every command."""

    def __init__(self, bound=(), namespaces=(), tagged=None):
        self.bound, self.namespaces, self.tagged, self.commands = list(bound), list(namespaces), dict(tagged or {}), []

    def __call__(self, cmd, check=True):
        self.commands.append(cmd)
        if cmd[:2] == ["ovs-vsctl", "--format=json"]:
            return ovs_list(*self.bound, tagged=self.tagged)
        if cmd == ["ip", "netns", "list"]:
            return "\n".join(f"{n} (id: 0)" for n in self.namespaces)
        if cmd[:3] == ["ovs-vsctl", "--may-exist", "add-port"]:
            self.tagged[cmd[4]] = cmd[-1].split("=", 1)[1]
        if cmd[:3] == ["ovs-vsctl", "--if-exists", "del-port"]:
            self.tagged.pop(cmd[4], None)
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
    a, listened = make(host, [DESC, DESC2])

    a.sync_once()
    assert ["ip", "netns", "add", NETNS] in host.commands and listened == [NETNS]
    assert set(host.tagged) == {agent.veth_names(DESC["name"])[0], agent.veth_names(DESC2["name"])[0]}
    server = a.servers[NET]
    assert server.network_id == NET and server.sock == f"sock-{NETNS}"

    host.bound, host.commands = [], []
    a.sync_once()
    assert server.stopped and ["ip", "netns", "del", NETNS] in host.commands and NET not in a.servers
    assert host.tagged == {}


def test_a_new_subnet_rebuilds_the_networks_namespace():
    host = Host(bound=["vm-a-port"])
    a, _ = make(host, [DESC])
    a.sync_once()

    a.networks = lambda ids: [DESC, DESC2]
    host.commands = []
    a.sync_once()

    assert host.commands.index(["ip", "netns", "del", NETNS]) < host.commands.index(["ip", "netns", "add", NETNS])
    assert a.present[NET] == [DESC, DESC2] and len(host.tagged) == 2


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


def test_start_clears_namespaces_and_tagged_ports_left_by_an_earlier_run():
    host = Host(namespaces=[NETNS, "other-ns"], tagged={"mo-aa11bb22cc3": NETNS, "mo-gone0000000": "cxmeta-gone0000000"})
    a, _ = make(host, [])

    a.start()

    assert ["ip", "netns", "del", NETNS] in host.commands
    assert ["ovs-vsctl", "--if-exists", "del-port", "br-int", "mo-3f1c2a9b7d4"] in host.commands   # first-release name
    assert host.tagged == {}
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
    assert ["ip", "netns", "del", NETNS] in host.commands

    a.run = host
    a.sync_once()
    assert NET in a.servers


def test_a_server_on_a_given_socket_answers_with_the_network_it_was_made_for(token, monkeypatch):
    import socket
    import urllib.request

    seen = []
    monkeypatch.setattr(agent, "lookup_ports", lambda nid, ip: seen.append((nid, ip)) or ["p1"])
    monkeypatch.setattr(agent, "fetch_metadata", lambda path, headers: (200, "text/plain", f"{path}:{headers['X-Port-ID']}".encode()))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    server = agent.Server(sock, NET)
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{sock.getsockname()[1]}/latest/meta-data/instance-id", timeout=5).read()
    finally:
        server.stop()

    assert body == b"latest/meta-data/instance-id:p1" and seen == [(NET, "127.0.0.1")]


def test_the_port_lookup_reads_the_list_and_an_older_single_answer(monkeypatch):
    class Answer:
        def __init__(self, code, body):
            self.status_code, self.body = code, body

        def raise_for_status(self):
            pass

        def json(self):
            return self.body

    monkeypatch.setattr(agent, "_service_url", lambda name: "http://net")
    monkeypatch.setattr(agent, "internal_headers", lambda: {})
    for code, body, want in ((200, {"ports": ["p1", "p2"]}, ["p1", "p2"]), (200, {"id": "p1", "device_id": "i1"}, ["p1"]),
                             (404, {}, [])):
        monkeypatch.setattr(agent.requests, "get", lambda *a, _c=code, _b=body, **k: Answer(_c, _b))
        assert agent.lookup_ports(NET, "10.10.0.5") == want
