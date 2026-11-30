"""The QoS rules of a port as OVN `QoS` rows: which rows a port should have, and the ovn-nbctl calls that put them there."""
from types import SimpleNamespace as NS

import pytest
from services.networking.app import qos_ovn


def bw(max_kbps, direction="egress", burst=0):
    return NS(max_kbps=max_kbps, max_burst_kbps=burst, direction=direction)


def port(max_kbps=None, burst=None, switch="net-1", lsp="p-1", pid="port-id-1"):
    return NS(id=pid, qos_max_kbps=max_kbps, qos_burst_kbps=burst, logical_switch_name=switch, logical_port_name=lsp)


def rows(p, bandwidth=(), dscp=()):
    return [(r.direction, r.rate, r.burst, r.dscp) for r in qos_ovn.wanted_rows(p, list(bandwidth), list(dscp))]


def test_a_port_with_no_qos_has_no_rows():
    assert rows(port()) == []


def test_the_limit_stored_on_the_port_is_an_egress_row():
    assert rows(port(1000, 200)) == [("from-lport", 1000, 200, None)]


def test_a_missing_burst_is_zero_and_zero_means_no_burst_in_ovn():
    assert rows(port(1000)) == [("from-lport", 1000, 0, None)]


def test_a_policy_gives_one_row_per_direction():
    assert rows(port(), [bw(500, "ingress"), bw(800, "egress", 100)]) == [
        ("from-lport", 800, 100, None), ("to-lport", 500, 0, None)]


def test_a_policy_rule_replaces_the_limit_of_the_port_for_that_direction_only():
    assert rows(port(1000, 50), [bw(300, "egress", 10), bw(700, "ingress")]) == [
        ("from-lport", 300, 10, None), ("to-lport", 700, 0, None)]


def test_the_limit_of_the_port_stays_when_the_policy_has_only_an_ingress_rule():
    assert rows(port(1000), [bw(700, "ingress")]) == [("from-lport", 1000, 0, None), ("to-lport", 700, 0, None)]


def test_two_rules_for_one_direction_make_one_row_with_the_lowest_limit():
    assert rows(port(), [bw(900), bw(400, burst=7), bw(600)]) == [("from-lport", 400, 7, None)]


def test_dscp_rides_on_the_egress_row_with_the_bandwidth_limit():
    assert rows(port(), [bw(400)], [NS(dscp_mark=46)]) == [("from-lport", 400, 0, 46)]


def test_dscp_alone_is_an_egress_row_without_a_rate():
    assert rows(port(), dscp=[NS(dscp_mark=10)]) == [("from-lport", None, 0, 10)]


def test_dscp_zero_is_a_real_marking():
    assert rows(port(), dscp=[NS(dscp_mark=0)]) == [("from-lport", None, 0, 0)]


def test_the_create_command_for_an_egress_row_with_everything():
    r = qos_ovn.QosRow("from-lport", 400, 7, 46)
    assert qos_ovn.create_args(port(), r) == [
        "--id=@q", "create", "QoS", "direction=from-lport", "priority=1000", 'match="inport == \\"p-1\\""',
        "bandwidth:rate=400", "bandwidth:burst=7", "action:dscp=46", "external_ids:cloudx_port=port-id-1",
        "--", "add", "Logical_Switch", "net-1", "qos_rules", "@q"]


def test_the_create_command_for_an_ingress_row_matches_the_outport_and_leaves_out_a_zero_burst():
    r = qos_ovn.QosRow("to-lport", 500, 0, None)
    args = qos_ovn.create_args(port(), r)
    assert 'match="outport == \\"p-1\\""' in args and "bandwidth:rate=500" in args
    assert not [a for a in args if a.startswith(("bandwidth:burst", "action:dscp"))]


class Ovn:
    """Stands in for ovn_cli.ovn: records the calls and answers a find with the uuids it was given."""

    def __init__(self, found=()):
        self.calls, self.found = [], list(found)

    def __call__(self, *args, **kwargs):
        self.calls.append(list(args))
        if "find" in args:
            return "\n\n".join(f"_uuid               : {u}" for u in self.found)
        return ""


@pytest.fixture
def ovn(monkeypatch):
    o = Ovn()
    monkeypatch.setattr(qos_ovn.ovn_cli, "ovn", o)
    return o


def test_clearing_a_port_removes_every_row_it_has_from_the_switch(ovn):
    ovn.found = ["u1", "u2"]

    qos_ovn.clear_port_qos(port())

    assert ovn.calls == [
        ["--format=list", "--columns=_uuid", "find", "QoS", "external_ids:cloudx_port=port-id-1"],
        ["--if-exists", "remove", "Logical_Switch", "net-1", "qos_rules", "u1"],
        ["--if-exists", "remove", "Logical_Switch", "net-1", "qos_rules", "u2"]]


def test_a_port_without_a_switch_name_is_left_alone(ovn):
    qos_ovn.clear_port_qos(port(switch=None))
    qos_ovn.apply_rows(port(switch=None), [qos_ovn.QosRow("from-lport", 1, 0, None)])
    assert ovn.calls == []


def test_applying_replaces_the_old_rows_with_the_wanted_ones(ovn):
    ovn.found = ["old"]
    wanted = [qos_ovn.QosRow("from-lport", 100, 0, None), qos_ovn.QosRow("to-lport", 200, 0, None)]

    qos_ovn.apply_rows(port(), wanted)

    kinds = [c[0] if c[0] != "--if-exists" else c[1] for c in ovn.calls]
    assert kinds == ["--format=list", "remove", "--id=@q", "--id=@q"]
    assert ovn.calls[1][-1] == "old"
    assert [c[3] for c in ovn.calls[2:]] == ["direction=from-lport", "direction=to-lport"]


def test_applying_nothing_still_clears_what_was_there(ovn):
    ovn.found = ["old"]
    qos_ovn.apply_rows(port(), [])
    assert ovn.calls[-1] == ["--if-exists", "remove", "Logical_Switch", "net-1", "qos_rules", "old"]


def test_a_port_name_with_quotes_or_backslashes_cannot_break_out_of_the_match():
    args = qos_ovn.create_args(port(lsp='a"b\\c'), qos_ovn.QosRow("from-lport", 1, 0, None))
    match = [a for a in args if a.startswith("match=")][0]
    assert match == 'match="inport == \\"a\\\\\\"b\\\\\\\\c\\""'
