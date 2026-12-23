# NVMe storage cutover

Longhorn and SeaweedFS were given two partitions on the NVMe. A parent bind mount of
`/var/mnt` in the kubelet configuration hides them, so **all of their data lives on the
system SSD**, next to etcd and the operating system. This moves the data to the NVMe, onto
**one shared volume** so that the two consumers size themselves as they do today.

Nothing here is applied by Flux: the machine configuration is patched with `talosctl`. The
files used below are in [`nvme-cutover/`](nvme-cutover/). Commands are for bash, with
`NODE` set to the node's address.

## Read this before touching the node

**The NVMe is not empty.** Its two partitions hold an old copy from 24-26 August 2026:
SeaweedFS data and fifteen Longhorn replicas. That copy carries the **same Longhorn disk
UUID** as the live disk, and eight of its replica directories have **exactly the names of
replicas in use today** (among them the Paperless database and documents and the Immich
library).

If that copy is ever mounted at Longhorn's path, Longhorn serves August data without any
error. The order below prevents it: step A removes the bind mount **and both old volume
definitions in the same reboot**, so nothing mounts the partitions, and step B destroys
them **before** a volume is defined again (Talos finds its volumes by partition label).

## Measured

| | System SSD (SATA) | NVMe |
| --- | --- | --- |
| Size | 465.8 GiB | 476.9 GiB |
| Sequential read, 4 GiB, direct | 431 MiB/s | 1727 MiB/s |
| Sequential write, 2 GiB, direct | not measured | 2477 MiB/s |
| Random 4 KiB read, p50 / p99 | 0.13 / 0.18 ms | 0.03 / 0.11 ms |
| `fdatasync` of 2300 bytes, p50 / p99 / max | 5.6 / 12.8 / 382 ms | 5.3 / 8.9 / 31 ms |

Benchmarks from 21 December 2026. The `fdatasync` row is etcd's own disk check; etcd asks
for a p99 under 10 ms. On 23 December, during backups and restore tests, etcd's WAL fsync
p99 reached 1.2-1.5 s and controllers across the cluster lost their leader election.

On 23 December: Longhorn 103 GiB actual in 22 volumes (221 GiB scheduled), SeaweedFS
24 GiB, and the bind mount stacked sixteen times over `/var/mnt` on the node.

## Target layout

One Talos user volume on the NVMe, named `longhorn0`, so that Longhorn keeps its disk path
`/var/mnt/longhorn0` and its disk UUID. SeaweedFS moves into a directory on it.

| Consumer | Path after the cutover |
| --- | --- |
| Longhorn | `/var/mnt/longhorn0` (unchanged) |
| SeaweedFS | `/var/mnt/longhorn0/seaweedfs/<master, volume, filer, ...>` |

The price of one shared volume is that either consumer can fill it for both. SeaweedFS has
**no limit of its own** (`maxVolumes: 0` lets it grow into whatever is free), and
Longhorn's reservation only limits what Longhorn schedules. The disk alert
`SharedNVMeSpaceLow` is the safeguard.

Step B also needs the branch `ops/nvme-cutover-window` (SeaweedFS paths, hostPath
allowlist, disk alert). **Merge it only inside the window, after the copy**, by squash
merge: Flux applies signed commits only.

## Preflight

1. Keep the scheduled upgrade Plans held. Book a staffed window with console access and
   rescue media for the single node.
2. Have the Talos secrets bundle, the SOPS age key and the restic password from offline
   storage (`backup-recovery.md`, A8).
3. Save the running machine configuration securely (it contains secrets). It has drifted
   from git, so it, not the repository, is what a rollback restores.
4. Preview step A. It must show only the bind mount entries and the two volume documents
   being removed:

   ```bash
   talosctl -n $NODE patch machineconfig --patch @docs/runbooks/nvme-cutover/01-unshadow.yaml \
     --mode staged --dry-run
   ```

5. Have recovery points of the same day for every application, promoted and restored by
   their drills. The offsite copy covers named datasets only; metrics, logs, traces and the
   registry cache are not in it and exist only in the source.

## Stop everything that writes

Monitoring is part of what stops, so nothing alerts during the window.

