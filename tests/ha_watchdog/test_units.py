"""The services of a compute node: one that failed is started again, one that stays down is reported."""
import pytest

from services.ha_watchdog.app import units
from shared.proc import CommandError


@pytest.fixture
def node(monkeypatch):
    """`state[unit]` is what systemd says; starting a unit in `broken` does not help."""
    class Node:
        state = {u: "active" for u in units.UNITS}
        broken, started, virsh = set(), [], True
    node = Node()
    node.state, node.started, node.broken = dict(Node.state), [], set()

    def run(cmd, check=True, timeout=None):
        class R:
            returncode, stdout = 0, ""
        if cmd[0] == "virsh":
            if not node.virsh:
                raise CommandError(cmd, 1)
        elif cmd[1] == "show":
            unit = cmd[-1]
            R.stdout = f"LoadState={'loaded' if unit in node.state else 'not-found'}\nActiveState={node.state.get(unit, 'inactive')}\n"
        elif cmd[1] == "restart":
            node.started.append(cmd[-1])
            if cmd[-1] not in node.broken:
                node.state[cmd[-1]] = "active"
                node.virsh = node.virsh or cmd[-1] == "libvirtd"
        return R()
    monkeypatch.setattr(units, "run", run)
    return node


def test_nothing_to_say_about_a_healthy_node(node):
    c = units.Checks()
    assert [c.look(t) for t in range(0, 60, 10)] == [[]] * 6 and node.started == []


def test_a_unit_that_failed_is_started_again(node):
    c = units.Checks()
    node.state["ovn-controller"] = "failed"
    assert c.look(0) == [] and node.started == ["ovn-controller"]
    assert c.look(10) == [] and node.started == ["ovn-controller"]


def test_a_unit_that_stays_down_is_reported_after_three_attempts(node):
    c = units.Checks()
    node.state["ovn-controller"], node.broken = "failed", {"ovn-controller"}
    said = [c.look(t) for t in range(0, 120, 10)]
    assert len(node.started) == 3
    assert said[2] == [] and said[3] == ["ovn-controller does not run"] and said[-1] == ["ovn-controller does not run"]
    node.state["ovn-controller"] = "active"
    assert c.look(130) == []
    node.state["ovn-controller"] = "failed"   # the next time it gets its attempts again
    c.look(140)
    assert len(node.started) == 4


def test_a_unit_that_somebody_stopped_is_reported_and_left_alone(node):
    c = units.Checks()
    node.state["cloudx-compute-worker"] = "inactive"
    assert [c.look(t) for t in (0, 10, 30)][-1] == ["cloudx-compute-worker does not run"] and node.started == []


def test_a_unit_that_starts_over_and_over_is_reported(node):
    c = units.Checks()
    node.state["cloudx-compute-worker"] = "activating"
    assert c.look(0) == c.look(20) == [] and c.look(30) == ["cloudx-compute-worker does not run"]


def test_a_unit_that_this_node_does_not_have_is_no_fault(node):
    del node.state["ovn-controller"]
    assert units.Checks().look(0) == [] and units.Checks().look(100) == []


def test_libvirtd_is_asked_and_not_only_looked_at(node):
    """With socket activation it may be inactive and fine, and one that hangs is active."""
    c = units.Checks()
    node.state["libvirtd"] = "inactive"
    assert c.look(0) == [] and node.started == []
    node.state["libvirtd"], node.virsh = "active", False
    assert c.look(10) == [] and node.started == ["libvirtd"]
    assert c.look(20) == [] and node.virsh
