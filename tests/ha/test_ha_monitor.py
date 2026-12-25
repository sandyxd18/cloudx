import importlib
from datetime import datetime, timedelta

import pytest
from shared.ha_logic import SHARED_CEPH, SHARED_NFS

T0 = datetime(2026, 10, 19, 12, 0, 0)


class Fake:
    def __init__(self):
        self.calls = []
        self.srv = [{"id": "ok", "host": "h1", "status": "ACTIVE"}]
        self.vh = {"ok": ["h2"]}
        self.fence_fails = False
        self.unfenced = []  # volumes on which fence found no Ceph client
        self.nofence = []  # NFS volumes: nothing to cut off
        self.noclient = []  # NFS volumes: blocked at the server, the node had no client
        self.addresses = []  # the node address recover passed to fence
        self.unfence_fails = False
        self.refence_fails = False
        self.status = "ACTIVE"
        self.fence_errors = {}  # volume -> why it cannot be cut off
        self.evacuate_error = self.down_error = None
        self.deleted = set()
        self.hosts, self.full, self.opened = [], set(), []
        self.closed, self.disabled = [], set()   # out of scheduling: by ha-api, by an admin

    def servers(self):
        return self.srv

    def volumes(self):
        return {sid: [(f"vol-{sid}", h) for h in hosts] for sid, hosts in self.vh.items()}

    def force_down(self, host):
        if self.down_error:
            raise RuntimeError(self.down_error)
        self.calls.append(("force_down", host))

    def force_up(self, host):
        self.calls.append(("force_up", host))

    def open(self, host):
        self.opened.append(host)

    def disabled_for(self, host):
        if self.down_error:
            raise RuntimeError(self.down_error)
        return "maintenance" if host in self.disabled else next((why for h, why in reversed(self.closed) if h == host and host not in self.opened), None)

    def close(self, host, reason):
        self.closed.append((host, reason))

    def is_gone(self, sid):
        return sid in self.deleted

    def fence(self, iqn, ids, address=None):
        self.calls.append(("fence", iqn, tuple(ids)))
        self.addresses.append(address)
        if self.fence_fails:
            raise RuntimeError("fence boom")
        for i in ids:
            if i in self.fence_errors:
                raise RuntimeError(self.fence_errors[i])
        return ({i: "no-watcher" for i in self.unfenced} | {i: "no-fence" for i in self.nofence}
                | {i: "no-client" for i in self.noclient})

    def unfence(self, address):
        self.calls.append(("unfence", address))
        if self.unfence_fails:
            raise RuntimeError("unfence boom")
        return "ok"

    def refence(self, address):
        self.calls.append(("refence", address))
        if self.refence_fails:
            raise RuntimeError("refence boom")
        return "ok"

    def evacuate(self, sid, hosts=None):
        self.calls.append(("evacuate", sid))
        self.hosts.append(hosts)   # the ones it may go to
        if hosts is not None and self.full & set(hosts) == set(hosts):
            raise RuntimeError("No valid host was found")
        if self.evacuate_error:
            raise RuntimeError(self.evacuate_error)

    def server_status(self, sid):
        return self.status


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ha.sqlite'}")
    import services.ha.app.main as m
    m = importlib.reload(m)
    mon = importlib.reload(importlib.import_module("services.ha.app.monitor"))
    m.monitor = mon
    monkeypatch.setattr(mon.recovery, "publish_event", lambda kind, payload: None)
    m.Base.metadata.create_all(bind=m.engine)
    db = m.SessionLocal()
    db.add(m.Host(host="h1", initiator_iqn="iqn.h1", last_seen=T0 - timedelta(seconds=120), state="up", fails=0))
    db.add(m.Host(host="h2", initiator_iqn="iqn.h2", last_seen=T0 + timedelta(days=365), state="up", fails=0))  # always heard
    db.add(m.Protected(server_id="ok", project_id="p1"))
    db.commit()
    api = Fake()
    return m, mon, db, api


