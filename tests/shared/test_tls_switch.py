"""`cloudx-manage tls enable|disable`: the listen includes of the nginx APIs switch between plain and TLS, and nginx is only reloaded
when its own test accepts the result."""
import subprocess

import pytest

from services.shared import manage, tls_switch

PLAIN = "listen {port};\n"
TLS = ("listen {port} ssl;\nssl_certificate {d}/node.crt;\nssl_certificate_key {d}/node.key;\nssl_protocols TLSv1.2 TLSv1.3;\n")


RESTART = ["systemctl", "try-restart", "cloudx-dashboard.service", "cloudx-object-store-api.service"]   # they read the marker at start


class FakeRun:
    def __init__(self, fail_test=False):
        self.calls, self.fail_test = [], fail_test

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        if self.fail_test and cmd[:2] == ["nginx", "-t"]:
            return subprocess.CompletedProcess(cmd, 1, "", "nginx: [emerg] bad certificate")
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture
def node(tmp_path):
    tls, conf = tmp_path / "tls", tmp_path / "conf.d"
    (tls / "listen").mkdir(parents=True)
    conf.mkdir()
    for name, port in (("auth-api", 8005), ("image-api", 8002)):
        (tls / "listen" / f"{name}.inc").write_text(PLAIN.format(port=port))
        (conf / f"cloudx-{name}.conf").write_text(f"server {{ include {tls}/listen/{name}.inc; }}\n")
    (tls / "node.crt").write_text("c")
    (tls / "node.key").write_text("k")
    return tls, conf


def incs(tls):
    return {p.name: p.read_text() for p in sorted((tls / "listen").glob("*.inc"))}


def test_enable_switches_every_include_keeps_the_ports_and_tests_before_it_reloads(node):
    tls, conf = node
    run = FakeRun()

    tls_switch.enable(tls, conf, run)

    assert incs(tls) == {"auth-api.inc": TLS.format(port=8005, d=tls), "image-api.inc": TLS.format(port=8002, d=tls)}
    assert (tls / "enabled").exists()
    assert run.calls == [["nginx", "-t"], ["systemctl", "reload", "nginx"], RESTART]


def test_disable_writes_the_plain_lines_back_and_removes_the_marker(node):
    tls, conf = node
    tls_switch.enable(tls, conf, FakeRun())

    tls_switch.disable(tls, conf, FakeRun())

    assert incs(tls) == {"auth-api.inc": PLAIN.format(port=8005), "image-api.inc": PLAIN.format(port=8002)}
    assert not (tls / "enabled").exists()


def test_a_failing_nginx_test_changes_nothing_and_reloads_nothing(node):
    tls, conf = node
    before = incs(tls)
    run = FakeRun(fail_test=True)

    with pytest.raises(RuntimeError, match="bad certificate"):
        tls_switch.enable(tls, conf, run)

    assert incs(tls) == before and not (tls / "enabled").exists()
    assert ["systemctl", "reload", "nginx"] not in run.calls


def test_enable_without_the_certificate_or_the_key_changes_nothing(node):
    tls, conf = node
    before = incs(tls)
    (tls / "node.key").unlink()

    with pytest.raises(FileNotFoundError, match="node.key"):
        tls_switch.enable(tls, conf, FakeRun())

    assert incs(tls) == before


def test_enable_twice_is_the_same_as_once(node):
    tls, conf = node
    tls_switch.enable(tls, conf, FakeRun())
    once = incs(tls)

    lines = tls_switch.enable(tls, conf, FakeRun())

    assert incs(tls) == once and lines == []


def test_a_snippet_of_an_older_package_is_reported_and_left_alone(node):
    tls, conf = node
    (conf / "cloudx-dns-api.conf").write_text("server { listen 8016; }\n")

    lines = tls_switch.enable(tls, conf, FakeRun())

    assert any(line.startswith("skipped: ") and "cloudx-dns-api.conf" in line for line in lines)


def test_manage_runs_enable_and_disable(node, monkeypatch):
    tls, conf = node
    run = FakeRun()
    monkeypatch.setattr(tls_switch, "TLS_DIR", tls)
    monkeypatch.setattr(tls_switch, "NGINX_CONF_DIR", conf)
    monkeypatch.setattr(tls_switch, "_run", run)

    assert manage.main(["tls", "enable"]) == 0
    assert (tls / "enabled").exists()
    assert manage.main(["tls", "disable"]) == 0
    assert not (tls / "enabled").exists()


def test_the_direct_services_are_restarted_when_the_marker_changes_and_not_when_it_does_not(node):
    tls, conf = node
    first, again, off = FakeRun(), FakeRun(), FakeRun()

    tls_switch.enable(tls, conf, first)
    tls_switch.enable(tls, conf, again)
    tls_switch.disable(tls, conf, off)

    assert RESTART in first.calls and RESTART not in again.calls and RESTART in off.calls


def test_a_failing_nginx_test_restarts_nothing(node):
    tls, conf = node
    run = FakeRun(fail_test=True)

    with pytest.raises(RuntimeError):
        tls_switch.enable(tls, conf, run)

    assert RESTART not in run.calls


def test_a_listen_line_bound_to_one_address_keeps_its_address_both_ways(node):
    # HA: the VIP port belongs to HAProxy, so nginx listens on the node's own address (docs/tutorials/ha-control-plane.md 3.5)
    tls, conf = node
    (tls / "listen" / "auth-api.inc").write_text("listen 172.20.0.171:8005;\n")

    tls_switch.enable(tls, conf, FakeRun())
    assert incs(tls)["auth-api.inc"].startswith("listen 172.20.0.171:8005 ssl;\n")
    assert incs(tls)["image-api.inc"].startswith("listen 8002 ssl;\n")

    tls_switch.disable(tls, conf, FakeRun())
    assert incs(tls)["auth-api.inc"] == "listen 172.20.0.171:8005;\n"
