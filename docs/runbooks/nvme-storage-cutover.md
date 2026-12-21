# NVMe storage cutover

Longhorn and SeaweedFS were given two partitions on the NVMe. A parent bind mount of
`/var/mnt` in the kubelet configuration hides them, so **all of their data lives on the
system SSD**, next to etcd and the operating system. This moves the data to the NVMe, onto
**one shared volume** so that the two consumers size themselves as they do today.

Nothing here is applied by Flux: the machine configuration is patched with `talosctl`.

## Read this before touching the node

**The NVMe is not empty.** Its two partitions hold an old copy from 24-26 August 2026:
SeaweedFS data and fifteen Longhorn replicas. That copy carries the **same Longhorn disk
UUID** as the live disk, and eight of its replica directories have **exactly the names of
replicas in use today** (among them the Paperless database and documents and the Immich
library).

Removing the parent bind mount while that copy exists would let Longhorn pick it up and
serve August data without any error. **Destroy both old partitions before the bind mount is
removed, never after.**

## Measured on 21 December 2026

| | System SSD (SATA) | NVMe |
| --- | --- | --- |
| Size | 465.8 GiB | 476.9 GiB |
| Sequential read, 4 GiB, direct | 431 MiB/s | 1727 MiB/s |
| Sequential write, 2 GiB, direct | not measured | 2477 MiB/s |
| Random 4 KiB read, p50 / p99 | 0.13 / 0.18 ms | 0.03 / 0.11 ms |
| `fdatasync` of 2300 bytes, p50 / p99 / max | 5.6 / 12.8 / 382 ms | 5.3 / 8.9 / 31 ms |

The `fdatasync` row is etcd's own disk check; etcd asks for a p99 under 10 ms. Over the
seven days before the measurement, etcd's WAL fsync p99 peaked at 1.07 s.

Data to move: Longhorn about 103 GiB actual (221 GiB provisioned), SeaweedFS 18.8 GiB.

## Target layout

One Talos user volume on the NVMe, named `longhorn0`, so that Longhorn keeps its disk path
`/var/mnt/longhorn0` and its disk UUID. SeaweedFS moves into a directory on it.

| Consumer | Path after the cutover |
| --- | --- |
| Longhorn | `/var/mnt/longhorn0` (unchanged) |
| SeaweedFS | `/var/mnt/longhorn0/seaweedfs/<master, volume, filer, ...>` |

The price of one shared volume is that either consumer can fill it for both. Longhorn keeps
its reservation (102 GiB today, which leaves about 368 GiB schedulable); SeaweedFS is
bounded by the number of volumes its volume server may create. Check both after the move.

Changes that are **not** in the machine configuration and must merge inside the window,
before SeaweedFS starts again:

- every `hostPathPrefix` in `cluster/base/infrastructure/01-seaweedfs/helmrelease.yaml`
- the disk alert in `04-grafana/alerting/rules-gateway-auth-alerts.yaml` that names
  `/var/mnt/seaweedfs`

## Preflight

1. Keep the scheduled upgrade Plans held. Book a staffed window with console access and
   rescue media for the single node.
2. Have the Talos secrets bundle, the SOPS age key and the restic password from offline
   storage (`backup-recovery.md`, A8).
3. Export the running machine configuration securely. It has drifted from git: SeaweedFS
   `maxSize` still reads 480 GiB, and the parent bind mount is listed twice. The patch must
   remove both entries.
4. Confirm that tonight's recovery points are validated and verified in AWS, and rehearse a
   restore into scratch storage. The offsite copy covers named datasets only; metrics, logs,
   traces and the registry cache are not in it and exist only in the source.
5. Re-measure the sources with `du -skx` and the free space with `df -B1`.

## Cutover

Keep the source data on the system SSD untouched until the last step has passed.

1. Suspend the Flux Kustomizations and the recovery CronWorkflows. Stop the application
   writers, then SeaweedFS. Wait until every Longhorn volume is detached.
2. With the parent bind mount **still in place**, remove the two `UserVolumeConfig`
   documents (`seaweedfs`, `longhorn0`) from the running configuration, confirm the
   partitions are no longer volumes, and destroy them:
   `talosctl wipe disk nvme0n1p1 nvme0n1p2 --drop-partition`. This deletes only the old
   August copy.
3. Add the single `longhorn0` document from this repository's machine configuration and
   confirm `talosctl get volumestatus` reports it ready.
4. Mount the new partition at a separate path and copy `/var/mnt/longhorn0` and
   `/var/mnt/seaweedfs` (into `seaweedfs/`) from the system SSD, preserving sparse files,
   hard links, ownership, permissions, ACLs and xattrs. Verify file counts, byte hashes and
   the UUID in `longhorn-disk.cfg`.
5. Patch the machine configuration to drop the parent bind mount, preview with `--dry-run`,
   apply with `--mode staged` and reboot:

   ```yaml
   machine:
     kubelet:
       extraMounts:
         $patch: delete
   ```

6. Merge the SeaweedFS path change, resume Flux and start the storage services.
7. Verify that the files in use are backed by the NVMe, the Longhorn disk is Ready and every
   volume healthy, SeaweedFS reads and writes an object, and the databases are healthy. Then
   resume the recovery schedules, check the next night's restore tests and etcd latency, and
   only then remove the upgrade hold.

## Rollback

- Before the reboot in step 5, the workloads' data has not changed: restore the previous
  configuration.
- After the reboot and before anything has written, restore the parent bind mount and
  reboot; the source data on the system SSD is what the kubelet sees again.
- Once applications have written, quiesce and copy the newer data back first.

## Not yet verified

- That Talos removes and creates user volumes cleanly on a running node while the parent
  bind mount hides them. If it does not, do steps 2 to 4 from the rescue environment.
- The copy and hash verification at this size, and how long the window needs to be.

## Open decision

Leaving SeaweedFS on the system SSD instead would keep the local backup repository and the
database WAL archive on a different disk from the data they protect, at the price of
SeaweedFS writes staying next to etcd. This runbook describes the shared volume.
