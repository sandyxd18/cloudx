"""`cloudx-manage ha render`: the HA data tier and entry point of three controllers, written from one inventory."""
import tomllib
from pathlib import Path

import pytest

from services.shared import ha_render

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
    assert config["bootstrap"]["dcs"]["postgresql"]["parameters"]["max_connections"] == 300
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
