"""`cloudx-manage ha render`: the HA data tier and entry point of three controllers, written from one inventory."""
import os
import stat
import sys
import tomllib
from pathlib import Path

import pytest

from services.shared import ha_render, manage

ROOT = Path(__file__).resolve().parents[2]

LAB = """
vip = "172.20.0.170"
prefix = 16
interface = "eth0"
router_id = 170
clients = ["172.20.0.177", "172.20.0.178"]

[[controller]]
name = "ctl01"
address = "172.20.0.171"

[[controller]]
name = "ctl02"
address = "172.20.0.172"

[[controller]]
name = "ctl03"
address = "172.20.0.173"
"""

SECRETS = {"replication_password": "repl-pw", "superuser_password": "super-pw"}


def inventory(tmp_path, text=LAB):
    path = tmp_path / "ha.toml"
    path.write_text(text)
    return ha_render.load_inventory(path)


def split_net(text=LAB):
    for n in (1, 2, 3):
        text = text.replace(f'address = "172.20.0.17{n}"', f'address = "172.20.0.17{n}"\ncluster_address = "192.168.29.{n}"')
    return text


# --- inventory and secrets -------------------------------------------------------------------------------------------------

def test_inventory_defaults(tmp_path):
    inv = inventory(tmp_path)
    assert [c.name for c in inv.controllers] == ["ctl01", "ctl02", "ctl03"]
    first = inv.controllers[0]
    assert (first.cluster_address, first.cluster_host) == ("172.20.0.171", "ctl01")
    assert inv.apis == ha_render.DEFAULT_APIS and len(inv.apis) == 11


def test_a_separate_cluster_network_gives_the_dash_c_host_name(tmp_path):
    first = inventory(tmp_path, split_net()).controllers[0]
    assert (first.address, first.cluster_address, first.cluster_host) == ("172.20.0.171", "192.168.29.1", "ctl01-c")


@pytest.mark.parametrize("change, message", [
    (lambda t: t.split('[[controller]]\nname = "ctl03"')[0], "three"),
    (lambda t: t.replace("router_id", "routerid"), "routerid"),
    (lambda t: t.replace('name = "ctl03"', 'name = "ctl03"\nadress = "1.2.3.4"'), "adress"),
    (lambda t: t.replace("172.20.0.173", "172.20.0.172"), "twice"),
    (lambda t: t.replace('vip = "172.20.0.170"', 'vip = "172.20.0.171"'), "vip"),
    (lambda t: t.replace("172.20.0.173", "ctl03.lan"), "address"),
    (lambda t: t.replace("172.20.0.173", "fd00::3"), "IPv4"),
    (lambda t: t.replace('name = "ctl03"', 'name = "ctl 03"'), "name"),
    (lambda t: t.replace('name = "ctl03"', 'name = "ctl03\\nx"'), "name"),
    (lambda t: t.replace('interface = "eth0"', 'interface = "eth0\\n}"'), "interface"),
    (lambda t: t.replace("router_id = 170", "router_id = 300"), "router_id"),
    (lambda t: t.replace("prefix = 16", "prefix = 40"), "prefix"),
    (lambda t: t.replace('interface = "eth0"\n', ""), "interface"),
    (lambda t: 'apis = ["auth-api", "nope-api"]\n' + t, "nope-api"),
])
def test_a_wrong_inventory_is_refused(tmp_path, change, message):
    with pytest.raises(ValueError, match=message):
        inventory(tmp_path, change(LAB))


def test_secrets_must_both_be_there_and_non_empty(tmp_path):
    path = tmp_path / "secrets.toml"
    path.write_text('replication_password = "a"\nsuperuser_password = "b"\n')
    assert ha_render.load_secrets(path) == {"replication_password": "a", "superuser_password": "b"}
    for bad in ('replication_password = "a"\n', 'replication_password = "a"\nsuperuser_password = ""\n',
                'replication_password = "a"\nsuperuser_password = "b\\nc"\n'):
        path.write_text(bad)
        with pytest.raises(ValueError, match="superuser_password"):
            ha_render.load_secrets(path)


def test_the_api_table_matches_the_package_manifest():
    with open(ROOT / "packaging/manifest.toml", "rb") as fh:
        units = {u["name"]: u for u in tomllib.load(fh)["unit"] if u["kind"] == "api" and u["name"] != "metadata-proxy"}
    assert ha_render.APIS == {n: (u["dir"], u["port"], u["workers"], u["frontend"]) for n, u in units.items()}