```bash
# Flux first, the root Kustomization before the others, then every HelmRelease.
for k in flux-system/flux-system flux-system/config flux-system/operators-ready lakehouse/lakehouse-code; do
  kubectl patch kustomization -n ${k%/*} ${k#*/} --type merge -p '{"spec":{"suspend":true}}'
done
kubectl get helmrelease -A --no-headers | while read -r ns name _; do
  kubectl patch helmrelease -n "$ns" "$name" --type merge -p '{"spec":{"suspend":true}}'
done

# Schedules. The list keeps the resume step to what was running before.
kubectl get cronworkflow -n backup-system -o name |
  xargs -I{} kubectl patch -n backup-system {} --type merge -p '{"spec":{"suspend":true}}'
kubectl get cronjob -A -o jsonpath='{range .items[?(@.spec.suspend==false)]}{.metadata.namespace} {.metadata.name}{"\n"}{end}' > cronjobs-to-resume.txt
while read -r ns name; do
  kubectl patch cronjob -n "$ns" "$name" --type merge -p '{"spec":{"suspend":true}}' </dev/null
done < cronjobs-to-resume.txt
kubectl get workflow -n backup-system   # wait until none is Running
kubectl get job -A                      # and no Job is active

# Applications.
kubectl scale -n monitoring deploy/vmstack-victoria-metrics-operator --replicas=0
kubectl scale -n monitoring deploy/vmsingle-vmstack-victoria-metrics-k8s-stack \
  deploy/vlsingle-vmstack-victoria-metrics-k8s-stack \
  deploy/vtsingle-vmstack-victoria-metrics-k8s-stack --replicas=0
kubectl scale -n immich deploy/immich-server deploy/immich-machine-learning deploy/immich-valkey --replicas=0
kubectl scale -n paperless deploy/paperless-ngx deploy/paperless-valkey --replicas=0
kubectl scale -n keycloak deploy/keycloak --replicas=0
kubectl scale -n real-estate-screener deploy/screener-web --replicas=0
kubectl scale -n lakehouse deploy/lakehouse-dagster --replicas=0
kubectl scale -n sre-agent deploy/agent-api --replicas=0
kubectl scale -n cao-sre deploy/cao-sre --replicas=0
kubectl scale -n zot statefulset/zot --replicas=0

# Databases, while SeaweedFS still takes their last WAL.
for c in immich/immich-pg keycloak/keycloak-pg lakehouse/lakehouse-pg \
         real-estate-screener/screener-pg seaweedfs/filer-meta-pg; do
  kubectl annotate clusters.postgresql.cnpg.io -n ${c%/*} ${c#*/} cnpg.io/hibernation=on --overwrite
done
kubectl get pods -A | grep -- '-pg-'    # wait until they are gone

# SeaweedFS last.
kubectl scale -n seaweedfs statefulset/seaweedfs-filer statefulset/seaweedfs-volume \
  statefulset/seaweedfs-master --replicas=0
kubectl get volumes.longhorn.io -n longhorn-system   # wait until every volume is detached
```

## Step A: uncover, and stay on the system SSD

```bash
talosctl -n $NODE patch machineconfig --patch @docs/runbooks/nvme-cutover/01-unshadow.yaml --mode staged
talosctl -n $NODE reboot
```

Check before going on:

- `talosctl -n $NODE read /proc/mounts | grep /var/mnt` prints nothing.
- `talosctl -n $NODE get volumestatus` lists neither `u-longhorn0` nor `u-seaweedfs`.
- The Longhorn disk is Ready with the same UUID.

