import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import compute  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

NET, COMPUTE = "http://net.test:8001", "http://compute.test:8003"


def _capture(monkeypatch, refuse=None):
    """The requests the command makes; `refuse` ends the call whose URL ends in it the way _api does."""
    calls = []

    def fake_api(method, url, profile="default", **kw):
        calls.append((method, url, kw.get("json")))
        if refuse and url.endswith(refuse):
            sys.exit(1)
        if url.startswith(f"{NET}/subnets/"):
            return {"id": "sub-2", "name": "rack2"}
        return {"id": "port-9"} if url == f"{NET}/ports" else {"status": "attaching"}

    monkeypatch.setattr(compute, "_api", fake_api)
    monkeypatch.setattr(compute, "DEFAULT_URLS", {"network": NET, "compute": COMPUTE})
    return calls


def add(*args):
    return CliRunner().invoke(cli, ["server", "port", "add", "vm1", *args])


def test_a_new_port_takes_its_address_from_the_named_subnet(monkeypatch):
    # the API looks a subnet of fixed_ips up by ID only and skips one it does not find, so a name is resolved first
    calls = _capture(monkeypatch)

    res = add("--network", "net1", "--subnet", "rack2")

    assert res.exit_code == 0, res.output
    assert calls == [
        ("get", f"{NET}/subnets/rack2", None),
        ("post", f"{NET}/ports", {"name": "vm1-port", "network": "net1", "fixed_ips": [{"subnet_id": "sub-2"}]}),
        ("post", f"{COMPUTE}/servers/vm1/ports", {"port": "port-9"}),
    ]


def test_without_a_subnet_the_request_is_as_before(monkeypatch):
    calls = _capture(monkeypatch)

    assert add("--network", "net1").exit_code == 0

    assert calls[0] == ("post", f"{NET}/ports", {"name": "vm1-port", "network": "net1"})
    assert len(calls) == 2


def test_an_unknown_subnet_makes_no_port(monkeypatch):
    calls = _capture(monkeypatch, refuse="/subnets/typo")

    res = add("--network", "net1", "--subnet", "typo")

    assert res.exit_code == 1
    assert [c[0] for c in calls] == ["get"]


def test_a_subnet_goes_with_a_new_port_only(monkeypatch):
    calls = _capture(monkeypatch)

    res = add("--port", "port-1", "--subnet", "rack2")

    assert res.exit_code == 2 and "--network" in res.output, res.output
    assert not calls


def test_a_port_made_but_not_attached_is_named_so_it_can_be_removed(monkeypatch):
    # it keeps the name <server>-port, so the next try would answer "port already exists"
    calls = _capture(monkeypatch, refuse="/servers/vm1/ports")

    res = add("--network", "net1", "--subnet", "rack2")

    assert res.exit_code == 1
    assert "cloudx port delete port-9" in res.output
    assert not [c for c in calls if c[0] == "delete"]   # a failed answer does not prove the server did not take it


def test_a_port_the_user_brought_is_not_offered_for_deletion(monkeypatch):
    _capture(monkeypatch, refuse="/servers/vm1/ports")

    res = add("--port", "port-1")

    assert res.exit_code == 1
    assert "port delete" not in res.output
