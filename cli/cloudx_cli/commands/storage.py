import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output


# ═══════════════════════════════════════════════════════════════════════════════
# VOLUME
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def volume(ctx):
    """Manage block storage volumes"""


@volume.command("create")
@click.argument("name")
@click.option("--size", type=int, required=True, help="Size in GB")
@click.option("--type", "volume_type", default=None, help="Volume type name (e.g. gp2, gp3, io2)")
@click.option("--image", help="Create from image (name or ID)")
@click.option("--snapshot", help="Create from snapshot (name or ID)")
@click.option("--source", "source_volume", help="Clone from existing volume")
@click.option("--encrypted", is_flag=True, help="LUKS-encrypt the volume (key in key-manager); a blank volume, one from an image, or a copy of an encrypted one")
@click.option("--group", default=None, help="Make the volume in this volume group (its type must be one the group allows)")
@click.pass_context
def volume_create(ctx, name, size, volume_type, image, snapshot, source_volume, encrypted, group):
    payload: dict = {"name": name, "size": size}
    if encrypted:     payload["encrypted"] = True
    if volume_type:   payload["volume_type"] = volume_type
    if image:         payload["image_id"] = image
    if snapshot:      payload["snapshot"] = snapshot
    if source_volume: payload["source_volume"] = source_volume
    if group:         payload["group"] = group
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@volume.command("list")
@click.pass_context
def volume_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['volume']}/volumes", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"],
            ["id", "name", "size", "status", "type", "bootable", "encrypted", "availability_zone"])


@volume.command("show")
@click.argument("ref")
@click.pass_context
def volume_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['volume']}/volumes/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@volume.command("delete")
@click.argument("ref")
@click.pass_context
def volume_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['volume']}/volumes/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Volume {ref} deleted")


@volume.command("extend")
@click.argument("ref")
@click.option("--size", type=int, required=True, help="New size in GB")
@click.pass_context
def volume_extend(ctx, ref, size):
    _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/extend",
         ctx.obj["profile"], json={"new_size": size})
    click.echo(f"✓ Volume {ref} extended to {size} GB")


@volume.command("retype")
@click.argument("ref")
@click.argument("new_type")
@click.option("--encrypt", is_flag=True, help="Encrypt the volume (a copy: detached, no snapshots)")
@click.option("--decrypt", is_flag=True, help="Decrypt the volume (a copy: detached, no snapshots)")
@click.pass_context
def volume_retype(ctx, ref, new_type, encrypt, decrypt):
    """Change the type of a volume (same backend). With --encrypt or --decrypt the volume is copied into a new one with or
    without LUKS; it is `retyping` meanwhile."""
    if encrypt and decrypt:
        raise click.UsageError("give --encrypt or --decrypt, not both")
    body: dict = {"new_type": new_type}
    if encrypt or decrypt:
        body["encrypted"] = encrypt
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/action", ctx.obj["profile"], json={"os-retype": body})
    _output(data, ctx.obj["fmt"])


@volume.command("migrate")
@click.argument("ref")
@click.option("--backend", required=True, type=click.Choice(["lvm", "ceph", "nfs"]), help="Backend to move the volume to")
@click.option("--node", help="With --backend lvm: the storage node of the new LV (admin); an attached volume, or a detached LVM one")
@click.pass_context
def volume_migrate(ctx, ref, backend, node):
    """Move a volume to another backend, or an LVM volume to another storage node (--node). A volume attached to a running
    server, its root disk included, is copied while the guest runs; a detached one is copied cold. Encrypted volumes keep
    their key either way"""
    if node and backend != "lvm":
        raise click.UsageError("--node goes with --backend lvm")
    body = {"host": f"block_store@{backend}#{backend}", "backend": backend, **({"node": node} if node else {})}
    out = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/action", ctx.obj["profile"], json={"os-migrate_volume": body})
    kind = "Online migration" if out.get("online") else "Migration"
    to = f"{backend} on {node}" if node else backend
    click.echo(f"✓ {kind} of volume {ref} to {to} started (status: {out.get('migration_status', 'migrating')}); `cloudx volume show {ref}` shows when it is done")


