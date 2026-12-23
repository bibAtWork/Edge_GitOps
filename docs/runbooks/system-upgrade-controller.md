# Upgrade controller settings and kubectl compatibility

Scheduled upgrade Plans are held during the NVMe cutover. Their selectors
require `talos.homelab/storage-cutover-ready=true`. After the cutover passes
its backup and API health checks, remove this temporary selector from all
three scheduled Plans in a single PR. The regular upgrade gates then apply.

## Storage and lease preflight

A Plan with no matching nodes may report Complete. Compare the node OS,
kubelet and API versions with the targets. Leave the storage selector in
place until the staffed cutover and recovery checks have passed.

On 16, 17 and 18 December 2026 the Trivy DB downloads coincided with etcd
WAL fsync p99 of 336, 605 and 308 ms respectively over two-minute windows.
The 18 December control-plane lease failures occurred during the download.
This is a repeatable correlation. Check other writers before changing disk layout.

1. Run `python scripts/cluster-health.py --mode pre-update` and inspect each
   warning. Verify all offsite recovery points, a tested restore, console access,
   the previous boot image and free staging space before scheduling downtime.
2. Compare `kubectl -n trivy-system logs deploy/trivy-server --since=48h`
   download times against the following instant queries at the end of each
   download and one hour earlier. Check scheduler and controller-manager lease
   errors over the same interval.
   ```promql
   histogram_quantile(0.99, sum by (le) (rate(etcd_disk_wal_fsync_duration_seconds_bucket[2m])))
   topk(5, sum by (namespace,pod) (rate(container_fs_writes_bytes_total{container!=""}[2m])))
   ```
3. Check `kubectl -n trivy-system exec deploy/trivy-server -- du -sh /cache/db`.
   The extracted DB approached the 2 GiB cache ceiling in December. Check the
   actual size before staging a new copy. A memory-backed cache needs a separate
   memory budget for extraction and replacement.
4. Defer the upgrade on recurring lease failures, a failed health gate or
   insufficient copy space. Repeat these measurements across a complete DB
   refresh after the cutover. Confirm the node and API versions independently
   after each staffed upgrade.

The controller in `cattle-system` reads `system-upgrade-controller-config` only
when its Pod starts. Flux can apply a ConfigMap change without disturbing an
upgrade Plan. Restart the Deployment separately, in a staffed maintenance
window. A restart on 2026-10-24 resumed a failed applying Plan and rebooted
the single node outside its scheduled window.

CI compares the proposed `rancher/kuberlr-kubectl` image in the controller
ConfigMap with both upgrade-gate images, inspects the **bundled executables** in
that image, and requires a client within one Kubernetes minor of both the base
and target API versions. Keep any image update in the same PR as a version bump.
The required check is **Kubectl image compatibility**. The Sunday 11:00 UTC
pre-upgrade gate then checks the real gate Pod image against the live controller
ConfigMap, runs its `kubectl get node` against the live API, checks selected
client skew against the live API and target, and requires the controller Pod to
have started after the last ConfigMap write. A failed check removes the
`talos.homelab/upgrade-ready` label and prevents scheduled Plans from acting.

After a controller ConfigMap change is merged and reconciled:

1. In a staffed window, inspect `kubectl -n cattle-system get plans -o yaml`.
   Review `status.applying`, `status.latestHash`, and every `Complete` condition.
   An applying or failed Plan may resume immediately on controller restart;
   resolve it or prepare for that node upgrade before continuing.
2. Confirm the ConfigMap has the intended image and the gate CronJob uses the
   same tag with `kubectl -n cattle-system get cm
   system-upgrade-controller-config -o yaml` and `kubectl -n longhorn-system
   get cronjob upgrade-backup-gate -o yaml`.
3. Run `kubectl -n cattle-system rollout restart
   deployment/system-upgrade-controller`, then `kubectl -n cattle-system
   rollout status deployment/system-upgrade-controller --timeout=10m`.
4. Check `kubectl -n cattle-system get cm system-upgrade-controller-config
   --show-managed-fields -o yaml` and `kubectl -n cattle-system get pods -l
   app.kubernetes.io/name=system-upgrade-controller -o wide`. The one ready
   controller Pod must have started after the newest ConfigMap managed-field
   timestamp. Inspect `kubectl -n cattle-system logs
   deployment/system-upgrade-controller --since=10m` for a resumed Plan.
5. Before the next upgrade window, inspect the 11:00 gate Job and its logs:
   `kubectl -n longhorn-system get jobs --sort-by=.metadata.creationTimestamp`
   and `kubectl -n longhorn-system logs job/<gate-job-name>`. Look for the
   `kubectl ... can reach a node` and `GATE_OK` messages, then confirm the
   `talos.homelab/upgrade-ready=true` label on the intended nodes. If the gate
   refuses, fix the cause and rerun it before the upgrade window.

An image that lacks a compatible kubectl fails CI even if Renovate grouped its
tag with the version bump. A changed ConfigMap cannot silently reach the next
upgrade: the gate stays closed until the staffed restart is complete.
