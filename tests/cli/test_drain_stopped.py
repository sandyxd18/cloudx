"""`host drain --move-volumes` cold-migrates a SHUTOFF server of the node to the target with move_volumes: its LVM volumes
on the node go along, within the target's free space."""
import pytest

from tests.cli.test_drain_capacity import SERVICES, PoolFake, installer
from tests.cli.test_host_drain import _drain, _lv, _posts, _server, host_cmd


@pytest.fixture
def install(monkeypatch):
    return installer(monkeypatch)


def stopped(sid="s1", name="a"):
    return _server(sid, name, status="SHUTOFF")


def test_a_stopped_server_takes_its_local_lvm_volumes_along():
    servers = [stopped()]
    volumes = [_lv("root-s1", "s1", size=10), _lv("d1", "s1", size=5), _lv("multi", "s1", multiattach=True),
               _lv("rep", "s1", replication_status="enabled"), _lv("rbd", "s1", backend="ceph", host=None)]

    [entry] = host_cmd.plan_drain("n1", servers, volumes, target="n2")

    assert entry["action"] == "cold-migrate" and [v["id"] for v in entry["volumes"]] == ["root-s1", "d1"]
    assert "root-s1" in entry["reason"] and "n2" in entry["reason"]
    assert sorted(v["volume"] for v in host_cmd.left_behind("n1", [entry], volumes)) == ["vol-multi", "vol-rep"]


def test_without_a_target_a_stopped_server_moves_alone():
    [entry] = host_cmd.plan_drain("n1", [stopped()], [_lv("root-s1", "s1")])

    assert entry["action"] == "cold-migrate" and "volumes" not in entry


def test_the_server_is_migrated_with_move_volumes_and_nothing_is_copied_beforehand(install):
    fake = install(PoolFake([stopped()], [_lv("root-s1", "s1", size=10)], after={"s1": [("MIGRATING", "n2"), ("SHUTOFF", "n2")]},
                            moves={"root-s1": [("in-use", "n2", None)]}, pools={"n2": 100}, services=SERVICES))

    res = _drain("--move-volumes", "--target", "n2")

    assert res.exit_code == 0, res.output
    posts = [p for p in _posts(fake) if p[0] != "C/os-services/n1"]
    assert posts == [("C/servers/s1/migrate", {"host": "n2", "move_volumes": True})]
    assert "All 1 server(s) moved off n1" in res.output


def test_a_volume_that_stayed_behind_is_named(install):
    install(PoolFake([stopped()], [_lv("root-s1", "s1", size=10), _lv("d1", "s1", size=5)],
                     after={"s1": [("SHUTOFF", "n2")]},
                     moves={"root-s1": [("in-use", "n2", None)],
                            "d1": [("in-use", "n1", "move to n2 failed: lvcreate failed")]},
                     pools={"n2": 100}, services=SERVICES))

    res = _drain("--move-volumes", "--target", "n2")

    assert res.exit_code == 1
    assert "vol-d1" in res.output and "lvcreate failed" in res.output


def test_a_stopped_server_whose_volumes_do_not_fit_is_skipped(install):
    fake = install(PoolFake([stopped()], [_lv("root-s1", "s1", size=50)], after={"s1": [("SHUTOFF", "n2")]},
                            pools={"n2": 30}, services=SERVICES))

    res = _drain("--move-volumes", "--target", "n2")

    assert res.exit_code == 1 and "does not fit" in res.output
    assert not any(url.endswith("/migrate") for url, _ in _posts(fake))


class StayFake(PoolFake):
    """The migrate request answers that a volume stays (block-store refused it before the migration)."""

    def __call__(self, method, url, profile="default", **kw):
        answer = super().__call__(method, url, profile, **kw)
        if method == "post" and url.endswith("/servers/s1/migrate"):
            return {"moving_volumes": ["root-s1"], "staying_volumes": [{"id": "d1", "reason": "a volume with snapshots cannot be moved"}]}
        return answer


def test_the_reason_block_store_gave_for_a_volume_that_stays_is_shown(install):
    install(StayFake([stopped()], [_lv("root-s1", "s1", size=10), _lv("d1", "s1", size=5)], after={"s1": [("SHUTOFF", "n2")]},
                     moves={"root-s1": [("in-use", "n2", None)], "d1": [("in-use", "n1", None)]},
                     pools={"n2": 100}, services=SERVICES))

    res = _drain("--move-volumes", "--target", "n2")

    assert res.exit_code == 1
    assert "volume vol-d1 stayed on n1 (a volume with snapshots cannot be moved)" in res.output
