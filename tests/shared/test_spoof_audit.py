"""cloudx-manage networking spoof-audit: what the audit ACLs of `anti_spoofing = audit` logged in ovn-controller's log."""
import json

from shared import manage, spoof_audit

P1 = "0c9d7f6e-1111-4222-8333-444455556666"
P2 = "7a7a7a7a-1111-4222-8333-444455556666"
LOG = f"""\
2026-12-22T08:00:01.123Z|00010|pinctrl(ovn_pinctrl0)|INFO|unrelated line
2026-12-22T08:00:02.001Z|00011|acl_log(ovn_pinctrl0)|INFO|name="spoof_{P1}", verdict=allow, severity=info, direction=from-lport: tcp,vlan_tci=0x0000,dl_src=fa:16:3e:00:00:01,dl_dst=fa:16:3e:00:00:02,nw_src=10.1.0.99,nw_dst=10.1.0.1,nw_tos=0,nw_ecn=0,nw_ttl=64,nw_frag=no,tp_src=4000,tp_dst=22,tcp_flags=syn
2026-12-22T08:00:02.101Z|00012|acl_log(ovn_pinctrl0)|INFO|name="spoof_{P1}", verdict=allow, severity=info, direction=from-lport: icmp,vlan_tci=0x0000,dl_src=fa:16:3e:00:00:01,dl_dst=fa:16:3e:00:00:02,nw_src=10.1.0.99,nw_dst=10.1.0.1,nw_tos=0,nw_ecn=0,nw_ttl=64,nw_frag=no,icmp_type=8,icmp_code=0
2026-12-22T08:00:03.000Z|00013|acl_log(ovn_pinctrl0)|INFO|name="spoof_{P1}", verdict=allow, severity=info, direction=from-lport: arp,vlan_tci=0x0000,dl_src=fa:16:3e:00:00:01,dl_dst=ff:ff:ff:ff:ff:ff,arp_spa=10.1.0.7,arp_tpa=10.1.0.1,arp_op=1,arp_sha=fa:16:3e:00:00:01,arp_tha=00:00:00:00:00:00
2026-12-22T08:00:04.000Z|00014|acl_log(ovn_pinctrl0)|INFO|name="spoof_{P2}", verdict=allow, severity=info, direction=from-lport: icmp6,vlan_tci=0x0000,dl_src=fa:16:3e:00:00:09,dl_dst=33:33:00:00:00:01,ipv6_src=fd00::99,ipv6_dst=ff02::1,ipv6_label=0x00000,nw_tos=0
2026-12-22T08:00:05.000Z|00015|acl_log(ovn_pinctrl0)|INFO|name="other-acl", verdict=allow, severity=info, direction=from-lport: tcp,dl_src=fa:16:3e:00:00:0a,nw_src=1.1.1.1
2026-12-22T08:00:06.000Z|00016|acl_log(ovn_pinctrl0)|INFO|name="spoof_{P2}", verdict=allow, severity=info, direction=from-lport: ip,dl_src=fa:16:3e:00:00:09
"""


def rows(text=LOG):
    return spoof_audit.summarize(text.splitlines())


def test_the_packets_are_counted_per_port_mac_and_address_and_the_busiest_comes_first():
    assert rows() == [
        {"port": P1, "mac": "fa:16:3e:00:00:01", "address": "10.1.0.99", "packets": 2},
        {"port": P1, "mac": "fa:16:3e:00:00:01", "address": "10.1.0.7", "packets": 1},
        {"port": P2, "mac": "fa:16:3e:00:00:09", "address": "fd00::99", "packets": 1},
        {"port": P2, "mac": "fa:16:3e:00:00:09", "address": "-", "packets": 1},
    ]


def test_lines_of_other_acls_and_other_messages_are_ignored():
    assert rows("nothing here\n" + LOG.splitlines()[5]) == []
    assert rows("") == []


def test_the_report_names_each_column_and_says_when_nothing_was_logged():
    text = spoof_audit.render(rows())
    assert text.splitlines()[0].split() == ["PORT", "MAC", "ADDRESS", "PACKETS"]
    assert f"{P1}" in text and "10.1.0.99" in text
    assert "no packets" in spoof_audit.render([]).lower()


def test_the_command_reads_the_file_given_and_prints_json_on_request(tmp_path, capsys):
    log = tmp_path / "ovn-controller.log"
    log.write_text(LOG)

    assert manage.main(["networking", "spoof-audit", "--file", str(log), "--json"]) == 0

    out = json.loads(capsys.readouterr().out)
    assert out[0] == {"port": P1, "mac": "fa:16:3e:00:00:01", "address": "10.1.0.99", "packets": 2}


def test_a_missing_file_is_an_error_with_a_hint(tmp_path, capsys):
    assert manage.main(["networking", "spoof-audit", "--file", str(tmp_path / "none.log")]) == 1
    assert "run it on the compute node" in capsys.readouterr().err
