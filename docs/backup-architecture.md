# Backup Architecture

**Status:** implemented as the recovery system ([ADR-012](adr/0012-recovery-system.md)), the only
backup system since the cutover on 2026-09-13. This page shows how it fits together. The ADR
records why it is built this way, and [the recovery runbook](runbooks/backup-recovery.md) covers
how to restore.

What has to be recoverable, and how well, is stated in one place:
[`37-backup-system/deferred/recovery-policy.yaml`](../cluster/base/infrastructure/37-backup-system/deferred/recovery-policy.yaml).

## What is protected

| Dataset | Application | Taken from |
|---|---|---|
| `immich-media` | Immich | its library volume, via a Longhorn snapshot clone |
| `immich-db` | Immich | its CNPG cluster: a base backup plus the WAL that makes it consistent |
| `paperless-media` | Paperless | its document volume, via a snapshot clone |
| `paperless-db` | Paperless | its SQLite database, copied with SQLite's online backup API on a clone |
| `keycloak-db` | Keycloak | its CNPG cluster |
| `filer-db` | SeaweedFS | the filer's CNPG cluster |

**Not protected, on purpose:**

- metrics, logs and traces, which are derived data;
- caches, including Zot's copies of upstream images;
- etcd (below);
- specific whole volumes, listed with a reason in recovery-policy's `excluded-volumes` --
  including `paperless-export-lh` (regenerable) and `paperless-consume-lh`. Consume files are
  unique until ingestion, so `PaperlessConsumeFileStalled` alerts when one remains for six hours;
  its monitor also alerts when the directory cannot be scanned.

**Not protected by accident:** CI rejects a declared Longhorn PVC that is in neither `datasets`
nor `excluded-volumes`. It checks both deployment profiles and also rejects stale or contradictory
policy entries.

## How a recovery point is made

```mermaid
flowchart LR
    subgraph src["Sources"]
        VOL["Longhorn volume"]
        PG[("CNPG cluster")]
    end

    subgraph point["Recovery point: one Argo DAG per application, 01:00"]
        CL["snapshot clone<br/>mounted in backup-system"]
        BB["base backup + WAL<br/>staged from the barman archive"]
        R[("restic<br/>SeaweedFS recovery bucket")]
        T{"restore test<br/>per dataset"}
        V["record: VALIDATED<br/>or FAILED"]
    end

    AWS[("restic<br/>AWS recovery vault<br/>Object Lock")]

    VOL --> CL --> R
    PG -- "continuous WAL archive<br/>(7-day point in time)" --> BB --> R
    R --> T --> V
    V -- "promotion 03:00<br/>copy, then verify in AWS" --> AWS
```

- **Nothing opens an application's namespace to take a backup.** Files and SQLite are read from a
  snapshot clone mounted in `backup-system`. PostgreSQL is archived by CNPG from inside the
  database pod.
- **A point counts only once it has been read back.**
  - Files are restored and checked against their hashes.
  - SQLite is integrity-checked, and the policy's restore checks are run against it.
  - Each PostgreSQL copy is recovered into a scratch cluster and queried.

  A point with any failed dataset is FAILED, and the previous validated point stays the one to
  restore.
- **Only validated points are promoted,** and each one is verified in AWS before its record says
  REMOTE_VERIFIED.
- **Records travel with the data.** Each point's JSON record sits in the repository bucket next to
  the data it describes, and is promoted with it, so a recovery from AWS alone can find it.
- **Retention thins each repository to its schedule behind two guards:**
  - a verification gate: it thins nothing whose newest point is unvalidated;
  - dry-run caps: it refuses an anomalously large full plan, then limits a valid
    backlog to an oldest-first batch per dataset and bounds that batch's data loss.

  Recovery-record cleanup is retry-safe: an object already removed by an earlier attempt counts
  as complete, while authentication, transport and other remote errors still fail the workflow.

  AWS deletes are delete markers under Object Lock.

## Schedule

| When | What |
|---|---|
| continuous | CNPG WAL archiving, a 7-day point-in-time window per database |
| 01:00 daily | recovery points, one Workflow per application |
| 03:00 daily | promotion to AWS |
| 04:00 daily | local retention: 7 daily, 3 weekly, 3 monthly |
| 04:30 Sundays | AWS retention: 1 weekly, 3 monthly |
| :30 hourly | the reconciler, which submits a recovery point or a promotion only when a guarantee is missed |
| 11:00 Sundays | the pre-upgrade gate, which authorises that day's Talos and Kubernetes upgrades only if every application has a restore-tested point with a verified AWS copy |
| 05:00 Mondays / Wednesdays / Saturdays | Keycloak AWS, Keycloak PITR, and Immich AWS restore drills; each critical recovery route is exercised every 7 days |
| 06:00 on the 1st / 15th | Paperless and SeaweedFS AWS restore drills; each important application is exercised at least every 31 days |

## What says it is working

