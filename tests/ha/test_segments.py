"""Segments: hosts that stand in for each other, reserved hosts, the damage limit, and maintenance."""
from datetime import timedelta

import pytest

from tests.ha.test_ha_monitor import T0, Fake, env, kinds, state  # noqa: F401
from tests.ha.test_recovery import at, ha, heard, protect  # noqa: F401


@pytest.fixture
def seg(ha):  # noqa: F811
    """h1 (silent) and h2 in one segment, h3 outside, r1 and r2 reserved; `method(x)` sets how it recovers."""
    m, mon, db, api = ha
    db.add(m.Segment(id="s", name="rack", recovery_method="auto"))
    for name, more in (("h3", {}), ("r1", {"reserved": True, "segment_id": "s"}), ("r2", {"reserved": True, "segment_id": "s"})):
        db.add(m.Host(host=name, initiator_iqn=f"iqn.{name}", last_seen=T0 + timedelta(days=365), state="up", fails=0, **more))
    db.flush()
    for name in ("h1", "h2"):
        db.get(m.Host, name).segment_id = "s"
    db.commit()

    def method(name, **more):
        s = db.get(m.Segment, "s")
        for k, v in {"recovery_method": name, **more}.items():
            setattr(s, k, v)
        db.commit()
    mon.method = method
    mon.reserved = lambda: sorted(h.host for h in db.query(m.Host) if h.reserved)
    return ha


def test_servers_stay_in_their_segment(seg):
    m, mon, db, api = seg
    mon.down()
    assert api.hosts == [["h2"]] and mon.rows()["ok"].status == "done" and mon.reserved() == ["r1", "r2"]


def test_a_host_without_a_segment_leaves_the_choice_to_the_scheduler(seg):
    m, mon, db, api = seg
    db.get(m.Host, "h1").segment_id = None
    db.commit()
    mon.down()
    assert api.hosts == [None]


def test_a_reserved_host_takes_the_servers_and_is_an_ordinary_one_from_then_on(seg):
    m, mon, db, api = seg
    mon.method("reserved_host")
    mon.down()
    assert api.hosts == [["r1"]] and api.opened == ["r1"] and mon.reserved() == ["r2"]
    assert [p for k, p in mon.told if k == "host.reserved_used"] == [{"host": "r1", "segment": "rack", "for_host": "h1", "left": 1}]


def test_the_next_reserved_host_is_used_when_the_first_is_full(seg):
    m, mon, db, api = seg
    mon.method("reserved_host")
    api.full = {"r1"}
    mon.down()
    assert mon.rows()["ok"].status == "pending"
    mon.cycle(db, api, at(45))
    assert api.hosts == [["r1"], ["r1", "r2"]] and mon.rows()["ok"].status == "done" and mon.reserved() == []


def test_a_disk_that_cannot_be_cut_off_uses_up_no_reserved_host(seg):
    m, mon, db, api = seg
    mon.method("reserved_host")
    api.fence_errors = {"vol-ok": "no answer"}
    mon.down()
    mon.cycle(db, api, at(45))
    mon.cycle(db, api, at(70))
    assert api.opened == ["r1"] and mon.reserved() == ["r2"]


def test_auto_priority_takes_a_reserved_host_only_when_the_others_are_full(seg):
    m, mon, db, api = seg
    mon.method("auto_priority")
    api.full = {"h2"}
    mon.down()
    assert api.hosts == [["h2"]] and api.opened == []
    mon.cycle(db, api, at(45))
    assert api.hosts[-1] == ["h2", "r1"] and api.opened == ["r1"] and mon.rows()["ok"].status == "done"


def test_rh_priority_takes_the_others_when_the_reserved_hosts_are_full(seg):
    m, mon, db, api = seg
    mon.method("rh_priority")
    api.full = {"r1"}
    mon.down()
    assert api.hosts == [["r1"]]
    mon.cycle(db, api, at(45))
    assert api.hosts[-1] == ["h2", "r1", "r2"] and mon.rows()["ok"].status == "done"


