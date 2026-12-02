"""`cloudx-manage tls rabbitmq enable|disable`: a drop-in, the service's own copy of the key, a restart that is checked and undone."""
import stat
import subprocess

import pytest

from services.shared import tls_servers


class FakeRun:
    def __init__(self, listener_ok=True):
        self.calls, self.listener_ok = [], listener_ok

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        if cmd[:2] == ["rabbitmq-diagnostics", "-q"] and not self.listener_ok:
            return subprocess.CompletedProcess(cmd, 69, "", "no listener on port 5671")
        return subprocess.CompletedProcess(cmd, 0, "", "")


RESTART = ["systemctl", "restart", "rabbitmq-server"]
CHECK = ["rabbitmq-diagnostics", "-q", "check_port_listener", "5671"]


@pytest.fixture
def node(tmp_path):
    tls, rabbit = tmp_path / "tls", tmp_path / "rabbitmq"
    tls.mkdir()
    rabbit.mkdir()
    for name, body in (("ca.crt", "CA"), ("node.crt", "CERT"), ("node.key", "KEY")):
        (tls / name).write_text(body)
    (rabbit / "rabbitmq.conf").write_text("listeners.tcp.1 = 172.20.0.171:5672\ncluster_partition_handling = pause_minority\n")
    return tls, rabbit


def enable(node, run=None, **kw):
    tls, rabbit = node
    owners = []
    lines = tls_servers.rabbitmq_enable(tls_dir=tls, rabbit_dir=rabbit, run=run or FakeRun(), chown=lambda p, o: owners.append((p.name, o)), **kw)
    return lines, owners


def test_enable_copies_the_files_for_the_broker_and_writes_one_drop_in(node):
    tls, rabbit = node
    run = FakeRun()

    lines, owners = enable(node, run)

    assert (rabbit / "tls" / "server.key").read_text() == "KEY" and (rabbit / "tls" / "server.crt").read_text() == "CERT"
    assert stat.S_IMODE((rabbit / "tls" / "server.key").stat().st_mode) == 0o600
    assert ("server.key", "rabbitmq") in owners
    conf = (rabbit / "conf.d" / "90-cloudx-tls.conf").read_text()
    assert "listeners.ssl.1 = 172.20.0.171:5671" in conf        # the address of the plain listener, the TLS port
    assert f"ssl_options.keyfile = {rabbit}/tls/server.key" in conf and "ssl_options.verify = verify_none" in conf
    assert run.calls == [RESTART, CHECK]
    assert lines


def test_a_broker_without_a_tcp_listener_line_listens_on_every_address(node):
    tls, rabbit = node
    (rabbit / "rabbitmq.conf").write_text("cluster_partition_handling = pause_minority\n")

    enable(node)

    assert "listeners.ssl.default = 5671" in (rabbit / "conf.d" / "90-cloudx-tls.conf").read_text()


def test_every_plain_listener_gets_a_tls_twin_and_the_port_can_be_chosen(node):
    tls, rabbit = node
    (rabbit / "rabbitmq.conf").write_text("listeners.tcp.1 = 10.0.0.1:5672\nlisteners.tcp.2 = 10.0.0.2:5672\n")

    enable(node, port=5999)

    conf = (rabbit / "conf.d" / "90-cloudx-tls.conf").read_text()
    assert "listeners.ssl.1 = 10.0.0.1:5999" in conf and "listeners.ssl.2 = 10.0.0.2:5999" in conf


def test_a_missing_node_key_stops_before_anything_is_written(node):
    tls, rabbit = node
    (tls / "node.key").unlink()
    run = FakeRun()

    with pytest.raises(FileNotFoundError):
        enable(node, run)

    assert run.calls == [] and not (rabbit / "conf.d").exists() and not (rabbit / "tls").exists()


def test_a_broker_that_does_not_listen_is_put_back_and_restarted(node):
    tls, rabbit = node
    run = FakeRun(listener_ok=False)

    with pytest.raises(RuntimeError, match="5671"):
        enable(node, run)

    assert not (rabbit / "conf.d" / "90-cloudx-tls.conf").exists() and not (rabbit / "tls").exists()
    assert run.calls == [RESTART, CHECK, RESTART]


def test_enable_twice_does_not_restart_the_broker_again(node):
    enable(node)
    run = FakeRun()

    lines, _ = enable(node, run)

    assert lines == [] and run.calls == []


def test_disable_removes_the_drop_in_and_the_copies_and_restarts_once(node):
    tls, rabbit = node
    enable(node)
    run = FakeRun()

    lines = tls_servers.rabbitmq_disable(rabbit_dir=rabbit, run=run)

    assert not (rabbit / "conf.d" / "90-cloudx-tls.conf").exists() and not (rabbit / "tls").exists()
    assert run.calls == [RESTART] and lines
    assert tls_servers.rabbitmq_disable(rabbit_dir=rabbit, run=run) == [] and run.calls == [RESTART]


def test_manage_routes_the_four_commands_and_says_when_nothing_changed(monkeypatch, capsys):
    from services.shared import manage
    seen = []
    monkeypatch.setattr(tls_servers, "rabbitmq_enable", lambda port: seen.append(("rabbit-on", port)) or ["rabbitmq: on"])
    monkeypatch.setattr(tls_servers, "rabbitmq_disable", lambda: seen.append("rabbit-off") or [])
    monkeypatch.setattr(tls_servers, "postgres_enable", lambda: seen.append("pg-on") or ["pg: on"])
    monkeypatch.setattr(tls_servers, "postgres_disable", lambda: seen.append("pg-off") or [])

    for argv in (["rabbitmq", "enable", "--port", "5999"], ["rabbitmq", "disable"], ["postgres", "enable"], ["postgres", "disable"]):
        assert manage.main(["tls", *argv]) == 0

    assert seen == [("rabbit-on", 5999), "rabbit-off", "pg-on", "pg-off"]
    out = capsys.readouterr().out
    assert "rabbitmq: on" in out and "nothing to change" in out