| Signal | Fires when |
|---|---|
| RecoveryPointStale (critical) | a dataset has no validated point within 26 hours |
| RecoveryOffsiteStale (critical) | a dataset has no copy verified in AWS within 48 hours |
| RecoveryPointFailed | a point's backup, plausibility check or restore test failed |
| RecoveryPromotionRefused | promotion would push the vault past its cap |
| RecoveryRetentionHeld / Refused | retention's gate held a dataset, or its dry-run cap refused the plan |
| RecoveryRetentionStale | retention has not completed on schedule |
| RecoveryBackupUnusualGrowth, RecoveryLocalRepositoryOverCap | a backup grew unusually, or the local repository passed its cap |

Also: `python3 scripts/cluster-health.py --group backup`, and the upgrade gate's own verdict.

Successful drills write timestamped `recovery_drill_*` samples directly to VictoriaMetrics. The
samples retain the recovered point's timestamp, its age when validation completed (measured RPO),
elapsed workflow time (measured RTO), the policy's RTO objective, and the latest success time. This
keeps the evidence queryable after Argo removes old Workflow objects. CI runs
`scripts/check-recovery-drills.py` against both config overlays so a policy interval, drill mapping,
or catch-up deadline cannot drift independently of its schedule.

## Where the credentials live

- **Every backup-store credential is in `backup-system`, with one exception.** The barman-cloud
  plugin reads its object-store credential from the database's own namespace, so each namespace
  with a CNPG cluster holds the *local* store's credential. No application namespace holds an AWS
  credential.
- **AWS has two in-cluster identities:**
  - the promoter, which may write, and may delete only restic's own lock files;
  - retention, whose deletes are only delete markers on the versioned, Object-Lock bucket.

  Removing a version needs an interactive identity behind MFA -- `backup-admin`, or (since PR #632)
  any other principal in the account, while using an MFA session and holding the underlying
  permission itself. No long-lived key can do it no matter what it is otherwise allowed, on this
  bucket or the old vault's (runbook A8).
- **The restic password encrypts both repositories.** It is escrowed off-site with the age key
  (runbook A8): without it, the AWS copy cannot be read.

## Failure domain: the local repository is not offsite from production

**SeaweedFS and Longhorn are meant to share one volume on the NVMe**
(`cluster/overlays/1-node/talos-machineconfigs/controlplane.yaml`, `UserVolumeConfig` `longhorn0`).
Until [the cutover](runbooks/nvme-storage-cutover.md) has run, a parent bind mount hides the NVMe
and both live on `sda`, together with the OS, etcd and every `local-path` PVC: losing that one disk
loses the cluster, the volumes, the local restic repository and every WAL archive at once. After
the cutover the NVMe holds the volumes and the local repository, so losing it loses both of those
and the WAL archives in the same event.

What that leaves is the AWS copy: offsite RPO up to 48 hours (`RecoveryOffsiteStale`), and no
point-in-time recovery -- PostgreSQL's 7-day PITR window (above) only reaches back through the WAL
archive on this same disk. A disk loss and a PostgreSQL restore both fall back to the newest daily
recovery point in AWS, not to "a moment in the last week."

The 120 GiB SeaweedFS partition also holds Zot's registry blobs, not only the local repository, which
is why `recovery-policy`'s `local-repository`/`aws-repository` limits are sized well under it rather
than under the disk's full ~460 GiB (`recovery-policy.yaml`'s `limits` comment).

**The coupling runs the other way too.** When this partition fills, CNPG cannot archive WAL and keeps
it on each database's own Longhorn volume instead -- so a full backup disk can degrade into a
Keycloak or Immich database outage, not just a stale backup. `SeaweedFSDiskSpaceLow` (04-grafana) is
the warning for both failure modes at once, since they share the same root cause.

Giving the local repository a genuinely separate device would close this gap; on a one-node
homelab with a single NVMe, that is a hardware change, not a configuration one. Found on code
review: the docs previously implied full separation ("Dedicated NVMe for SeaweedFS", the
`SeaweedFSDiskSpaceLow` alert text) without stating what it does and does not separate.

## Deliberately out of scope: etcd

There is no etcd backup, and that is a decision rather than a gap. It is written here because it
has been rediscovered as a gap twice, once by reading a Talos API grant that outlived the workload
behind it.

`talos-backup` was deployed and removed (#327). It ran every six hours for 44 days, exited 0 every
time, took a real snapshot -- the logs record 219 MB -- and never uploaded it. Upstream has
published no release since the version that failed.

The cluster does not need it. The recovery system covers the applications' data, and everything
else in etcd is declared in Git and rebuilt by Flux. An etcd snapshot would make recovery faster,
not possible where it otherwise was not. `machine.features.kubernetesTalosAPIAccess` stays
disabled for the same reason.

## History

This page used to describe the pipeline the recovery system replaced: Longhorn backups and
database dumps in SeaweedFS, relayed one-way to an ADR-005 vault, with Velero for Kubernetes
objects. [ADR-005](adr/0005-two-stage-backup-relay.md), [ADR-010](adr/0010-backup-topology.md)
and [ADR-011](adr/0011-recovery-oriented-backup-policy.md) record it, and Git history has the
rest. It was removed at the cutover on 2026-09-13.

The lesson it left shaped what replaced it. The cluster once went 37 days with no working backup
of any persistent data while every job reported success. Later, backup objects listed at their
correct size and failed on read. Every failure was silent. So the recovery system counts nothing
as a backup until it has been restored and checked.