def state(m, db):
    db.expire_all()
    return db.get(m.Host, "h1").state


def recover(m, mon, db, api, now=T0):
    mon.recovery.report(db, db.get(m.Host, "h1"), "monitor", now, None)
    mon.recovery.step(db, api, db.get(m.Host, "h1"), now)


def kinds(api):
    return [c[0] for c in api.calls]


def test_blip_no_action(env):
    m, mon, db, api = env
    mon.cycle(db, api, T0)
    assert state(m, db) == "suspect"
    db.get(m.Host, "h1").last_seen = T0 + timedelta(seconds=5)  # heartbeat is back
    db.commit()
    mon.cycle(db, api, T0 + timedelta(seconds=40))
    assert state(m, db) == "up" and api.calls == []


def test_no_confirm_before_window(env):
    m, mon, db, api = env
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=10))
    assert api.calls == [] and state(m, db) == "suspect"


def test_dead_host_no_protected_only_force_down(env):
    m, mon, db, api = env
    db.query(m.Protected).delete()
    db.commit()
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert api.calls == [("force_down", "h1")] and state(m, db) == "down"


def test_mixed_partition_evacuates_safe_only(env):
    m, mon, db, api = env
    api.srv += [{"id": "bad", "host": "h1", "status": "ACTIVE"}]
    api.vh["bad"] = ["h1"]
    db.add(m.Protected(server_id="bad", project_id="p1"))
    db.commit()
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert ("evacuate", "ok") in api.calls and ("evacuate", "bad") not in api.calls
    rows = {r.server_id: r for r in db.query(m.Recovery)}
    assert rows["ok"].status == "done" and rows["bad"].status == "skipped" and "failed host" in rows["bad"].message
    assert state(m, db) == "fenced"


def test_a_live_migrating_server_is_never_evacuated_by_ha(env):
    m, mon, db, api = env
    api.srv += [{"id": "moving", "host": "h1", "status": "MIGRATING"}]
    api.vh["moving"] = ["h2"]
    db.add(m.Protected(server_id="moving", project_id="p1"))
    db.commit()
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert ("evacuate", "moving") not in api.calls and ("evacuate", "ok") in api.calls
    # its volumes are not fenced either: the target of the migration may be using them
    assert all("vol-moving" not in c[2] for c in api.calls if c[0] == "fence")
    rows = {r.server_id: r for r in db.query(m.Recovery)}
    assert rows["moving"].status == "skipped" and "live migration" in rows["moving"].message
    assert state(m, db) == "fenced"


def test_force_down_before_fence_before_evacuate(env):
    m, mon, db, api = env
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert kinds(api) == ["force_down", "fence", "evacuate"]
    assert api.calls[1] == ("fence", "iqn.h1", ("vol-ok",))


def test_no_iqn_skipped(env):
    m, mon, db, api = env
    db.get(m.Host, "h1").initiator_iqn = None
    db.commit()
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert "evacuate" not in kinds(api) and "fence" not in kinds(api)
    assert db.query(m.Recovery).one().status == "skipped"
    assert state(m, db) == "down"


def test_evacuate_not_active_marks_failed(env):
    m, mon, db, api = env
    api.status = "ERROR"
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert db.query(m.Recovery).one().status == "failed"


def test_fenced_host_ignored_after_heartbeat_returns(env):
    m, mon, db, api = env
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    n = len(api.calls)
    db.get(m.Host, "h1").last_seen = T0 + timedelta(seconds=60)
    db.commit()
    mon.cycle(db, api, T0 + timedelta(seconds=70))
    assert state(m, db) == "fenced" and len(api.calls) == n


def test_recovery_notes_missing_watchdog(env):
    m, mon, db, api = env
    recover(m, mon, db, api)
    r = db.scalars(m.select(m.Recovery).where(m.Recovery.server_id == "ok")).one()
    assert r.status == "done" and "no watchdog seen" in r.message