@volume.command("migrate-cancel")
@click.argument("ref")
@click.pass_context
def volume_migrate_cancel(ctx, ref):
    """Stop the migration of a volume before its copy is done: the volume stays where it was and the half-made copy is
    deleted. An online migration that has reached the switch to the new volume, or a cold one whose copy is done, finishes"""
    out = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/action", ctx.obj["profile"], json={"os-migrate_volume_cancel": {}})
    status, kind = ("in-use", "online") if out.get("online", True) else ("available", "cold")
    click.echo(f"✓ Cancel of the migration of volume {ref} requested; `cloudx volume show {ref}` shows `{status}` and "
               f"\"{kind} migration cancelled on request\" when it has stopped")


@volume.command("attach")
@click.argument("ref")
@click.option("--server", required=True)
@click.pass_context
def volume_attach(ctx, ref, server):
    _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/attach",
         ctx.obj["profile"], json={"server": server, "server_id": server})
    click.echo(f"✓ Volume {ref} attached to {server}")


@volume.command("detach")
@click.argument("ref")
@click.pass_context
def volume_detach(ctx, ref):
    _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/detach", ctx.obj["profile"])
    click.echo(f"✓ Volume {ref} detached")


@volume.command("snapshot")
@click.argument("ref")
@click.option("--name", required=True)
@click.pass_context
def volume_snapshot(ctx, ref, name):
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/snapshots",
                ctx.obj["profile"], json={"name": name})
    _output(data, ctx.obj["fmt"])


@volume.command("set-bootable")
@click.argument("ref")
@click.option("--off", is_flag=True, help="Mark the volume not bootable")
@click.pass_context
def volume_set_bootable(ctx, ref, off):
    """Mark a volume bootable (or not, with --off), e.g. one restored from a backup made before backups kept the flag."""
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/action", ctx.obj["profile"],
                json={"os-set_bootable": {"bootable": not off}})
    click.echo(f"✓ Volume {data.get('name', ref)} is {'bootable' if data.get('bootable') else 'not bootable'}")


@volume.command("upload-image")
@click.argument("ref")
@click.option("--name", required=True, help="Name of the new image")
@click.option("--visibility", default="private", type=click.Choice(["private", "public"]))
@click.pass_context
def volume_upload_image(ctx, ref, name, visibility):
    """Save the volume as an image. The worker snapshots the volume and uploads the snapshot; an encrypted volume
    becomes an encrypted image with its own copy of the key."""
    _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/upload-image", ctx.obj["profile"],
         json={"image_name": name, "visibility": visibility})
    click.echo(f"✓ Uploading volume {ref} as image {name}; `cloudx image show {name}` once the upload ends")


@volume.command("backup")
@click.argument("ref")
@click.option("--name", required=True)
@click.pass_context
def volume_backup(ctx, ref, name):
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/backup",
                ctx.obj["profile"], json={"name": name})
    _output(data, ctx.obj["fmt"])


@volume.command("transfer-create")
@click.argument("ref")
@click.option("--name", required=True)
@click.pass_context
def volume_transfer_create(ctx, ref, name):
    """Create a transfer token to move volume ownership"""
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/transfer",
                ctx.obj["profile"], json={"name": name})
    click.echo(f"✓ Transfer created. Share this auth_key: {data.get('auth_key', '?')}")
    _output(data, ctx.obj["fmt"])


@volume.command("transfer-accept")
@click.argument("transfer_id")
@click.option("--auth-key", required=True)
@click.pass_context
def volume_transfer_accept(ctx, transfer_id, auth_key):
    data = _api("post", f"{DEFAULT_URLS['volume']}/volume-transfers/{transfer_id}/accept",
                ctx.obj["profile"], json={"auth_key": auth_key})
    click.echo(f"✓ Volume transfer accepted")
    _output(data, ctx.obj["fmt"])


@volume.command("enable-replication")
@click.argument("ref")
@click.option("--target", help="Storage node of an LVM replica")
@click.option("--target-type", help="Volume type of the replica (LVM, Ceph or NFS); the volume's own type by default")
@click.option("--interval", type=click.IntRange(min=5), help="Sync every N minutes (5 or more); by hand when left out")
@click.option("--mode", default="async", help="Replication mode (a label)")
@click.pass_context
def volume_enable_replication(ctx, ref, target, target_type, interval, mode):
    """Make a replica of the volume and start its first (full) sync."""
    body = {k: v for k, v in (("target", target), ("target_type", target_type), ("interval", interval)) if v is not None}
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/enable-replication", ctx.obj["profile"],
                json={**body, "mode": mode})
    _output(data, ctx.obj["fmt"])


