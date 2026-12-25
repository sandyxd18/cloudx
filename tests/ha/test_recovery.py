"""A recovery from the report that a host is down to the last server: what is moved, what is tried again, and who is told."""
from datetime import timedelta

import pytest

from tests.ha.test_ha_monitor import T0, Fake, env, kinds, state  # noqa: F401


def at(seconds):
    return T0 + timedelta(seconds=seconds)


@pytest.fixture
def ha(env, monkeypatch):  # noqa: F811
    m, mon, db, api = env
    mon.told = []
    monkeypatch.setattr(mon.recovery, "publish_event", lambda kind, payload: mon.told.append((kind, payload)))
    mon.down = lambda t=0: (mon.cycle(db, api, at(t)), mon.cycle(db, api, at(t + 31)))
    mon.rows = lambda: {r.server_id: r for r in db.query(m.Recovery)}
    mon.report = lambda: db.query(m.Notification).order_by(m.Notification.created_at.desc()).first()
    return env


def test_every_event_is_in_the_list():
    from shared.events import TYPES
    assert {"host.down", "host.recovered", "server.recover", "server.recover_error"} <= set(TYPES)


def protect(m, db, api, *ids):
    for sid in ids:
        api.srv.append({"id": sid, "host": "h1", "status": "ACTIVE"})
        api.vh[sid] = ["h2"]
        db.add(m.Protected(server_id=sid, project_id="p1"))
    db.commit()


def heard(m, db, when):
    db.get(m.Host, "h1").last_seen = when
    db.commit()


def test_the_owner_and_the_admin_are_told(ha):
    m, mon, db, api = ha
    mon.down()
    assert [k for k, _ in mon.told] == ["host.down", "server.recover", "host.recovered"]
    assert mon.told[1][1] == {"server_id": "ok", "project_id": "p1", "old_host": "h1"} and "project_id" not in mon.told[0][1]
    n = mon.report()
    assert (n.host, n.source, n.status) == ("h1", "monitor", "finished") and "1 moved" in n.message
    assert mon.rows()["ok"].notification_id == n.id


def test_a_server_that_found_no_room_is_tried_again_for_half_an_hour(ha):
    m, mon, db, api = ha
    api.evacuate_error = "No valid host was found"
    mon.down()
    assert mon.rows()["ok"].status == "pending" and "No valid host" in mon.rows()["ok"].message and state(m, db) == "recovering"
    for t in range(40, 600, 10):
        mon.cycle(db, api, at(t))
    tries = kinds(api).count("evacuate")
    assert 5 <= tries <= 8 and kinds(api).count("fence") == 1   # less and less often, and its disks are cut off already
    api.evacuate_error = None
    for t in range(600, 1000, 10):
        mon.cycle(db, api, at(t))
    assert mon.rows()["ok"].status == "done" and state(m, db) == "fenced"


def test_after_half_an_hour_it_has_failed_and_the_owner_hears_why(ha):
    m, mon, db, api = ha
    api.evacuate_error = "No valid host was found"
    mon.down()
    for t in range(40, 2400, 10):
        mon.cycle(db, api, at(t))
    r = mon.rows()["ok"]
    assert r.status == "failed" and "No valid host" in r.message and mon.report().status == "failed" and state(m, db) == "fenced"
    assert [p["reason"] for k, p in mon.told if k == "server.recover_error"] == [r.message]
    n = len(api.calls)
    mon.cycle(db, api, at(2500))
    assert len(api.calls) == n


def test_a_server_whose_disk_cannot_be_cut_off_does_not_hold_up_the_others(ha):
    m, mon, db, api = ha
    protect(m, db, api, "stuck")
    api.fence_errors = {"vol-stuck": "no answer from the storage node"}
    mon.down()
    rows = mon.rows()
    assert rows["ok"].status == "done" and rows["stuck"].status == "pending" and "no answer" in rows["stuck"].message
    assert ("evacuate", "stuck") not in api.calls and state(m, db) == "recovering"
    api.fence_errors = {}
    mon.cycle(db, api, at(60))
    assert mon.rows()["stuck"].status == "done" and state(m, db) == "fenced"


def test_a_second_attempt_does_not_say_that_nobody_was_cut_off(ha):
    m, mon, db, api = ha
    api.fence_errors = {"vol-ok": "no answer"}
    mon.down()
    db.query(m.Recovery).one().cut = "part"   # as after an ha-api that stopped: the first attempt may have done it
    db.commit()
    api.fence_errors, api.unfenced = {}, ["vol-ok"]
    mon.cycle(db, api, at(60))
    assert "an earlier attempt may have cut it off" in mon.rows()["ok"].message and "only the watchdog" not in mon.rows()["ok"].message


def test_five_servers_move_at_a_time(ha):
    m, mon, db, api = ha
    protect(m, db, api, *(f"s{i}" for i in range(11)))
    api.status = "REBUILD"
    mon.down()
    assert kinds(api).count("evacuate") == 5
    mon.cycle(db, api, at(33))
    assert kinds(api).count("evacuate") == 5   # none of them is up yet
    api.status = "ACTIVE"
    mon.cycle(db, api, at(35))
    mon.cycle(db, api, at(37))
    mon.cycle(db, api, at(39))
    assert kinds(api).count("evacuate") == 12 and state(m, db) == "fenced"


