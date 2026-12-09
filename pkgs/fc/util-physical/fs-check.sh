#!/usr/bin/env bash

set -euo pipefail

export CEPH_ARGS="--id $HOSTNAME"

FSCHECK_CMD="xfs_repair"
# parse optional fscheck command arg
while getopts ':F:' OPT; do
    case $OPT in
        F)
            FSCHECK_CMD="$OPTARG"
            ;;
        ?)
            echo "fs-check [-F <fsck_command>] <pool> <vm>"
            echo "  shut down a VM, run a filesystem check on its root image, and start it again."
            echo "  <fsck_command> defaults to \`xfs_repair\`"
            echo "  note: <fsck_cmd> might need to be specified as an absolute path"
            echo
            echo "  Example: fs-check -F \"/run/current-system/sw/bin/fsck.ext4 -f -p\" rbd.hdd testgentoo"
            exit 1
            ;;
    esac
done

# trim CLI parameters
shift "$(($OPTIND -1))"

pool=${1?need pool}
vm=${2?need vm name}
image=${vm}.root
mountpoint=/mnt/restore/$vm

rados_lock_info() {
    rados -p fcio -N node lock info "$1" kvm
}

vm_is_unlocked() {
    local lockers
    lockers=$(rados_lock_info "$1" | jq '.lockers | length') || {
        echo "cannot read lock state of $1, giving up" >&2
        exit 2
    }
    [ "$lockers" -eq 0 ]
}

directory_url() {
    local dirURL
    dirURL="https://directory.fcio.net/machine/list?search=name-${1}"
    # OSC8 clickable URL
    echo -e "\033]8;;${dirURL}\007${dirURL}\033]8;;\007"
}


echo "Current lock state of ${vm}:"
rados_lock_info "$vm"

echo
echo "FS-Check (XFS!) for ${vm} ($pool) using \`$FSCHECK_CMD\`"
echo "Ready? VM will need to be shut down."
read

echo "=== ${vm} ==="

mkdir -p $mountpoint

# Shutdown: since DIR-1571, we cannot shutdown a VM via API anymore.
vm_is_unlocked "$vm" && VM_INITIALLY_LOCKED=0 || VM_INITIALLY_LOCKED=1

if (( VM_INITIALLY_LOCKED )); then
    echo -n "VM still running. Shut it down in directory: "
    directory_url "$vm"
fi
until vm_is_unlocked "$vm"; do echo "waiting for VM to shut down ..."; sleep 5; done

device=$(rbd map ${pool}/${image})
echo Mapped to $device
mount ${device}p1 $mountpoint
umount $mountpoint
$FSCHECK_CMD ${device}p1

rbd unmap $device


if (( VM_INITIALLY_LOCKED )); then
    echo -n "VM was running before. Start it again in directory: "
    directory_url "$vm"
    while vm_is_unlocked "$vm"; do echo "waiting for image to be locked ..."; sleep 5; done
fi