# --- data tier -------------------------------------------------------------------------------------------------------------

@pytest.fixture
def files(tmp_path):
    return ha_render.render(inventory(tmp_path), SECRETS)


@pytest.fixture
def split(tmp_path):
    return ha_render.render(inventory(tmp_path, split_net()), SECRETS)


def body(rendered, path):
    return rendered[path][0]


def lines(rendered, path):
    return [line.strip() for line in body(rendered, path).splitlines() if line.strip() and not line.strip().startswith(("#", "%"))]


def test_etcd_lists_the_three_members_on_the_cluster_addresses(split):
    got = lines(split, "ctl02/etc/default/etcd")
    assert 'ETCD_NAME="ctl02"' in got
    assert 'ETCD_LISTEN_PEER_URLS="http://192.168.29.2:2380"' in got
    assert 'ETCD_LISTEN_CLIENT_URLS="http://192.168.29.2:2379,http://127.0.0.1:2379"' in got
    assert ('ETCD_INITIAL_CLUSTER="ctl01=http://192.168.29.1:2380,ctl02=http://192.168.29.2:2380,'
            'ctl03=http://192.168.29.3:2380"') in got


def test_patroni_is_private_listens_on_the_cluster_address_and_allows_only_the_controllers(split):
    yaml = pytest.importorskip("yaml")
    text, mode = split["ctl01/etc/patroni/config.yml"]
    config = yaml.safe_load(text)
    assert mode == 0o600
    assert config["name"] == "ctl01" and config["postgresql"]["listen"] == "192.168.29.1:5432"
    assert config["etcd3"]["hosts"] == "192.168.29.1:2379,192.168.29.2:2379,192.168.29.3:2379"
    assert config["bootstrap"]["dcs"]["postgresql"]["parameters"]["max_connections"] == 500
    hba = config["bootstrap"]["pg_hba"]
    assert hba[:2] == ["local all all peer", "host all all 127.0.0.1/32 scram-sha-256"]
    assert hba[2:5] == [f"host replication replicator 192.168.29.{n}/32 scram-sha-256" for n in (1, 2, 3)]
    assert hba[5:] == [f"host all all 192.168.29.{n}/32 scram-sha-256" for n in (1, 2, 3)]


def test_a_password_with_yaml_characters_survives(tmp_path):
    yaml = pytest.importorskip("yaml")
    nasty = {"replication_password": 'a"b: #c \\d', "superuser_password": "{[*&!|>'%@`é"}
    rendered = ha_render.render(inventory(tmp_path), nasty)
    auth = yaml.safe_load(body(rendered, "ctl01/etc/patroni/config.yml"))["postgresql"]["authentication"]
    assert auth["replication"]["password"] == nasty["replication_password"]
    assert auth["superuser"]["password"] == nasty["superuser_password"]


def test_rabbitmq_names_the_node_and_listens_on_the_cluster_address(files, split):
    assert lines(files, "ctl01/etc/rabbitmq/rabbitmq-env.conf") == ["NODENAME=rabbit@ctl01"]
    assert lines(split, "ctl01/etc/rabbitmq/rabbitmq-env.conf") == ["NODENAME=rabbit@ctl01-c"]
    assert lines(split, "ctl03/etc/rabbitmq/rabbitmq.conf") == ["listeners.tcp.1 = 192.168.29.3:5672",
                                                              "cluster_partition_handling = pause_minority"]
    advanced = body(files, "ctl01/etc/rabbitmq/advanced.config")
    assert "{raw, 6, 18, <<30000:32/native>>}" in advanced and "{keepalive, true}" in advanced


def test_ovn_the_first_node_creates_the_clusters_and_the_others_join_it(split):
    first, second = (body(split, f"ctl0{n}/etc/default/ovn-central") for n in (1, 2))
    assert "cluster-remote-addr" not in first
    assert "--db-nb-cluster-remote-addr=192.168.29.1 --db-sb-cluster-remote-addr=192.168.29.1" in second
    assert "--db-nb-addr=172.20.0.172 " in second and "--db-nb-cluster-local-addr=192.168.29.2 " in second
    assert "--ovn-northd-nb-db=tcp:172.20.0.171:6641,tcp:172.20.0.172:6641,tcp:172.20.0.173:6641 " in first
    assert "--ovn-northd-sb-db=tcp:172.20.0.171:6642,tcp:172.20.0.172:6642,tcp:172.20.0.173:6642" in first


