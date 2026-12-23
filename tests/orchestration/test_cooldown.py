"""The cooldown of a scaling group, with what orchestration-api really tells the worker about the group."""
from datetime import datetime, timedelta, timezone

import pytest
from services.orchestration_worker.app import main as w
from tests.orchestration.test_history_internal import env  # noqa: F401


@pytest.fixture
def cycle(env, monkeypatch):  # noqa: F811
    """One look of the worker at the group: cycle(cpu, last_scale_out_at=..., last_scale_in_at=...) gives what it did."""
    done = []
    with env.m.SessionLocal() as db:
        db.add(env.m.ScalingGroupInstance(group_id="g1", server_id="srv-new", server_name="new", status="active"))
        db.commit()
    monkeypatch.setattr(w, "_get_group_instances", lambda gid: env.client.get(f"/scaling-groups/{gid}/instances").json())
    monkeypatch.setattr(w, "_peers_resolvable", lambda peers: True)
    monkeypatch.setattr(w, "_spawn_server", lambda group, name: done.append("out") or {"id": "srv-3"})
    monkeypatch.setattr(w, "_terminate_server", lambda server_id, group: done.append("in") or True)
    monkeypatch.setattr(w, "_record_history", lambda *a, **kw: None)

    def look(cpu, **scaled):
        done.clear()
        monkeypatch.setattr(w, "_get_instance_avg_cpu", lambda ids: cpu)
        with env.m.SessionLocal() as db:
            group = db.get(env.m.ScalingGroup, "g1")
            for name in ("last_scale_out_at", "last_scale_in_at"):
                setattr(group, name, scaled.get(name))
            db.commit()
        for group in env.client.get("/scaling-groups").json():
            w._check_group(group)
        return list(done)
    return look


def ago(seconds):
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


@pytest.mark.parametrize("cpu, last, cooldown, does", [(90, "last_scale_out_at", 300, "out"), (5, "last_scale_in_at", 600, "in")])
def test_the_cooldown_of_a_group_holds(cycle, cpu, last, cooldown, does):
    assert cycle(cpu) == [does]                                      # never scaled
    assert cycle(cpu, **{last: ago(cooldown - 30)}) == []
    assert cycle(cpu, **{last: ago(cooldown + 30)}) == [does]
