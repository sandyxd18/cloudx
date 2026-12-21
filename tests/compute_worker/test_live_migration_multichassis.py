"""Live migration with an OVN multi-chassis handover and over TLS.

The target answers prepare with its chassis name and whether it migrates over TLS. The source then asks networking-api
to bind the server's ports on both chassis (requested-chassis=src,dst, activation-strategy=rarp), lets the target give
its taps the iface-id before the guest moves (OVN holds the target's copy until the guest's RARP), and takes the options
away once the migration has ended, whichever way. When networking-api cannot set them, the old handover is used."""
import pytest

pytest.importorskip("fastapi")

from services.compute_worker.app import live_migration, network_manager, port_chassis  # noqa: E402
from tests.compute_worker import test_live_migration_source as src  # noqa: E402
from tests.compute_worker.test_live_migration_source import fakes  # noqa: E402,F401  (fixture)


@pytest.fixture
def mc(fakes, monkeypatch):  # noqa: F811
    fakes.rpc.replies["live_migrate_prepare"] = {**fakes.rpc.replies["live_migrate_prepare"], "chassis": "chassis-b", "tls": False}
    monkeypatch.setattr(live_migration, "LIVE_MIGRATION_MULTI_CHASSIS", True)
    monkeypatch.setattr(live_migration, "LIVE_MIGRATION_TLS", False)
    monkeypatch.setattr(live_migration.network_manager, "chassis_name", lambda: "chassis-a")
    monkeypatch.setattr(live_migration, "_networking_url", lambda args: "http://net")
    fakes.start_error = None
    fakes.end_errors = []

    def start(url, port_ids, chassis):
        fakes.log("ports_start", url, list(port_ids), list(chassis))
        return fakes.start_error

    def end(url, port_ids):
        fakes.log("ports_end", url, list(port_ids))
        return list(fakes.end_errors)

    monkeypatch.setattr(live_migration.port_chassis, "start", start)
    monkeypatch.setattr(live_migration.port_chassis, "end", end)
    return fakes


def _args(f):
    return {**src._args(f), "ports": [{"id": "p-main"}, {"id": "p-extra"}]}


def _steps(f):
    keep = ("live_migrate_prepare", "ports_start", "live_migrate_finish", "migrate_domain", "delete_tap", "ports_end",
            "live_migrate_rollback", "notify")
    return [c[0] for c in f.calls if c[0] in keep]


def test_both_chassis_carry_the_port_while_the_guest_moves(mc):
    src._run(mc, _args(mc))

    assert _steps(mc) == ["live_migrate_prepare", "ports_start", "live_migrate_finish", "migrate_domain",
                          "delete_tap", "delete_tap", "live_migrate_finish", "ports_end", "notify"]
    assert mc.of("ports_start") == [("http://net", ["p-main", "p-extra"], ["chassis-a", "chassis-b"])]
    assert mc.of("ports_end") == [("http://net", ["p-main", "p-extra"])]
    assert src._notified(mc) == [("success", None, "live_migrate")]


def test_without_a_chassis_from_the_target_the_old_handover_is_used(mc):
    del mc.rpc.replies["live_migrate_prepare"]["chassis"]   # a target on the old code

    src._run(mc, _args(mc))

    assert _steps(mc) == ["live_migrate_prepare", "migrate_domain", "delete_tap", "delete_tap", "live_migrate_finish", "notify"]
    assert src._notified(mc) == [("success", None, "live_migrate")]


def test_switched_off_it_is_not_used(mc, monkeypatch):
    monkeypatch.setattr(live_migration, "LIVE_MIGRATION_MULTI_CHASSIS", False)

    src._run(mc, _args(mc))

    assert "ports_start" not in _steps(mc) and "ports_end" not in _steps(mc)


def test_when_networking_refuses_the_migration_goes_on_the_old_way_and_says_so(mc):
    mc.start_error = "networking-api answered 502"

    src._run(mc, _args(mc))

    assert _steps(mc) == ["live_migrate_prepare", "ports_start", "ports_end", "migrate_domain",
                          "delete_tap", "delete_tap", "live_migrate_finish", "notify"]
    [(result, message, _action)] = src._notified(mc)
    assert result == "success" and "multi-chassis" in message and "networking-api answered 502" in message


def test_when_the_early_binding_fails_the_options_go_and_the_old_way_is_used(mc):
    calls = {"n": 0}
    real = mc.rpc.call

    def call(queue, method, args, timeout=None):
        if method == "live_migrate_finish":
            calls["n"] += 1
            if calls["n"] == 1:
                mc.log(method, queue, args, timeout)
                raise RuntimeError("target worker busy")
        return real(queue, method, args, timeout)

    mc.rpc.call = call
    src._run(mc, _args(mc))

    assert _steps(mc) == ["live_migrate_prepare", "ports_start", "live_migrate_finish", "ports_end", "migrate_domain",
                          "delete_tap", "delete_tap", "live_migrate_finish", "notify"]
    [(result, message, _action)] = src._notified(mc)
    assert result == "success" and "multi-chassis" in message


def test_a_failed_migration_rolls_back_the_target_before_the_options_go(mc):
    mc.migrate_error = RuntimeError("unable to connect")

    src._run(mc, _args(mc))

    steps = _steps(mc)
    assert steps.index("live_migrate_rollback") < steps.index("ports_end")
    assert src._notified(mc)[0][0] == "error"


