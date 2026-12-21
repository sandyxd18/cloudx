# Security Group

Security groups in this lab imitate the Networking/OVN model in a simple way:

- A SecurityGroup becomes an OVN Port Group.
- A SecurityGroupRule becomes an OVN ACL on the port group.
- A port becomes a member of the port group when `port_security_enabled=true`.

The default security group is created when networking-api starts. The following env settings control the lab's default usability:

```env
DEFAULT_SECURITY_GROUP_ALLOW_SSH=true
DEFAULT_SECURITY_GROUP_ALLOW_ICMP=true
```

If a port is created without a security group, the `default` group of the project that creates it is used automatically (the installation's `default` group when the project has none). Ingress is dropped by default and egress is allowed by default, for IPv4 and IPv6 alike: the default group has egress to `0.0.0.0/0` and `::/0`, and ssh and ICMP (ICMPv6 for IPv6) ingress from anywhere unless the switches above are `false`. The IPv6 rules are added to an existing default group when networking-api starts. Other groups carry only the rules you give them: a rule is IPv4 unless it says `--ethertype IPv6` (or its `--remote-ip` is an IPv6 prefix). Allow rules use `allow-related` for OVN's stateful behaviour.

Workflow:

```bash
networking security-group create web --description "Allow web and ssh"
networking security-group rule create web --direction ingress --protocol tcp --port 22 --remote-ip 0.0.0.0/0
networking security-group rule create web --direction ingress --protocol icmp --remote-ip 0.0.0.0/0
networking security-group rule list web
networking security-group ovn-show web

compute server create vm1 --image cirros --flavor tiny --network private-net --key-name mykey --security-group web

networking port set-security-group <port-id> --security-group web
networking port clear-security-groups <port-id>
networking port security-disable <port-id>
networking port security-enable <port-id>
networking port ovn-show <port-id>
```

`port security-disable` is only for lab/admin/debug use. When it is disabled, the port is removed from the security group's OVN port group.
Turning it off, and setting `allowed_address_pairs` on a port, is for the network's own project and administrators (403 for a project
that only uses a shared or external network). Any project may turn it on again and clear the pairs of its own ports.