def test_other_hosts_are_watched_while_one_is_recovered(ha):
    m, mon, db, api = ha
    api.status = "REBUILD"
    mon.down()
    db.add(m.Host(host="h3", last_seen=at(-120), state="up", fails=0))
    db.commit()
    mon.cycle(db, api, at(40))
    mon.cycle(db, api, at(71))
    assert ("force_down", "h3") in api.calls and state(m, db) == "recovering"


def test_a_server_that_ends_in_error_has_failed_at_once(ha):
    m, mon, db, api = ha
    api.status = "ERROR"
    mon.down()
    assert mon.rows()["ok"].status == "failed" and state(m, db) == "fenced"


def test_a_server_that_does_not_come_up_has_failed_after_five_minutes(ha):
    m, mon, db, api = ha
    api.status = "REBUILD"
    mon.down()
    mon.cycle(db, api, at(300))
    assert mon.rows()["ok"].status == "running"
    mon.cycle(db, api, at(340))
    assert mon.rows()["ok"].status == "failed" and "300 seconds" in mon.rows()["ok"].message


def test_a_host_that_answers_again_keeps_the_servers_that_were_not_touched(ha):
    m, mon, db, api = ha
    api.fence_errors = {"vol-ok": "no answer"}
    mon.down()
    heard(m, db, at(35))
    mon.cycle(db, api, at(45))
    r = mon.rows()["ok"]
    assert r.status == "skipped" and "heard again" in r.message and "evacuate" not in kinds(api)
    assert state(m, db) == "up" and api.calls[-1] == ("force_up", "h1")


def test_a_host_that_answers_again_loses_the_servers_whose_disks_are_cut_off(ha):
    m, mon, db, api = ha
    api.evacuate_error = "No valid host was found"
    mon.down()
    heard(m, db, at(35))
    api.evacuate_error = None
    mon.cycle(db, api, at(45))
    assert mon.rows()["ok"].status == "done" and state(m, db) == "fenced" and "force_up" not in kinds(api)


def test_a_host_without_protected_servers_is_back_by_itself(ha):
    m, mon, db, api = ha
    db.query(m.Protected).delete()
    db.commit()
    mon.down()
    assert state(m, db) == "down"
    mon.cycle(db, api, at(100))
    assert state(m, db) == "down" and api.calls == [("force_down", "h1")]
    heard(m, db, at(110))
    mon.cycle(db, api, at(111))
    assert state(m, db) == "up" and api.calls == [("force_down", "h1"), ("force_up", "h1")]


def test_a_heartbeat_from_before_the_report_does_not_bring_a_host_back(ha):
    m, mon, db, api = ha
    db.query(m.Protected).delete()
    db.commit()
    heard(m, db, at(-5))
    mon.recovery.report(db, db.get(m.Host, "h1"), "pacemaker", at(0), None)
    mon.cycle(db, api, at(2))
    mon.cycle(db, api, at(12))
    assert state(m, db) == "down" and "force_up" not in kinds(api)
    heard(m, db, at(20))
    mon.cycle(db, api, at(22))
    assert state(m, db) == "up"


def test_a_report_from_outside_starts_at_once(ha):
    m, mon, db, api = ha
    heard(m, db, at(-5))   # by its heartbeat it is alive
    n = mon.recovery.report(db, db.get(m.Host, "h1"), "pacemaker", at(0), "power supply")
    assert n.status == "running"
    mon.cycle(db, api, at(1))
    assert ("evacuate", "ok") in api.calls and state(m, db) == "fenced" and mon.report().status == "finished"


def test_a_false_report_moves_nothing(ha):
    m, mon, db, api = ha
    mon.recovery.report(db, db.get(m.Host, "h1"), "pacemaker", at(0), None)
    heard(m, db, at(2))
    mon.cycle(db, api, at(3))
    assert "evacuate" not in kinds(api) and "fence" not in kinds(api) and state(m, db) == "up"


def test_a_second_report_is_ignored(ha):
    m, mon, db, api = ha
    api.status = "REBUILD"
    mon.down()
    n = mon.recovery.report(db, db.get(m.Host, "h1"), "pacemaker", at(35), None)
    assert n.status == "ignored" and "under way" in n.message
    api.status = "ACTIVE"
    mon.cycle(db, api, at(40))
    n = mon.recovery.report(db, db.get(m.Host, "h1"), "pacemaker", at(45), None)
    assert n.status == "ignored" and "fenced" in n.message


def test_a_failed_recovery_can_be_tried_again(ha):
    m, mon, db, api = ha
    api.evacuate_error = "No valid host was found"
    mon.down()
    for t in range(40, 2400, 10):
        mon.cycle(db, api, at(t))
    api.evacuate_error = None
    mon.recovery.again(db, mon.rows()["ok"], at(3000))
    mon.cycle(db, api, at(3001))
    assert mon.rows()["ok"].status == "done" and state(m, db) == "fenced" and mon.report().status == "finished"


def test_when_compute_does_not_answer_the_recovery_waits(ha):
    m, mon, db, api = ha
    api.down_error = "compute-api is away"
    mon.down()
    assert "evacuate" not in kinds(api) and state(m, db) == "recovering" and "compute-api is away" in mon.report().message
    api.down_error = None
    mon.cycle(db, api, at(40))
    assert mon.rows()["ok"].status == "done"


def test_a_deleted_server_is_no_longer_protected(ha):
    m, mon, db, api = ha
    db.add(m.Protected(server_id="gone", project_id="p1"))
    db.commit()
    heard(m, db, at(0))
    api.deleted = {"gone"}
    mon.recovery.forget_deleted(db, api)
    assert [p.server_id for p in db.query(m.Protected)] == ["ok"]
