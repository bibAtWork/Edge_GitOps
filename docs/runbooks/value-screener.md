# value-screener

A private application (source in its own repository, `value-screener`). This page covers what the cluster
runs for it: today the database and its backups; the application itself follows.

## Database and recovery

`value-screener-pg` is a single CNPG instance in the `value-screener` namespace. Its barman sidecar
archives WAL and daily base backups to the dedicated `value-screener-recovery` SeaweedFS bucket. The
credential in this namespace has access only to that bucket; it cannot read or delete the shared
`recovery` repository. The daily `recovery-point-value-screener` workflow copies the base backup and the
WAL it needs into restic, restores a scratch cluster and checks it; `promote-value-screener` copies a
validated point offsite. `drill-value-screener-pitr` recovers the live archive to a point in time once a
month.

Until the application is deployed the restore checks only prove that the database and its owner come
back. Its deployment has to replace them with checks of its tables, in `recovery-policy` and in the drill.

## The archive credential

A manually rotated SOPS Secret. With the offline age key, generate a new bucket-scoped SeaweedFS identity
and update both `cluster/base/infrastructure/01-seaweedfs/s3-secret.yaml` and
`cluster/base/applications/value-screener/recovery-object-store.yaml` in the same change. Keep the
previous identity active until the filer has reloaded the S3 configuration, the sidecar has resumed WAL
archiving, and a new recovery point validates. Then remove the old identity and verify that the
replacement cannot access the shared `recovery` bucket.
