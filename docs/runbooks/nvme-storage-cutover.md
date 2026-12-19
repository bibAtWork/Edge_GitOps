# NVMe storage cutover

Talos automatically propagates user volumes to kubelet. The legacy `/var/mnt`
extra mount can shadow the child mounts with the system filesystem. The
control-plane config change removes that parent bind. Apply it only after the
live data has been staged on the correct filesystems. [Talos user volumes](https://docs.siderolabs.com/talos/v1.14/configure-your-talos-cluster/storage-and-disk-management/disk-management/user)

## Preflight

1. Keep the scheduled upgrade Plans held. Book a staffed maintenance window
   with console access and rescue media for the single node. Export the running
   machine configuration securely and confirm access to the Talos admin identity.
2. Record the devices and filesystem identities for `EPHEMERAL`, `u-longhorn0`,
   and `u-seaweedfs`. Check the volume mount in the SeaweedFS process and the
   mount ID of an open Longhorn replica file. Compare each mount ID with that
   process's `/proc/<pid>/mountinfo`. A name under `/var/mnt` alone gives no
   backing-device evidence.
3. Measure allocated source blocks and available space on the actual targets.
   Use `du -skx` for allocated blocks and `df -B1` for free bytes on a verified,
   unshadowed mount. On 2026-12-06 the sources used about 108 GiB for Longhorn
   and 109 GiB for SeaweedFS. The existing 120 GiB SeaweedFS partition would
   leave at most 11 GiB before accounting for its existing files. Provide a
   larger target with at least 20% free after the copy and enough room for the
   backup repository and object growth. Also check Longhorn's reservation and
   scheduled replica capacity.
4. Confirm current `REMOTE_VERIFIED` records and rehearse a restore into scratch
   storage. The offsite policy covers named datasets, including the filer
   database. The cutover also requires the entire SeaweedFS on-disk tree,
   including object volumes and local archives. Preserve the full tree and the
   Longhorn disk config and replicas in the source copies.

## Cutover

1. Record the desired replicas and suspended schedules. Quiesce application
   writers, backup and promotion workflows, and storage consumers. Flush and
   stop the storage services. Use the rescue environment for the final copy
   with the production services stopped.
2. Mount the source and destination filesystems at distinct rescue paths and
   verify their filesystem identities before copying. Use staging directories
   to keep any existing destination data available for comparison. Copy with
   sparse-file, hard-link, ownership, permissions, ACL, and xattr preservation.
   Verify byte hashes, file counts, and the Longhorn disk UUID before promoting
   the staged directories to their final paths. Retain the source copies.
3. Use a strategic merge patch against the running machine config in the
   staffed reboot window once both targets contain their verified copies. Save
   the following patch outside the repository and preview it with `talosctl
   patch machineconfig --dry-run --patch @<patch-file>`. The live preview on
   2026-12-06 removed two entries for the same legacy parent bind. Check the
   preview again before staging the patch with `--mode staged` and rebooting.

   ```yaml
   machine:
     kubelet:
       extraMounts:
         $patch: delete
   ```

   Both child mounts become visible at that reboot. Start and check the storage
   subsystems in order before resuming application writes. Check the API, the
   backing devices of real workload files, Longhorn disk and volume health,
   and a SeaweedFS object read and write.
4. If verification fails before write traffic resumes, restore the previous
   mount layout and bring up the preserved sources. If new writes have reached
   the destinations, quiesce again and reconcile those writes before moving
   back to the source copies.
5. Resume the serialized recovery schedules and verify a local restore test,
   the matching AWS recovery records, API readiness, and etcd latency during the
   cycle. Remove the upgrade hold only after those checks pass.