def test_a_reserved_host_that_is_silent_is_not_used(seg):
    m, mon, db, api = seg
    mon.method("reserved_host")
    db.get(m.Host, "r1").last_seen = T0 - timedelta(days=1)
    db.commit()
    mon.cycle(db, api, T0)
    mon.recovery.report(db, db.get(m.Host, "h1"), "admin", at(1), None)
    mon.cycle(db, api, at(2))
    assert api.opened == ["r2"]


def test_a_segment_with_nobody_left_says_so_and_waits(seg):
    m, mon, db, api = seg
    db.get(m.Host, "h2").segment_id = None
    db.commit()
    mon.down()
    r = mon.rows()["ok"]
    assert r.status == "pending" and "no other host of the segment rack" in r.message and "evacuate" not in kinds(api)


def silent(m, db, *names):
    for name in names:
        db.get(m.Host, name).last_seen = T0 - timedelta(seconds=120)
    db.commit()


def test_when_more_than_half_of_a_segment_is_silent_nothing_is_moved(seg):
    m, mon, db, api = seg
    silent(m, db, "h2", "r1")
    mon.down()
    for t in range(40, 300, 10):
        mon.cycle(db, api, at(t))
    assert api.calls == [] and state(m, db) == "suspect" and db.get(m.Host, "h1").held
    assert [p["host"] for k, p in mon.told if k == "host.recovery_held"] == ["h1", "h2", "r1"]   # once for each
    heard(m, db, at(300))
    mon.cycle(db, api, at(301))
    assert state(m, db) == "up" and not db.get(m.Host, "h1").held


def test_the_limit_can_be_changed_and_an_admin_can_overrule_it(seg):
    m, mon, db, api = seg
    silent(m, db, "h2", "r1")
    mon.down()
    mon.recovery.report(db, db.get(m.Host, "h1"), "admin", at(40), None)
    assert state(m, db) == "recovering"
    db.get(m.Host, "h1").state = "suspect"
    db.commit()
    mon.method("auto", max_down_percent=80)
    mon.cycle(db, api, at(50))
    mon.cycle(db, api, at(81))
    assert ("force_down", "h1") in api.calls


def test_the_limit_is_for_three_hosts_or_more(seg):
    m, mon, db, api = seg
    for name in ("r1", "r2"):
        db.get(m.Host, name).segment_id = None
    silent(m, db, "h2")
    mon.down()
    assert ("force_down", "h1") in api.calls


def test_hosts_that_were_lost_before_do_not_count(seg):
    m, mon, db, api = seg
    for name in ("h2", "r1"):
        db.get(m.Host, name).state = "fenced"
    silent(m, db, "h2", "r1")
    mon.down()
    assert ("force_down", "h1") in api.calls


def test_a_host_in_maintenance_is_left_alone(seg):
    m, mon, db, api = seg
    db.get(m.Host, "h1").maintenance = True
    db.commit()
    mon.down()
    assert api.calls == [] and state(m, db) == "up"
    n = mon.recovery.report(db, db.get(m.Host, "h1"), "pacemaker", at(40), None)
    assert n.status == "ignored" and "maintenance" in n.message


def test_a_host_in_maintenance_takes_no_servers(seg):
    m, mon, db, api = seg
    db.get(m.Host, "h2").maintenance = True
    db.commit()
    mon.down()
    assert "no other host of the segment rack" in mon.rows()["ok"].message


def test_every_server_of_a_segment_can_be_protected(seg):
    m, mon, db, api = seg
    mon.method("auto", protect_all=True)
    api.srv += [{"id": "other", "host": "h1", "status": "ACTIVE", "project_id": "p9"}, {"id": "local", "host": "h1", "status": "ACTIVE", "project_id": "p9"}]
    api.vh |= {"other": ["h2"], "local": ["h1"]}
    mon.down()
    rows = mon.rows()
    assert (rows["other"].status, rows["other"].project_id) == ("done", "p9") and rows["ok"].status == "done"
    assert rows["local"].status == "skipped"
