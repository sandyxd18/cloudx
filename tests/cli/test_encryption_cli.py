"""CLI for encryption: `server create --encrypted-root` (with the root volume's type), `volume retype` with --encrypt or
--decrypt."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import compute, storage  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


def _capture(monkeypatch, module, service, url):
    calls = []
    monkeypatch.setattr(module, "_api", lambda method, u, profile="default", **kw: calls.append((method, u, kw.get("json"))) or {"id": "x"})
    monkeypatch.setattr(module, "DEFAULT_URLS", {service: url})
    return calls


def test_server_create_asks_for_an_encrypted_root_of_a_type(monkeypatch):
    calls = _capture(monkeypatch, compute, "compute", "http://compute.test:8003")
    res = CliRunner().invoke(cli, ["server", "create", "vm1", "--image", "cirros", "--network", "net",
                                   "--encrypted-root", "--volume-type", "ceph"])
    assert res.exit_code == 0, res.output
    assert calls[0][2]["encrypted_root"] is True and calls[0][2]["volume_type"] == "ceph"


def test_server_create_without_the_flags_sends_neither(monkeypatch):
    calls = _capture(monkeypatch, compute, "compute", "http://compute.test:8003")
    res = CliRunner().invoke(cli, ["server", "create", "vm1", "--image", "cirros", "--network", "net"])
    assert res.exit_code == 0, res.output
    assert "encrypted_root" not in calls[0][2] and "volume_type" not in calls[0][2]


def test_volume_retype_posts_the_action(monkeypatch):
    calls = _capture(monkeypatch, storage, "volume", "http://bs.test:8004")
    for args in (["data", "fast"], ["data", "fast", "--encrypt"], ["data", "fast", "--decrypt"]):
        res = CliRunner().invoke(cli, ["volume", "retype", *args])
        assert res.exit_code == 0, res.output
    assert calls == [
        ("post", "http://bs.test:8004/volumes/data/action", {"os-retype": {"new_type": "fast"}}),
        ("post", "http://bs.test:8004/volumes/data/action", {"os-retype": {"new_type": "fast", "encrypted": True}}),
        ("post", "http://bs.test:8004/volumes/data/action", {"os-retype": {"new_type": "fast", "encrypted": False}}),
    ]


def test_volume_retype_takes_one_of_encrypt_and_decrypt(monkeypatch):
    calls = _capture(monkeypatch, storage, "volume", "http://bs.test:8004")
    res = CliRunner().invoke(cli, ["volume", "retype", "data", "fast", "--encrypt", "--decrypt"])
    assert res.exit_code != 0 and calls == []
