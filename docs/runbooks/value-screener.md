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

The restore checks count the applied database scripts and the four schemas. After creating the database
anew, let the web pod's `migrate` run once before the first recovery point.

## The application

One image, pinned in `cluster/base/applications/value-screener/kustomization.yaml`: the web pod
`value-screener-web` (its init container runs `migrate`) and the CronJob `value-screener-daily`. Releases,
rollback and the settings' meaning are described in the application's own `docs/deployment.md`.

The CronJob is suspended until a run with every company loaded has been timed.

## Who may open it

<https://value-screener.homelab.data-harness.org>, signed in through Keycloak with the operator or admin role. The application has no login
of its own: the route's SecurityPolicy signs you in, and the host's entry in OPA's `admin_only_apps` refuses
everybody else, the read-only role too. Removing either one opens the pages, and the data in them is for
private use.

A new host that a source needs has to be added to the `value-screener-daily-sources` network policy. A
blocked one shows as a failed source; find the name in the Hubble drops of the job's pod.

## The settings

The Secret `value-screener-settings` holds `value-screener.toml` (the funds followed and any `[daily_run]`
limits) and `sec-contact-email`, the address sent to the SEC. Change it with `sops` and the offline age key.
If you raise `daily_run.time_limit_minutes`, raise the CronJob's `activeDeadlineSeconds` with it.

## The archive credential

A manually rotated SOPS Secret. With the offline age key, generate a new bucket-scoped SeaweedFS identity
and update both `cluster/base/infrastructure/01-seaweedfs/s3-secret.yaml` and
`cluster/base/applications/value-screener/recovery-object-store.yaml` in the same change. Keep the
previous identity active until the filer has reloaded the S3 configuration, the sidecar has resumed WAL
archiving, and a new recovery point validates. Then remove the old identity and verify that the
replacement cannot access the shared `recovery` bucket.
