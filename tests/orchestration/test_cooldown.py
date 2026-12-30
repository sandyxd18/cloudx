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
    monkeypatch.setattr(w, "_change", lambda group, action, *a: done.append(action.removeprefix("scale_")))

    def look(cpu, **scaled):
        done.clear()
        monkeypatch.setattr(w, "_get_instance_cpu", lambda ids: [cpu] * len(ids))
        with env.m.SessionLocal() as db:
            group = db.get(env.m.ScalingGroup, "g1")
            for name in ("last_scale_out_at", "last_scale_in_at"):
                setattr(group, name, scaled.get(name))
            db.commit()
        for group in env.client.get("/scaling-groups").json():
            w._check_group(group, env.client.get(f"/scaling-groups/{group['id']}/instances").json())
        return list(done)
    return look


def ago(seconds):
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


@pytest.mark.parametrize("cpu, last, cooldown, does", [(90, "last_scale_out_at", 300, "out"), (5, "last_scale_in_at", 600, "in")])
def test_the_cooldown_of_a_group_holds(cycle, cpu, last, cooldown, does):
    assert cycle(cpu) == [does]                                      # never scaled
    assert cycle(cpu, **{last: ago(cooldown - 30)}) == []
    assert cycle(cpu, **{last: ago(cooldown + 30)}) == [does]


def test_a_group_whose_state_is_not_known_does_not_change(monkeypatch):
    class R:
        status_code, text = 503, "no"
    monkeypatch.setattr(w, "_get_scaling_groups", lambda: [{"id": "g1"}])
    monkeypatch.setattr(w, "_peer", lambda s: "http://x")
    monkeypatch.setattr(w, "_check_group", lambda *a: pytest.fail("nothing is known"))
    monkeypatch.setattr(w.requests, "post", lambda *a, **k: R())
    w.one_round()