def test_the_two_sysctl_drop_ins(files):
    assert lines(files, "ctl01/etc/sysctl.d/60-nonlocal-bind.conf") == ["net.ipv4.ip_nonlocal_bind=1"]
    assert lines(files, "ctl01/etc/sysctl.d/90-cloudx-keepalive.conf") == [
        "net.ipv4.tcp_keepalive_time = 30", "net.ipv4.tcp_keepalive_intvl = 10", "net.ipv4.tcp_keepalive_probes = 3"]


# --- entry point -------------------------------------------------------------------------------------------------------------

def listeners(rendered, path):
    """name -> stripped lines of each HAProxy `listen` block."""
    blocks, name = {}, None
    for line in body(rendered, path).splitlines():
        if line.startswith("listen "):
            name = line.split()[1]
            blocks[name] = []
        elif name and line.startswith("    "):
            blocks[name].append(line.strip())
    return blocks


def test_the_data_tier_listeners_use_cluster_backends_and_the_database_is_restricted(split):
    blocks = listeners(split, "ctl01/etc/haproxy/haproxy.cfg")
    pg, mq = blocks["postgres"], blocks["rabbitmq"]
    assert "acl allowed src 172.20.0.171 172.20.0.172 172.20.0.173 172.20.0.177 172.20.0.178 172.20.0.170" in pg
    assert "tcp-request connection reject if !allowed" in pg
    assert "server ctl02 192.168.29.2:5432 check port 8008" in pg
    assert "bind 172.20.0.170:5672 tcp-ut 30s" in mq and "option clitcpka" in mq and "option srvtcpka" in mq
    # Without them HAProxy keeps the database sessions of a controller that lost power for 30 minutes, and PostgreSQL runs out of connections.
    assert "bind 172.20.0.170:5432 tcp-ut 30s" in pg and "option clitcpka" in pg and "option srvtcpka" in pg
    assert "server ctl03 192.168.29.3:5672 check" in mq


def test_the_api_listeners_follow_the_frontend_of_each_unit(split):
    blocks = listeners(split, "ctl01/etc/haproxy/conf.d/api.cfg")
    assert len(blocks) == 11
    auth = blocks["api_8005_auth"]
    assert "bind 172.20.0.170:8005" in auth and "option httpchk GET /health" in auth
    assert "server ctl02 172.20.0.172:8005 check" in auth      # API backends stay on the management network
    assert "balance source" in blocks["api_8080_dashboard"]
    # a port that listens while the program behind it still starts is not a healthy one, with or without nginx in front
    assert all("option httpchk GET /health" in b and "http-check expect status 200" in b for b in blocks.values())
    assert list(blocks) == sorted(blocks, key=lambda n: int(n.split("_")[1]))


def test_a_request_that_one_controller_cannot_take_goes_to_another(split):
    """While a controller is upgraded nginx answers 502 for each API that restarts, and HAProxy sees that only after some seconds."""
    for name, block in listeners(split, "ctl01/etc/haproxy/conf.d/api.cfg").items():
        assert "option redispatch 1" in block and "retry-on conn-failure empty-response 502" in block, name
        assert "http-request disable-l7-retry unless METH_GET" in block, name   # anything else may have been done already


def test_haproxy_reads_the_conf_d_directory(files):
    assert 'EXTRAOPTS="-f /etc/haproxy/conf.d"' in lines(files, "ctl01/etc/default/haproxy")


def test_keepalived_priorities_differ_and_the_peers_are_the_other_two(files):
    for number, priority in ((1, 150), (2, 100), (3, 90)):
        got = lines(files, f"ctl0{number}/etc/keepalived/keepalived.conf")
        assert f"priority {priority}" in got and "virtual_router_id 170" in got and "nopreempt" in got
        assert f"unicast_src_ip 172.20.0.17{number}" in got and "172.20.0.170/16 dev eth0" in got
        peers = got[got.index("unicast_peer {") + 1:][:2]
        assert peers == [f"172.20.0.17{n}" for n in (1, 2, 3) if n != number]
    assert "Restart=on-failure" in lines(files, "ctl01/etc/systemd/system/keepalived.service.d/restart.conf")
    assert 'vrrp_script chk_haproxy {' in lines(files, "ctl01/etc/keepalived/keepalived.conf")


