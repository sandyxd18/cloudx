"""`host drain --move-volumes` also copies the node's detached LVM volumes to the target, after the servers."""
import pytest

from tests.cli.test_drain_capacity import SERVICES, PoolFake, _targets, installer
from tests.cli.test_host_drain import _drain, _lv, _server, host_cmd


@pytest.fixture
def install(monkeypatch):
    return installer(monkeypatch)


def test_a_detached_volume_is_planned_after_the_servers():
    servers = [_server("s1", "a")]
    volumes = [_lv("spare", size=5), _lv("root-s1", "s1"), _lv("busy", status="creating"), _lv("rep", replication_status="enabled"),
               _lv("other", host="n3")]

    plan = host_cmd.plan_drain("n1", servers, volumes, target="n2")

    assert [p["action"] for p in plan] == ["live-migrate", "move-volumes"]
    assert plan[1]["server"] == "volume vol-spare" and [v["id"] for v in plan[1]["volumes"]] == ["spare"]
    left = host_cmd.left_behind("n1", plan, volumes)
    assert sorted(v["volume"] for v in left) == ["vol-busy", "vol-rep"]


def test_without_a_target_detached_volumes_are_not_planned():
    assert host_cmd.plan_drain("n1", [], [_lv("spare")]) == []


def test_the_detached_volume_is_moved_and_counts_as_moved(install):
    fake = install(PoolFake([], [_lv("spare", size=5)], moves={"spare": [("migrating", "n1", None), ("available", "n2", None)]},
                            pools={"n2": 100}, services=SERVICES))

    res = _drain("--move-volumes", "--target", "n2")

    assert res.exit_code == 0, res.output
    assert _targets(fake) == ["n2"] and "volumes moved" in res.output
    assert "All 0 server(s) and 1 detached volume(s) moved off n1" in res.output


def test_a_detached_volume_that_does_not_fit_stays_and_is_listed(install):
    fake = install(PoolFake([_server("s1", "a")], [_lv("root-s1", "s1", size=20), _lv("spare", size=20)],
                            after={"s1": [("ACTIVE", "n2")]}, pools={"n2": 30}, services=SERVICES))

    res = _drain("--move-volumes", "--target", "n2")

    assert res.exit_code == 1
    assert _targets(fake) == ["n2"]          # only the server's root volume
    assert "does not fit" in res.output and "vol-spare" in res.output


def test_a_failed_detached_move_is_reported(install):
    fake = install(PoolFake([], [_lv("spare", size=5)], moves={"spare": [("available", "n1", "move to n2 failed: I/O error")]},
                            pools={"n2": 100}, services=SERVICES))

    res = _drain("--move-volumes", "--target", "n2")

    assert res.exit_code == 1 and "I/O error" in res.output
    assert _targets(fake) == ["n2"]
