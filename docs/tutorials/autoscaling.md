# Tutorial: auto-scaling a group of VMs on CPU load

You will create a scaling group, start its first VM, load that VM's CPU until the group adds a second VM, then remove the load and watch the group take the extra VM away. About 30 minutes.

> **Status.** Run end to end on 2026-10-26 on the three-node bare-metal lab from [multi-node.md](multi-node.md) (CirrOS, `tiny` flavor, a group of one to two VMs). Two bugs found by this run are fixed in builds after 0.8.6: the CLI's `scale-out`/`scale-in` answered `401` (orchestration did not read `X-Auth-Token`), and the telemetry worker sent no metrics at all (it read the wrong key of the server list and looked up libvirt domains by the wrong name). Use a build that has both fixes.

## How it works

- `orchestration-api` stores the scaling groups. `orchestration-worker` (controller) wakes up every 30 seconds, and for each group takes the CPU of every VM in it, the average of the last five minutes, from `telemetry-api`. It only decides how many VMs there should be; `orchestration-api` makes and deletes them.
- `telemetry-worker` (every compute node) samples each VM's CPU, memory, disk and network every 30 seconds and posts the samples to `telemetry-api`.
- **Scale out** when the average CPU of the group is above `--target-cpu`, by as many VMs as bring it down to the target, up to `--max-instances`, and not more often than every `--cooldown` seconds.
- **Scale in** when one VM less would still stay below 90 % of `--target-cpu` and the group has more than `--min-instances` VMs: the newest VM is deleted (one that is in `ERROR` before it), not more often than every `--scale-in-cooldown` seconds. The CPU of every VM of the group has to be known for that. A new VM counts when it is ready, `--grace` seconds (300) after it was made.
- **Upkeep**, also every 30 seconds: VMs are made until the group has the number it should have, `--min-instances` at first; a VM that somebody deleted leaves the group (`lost` in the history) and its pool; a change that a restart interrupted is finished.

`orchestration-api` makes every change, one at a time per group, so the worker can run on every controller.

Key pair, security groups, user data, zones and a load balancer pool are options of `create`, see [orchestration-vpc-bgp.md](../orchestration-vpc-bgp.md). Without them a VM gets no key pair and the default security group.

## 1. What has to be running

On the controller, three packages beyond the minimal set of the multi-node tutorial:

```bash
cd ~/debs
sudo apt install ./cloudx-orchestration-api_*.deb ./cloudx-orchestration-worker_*.deb ./cloudx-telemetry-api_*.deb
```

The packaged `/etc/cloudx/orchestration-api/orchestration-api.conf` has its own `database_url` with the default password `cloudx`. If you changed the PostgreSQL password, put the real one there too (database `cloudx_orchestration`) and keep the file `640 root:cloudx`. Then create the new tables, register the two services in the catalog and restart them. In `/etc/cloudx/auth-api/auth-api.conf` add the addresses other nodes can reach:

```ini
orchestration_api_url = http://192.168.15.11:8013
telemetry_api_url = http://192.168.15.11:8010
```

```bash
sudo cloudx-manage db sync
sudo cloudx-manage catalog sync --dry-run      # two services, "~ ... -> http://192.168.15.11:..."
sudo cloudx-manage catalog sync
sudo systemctl restart cloudx-orchestration-api cloudx-orchestration-worker cloudx-telemetry-api
cloudx auth login --username admin --auth-url http://192.168.15.11:8005    # the CLI learns the new services at login
```

On each compute node (the package comes with `cloudx-compute`; on a node trimmed for RAM it may have been disabled, as it was on the lab):

```bash
sudo systemctl enable --now cloudx-telemetry-worker
```

Check that metrics arrive. After a minute, with a VM running:

```console
$ cloudx telemetry stats
| metric_type | resource_type | resource_id                          | unit |   count |  avg | ...
| cpu_percent | server        | 862aeceb-246c-4d8b-b5dd-a902f2f3d033 | %    |       3 | 0.17 | ...
```

An empty table means the telemetry worker is not sending. Look at `journalctl -u cloudx-telemetry-worker` and make sure the node's `compute_host` in `/etc/cloudx/telemetry-worker/telemetry-worker.conf` is the same name `cloudx hypervisor list` shows.

## 2. Create the group