def test_a_server_on_ceph_only_is_fenced_and_evacuated_without_an_iqn(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_CEPH]
    db.get(m.Host, "h1").initiator_iqn = None  # a Ceph-only node never reports one
    db.commit()
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert kinds(api) == ["force_down", "fence", "evacuate"]
    assert api.calls[1] == ("fence", "", ("vol-ok",))
    assert db.query(m.Recovery).one().status == "done"


def test_a_server_with_lvm_and_ceph_volumes_still_needs_the_iqn(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_CEPH, "h2"]
    db.get(m.Host, "h1").initiator_iqn = None
    db.commit()
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert "fence" not in kinds(api) and "evacuate" not in kinds(api)
    r = db.query(m.Recovery).one()
    assert r.status == "skipped" and "initiator iqn" in r.message


def test_only_the_servers_that_need_an_iqn_are_skipped_without_one(env):
    m, mon, db, api = env
    api.srv.append({"id": "ceph", "host": "h1", "status": "ACTIVE"})
    api.vh["ceph"] = [SHARED_CEPH]
    db.add(m.Protected(server_id="ceph", project_id="p1"))
    db.get(m.Host, "h1").initiator_iqn = None
    db.commit()
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    rows = {r.server_id: r for r in db.query(m.Recovery)}
    assert rows["ok"].status == "skipped" and rows["ceph"].status == "done"
    assert [c for c in api.calls if c[0] == "fence"] == [("fence", "", ("vol-ceph",))]


def test_a_ceph_volume_with_no_client_to_cut_off_is_noted_and_the_server_still_moves(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_CEPH]
    api.unfenced = ["vol-ok"]
    recover(m, mon, db, api)
    r = db.scalars(m.select(m.Recovery).where(m.Recovery.server_id == "ok")).one()
    assert r.status == "done" and "no Ceph client" in r.message and "vol-ok" in r.message
    assert "evacuate" in kinds(api)


