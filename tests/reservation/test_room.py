from datetime import datetime, timedelta

from services.reservation.app.room import fits, unplaced

T = datetime(2030, 1, 1)
NODES = {"n1": (8, 12), "n2": (8, 12)}


def L(id, start, end, amount, ram=16, cpu=1, **kw):
    return {"id": id, "start": T + timedelta(hours=start), "end": T + timedelta(hours=end), "amount": amount, "vcpus": cpu, "ram_mb": ram, **kw}


def test_two_nodes_of_12_do_not_hold_a_server_of_16():
    assert unplaced(NODES, [L("a", 0, 1, 1)]) == {"a": 1}
    assert fits(NODES, [], L("a", 0, 1, 1)) == 0


def test_it_is_counted_node_by_node():
    assert fits(NODES, [], L("a", 0, 1, 4, ram=5)) == 4              # two on each, 2 left on both
    assert fits(NODES, [], L("a", 0, 1, 5, ram=5)) == 4              # though 4 are free in all


def test_the_room_of_a_lease_is_free_again_at_its_end():
    first = L("a", 0, 2, 2, ram=12)
    assert fits(NODES, [first], L("b", 1, 3, 1, ram=1)) == 0
    assert fits(NODES, [first], L("b", 2, 3, 2, ram=12)) == 2


def test_a_lease_does_not_take_the_room_of_a_later_one():
    later = L("z", 5, 6, 2, ram=12)
    assert fits(NODES, [later], L("a", 0, 5, 2, ram=12)) == 2
    assert fits(NODES, [later], L("a", 0, 6, 2, ram=12)) == 0        # the later one would find nothing


def test_what_did_not_fit_before_does_not_stop_a_new_one():
    lost = L("lost", 0, 9, 1, ram=99)
    assert fits(NODES, [lost], L("a", 0, 1, 1, ram=5)) == 1


def test_room_that_a_running_lease_has_already_stays_where_it_is():
    running = L("a", 0, 5, 2, ram=6, places={"n1": 2})
    assert fits(NODES, [running], L("b", 1, 2, 2, ram=12)) == 1
    assert fits(NODES, [running], L("b", 5, 6, 2, ram=12)) == 2
    assert unplaced(NODES, [L("a", 0, 5, 1, places={"gone": 1})]) == {}


def test_only_the_nodes_that_the_flavor_may_use():
    assert fits(NODES, [], L("a", 0, 1, 2, ram=12, hosts=["n2"])) == 1
    assert fits(NODES, [], L("a", 0, 1, 2, ram=12, hosts=[])) == 0