The data is where it was, so **the window can end here**: start everything again
([Start](#start), leaving out the merge) and do step B another day. After a reboot, pods
that are not scaled down or suspended start by themselves; that is expected.

## Step B: move to the NVMe

Everything that writes must be stopped, as above.

1. Pause the Longhorn manager, so that it does not initialise the empty disk as soon as it
   appears:

   ```bash
   kubectl patch daemonset -n longhorn-system longhorn-manager --type merge \
     -p '{"spec":{"template":{"spec":{"nodeSelector":{"nvme-cutover":"paused"}}}}}'
   ```

2. Destroy the old partitions. **This cannot be undone**; it deletes only the August copy.
   First confirm that the two carry the labels `u-seaweedfs` and `u-longhorn0`:

   ```bash
   talosctl -n $NODE get discoveredvolumes | grep nvme
   talosctl -n $NODE wipe disk nvme0n1p1 nvme0n1p2 --drop-partition
   ```

3. Define the shared volume and note its partition:

   ```bash
   talosctl -n $NODE patch machineconfig --patch @docs/runbooks/nvme-cutover/02-add-shared-volume.yaml \
     --mode no-reboot
   talosctl -n $NODE get volumestatus u-longhorn0     # ready, on /dev/nvme0n1p...
   ```

4. Copy and compare. [`copy.sh`](nvme-cutover/copy.sh) mounts the system partition a second
   time, read-only, copies both trees and compares every entry and every byte. It ends
   non-zero on any difference. **Go on only after `exit=0`.**

   ```bash
   kubectl apply -f docs/runbooks/nvme-cutover/copy-pod.yaml
   kubectl wait -n kube-system --for=condition=Ready pod/nvme-copy --timeout=5m
   kubectl cp docs/runbooks/nvme-cutover/copy.sh kube-system/nvme-copy:/tmp/copy.sh
   kubectl exec -n kube-system nvme-copy -- sh -c \
     'sh /tmp/copy.sh /dev/nvme0n1pN > /tmp/copy.log 2>&1; echo "exit=$?" >> /tmp/copy.log'
   kubectl exec -n kube-system nvme-copy -- cat /tmp/copy.log
   kubectl delete pod -n kube-system nvme-copy
   ```

   The script refuses a target that is not empty. To start over, delete the pod, create it
   again and empty **the new partition**:
   `mkdir -p /new && mount /dev/nvme0n1pN /new && find /new -mindepth 1 -delete`.

5. Resume the Longhorn manager and reboot, so that everything sees the new mount:

   ```bash
   kubectl patch daemonset -n longhorn-system longhorn-manager --type json \
     -p '[{"op":"remove","path":"/spec/template/spec/nodeSelector/nvme-cutover"}]'
   talosctl -n $NODE reboot
   ```

   `/var/mnt/longhorn0` must be on the NVMe partition and the Longhorn disk Ready with the
   same UUID and about 470 GiB.

6. Squash-merge `ops/nvme-cutover-window`, then [start](#start).

## Start

The order matters. The `seaweedfs` HelmRelease corrects drift: resumed before it has the new
paths, it starts SeaweedFS on the old ones, which writes to the system SSD.

```bash
# 1. Kustomizations, then wait until they have applied the newest commit.
for k in flux-system/flux-system flux-system/config flux-system/operators-ready lakehouse/lakehouse-code; do
  kubectl patch kustomization -n ${k%/*} ${k#*/} --type merge -p '{"spec":{"suspend":false}}'
done
kubectl get kustomization -A

# 2. After step B: every path must start with /var/mnt/longhorn0/seaweedfs/.
kubectl get helmrelease -n seaweedfs seaweedfs -o yaml | grep hostPathPrefix

# 3. HelmReleases.
kubectl get helmrelease -A --no-headers | while read -r ns name _; do
  kubectl patch helmrelease -n "$ns" "$name" --type merge -p '{"spec":{"suspend":false}}'
done

# 4. The filer's database, then SeaweedFS.
kubectl annotate clusters.postgresql.cnpg.io -n seaweedfs filer-meta-pg cnpg.io/hibernation=off --overwrite
kubectl get statefulset -n seaweedfs -o yaml | grep 'path: /var/mnt'   # same rule as in 2
kubectl scale -n seaweedfs statefulset/seaweedfs-master statefulset/seaweedfs-volume \
  statefulset/seaweedfs-filer --replicas=1

# 5. The other databases.
for c in immich/immich-pg keycloak/keycloak-pg lakehouse/lakehouse-pg real-estate-screener/screener-pg; do
  kubectl annotate clusters.postgresql.cnpg.io -n ${c%/*} ${c#*/} cnpg.io/hibernation=off --overwrite
done

# 6. Applications.
kubectl scale -n monitoring deploy/vmstack-victoria-metrics-operator \
  deploy/vmsingle-vmstack-victoria-metrics-k8s-stack \
  deploy/vlsingle-vmstack-victoria-metrics-k8s-stack \
  deploy/vtsingle-vmstack-victoria-metrics-k8s-stack --replicas=1
kubectl scale -n immich deploy/immich-server deploy/immich-machine-learning deploy/immich-valkey --replicas=1
kubectl scale -n paperless deploy/paperless-ngx deploy/paperless-valkey --replicas=1
kubectl scale -n keycloak deploy/keycloak --replicas=1
kubectl scale -n real-estate-screener deploy/screener-web --replicas=1
kubectl scale -n lakehouse deploy/lakehouse-dagster --replicas=1
kubectl scale -n sre-agent deploy/agent-api --replicas=1
kubectl scale -n cao-sre deploy/cao-sre --replicas=1
kubectl scale -n zot statefulset/zot --replicas=1
```

Then verify by use: every Longhorn volume healthy, SeaweedFS writes and reads an object,
every database healthy and archiving, the applications answer. Only then resume the
schedules:

```bash
kubectl get cronworkflow -n backup-system -o name |
  xargs -I{} kubectl patch -n backup-system {} --type merge -p '{"spec":{"suspend":false}}'
while read -r ns name; do
  kubectl patch cronjob -n "$ns" "$name" --type merge -p '{"spec":{"suspend":false}}' </dev/null
done < cronjobs-to-resume.txt
```

After step B, also merge the machine configuration change in git, check the next night's
restore tests and etcd latency, and remove the upgrade hold.

The old data stays on the system SSD underneath the new mount and keeps using its space
there. Delete it later, as a decision of its own.

## Rollback

- After step A: apply the saved configuration and reboot. The partitions are still there.
- After step B, before applications have started: remove the `longhorn0` document
  (`$patch: delete`), reboot and leave `ops/nvme-cutover-window` unmerged. Longhorn and
  SeaweedFS find their data on the system SSD, as after step A.
- Once applications have written to the NVMe: stop them and copy the newer data back first.

## Not yet verified

- That Talos boots step A and leaves the directories on the system SSD alone. Only the dry
  run has been done.
- That Talos mounts a new user volume over a directory that is not empty.
- The second mount of the system partition from the copy pod. The copy and comparison were
  tested on a small fixture in the pod's image; the two mounts were not.
- How long the copy takes. About 130 GiB are read twice from the SATA disk at 431 MiB/s, so
  expect some tens of minutes.
- Pausing and resuming the Longhorn manager, and the stop and start commands as a whole
  (the stop commands were checked with a server dry run).

## Open decision

Leaving SeaweedFS on the system SSD instead would keep the local backup repository and the
database WAL archive on a different disk from the data they protect, at the price of
SeaweedFS writes staying next to etcd. This runbook describes the shared volume.
