#!/usr/bin/env bash
# Bake PostgreSQL and MariaDB into an Ubuntu cloud image and upload it to Glance as db-ubuntu: a database instance then starts without
# downloading anything. Run as root on the compute node (needs qemu-img, growpart, cloudx CLI, and the package mirrors of Ubuntu).
set -euo pipefail

BASE_IMAGE=""
IMAGE_NAME="db-ubuntu"
DRY_RUN=false

usage() {
    cat <<EOF
Usage: scripts/build-db-image.sh --base-image ubuntu.img [--name db-ubuntu] [--dry-run]
Bakes the database servers of the base image's Ubuntu into a copy of it, then uploads that to Glance. The base image is not modified.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --base-image) BASE_IMAGE="$2"; shift ;;
        --name) IMAGE_NAME="$2"; shift ;;
        --dry-run) DRY_RUN=true ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

[ -n "$BASE_IMAGE" ] || { echo "--base-image is required" >&2; usage >&2; exit 2; }
[[ "$IMAGE_NAME" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "invalid --name: $IMAGE_NAME" >&2; exit 2; }

WORK="$(mktemp -d /var/tmp/db-image.XXXXXX)"
OUT="$WORK/$IMAGE_NAME.qcow2"
RAW="$WORK/disk.raw"
MNT="$WORK/mnt"
LOOP=""

run() { if [ "$DRY_RUN" = true ]; then echo "+ $*"; else "$@"; fi; }

cleanup() {
    [ "$DRY_RUN" = true ] && { rm -rf "$WORK"; return; }
    for m in "$MNT/dev" "$MNT"; do mountpoint -q "$m" 2>/dev/null && umount "$m"; done
    # still mounted: removing the folder would remove what is on the image, or in /dev
    if mountpoint -q "$MNT" 2>/dev/null; then echo "still mounted: $MNT" >&2; return; fi
    [ -z "$LOOP" ] || losetup -d "$LOOP" || true
    rm -rf "$WORK"
}
trap cleanup EXIT

if [ "$DRY_RUN" != true ]; then
    [ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
    [ -f "$BASE_IMAGE" ] || { echo "base image not found: $BASE_IMAGE" >&2; exit 1; }
    for c in qemu-img growpart losetup unshare cloudx; do command -v "$c" >/dev/null || { echo "missing: $c" >&2; exit 1; }; done
fi

run mkdir -p "$MNT"
run qemu-img convert -O raw "$BASE_IMAGE" "$RAW"
run qemu-img resize -f raw "$RAW" +1G
run growpart "$RAW" 1
if [ "$DRY_RUN" = true ]; then LOOP=/dev/loopN; echo "+ losetup -P $RAW"; else LOOP="$(losetup --find --show --partscan "$RAW")"; fi
run udevadm settle
run e2fsck -fp "${LOOP}p1" || [ "$?" = 1 ]   # 1: repaired
run resize2fs "${LOOP}p1"
run mount "${LOOP}p1" "$MNT"
# /run is empty in the image; at boot another one covers it
run mkdir -p "$MNT/run/systemd/resolve"
run cp -L /etc/resolv.conf "$MNT/run/systemd/resolve/stub-resolv.conf"
run mount --bind /dev "$MNT/dev"
run bash -c "printf '#!/bin/sh\nexit 101\n' > '$MNT/usr/sbin/policy-rc.d'; chmod 755 '$MNT/usr/sbin/policy-rc.d'"   # nothing is started here
# With processes of its own: the scripts of the packages neither see nor stop those of this node.
inside() { run unshare --mount --pid --fork --mount-proc="$MNT/proc" chroot "$MNT" "$@"; }
inside apt-get update -q
inside env DEBIAN_FRONTEND=noninteractive apt-get install -q -y postgresql mariadb-server nfs-common curl openssl
inside systemctl disable postgresql mariadb
inside apt-get clean
run find "$MNT/var/lib/apt/lists" -type f -delete
run rm "$MNT/usr/sbin/policy-rc.d"
run touch "$MNT/etc/cloudx-db-image"
run umount "$MNT/dev"
run rm -rf "$MNT/run/systemd"
run fstrim "$MNT"   # what was downloaded and removed does not go into the image
run umount "$MNT"
run losetup -d "$LOOP"
LOOP=""
run qemu-img convert -c -W -m 8 -O qcow2 "$RAW" "$OUT"
run cloudx image upload "$IMAGE_NAME" --file "$OUT" --disk-format qcow2
echo "done: image $IMAGE_NAME"