```bash
cloudx scaling-group create web-asg \
    --image cirros --flavor tiny --network demo-net \
    --min-instances 1 --max-instances 2 \
    --target-cpu 50 --cooldown 60 --scale-in-cooldown 60 --grace 60
```

The commands below take the name of the group or its id. The cooldowns are short so the tutorial moves along; use minutes in real life.

## 3. Wait for the first VM

It is made at once, because the minimum is 1:

```bash
GROUP=web-asg
sleep 20
cloudx scaling-group instance-list $GROUP
cloudx server list
```

The VM is named after the group and a part of a random id, `web-asg-asg-3f9c1a07` for example. Wait until its status is `ACTIVE`. `cloudx scaling-group history $GROUP` shows one entry, `scale_out`, reason `The group was made with 1 server`.

> The outputs below are from the run of 2026-10-26, when the first VM was started by hand and the names were made in another way.

## 4. Load the CPU

Log in to the VM and keep its CPU busy. CirrOS has user `cirros` and password `gocubsgo`; the serial console works without a floating IP:

```bash
cloudx server console <server name>          # press Ctrl+] to leave
```

Inside the VM start two busy loops:

```sh
dd if=/dev/zero of=/dev/null &
dd if=/dev/zero of=/dev/null &
```

(The lab drove the console from a script on the compute node, with `virsh console`; typing it by hand is the same.)

Within a minute `cloudx telemetry stats` shows that VM at about `100` for `cpu_percent`. The worker needs one more cycle:

```console
$ cloudx scaling-group history $GROUP
|  id | action    | reason                     | server_id    | avg_cpu_before | instance_count_after | created_at   |
|   2 | scale_out | High CPU usage: 100.0%     | e7cb4631-... | 100.0          |                    2 | ...T06:17:19 |
|   1 | scale_out | Manual scale-out requested | ecaa329a-... | None           |                    1 | ...T06:06:35 |

$ cloudx server list | grep asg
| ecaa329a-... | tut-asg-asg-1            | ACTIVE | tiny | 10.10.0.5 |
| e7cb4631-... | tut-asg-asg-1792995438-0 | ACTIVE | tiny | 10.10.0.6 |
```

The group is now at `--max-instances` and stays there while the load lasts.

## 5. Remove the load

In the VM:

```sh
killall dd
```

The CPU of the group is an average over five minutes, so it takes a few minutes until one VM can carry the rest of the load below 45 % (90 % of the target). Then the worker deletes the newest VM:

```console
$ cloudx scaling-group history $GROUP
|  3 | scale_in  | Low CPU usage: 0.2%        | e7cb4631-... | 0.1655... | 1 | ...
```

In the lab this took two to five minutes after the load stopped. The group is back at one VM, the floor.

## 6. Manual control and updates

```bash
cloudx scaling-group scale $GROUP 2           # this many VMs
cloudx scaling-group scale-out $GROUP         # add one VM now (up to max)
cloudx scaling-group scale-in $GROUP          # remove one VM now
cloudx scaling-group update --help            # change min, max, target, the cooldowns, or what new VMs are made from
cloudx scaling-group schedule add $GROUP --cron "0 8 * * 1-5" --timezone Asia/Jakarta --min 2    # from 8:00 on working days
cloudx scaling-group refresh $GROUP           # replace the VMs that were made from an older template
cloudx scaling-group show $GROUP              # `problem` says why a VM cannot be made
```

A VM of the group that is deleted, or that goes into `ERROR`, is replaced by a new one. Try it: `cloudx server delete NAME`, and look at the history half a minute later.

## Clean up

Deleting a group deletes its VMs too, after a question that names their number (`--yes` skips it):

```bash
cloudx scaling-group delete $GROUP
```

`--keep-servers` deletes the group alone. When a VM cannot be deleted now, for example because it is locked, the group stays as `deleting` and the worker tries again every 30 seconds.

## Limits

- For other metrics than the CPU, or limits of your own, let alarms change the group: create it with `--no-target-cpu` and see [Alarms](../telemetry-billing-events.md#alarms).
- The worker looks at the latest sample of each VM, so a short spike can trigger a scale-out; use the cooldown to damp it.
- Lab size: the nodes have 3.7 GB RAM, so the group was kept to two `tiny` VMs.