@volume.command("set-replication")
@click.argument("ref")
@click.option("--interval", type=click.IntRange(min=5), help="Sync every N minutes (5 or more)")
@click.option("--no-interval", is_flag=True, help="Stop the scheduled syncs (sync by hand)")
@click.pass_context
def volume_set_replication(ctx, ref, interval, no_interval):
    """Change how often the replica is synced."""
    if (interval is None) == (not no_interval):
        raise click.UsageError("give --interval N or --no-interval")
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/set-replication", ctx.obj["profile"],
                json={"interval": interval})
    _output(data, ctx.obj["fmt"])


@volume.command("sync-replication")
@click.argument("ref")
@click.option("--full", is_flag=True, help="Send every chunk, not only those that differ")
@click.pass_context
def volume_sync_replication(ctx, ref, full):
    """Bring the replica to the volume as it is now."""
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/sync-replication", ctx.obj["profile"], json={"full": full})
    _output(data, ctx.obj["fmt"])


@volume.command("failover")
@click.argument("ref")
@click.option("--force", is_flag=True, help="After a failed sync: go back to the last good sync (not for an NFS replica)")
@click.pass_context
def volume_failover(ctx, ref, force):
    """Turn the replica of a detached volume into the volume; it then has the replica's backend and type."""
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/failover{'?force=true' if force else ''}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@volume.command("disable-replication")
@click.argument("ref")
@click.pass_context
def volume_disable_replication(ctx, ref):
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{ref}/disable-replication", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


# ═══════════════════════════════════════════════════════════════════════════════
# VOLUME TYPE
# Volume types are AWS EBS-style performance profiles (gp2, gp3, io1, io2, sc1, st1, etc.)
# Admin must create them before any volumes can be created.
# Backend (lvm/ceph) is the storage infrastructure — separate from the type name.
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("volume-type")
@click.pass_context
def volume_type(ctx):
    """Manage volume types (AWS EBS-style performance profiles)"""


@volume_type.command("create")
@click.argument("name", metavar="NAME")
@click.option("--backend", type=click.Choice(["lvm", "ceph", "nfs"]), required=True,
              help="Storage backend: lvm (block device), ceph (RBD network disk) or nfs (qcow2 file on a shared export)")
@click.option("--disk-type", "disk_type",
              type=click.Choice(["sata_ssd", "sas_ssd", "nvme_ssd", "sata_hdd", "sas_hdd"]),
              default="sata_ssd", show_default=True,
              help="Hardware tier hint (informational)")
@click.option("--max-iops", "max_iops", type=int, default=None,
              help="Max IOPS, reads and writes together. Applied when a volume is attached or a server is built (LVM, NFS), or at creation (Ceph). E.g. 3000")
@click.option("--max-throughput", "max_throughput", type=int, default=None,
              help="Max throughput in MB/s, reads and writes together. Applied like --max-iops. E.g. 125")