def test_a_server_on_nfs_only_is_fenced_and_evacuated_without_an_iqn(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    db.get(m.Host, "h1").initiator_iqn = None
    db.commit()
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert kinds(api) == ["force_down", "fence", "evacuate"]
    assert api.calls[1] == ("fence", "", ("vol-ok",))
    assert db.query(m.Recovery).one().status == "done"


def test_an_nfs_volume_has_no_fence_and_the_recovery_says_so(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    api.nofence = ["vol-ok"]
    recover(m, mon, db, api)
    r = db.scalars(m.select(m.Recovery).where(m.Recovery.server_id == "ok")).one()
    assert r.status == "done" and "no NFS fence for vol-ok" in r.message and "image lock" in r.message
    assert "no Ceph client" not in r.message
    assert "evacuate" in kinds(api)


def test_recover_passes_the_host_address_to_the_fence(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    db.get(m.Host, "h1").address = "172.20.0.178"
    db.commit()
    recover(m, mon, db, api)
    assert api.addresses == ["172.20.0.178"]


def test_a_host_that_never_reported_an_address_is_fenced_with_none(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    api.nofence = ["vol-ok"]
    recover(m, mon, db, api)
    assert api.addresses == [None]
    assert "no NFS fence for vol-ok" in db.scalars(m.select(m.Recovery)).one().message


def test_the_nfs_note_is_only_for_no_fence(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    api.noclient = ["vol-ok"]  # cut off at the server, it just had no client: nothing to warn about
    recover(m, mon, db, api)
    r = db.scalars(m.select(m.Recovery)).one()
    assert r.status == "done" and "NFS fence" not in (r.message or "") and "no Ceph client" not in (r.message or "")
    assert "evacuate" in kinds(api)


def test_a_fence_error_for_an_nfs_volume_means_no_evacuation(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    api.fence_fails = True
    recover(m, mon, db, api)
    assert "evacuate" not in kinds(api)
    assert state(m, db) == "recovering"
    assert "could not be cut off" in db.scalars(m.select(m.Recovery)).one().message


def test_a_failed_fence_lifts_the_nfs_block_so_a_returning_node_is_not_left_frozen(env):
    # the block at the NFS server may be in place although another volume's fence failed, and a node that answers again
    # becomes `up` without any reset
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    db.get(m.Host, "h1").address = "172.20.0.178"
    db.commit()
    api.fence_fails = True
    recover(m, mon, db, api)
    assert kinds(api) == ["force_down", "fence", "unfence"] and api.calls[-1] == ("unfence", "172.20.0.178")


def test_a_failing_unfence_after_a_failed_fence_changes_nothing_else(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    db.get(m.Host, "h1").address = "172.20.0.178"
    db.commit()
    api.fence_fails = api.unfence_fails = True
    recover(m, mon, db, api)
    assert state(m, db) == "recovering"
    assert "fence boom" in db.scalars(m.select(m.Recovery)).one().message


def test_a_failed_fence_of_a_host_without_an_address_asks_for_no_unfence(env):
    m, mon, db, api = env
    api.fence_fails = True
    recover(m, mon, db, api)
    assert "unfence" not in kinds(api)


def test_a_server_with_nfs_and_lvm_volumes_still_needs_the_iqn(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS, "h2"]
    db.get(m.Host, "h1").initiator_iqn = None
    db.commit()
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert "fence" not in kinds(api) and "evacuate" not in kinds(api)
    r = db.query(m.Recovery).one()
    assert r.status == "skipped" and "initiator iqn" in r.message


def test_a_stopped_server_is_done_when_it_is_shutoff_again_on_the_new_node(env):
    # evacuate rebuilds a SHUTOFF server as SHUTOFF (compute keeps the status it had): waiting for ACTIVE would mark a
    # successful recovery `failed` after VERIFY seconds
    m, mon, db, api = env
    api.srv[0]["status"] = "SHUTOFF"
    api.status = "SHUTOFF"
    recover(m, mon, db, api)
    r = db.scalars(m.select(m.Recovery).where(m.Recovery.server_id == "ok")).one()
    assert r.status == "done"


def test_a_stopped_server_that_ends_in_error_is_failed_with_the_status_it_should_have_reached(env):
    m, mon, db, api = env
    api.srv[0]["status"] = "SHUTOFF"
    api.status = "ERROR"
    recover(m, mon, db, api)
    r = db.scalars(m.select(m.Recovery).where(m.Recovery.server_id == "ok")).one()
    assert r.status == "failed" and "SHUTOFF" in r.message


def test_a_running_server_that_comes_back_stopped_is_still_failed(env):
    m, mon, db, api = env
    api.status = "SHUTOFF"  # the server was ACTIVE: ending SHUTOFF is not what was asked
    recover(m, mon, db, api)
    mon.cycle(db, api, T0 + timedelta(seconds=301))
    r = db.scalars(m.select(m.Recovery).where(m.Recovery.server_id == "ok")).one()
    assert r.status == "failed" and "ACTIVE" in r.message


def test_an_errored_server_is_expected_to_come_back_active(env):
    m, mon, db, api = env
    api.srv[0]["status"] = "ERROR"
    api.status = "ACTIVE"
    recover(m, mon, db, api)
    r = db.scalars(m.select(m.Recovery).where(m.Recovery.server_id == "ok")).one()
    assert r.status == "done"


def blocked(m, db):
    db.expire_all()
    return db.get(m.Host, "h1").nfs_blocked


def test_a_host_cut_off_at_the_nfs_server_is_marked_blocked(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    db.get(m.Host, "h1").address = "172.20.0.178"
    db.commit()
    recover(m, mon, db, api)
    assert blocked(m, db) is True


def test_a_host_whose_nfs_volume_had_no_client_is_still_marked_blocked(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    api.noclient = ["vol-ok"]
    db.get(m.Host, "h1").address = "172.20.0.178"
    db.commit()
    recover(m, mon, db, api)
    assert blocked(m, db) is True


def test_an_nfs_volume_with_no_fence_leaves_the_host_unmarked(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    api.nofence = ["vol-ok"]
    db.get(m.Host, "h1").address = "172.20.0.178"
    db.commit()
    recover(m, mon, db, api)
    assert blocked(m, db) is False


def test_a_host_with_no_nfs_volume_to_fence_is_never_marked(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_CEPH]
    db.get(m.Host, "h1").address = "172.20.0.178"
    db.commit()
    recover(m, mon, db, api)
    assert blocked(m, db) is False


def test_a_failed_fence_leaves_the_host_unmarked(env):
    m, mon, db, api = env
    api.vh["ok"] = [SHARED_NFS]
    api.fence_fails = True
    db.get(m.Host, "h1").address = "172.20.0.178"
    db.commit()
    recover(m, mon, db, api)
    assert blocked(m, db) is False


def fenced_host(m, db, nfs_blocked=True):
    h = db.get(m.Host, "h1")
    h.state, h.address, h.nfs_blocked, h.last_seen = "fenced", "172.20.0.178", nfs_blocked, T0
    db.commit()


def test_a_host_blocked_at_the_nfs_server_gets_its_block_put_back_every_30_seconds(env):
    m, mon, db, api = env
    fenced_host(m, db)
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=10))
    mon.cycle(db, api, T0 + timedelta(seconds=29))
    assert api.calls == [("refence", "172.20.0.178")]
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert api.calls == [("refence", "172.20.0.178")] * 2
    assert state(m, db) == "fenced"


def test_a_fenced_host_that_was_not_blocked_at_the_nfs_server_is_left_alone(env):
    m, mon, db, api = env
    fenced_host(m, db, nfs_blocked=False)
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=40))
    assert api.calls == []


def test_a_host_that_is_up_is_never_refenced_even_if_marked(env):
    m, mon, db, api = env
    fenced_host(m, db)
    h = db.get(m.Host, "h1")
    h.state = "up"
    db.commit()
    mon.cycle(db, api, T0)
    assert api.calls == []


def test_a_failing_refence_changes_nothing_and_is_tried_again_after_30_seconds(env):
    m, mon, db, api = env
    fenced_host(m, db)
    api.refence_fails = True
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=10))
    assert api.calls == [("refence", "172.20.0.178")]
    assert state(m, db) == "fenced" and blocked(m, db) is True
    api.refence_fails = False
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert api.calls == [("refence", "172.20.0.178")] * 2


# ── A monitor that is itself the one that is cut off, stops halfway, or has to try again ──

def host(m, db, name, seen):
    db.get(m.Host, name).last_seen = seen
    db.commit()


def test_when_no_host_is_heard_nothing_is_fenced(env):
    m, mon, db, api = env
    host(m, db, "h2", T0 - timedelta(seconds=120))
    for s in range(0, 600, 10):
        mon.cycle(db, api, T0 + timedelta(seconds=s))
    assert api.calls == []


def test_hosts_get_time_to_report_once_the_first_one_is_heard_again(env):
    m, mon, db, api = env
    host(m, db, "h2", T0 - timedelta(seconds=120))
    for s in range(0, 600, 10):
        mon.cycle(db, api, T0 + timedelta(seconds=s))
    back = T0 + timedelta(seconds=600)
    db.get(m.Host, "h2").last_seen = back
    db.commit()
    mon.cycle(db, api, back)
    mon.cycle(db, api, back + timedelta(seconds=10))
    assert api.calls == []   # h1 may still be on its way
    mon.cycle(db, api, back + timedelta(seconds=30))
    assert ("evacuate", "ok") in api.calls


def test_the_only_host_is_not_forced_down(env):
    m, mon, db, api = env
    db.delete(db.get(m.Host, "h2"))
    db.commit()
    for s in range(0, 200, 10):
        mon.cycle(db, api, T0 + timedelta(seconds=s))
    assert api.calls == []


def stopped_halfway(env, *more):
    """ha-api stops while it moves the first server of h1."""
    m, mon, db, api = env
    for sid in more:
        api.srv += [{"id": sid, "host": "h1", "status": "ACTIVE"}]
        api.vh[sid] = ["h2"]
        db.add(m.Protected(server_id=sid, project_id="p1"))
    db.commit()

    def stop(sid, hosts=None):
        raise KeyboardInterrupt
    api.evacuate = stop
    mon.cycle(db, api, T0)
    with pytest.raises(KeyboardInterrupt):
        mon.cycle(db, api, T0 + timedelta(seconds=31))
    db.rollback()
    del api.evacuate
    api.calls.clear()


def test_a_recovery_that_was_cut_short_goes_on(env):
    m, mon, db, api = env
    stopped_halfway(env, "two")
    mon.cycle(db, api, T0 + timedelta(seconds=60))
    assert {c[1] for c in api.calls if c[0] == "evacuate"} == {"ok", "two"} and kinds(api).index("fence") < kinds(api).index("evacuate")
    assert state(m, db) == "fenced"
    assert sorted((r.server_id, r.status) for r in db.query(m.Recovery)) == [("ok", "done"), ("two", "done")]


def test_a_server_that_had_moved_when_the_recovery_was_cut_short_is_done(env):
    m, mon, db, api = env
    stopped_halfway(env)
    api.srv[0]["host"] = "h2"
    mon.cycle(db, api, T0 + timedelta(seconds=60))
    assert "evacuate" not in kinds(api) and db.query(m.Recovery).one().status == "done" and state(m, db) == "fenced"


def test_an_instance_that_lost_the_lead_stops_moving_servers(env):
    m, mon, db, api = env
    api.srv += [{"id": "two", "host": "h1", "status": "ACTIVE"}]
    api.vh["two"] = ["h2"]
    db.add(m.Protected(server_id="two", project_id="p1"))
    db.commit()
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31), lambda: False)
    assert "evacuate" not in kinds(api) and state(m, db) == "recovering"   # the one that leads now goes on


def test_failed_fences_of_an_earlier_outage_do_not_count(env):
    m, mon, db, api = env
    api.fence_fails, t = True, T0
    for _ in range(3):
        mon.cycle(db, api, t)
        mon.cycle(db, api, t + timedelta(seconds=31))
        db.get(m.Host, "h1").last_seen = t + timedelta(seconds=40)
        db.commit()
        mon.cycle(db, api, t + timedelta(seconds=41))
        assert state(m, db) == "up"
        t += timedelta(days=30)
    api.fence_fails = False
    mon.cycle(db, api, t)
    mon.cycle(db, api, t + timedelta(seconds=31))
    assert ("evacuate", "ok") in api.calls


def test_each_server_is_fenced_with_a_request_of_its_own(env):
    """One request for all of them takes longer than anything between ha-api and block-store waits."""
    m, mon, db, api = env
    api.srv += [{"id": "two", "host": "h1", "status": "ACTIVE"}]
    api.vh["two"] = ["h2"]
    db.add(m.Protected(server_id="two", project_id="p1"))
    db.commit()
    mon.cycle(db, api, T0)
    mon.cycle(db, api, T0 + timedelta(seconds=31))
    assert kinds(api)[0] == "force_down" and kinds(api).count("fence") == 2
    for sid in ("ok", "two"):   # they go side by side; each is cut off before it moves
        assert api.calls.index(("fence", "iqn.h1", (f"vol-{sid}",))) < api.calls.index(("evacuate", sid))


def test_a_host_that_comes_back_after_ha_api_stopped_in_the_middle_of_a_fence_is_not_trusted(env):
    m, mon, db, api = env
    stopped_halfway(env)
    host(m, db, "h1", T0 + timedelta(seconds=55))
    mon.cycle(db, api, T0 + timedelta(seconds=60))
    assert ("evacuate", "ok") in api.calls and state(m, db) == "fenced"   # its disks may be cut off