def test_nginx_units_get_a_listen_include_and_direct_units_a_drop_in(files):
    includes = sorted(p.split("/")[-1] for p in files if p.startswith("ctl02/etc/cloudx/tls/listen/"))
    assert len(includes) == 9 and "dashboard.inc" not in includes and "metadata-api.inc" not in includes
    assert body(files, "ctl02/etc/cloudx/tls/listen/auth-api.inc") == "listen 172.20.0.172:8005;\n"
    drop = lines(files, "ctl02/etc/systemd/system/cloudx-metadata-api.service.d/ha-bind.conf")
    assert drop == ["[Service]", "ExecStart=",
                    "ExecStart=/usr/local/sbin/cloudx-bind-direct metadata-api /opt/cloudx/services/metadata 8775 2 172.20.0.172"]


@pytest.mark.parametrize("text, port", [(LAB, 18008), (split_net(), 8008)], ids=["one address", "two addresses"])
def test_the_load_balancer_api_leaves_8008_to_patroni(tmp_path, text, port):
    """nginx could not start next to it on the same address."""
    text = text.replace('interface = "', 'apis = ["auth-api", "load-balancer-api"]\ninterface = "', 1)
    rendered = ha_render.render(inventory(tmp_path, text), SECRETS)
    assert body(rendered, "ctl01/etc/cloudx/tls/listen/load-balancer-api.inc") == f"listen 172.20.0.171:{port};\n"
    block = listeners(rendered, "ctl01/etc/haproxy/conf.d/api.cfg")["api_8008_load_balancer"]
    assert "bind 172.20.0.170:8008" in block and f"server ctl02 172.20.0.172:{port} check" in " ".join(block)


def test_an_extra_api_gets_a_listener_and_an_include(tmp_path):
    inv = inventory(tmp_path, 'apis = ["auth-api", "k8s-engine-api"]\n' + LAB)
    rendered = ha_render.render(inv, SECRETS)
    assert list(listeners(rendered, "ctl01/etc/haproxy/conf.d/api.cfg")) == ["api_8005_auth", "api_8015_k8s_engine"]
    assert body(rendered, "ctl01/etc/cloudx/tls/listen/k8s-engine-api.inc") == "listen 172.20.0.171:8015;\n"
    assert not any("bind-direct" in path or "ha-bind" in path for path in rendered)


def test_the_direct_wrapper_is_executable_python_that_keeps_tls(files):
    text, mode = files["ctl01/usr/local/sbin/cloudx-bind-direct"]
    assert mode == 0o755 and text.startswith("#!/opt/cloudx/venv/bin/python\n")
    compile(text, "cloudx-bind-direct", "exec")
    assert 'tls_for(name, "direct")' in text


def test_the_hosts_lines_cover_both_networks(files, split):
    assert lines(files, "hosts.snippet") == [f"172.20.0.17{n} ctl0{n}" for n in (1, 2, 3)]
    assert lines(split, "hosts.snippet") == [*[f"172.20.0.17{n} ctl0{n}" for n in (1, 2, 3)],
                                           *[f"192.168.29.{n} ctl0{n}-c" for n in (1, 2, 3)]]


# --- writing and the command ---------------------------------------------------------------------------------------------------