@click.option("--description", "-d", default=None, help="Human-readable description")
@click.option("--private", is_flag=True, default=False, help="Make type private (admin-only)")
@click.pass_context
def vt_create(ctx, name, backend, disk_type, max_iops, max_throughput, description, private):
    """Create a new volume type.

    \b
    Examples (AWS EBS equivalents):
      cloudx volume-type create gp2  --backend lvm  --disk-type sata_ssd --max-iops 3000  --max-throughput 125
      cloudx volume-type create gp3  --backend lvm  --disk-type sas_ssd  --max-iops 16000 --max-throughput 1000
      cloudx volume-type create io1  --backend lvm  --disk-type nvme_ssd --max-iops 64000 --max-throughput 4000
      cloudx volume-type create io2  --backend ceph --disk-type nvme_ssd --max-iops 64000 --max-throughput 4000
      cloudx volume-type create sc1  --backend lvm  --disk-type sata_hdd --max-iops 250   --max-throughput 250
      cloudx volume-type create st1  --backend lvm  --disk-type sas_hdd  --max-iops 500   --max-throughput 500
    """
    payload = {
        "name":           name,
        "backend":        backend,
        "disk_type":      disk_type,
        "max_iops":       max_iops,
        "max_throughput": max_throughput,
        "description":    description,
        "is_public":      not private,
    }
    data = _api("post", f"{DEFAULT_URLS['volume']}/volume-types", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@volume_type.command("list")
@click.pass_context
def vt_list(ctx):
    """List all volume types."""
    data = _api("get", f"{DEFAULT_URLS['volume']}/volume-types", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"],
            ["name", "disk_type", "backend", "max_iops", "max_throughput", "description", "is_public"])


@volume_type.command("show")
@click.argument("ref")
@click.pass_context
def vt_show(ctx, ref):
    """Show details of a volume type."""
    data = _api("get", f"{DEFAULT_URLS['volume']}/volume-types/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@volume_type.command("set")
@click.argument("ref")
@click.option("--description", "-d", default=None)
@click.option("--max-iops", "max_iops", type=int, default=None)
@click.option("--max-throughput", "max_throughput", type=int, default=None)
@click.option("--public/--private", default=None)
@click.pass_context
def vt_set(ctx, ref, description, max_iops, max_throughput, public):
    """Update mutable fields of a volume type (admin only)."""
    payload: dict = {}
    if description is not None:    payload["description"] = description
    if max_iops is not None:       payload["max_iops"] = max_iops
    if max_throughput is not None: payload["max_throughput"] = max_throughput
    if public is not None:         payload["is_public"] = public
    if not payload:
        click.echo("Nothing to update. Use --description, --max-iops, --max-throughput, or --public/--private.")
        return
    data = _api("patch", f"{DEFAULT_URLS['volume']}/volume-types/{ref}", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@volume_type.command("delete")
@click.argument("ref")
@click.pass_context
def vt_delete(ctx, ref):
    """Delete a volume type (admin only). Fails if any volumes use this type."""
    _api("delete", f"{DEFAULT_URLS['volume']}/volume-types/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Volume type {ref} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# SNAPSHOT (volume)
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def snapshot(ctx):
    """Manage volume snapshots"""


@snapshot.command("list")
@click.pass_context
def snapshot_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['volume']}/snapshots", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"], ["id", "name", "volume_id", "size", "status"])


@snapshot.command("show")
@click.argument("ref")
@click.pass_context
def snapshot_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['volume']}/snapshots/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@snapshot.command("delete")
@click.argument("ref")
@click.pass_context
def snapshot_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['volume']}/snapshots/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Snapshot {ref} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# VOLUME BACKUP (Volume backup to object storage)
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("backup")
@click.pass_context
def backup_group(ctx):
    """Manage full volume backups to object storage"""


@backup_group.command("list")
@click.pass_context
def volume_backup_list(ctx):
    """List all volume backups"""
    data = _api("get", f"{DEFAULT_URLS['volume']}/backups", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"], ["id", "name", "volume_id", "size_gb", "status"])


@backup_group.command("show")
@click.argument("ref")
@click.pass_context
def volume_backup_show(ctx, ref):
    """Show details of a volume backup"""
    data = _api("get", f"{DEFAULT_URLS['volume']}/backups/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@backup_group.command("create")
@click.argument("volume_ref")
@click.option("--name", default=None, help="Backup name")
@click.option("--description", default=None, help="Backup description")
@click.pass_context
def volume_backup_create(ctx, volume_ref, name, description):
    """Create a backup of a volume to object storage"""
    payload = {}
    if name: payload["name"] = name
    if description: payload["description"] = description
    data = _api("post", f"{DEFAULT_URLS['volume']}/volumes/{volume_ref}/backup", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@backup_group.command("restore")
@click.argument("backup_id")
@click.option("--name", default=None, help="Name for the restored volume")
@click.pass_context
def volume_backup_restore(ctx, backup_id, name):
    """Restore a backup into a new volume"""
    payload = {}
    if name: payload["name"] = name
    data = _api("post", f"{DEFAULT_URLS['volume']}/backups/{backup_id}/restore", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@backup_group.command("delete")
@click.argument("backup_id")
@click.pass_context
def volume_backup_delete(ctx, backup_id):
    """Delete a volume backup"""
    _api("delete", f"{DEFAULT_URLS['volume']}/backups/{backup_id}", ctx.obj["profile"])
    click.echo(f"✓ Backup {backup_id} deletion requested")
