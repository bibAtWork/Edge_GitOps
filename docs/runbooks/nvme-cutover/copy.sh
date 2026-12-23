#!/bin/sh
# Cutover step 4: copy Longhorn and SeaweedFS from the system SSD to the new volume and compare.
#
#   copy.sh /dev/nvme0n1pN    in the pod from copy-pod.yaml: the new partition
#   copy.sh --dirs SRC DST    copy and compare only; SRC holds longhorn0/ and seaweedfs/
#
# Exits non-zero unless every entry and every byte matches.
set -eu

if [ "${1:-}" = --dirs ]; then
    src=$2 dst=$3
else
    new=${1:?the new partition, from: talosctl get volumestatus u-longhorn0}
    mkdir -p /old /new
    # A fresh mount of the system partition shows its real directories, whatever is mounted over
    # /var/mnt on the node. A hostPath would show whichever mount happens to be on top.
    mount /dev/sda4 /old
    mount -o remount,bind,ro /old
    mount "$new" /new
    src=/old/mnt dst=/new
fi

[ -f "$src/longhorn0/longhorn-disk.cfg" ] || { echo "STOP: no Longhorn disk under $src/longhorn0"; exit 1; }
[ -z "$(ls -A "$dst")" ] || { echo "STOP: $dst is not empty"; exit 1; }
[ ! -e "$src/longhorn0/seaweedfs" ] || { echo "STOP: the Longhorn disk already has a seaweedfs entry"; exit 1; }

cp -a --sparse=always "$src/longhorn0/." "$dst/"
mkdir "$dst/seaweedfs"
cp -a --sparse=always "$src/seaweedfs/." "$dst/seaweedfs/"
sync

# Type, mode, owner, link target and (for files) size and hash of everything below $1, without the
# entry named $2. The target's own top directory is left out of the first comparison.
manifest() {
    cd "$1"
    find . -mindepth 1 -path "./$2" -prune -o ! -type f -printf '%y %m %U %G %p %l\n' | sort
    find . -mindepth 1 -path "./$2" -prune -o -type f -printf '%y %m %U %G %s %p\n' | sort
    find . -mindepth 1 -path "./$2" -prune -o -type f -print0 | xargs -0 -r -P4 -n1 sha256sum | sort -k2
}

work=$(mktemp -d)
status=0
for part in longhorn0 seaweedfs; do
    if [ "$part" = longhorn0 ]; then
        (manifest "$src/longhorn0" no-such-entry) > "$work/source"
        (manifest "$dst" seaweedfs) > "$work/copy"
    else
        (manifest "$src/seaweedfs" no-such-entry) > "$work/source"
        (manifest "$dst/seaweedfs" no-such-entry) > "$work/copy"
    fi
    if cmp -s "$work/source" "$work/copy"; then
        echo "$part: identical ($(wc -l < "$work/source") manifest lines)"
    else
        echo "STOP: $part differs"
        diff "$work/source" "$work/copy" | head -n 20
        status=1
    fi
done
grep -o '"diskUUID":"[^"]*"' "$dst/longhorn-disk.cfg" || { echo "STOP: no disk UUID in the copy"; status=1; }
exit $status
