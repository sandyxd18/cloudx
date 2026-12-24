"""A node whose worker or another of its services does not work is closed to new servers; its guests run on."""

import pytest

from tests.ha.test_ha_monitor import T0, Fake, env, kinds, state  # noqa: F401
from tests.ha.test_recovery import at, ha, heard  # noqa: F401


@pytest.fixture
def node(ha):  # noqa: F811
    """h1 with a watchdog; `watchdog(t, *faults)` is a word from it."""
    m, mon, db, api = ha

    def watchdog(t, *faults):
        h = db.get(m.Host, "h1")
        h.watchdog_at, h.reported = at(t), "; ".join(faults) or None
        db.commit()
    mon.watchdog = watchdog
    mon.host = lambda: (db.expire_all(), db.get(m.Host, "h1"))[1]
    return ha


def test_only_the_worker_is_silent(node):
    m, mon, db, api = node   # its last heartbeat was at -120
    for t in range(0, 300, 10):
        mon.watchdog(t)
        mon.cycle(db, api, at(t))
    assert api.calls == [] and state(m, db) == "up" and mon.host().faults == "cloudx-compute-worker is silent"
    assert api.closed == [("h1", "ha: cloudx-compute-worker is silent")]
    assert mon.told == [("host.degraded", {"host": "h1", "reason": "cloudx-compute-worker is silent"})]
    heard(m, db, at(300))
    mon.watchdog(300)
    mon.cycle(db, api, at(301))
    assert api.opened == ["h1"] and mon.host().faults is None and not mon.host().closed and mon.told[-1] == ("host.healthy", {"host": "h1"})


def test_when_the_watchdog_falls_silent_too_the_node_is_down(node):
    m, mon, db, api = node
    mon.watchdog(0)
    for t in range(0, 110, 10):
        mon.cycle(db, api, at(t))
    assert ("evacuate", "ok") in api.calls and state(m, db) == "fenced"


def test_a_service_that_does_not_run_closes_the_node(node):
    m, mon, db, api = node
    heard(m, db, at(0))
    mon.watchdog(0, "libvirtd does not run")
    mon.cycle(db, api, at(1))
    assert api.closed == [("h1", "ha: libvirtd does not run")] and api.calls == [] and mon.host().faults == "libvirtd does not run"
    mon.watchdog(10)
    mon.cycle(db, api, at(11))
    assert api.opened == ["h1"]


def test_a_node_that_an_admin_has_disabled_stays_disabled(node):
    m, mon, db, api = node
    api.disabled = {"h1"}
    heard(m, db, at(0))
    mon.watchdog(0, "libvirtd does not run")
    mon.cycle(db, api, at(1))
    mon.watchdog(10)
    mon.cycle(db, api, at(11))
    assert api.closed == api.opened == [] and mon.host().faults is None


def test_a_node_with_faults_takes_no_servers_of_a_segment(node):
    m, mon, db, api = node
    db.add(m.Segment(id="s", name="rack", recovery_method="auto"))
    for name in ("h1", "h2"):
        db.get(m.Host, name).segment_id = "s"
    db.get(m.Host, "h2").faults = "libvirtd does not run"
    db.get(m.Host, "h2").reported, db.get(m.Host, "h2").watchdog_at = "libvirtd does not run", at(100)
    db.commit()
    mon.down()
    assert "no other host of the segment rack" in mon.rows()["ok"].message


def test_a_node_that_was_closed_before_it_died_is_opened_when_it_is_back(node):
    m, mon, db, api = node
    db.query(m.Protected).delete()
    db.commit()
    mon.watchdog(0)
    for t in range(0, 110, 10):
        mon.cycle(db, api, at(t))
    assert state(m, db) == "down" and mon.host().closed
    heard(m, db, at(200))
    mon.watchdog(200)
    mon.cycle(db, api, at(201))
    mon.cycle(db, api, at(211))
    assert state(m, db) == "up" and not mon.host().closed and api.opened == ["h1"]


def test_maintenance_leaves_a_node_with_faults_alone(node):
    m, mon, db, api = node
    db.get(m.Host, "h1").maintenance = True
    mon.watchdog(0, "libvirtd does not run")
    mon.cycle(db, api, at(1))
    assert api.closed == [] and mon.told == []


def test_compute_that_does_not_answer_is_asked_again(node):
    m, mon, db, api = node
    heard(m, db, at(0))
    mon.watchdog(0, "libvirtd does not run")
    api.down_error = "compute-api is away"
    mon.cycle(db, api, at(1))
    assert not mon.host().closed
    api.down_error = None
    mon.cycle(db, api, at(11))
    assert mon.host().closed and [k for k, _ in mon.told] == ["host.degraded"]


def test_a_node_that_an_admin_disabled_after_the_monitor_did_stays_disabled(node):
    m, mon, db, api = node
    heard(m, db, at(0))
    mon.watchdog(0, "libvirtd does not run")
    mon.cycle(db, api, at(1))
    api.disabled = {"h1"}
    mon.watchdog(10)
    mon.cycle(db, api, at(11))
    assert api.opened == [] and not mon.host().closed