def mode_of(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_write_keeps_secrets_private(tmp_path, files):
    out = tmp_path / "out"
    ha_render.write(files, out)
    assert mode_of(out) == 0o700
    assert mode_of(out / "ctl01/etc/patroni/config.yml") == 0o600
    assert mode_of(out / "ctl01/etc/default/etcd") == 0o644
    assert mode_of(out / "ctl01/usr/local/sbin/cloudx-bind-direct") == 0o755


def test_a_used_directory_is_refused_unless_forced(tmp_path, files):
    out = tmp_path / "out"
    out.mkdir()
    (out / "left-over").write_text("x")
    with pytest.raises(FileExistsError, match="--force"):
        ha_render.write(files, out)
    assert not (out / "ctl01").exists()
    ha_render.write(files, out, force=True)
    (out / "ctl01/etc/patroni/config.yml").chmod(0o644)
    ha_render.write(files, out, force=True)
    assert mode_of(out / "ctl01/etc/patroni/config.yml") == 0o600


def test_the_readme_has_an_install_command_for_every_file(tmp_path, files):
    readme = ha_render.readme(files)
    for path, (_, mode) in files.items():
        node, _, rest = path.partition("/")
        if node != "ctl01":
            continue
        owner = " -o postgres -g postgres" if rest == "etc/patroni/config.yml" else ""
        assert f"sudo install -D -m {mode:o}{owner} {rest} /{rest}\n" in readme
    assert "tls enable" in readme and "hosts.snippet" in readme


def test_manage_ha_render_writes_the_pack(tmp_path, capsys):
    (tmp_path / "ha.toml").write_text(LAB)
    (tmp_path / "secrets.toml").write_text('replication_password = "r"\nsuperuser_password = "s"\n')
    out = tmp_path / "out"
    args = ["ha", "render", "--inventory", str(tmp_path / "ha.toml"), "--secrets", str(tmp_path / "secrets.toml"), "--out", str(out)]

    assert manage.main(args) == 0
    assert (out / "README.txt").exists() and (out / "ctl03/etc/keepalived/keepalived.conf").exists()
    assert str(out) in capsys.readouterr().out

    with pytest.raises(SystemExit, match="--force"):
        manage.main(args)
    assert manage.main([*args, "--force"]) == 0


def test_manage_ha_render_explains_a_bad_inventory(tmp_path):
    (tmp_path / "ha.toml").write_text(LAB.replace("router_id", "routerid"))
    (tmp_path / "secrets.toml").write_text('replication_password = "r"\nsuperuser_password = "s"\n')
    with pytest.raises(SystemExit, match="routerid"):
        manage.main(["ha", "render", "--inventory", str(tmp_path / "ha.toml"), "--secrets", str(tmp_path / "secrets.toml"),
                     "--out", str(tmp_path / "out")])
    assert not (tmp_path / "out").exists()


def test_the_inventory_shown_in_the_tutorial_renders(tmp_path):
    page = (ROOT / "docs/tutorials/ha-control-plane.md").read_text()
    example = page.split("```toml\n# ha.toml")[1].split("```")[0]
    rendered = ha_render.render(inventory(tmp_path, "# ha.toml" + example), SECRETS)
    assert "bind 172.20.0.151:5432" in body(rendered, "ctl01/etc/haproxy/haproxy.cfg")
    assert lines(rendered, "ctl01/etc/rabbitmq/rabbitmq-env.conf") == ["NODENAME=rabbit@ctl01-c"]


def test_the_readme_says_what_to_restart_and_that_the_pack_is_plain(files):
    text = ha_render.readme(files)
    assert "restart etcd" in text
    assert "ovnnb_db.db" in text
    assert "restart nginx and every service that got an ha-bind.conf, before HAProxy" in text
    assert "replace the TLS settings" in text and "haproxy.cfg" in text.split("replace the TLS settings")[0].splitlines()[-1]


@pytest.mark.parametrize("loader, name", [(ha_render.load_inventory, "ha.toml"), (ha_render.load_secrets, "secrets.toml")])
def test_a_toml_syntax_error_names_the_file(tmp_path, loader, name):
    path = tmp_path / name
    path.write_text("vip = \n")
    with pytest.raises(ValueError, match=name):
        loader(path)


def test_the_direct_service_wrapper_runs_against_the_launcher_it_ships_beside(tmp_path, monkeypatch):
    """cloudx-bind-direct is written out as text, so only running it shows that what it imports from shared exists."""
    from shared import config, launcher

    for name in ("node.crt", "node.key", "enabled"):
        (tmp_path / name).write_text("x")
    execs = []
    monkeypatch.setattr(launcher, "TLS_DIR", tmp_path)
    monkeypatch.setattr(config, "load_service_config", lambda name: {})
    monkeypatch.setattr(os, "execv", lambda path, argv: execs.append(argv))
    monkeypatch.setattr(sys, "argv", ["cloudx-bind-direct", "dashboard", "/opt/cloudx/services/dashboard", "8080", "1", "10.0.0.11"])

    exec(compile(ha_render._WRAPPER, "cloudx-bind-direct", "exec"), {"__name__": "__main__"})

    argv = execs[0]
    assert argv[argv.index("--bind") + 1] == "10.0.0.11:8080"
    assert argv[argv.index("--certfile") + 1] == str(tmp_path / "node.crt")   # `tls enable` reaches a bound-address dashboard too


# --- moving DNS addresses --------------------------------------------------------------------------------------------------

DNS = '\n[dns]\npublic = ["203.0.113.10", "203.0.113.11"]\nresolver = "172.20.0.118"\nrouter_id = 171\ndomain = "cloud.example"\n'


def instances(files, node):
    text = files[f"{node}/etc/keepalived/keepalived.conf"][0]
    out = {}
    for block in text.split("vrrp_instance ")[1:]:
        block = block.split("\n}\n")[0]
        words = block.split()
        out[words[0]] = {k: words[words.index(k) + 1] for k in ("priority", "virtual_router_id")} | {"text": block, "address": block.split("virtual_ipaddress {")[1].split()[0]}
    return out


def test_without_a_dns_table_nothing_about_dns_is_written(tmp_path):
    files = ha_render.render(inventory(tmp_path), SECRETS)
    assert not [p for p in files if "dns" in p] and "DNS" not in files["ctl01/etc/keepalived/keepalived.conf"][0]


def test_each_dns_address_moves_alone_and_starts_on_another_controller(tmp_path):
    files = ha_render.render(inventory(tmp_path, LAB + DNS), SECRETS)
    by_node = {n: instances(files, n) for n in ("ctl01", "ctl02", "ctl03")}
    names = {"DNS_NS1": ("203.0.113.10/16", "171"), "DNS_NS2": ("203.0.113.11/16", "172"), "DNS_RESOLVER": ("172.20.0.118/16", "173")}
    first = []
    for name, (address, router) in names.items():
        for node in by_node:
            i = by_node[node][name]
            assert (i["address"], i["virtual_router_id"]) == (address, router)
            assert "nopreempt" not in i["text"] and "preempt_delay" in i["text"]   # comes back, so that one controller does not end with all
        ranks = {node: int(by_node[node][name]["priority"]) for node in by_node}
        assert len(set(ranks.values())) == 3
        first.append(max(ranks, key=ranks.get))
    assert first == ["ctl01", "ctl02", "ctl03"]
    assert "chk_dns_auth" in by_node["ctl01"]["DNS_NS1"]["text"] and "chk_dns_resolver" in by_node["ctl01"]["DNS_RESOLVER"]["text"]
    assert "nopreempt" in by_node["ctl01"]["VI_1"]["text"] and "chk_dns" not in by_node["ctl01"]["VI_1"]["text"]


def test_the_dns_check_asks_the_name_server_of_this_host(tmp_path):
    from services.dns_worker.app.main import CHECK_PORTS
    files = ha_render.render(inventory(tmp_path, LAB + DNS), SECRETS)
    script, mode = files["ctl02/usr/local/sbin/cloudx-check-dns"]
    assert mode == 0o755 and "@127.0.0.1" in script
    conf = files["ctl02/etc/keepalived/keepalived.conf"][0]
    for role, port in CHECK_PORTS.items():
        assert f'script "/usr/local/sbin/cloudx-check-dns {port} cloud.example"' in conf, role
    assert "usr/local/sbin/cloudx-check-dns" in files["README.txt"][0] and "dns_public_address = 203.0.113.10, 203.0.113.11" in files["README.txt"][0]


@pytest.mark.parametrize("change, message", [
    (("203.0.113.11", "203.0.113.10"), "appears twice"), (("203.0.113.10", "172.20.0.170"), "already"), (("172.20.0.118", "172.20.0.172"), "already"),
    (("router_id = 171", "router_id = 168"), "170"), (("router_id = 171", "router_id = 254"), "router_id"), (('domain = "cloud.example"', 'domain = "a; reboot"'), "domain"),
    (('public = ["203.0.113.10", "203.0.113.11"]', "public = []"), "public"), (("resolver =", "resolvers ="), "unknown key")])
def test_a_wrong_dns_table_is_refused(tmp_path, change, message):
    assert change[0] in DNS
    with pytest.raises(ValueError, match=message):
        inventory(tmp_path, LAB + DNS.replace(*change))
