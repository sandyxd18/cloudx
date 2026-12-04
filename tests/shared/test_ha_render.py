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
