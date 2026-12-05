# OVS/OVN VM Binding

`networking-api` creates an OVN logical switch port for each compute port. `compute-worker` creates a Linux tap and binds it to `br-int`.

The logical switch port is named `port-<port id>`, shown as `logical_port_name` by `GET /ports`. A port's `name` is
unique only within its project and can be changed, so it is not what OVN knows the port by. Ports made by earlier
releases keep the logical switch port named after them. Networks and routers are named by ID too, see
[ovn.md](ovn.md#names-in-ovn). To find a port in OVN, use its `logical_port_name`:

```bash
ovn-nbctl lsp-get-addresses <logical_port_name>
```

Tap naming:

```text
tap-mini-<6-char-server-id>
```

OVS commands used by the worker:

```bash
ovs-vsctl --may-exist add-port br-int tap-mini-xxx
ovs-vsctl set Interface tap-mini-xxx external_ids:iface-id=<logical_port_name>
ovs-vsctl set Interface tap-mini-xxx external_ids:attached-mac=<mac_address>
ovs-vsctl set Interface tap-mini-xxx external_ids:vm-id=<server_id>
ovs-vsctl set Interface tap-mini-xxx external_ids:iface-status=active
```

Linux interface names are limited to 15 characters, so the `tap-mini-` prefix uses a 6 character server id suffix.

Cleanup only targets project-owned resources with `cloudx-` and `tap-mini-` prefixes.