def test_when_it_is_unclear_where_the_guest_runs_the_options_stay(mc):
    mc.migrate_error = RuntimeError("lost")
    mc.source_state = None   # gone from here, but no job was started: unclear

    src._run(mc, _args(mc))

    assert "ports_end" not in _steps(mc) and "live_migrate_rollback" not in _steps(mc)


def test_a_failure_to_take_the_options_away_is_reported_but_still_a_success(mc):
    mc.end_errors = ["port p-extra: networking-api unreachable"]

    src._run(mc, _args(mc))

    [(result, message, _action)] = src._notified(mc)
    assert result == "success" and "p-extra" in message


# ── TLS ──

@pytest.mark.parametrize("source_tls, target_tls", [(True, False), (False, True)])
def test_nodes_that_differ_in_tls_do_not_migrate(mc, monkeypatch, source_tls, target_tls):
    monkeypatch.setattr(live_migration, "LIVE_MIGRATION_TLS", source_tls)
    mc.rpc.replies["live_migrate_prepare"]["tls"] = target_tls

    src._run(mc, _args(mc))

    assert "migrate_domain" not in _steps(mc) and "ports_start" not in _steps(mc)
    assert "live_migrate_rollback" in _steps(mc)
    [(result, message, _action)] = src._notified(mc)
    assert result == "error" and "TLS" in message


def test_a_target_on_the_old_code_counts_as_without_tls(mc, monkeypatch):
    monkeypatch.setattr(live_migration, "LIVE_MIGRATION_TLS", True)
    del mc.rpc.replies["live_migrate_prepare"]["tls"]

    src._run(mc, _args(mc))

    assert src._notified(mc)[0][0] == "error"


def test_over_tls_libvirt_is_asked_for_an_encrypted_stream(mc, monkeypatch):
    monkeypatch.setattr(live_migration, "LIVE_MIGRATION_TLS", True)
    monkeypatch.setattr(live_migration, "LIVE_MIGRATION_URI", "qemu+tls://{host}/system")
    mc.rpc.replies["live_migrate_prepare"]["tls"] = True

    src._run(mc, _args(mc))

    [(_name, uri, _xml, kwargs)] = mc.of("migrate_domain")
    assert uri == "qemu+tls://node-b.mig/system" and kwargs["tls"] is True


def test_the_default_uri_follows_the_tls_setting(monkeypatch):
    from services.compute_worker.app import config
    assert config.default_migration_uri(False) == "qemu+ssh://root@{host}/system"
    assert config.default_migration_uri(True) == "qemu+tls://{host}/system"


# ── the target ──

def test_chassis_name_is_the_ovs_system_id(monkeypatch):
    seen = []
    monkeypatch.setattr(network_manager, "run", lambda cmd, **k: seen.append(cmd) or type("R", (), {"stdout": '"comp01"\n'})())

    assert network_manager.chassis_name() == "comp01"
    assert seen == [["ovs-vsctl", "get", "Open_vSwitch", ".", "external_ids:system-id"]]


# ── port_chassis: the calls to networking-api ──

class Http:
    def __init__(self, codes=None, error=None):
        self.calls, self.codes, self.error = [], codes or {}, error

    def _answer(self, method, url, **kw):
        self.calls.append((method, url, kw.get("json")))
        if self.error:
            raise self.error
        return type("R", (), {"status_code": self.codes.get(url, 200), "text": "nope"})()

    def put(self, url, **kw):
        return self._answer("PUT", url, **kw)

    def delete(self, url, **kw):
        return self._answer("DELETE", url, **kw)


def test_start_asks_for_both_chassis_on_every_port(monkeypatch):
    http = Http()
    monkeypatch.setattr(port_chassis, "requests", http)
    monkeypatch.setattr(port_chassis, "internal_headers", lambda: {})

    assert port_chassis.start("http://net/", ["p1", "p2"], ["a", "b"]) is None
    assert http.calls == [("PUT", "http://net/internal/ports/p1/migration", {"chassis": ["a", "b"]}),
                          ("PUT", "http://net/internal/ports/p2/migration", {"chassis": ["a", "b"]})]


def test_start_stops_at_the_first_refusal_and_names_it(monkeypatch):
    http = Http(codes={"http://net/internal/ports/p1/migration": 502})
    monkeypatch.setattr(port_chassis, "requests", http)
    monkeypatch.setattr(port_chassis, "internal_headers", lambda: {})

    error = port_chassis.start("http://net", ["p1", "p2"], ["a", "b"])

    assert "p1" in error and "502" in error and len(http.calls) == 1


def test_end_takes_the_options_from_every_port_and_lists_what_failed(monkeypatch):
    http = Http(codes={"http://net/internal/ports/p2/migration": 500, "http://net/internal/ports/p3/migration": 404})
    monkeypatch.setattr(port_chassis, "requests", http)
    monkeypatch.setattr(port_chassis, "internal_headers", lambda: {})

    failures = port_chassis.end("http://net", ["p1", "p2", "p3"])

    assert [c[0] for c in http.calls] == ["DELETE"] * 3
    assert len(failures) == 1 and "p2" in failures[0]   # a port that is gone has no options left


def test_an_unreachable_networking_api_is_an_answer_not_an_exception(monkeypatch):
    monkeypatch.setattr(port_chassis, "requests", Http(error=OSError("connection refused")))
    monkeypatch.setattr(port_chassis, "internal_headers", lambda: {})

    assert "connection refused" in port_chassis.start("http://net", ["p1"], ["a", "b"])
    assert "connection refused" in port_chassis.end("http://net", ["p1"])[0]
