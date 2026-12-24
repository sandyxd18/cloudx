"""`host drain --move-volumes` picks its target when none is given (an enabled compute node that is an LVM storage node
with the most free space) and moves only the volumes that fit in the target's free space."""
import pytest

from tests.cli.test_host_drain import C, V, MoveFake, _drain, _lv, _posts, _server, host_cmd


class PoolFake(MoveFake):
    """MoveFake that also answers GET /scheduler-stats/get_pools and GET /os-services."""

    def __init__(self, *args, pools=None, services=None, **kw):
        super().__init__(*args, **kw)
        self.pools, self.services = pools, services

    def __call__(self, method, url, profile="default", **kw):
        if method == "get" and url == f"{V}/scheduler-stats/get_pools":
            self.calls.append((method, "V/scheduler-stats/get_pools", None))
            if isinstance(self.pools, BaseException):
                raise self.pools
            return {"pools": [{"name": f"{h}@lvm#lvm", "capabilities": {"host": h, "free_capacity_gb": free,
                                                                         **({"error": "no answer"} if free is None else {})}}
                              for h, free in (self.pools or {}).items()]}
        if method == "get" and url == f"{C}/os-services":
            return {"services": [{"host": h, "status": status, "forced_down": status == "down"}
                                 for h, status in (self.services or {}).items()]}
        return super().__call__(method, url, profile, **kw)


def installer(monkeypatch):
    """What the `install` fixture returns: put a fake API in place of the CLI's (other test modules use it too)."""
    def _install(fake):
        monkeypatch.setattr(host_cmd, "_api", fake)
        monkeypatch.setattr(host_cmd, "DEFAULT_URLS", {"compute": C, "volume": V, "ha": "http://ha.test:8020"})
        monkeypatch.setattr(host_cmd.time, "sleep", lambda s: fake.sleeps.append(s))
        return fake
    return _install


@pytest.fixture
def install(monkeypatch):
    return installer(monkeypatch)


SERVICES = {"n1": "enabled", "n2": "enabled", "n3": "enabled", "n4": "disabled", "n5": "down"}


def _targets(fake):
    return [body["os-migrate_volume"]["node"] for url, body in _posts(fake) if "os-migrate_volume" in (body or {})]


def test_without_a_target_the_enabled_lvm_node_with_the_most_free_space_is_picked(install):
    fake = install(PoolFake([_server("s1", "a")], [_lv("root-s1", "s1", size=20)], after={"s1": [("ACTIVE", "n3")]},
                            pools={"n1": 500, "n2": 30, "n3": 60, "n4": 900, "n5": 900, "n6": 900}, services=SERVICES))

    res = _drain("--move-volumes")

    assert res.exit_code == 0, res.output
    assert "n3" in res.output and _targets(fake) == ["n3"]
    assert ("C/servers/s1/live-migrate", {"host": "n3"}) in _posts(fake)


def test_a_node_whose_free_space_is_unknown_is_not_picked(install):
    fake = install(PoolFake([_server("s1", "a")], [_lv("root-s1", "s1", size=20)], after={"s1": [("ACTIVE", "n2")]},
                            pools={"n2": 25, "n3": None}, services=SERVICES))

    res = _drain("--move-volumes")

    assert res.exit_code == 0, res.output
    assert _targets(fake) == ["n2"]


@pytest.mark.parametrize("pools", [{}, {"n1": 900, "n4": 900}, RuntimeError("boom")], ids=["none", "only unusable", "no answer"])
def test_without_a_usable_node_nothing_moves_and_the_drain_asks_for_a_target(install, pools):
    error = SystemExit(1) if isinstance(pools, RuntimeError) else None
    fake = install(PoolFake([_server("s1", "a")], [_lv("root-s1", "s1")], pools=error or pools, services=SERVICES))

    res = _drain("--move-volumes")

    assert res.exit_code == 1
    assert "--target" in res.output and "nothing was changed" in res.output
    assert [c for c in fake.calls if c[0] != "get"] == []   # the node is not even disabled


def test_volumes_that_do_not_fit_in_the_targets_free_space_hold_their_server_back(install):
    servers = [_server("s1", "a"), _server("s2", "b")]
    volumes = [_lv("root-s1", "s1", size=20), _lv("root-s2", "s2", size=20)]
    fake = install(PoolFake(servers, volumes, after={"s1": [("ACTIVE", "n2")]}, pools={"n2": 30}, services=SERVICES))

    res = _drain("--move-volumes", "--target", "n2")

    assert res.exit_code == 1
    assert _targets(fake) == ["n2"]
    assert "30 GB free" in res.output and "vol-root-s2" in res.output


def test_a_dry_run_shows_the_picked_target_and_what_does_not_fit(install):
    servers = [_server("s1", "a"), _server("s2", "b")]
    volumes = [_lv("root-s1", "s1", size=20), _lv("root-s2", "s2", size=20)]
    fake = install(PoolFake(servers, volumes, pools={"n2": 30}, services=SERVICES))

    res = _drain("--move-volumes", "--dry-run")

    assert res.exit_code == 1
    assert "n2" in res.output and "30 GB free" in res.output
    assert _posts(fake) == [] and not any(m == "put" for m, _u, _b in fake.calls)


def test_with_a_target_and_no_capacity_answer_the_volumes_still_move_with_a_warning(install):
    fake = install(PoolFake([_server("s1", "a")], [_lv("root-s1", "s1", size=20)], after={"s1": [("ACTIVE", "n2")]},
                            pools=SystemExit(1), services=SERVICES))

    res = _drain("--move-volumes", "--target", "n2")

    assert res.exit_code == 0, res.output
    assert "free space" in res.output and _targets(fake) == ["n2"]


def test_a_target_that_is_not_an_lvm_node_is_refused_before_anything_changes(install):
    fake = install(PoolFake([_server("s1", "a")], [_lv("root-s1", "s1")], pools={"n3": 100}, services=SERVICES))

    res = _drain("--move-volumes", "--target", "n2")

    assert res.exit_code == 1 and "not an LVM storage node" in res.output
    assert [c for c in fake.calls if c[0] != "get"] == []


def test_short_and_full_host_names_match():
    services = [{"host": "comp02.lab", "status": "enabled", "forced_down": False}]
    assert host_cmd.pick_target("comp01", {"comp01": 900, "comp02": 50}, services) == "comp02"
