# Upgrading a database major version

For every CloudNativePG cluster in this repository. Minor and patch releases are the merge agent's
work and need none of this. A major is decided by a person and follows these steps.

## Rules

- **Upgrade the existing cluster in place.** Changing the major in `spec.imageName` makes the
  operator stop the cluster and run `pg_upgrade`. No parallel cluster. Names and `-rw` services stay
  as they are, so no consumer changes.
- **No upgrade without a backup in the cloud that has been restored.** It is taken after the writers
  stopped, so it holds exactly what is being upgraded.
- **Image:** the newest Debian release with long-term support, the smallest supported flavour
  (`minimal`), pinned by digest. If an option with a smaller footprint and equal stability appears,
  ask before using it.
- **All databases in one night, 01:00–03:00 UTC, unless something comes up.** A failed step stops the
  night. Databases not yet upgraded stay on their version until the next one.
- **Order:** least critical first, the filer's database last. While it is down, all object storage is
  down, including the local backup repository and every WAL archive.

## Preparation, any time before the night

1. Read the release notes of the new major and each application's statement of support for it.
2. Every installed extension (`select extname, extversion from pg_extension`) must exist in the new
   image in the same or a newer version.
3. `pg_upgrade` needs the same operating system release in the old and new image. Change the major
   first and the Debian release afterwards, in two commits (see "Changing the Debian release").
4. Data checksums must match between old and new data directory. The operator passes
   `--no-data-checksums` for clusters without them from 1.30.1 on; check the operator version.
5. Rehearse on a throwaway copy: restore the archive into a scratch cluster in `backup-system`
   (route A), count the rows of every table, change its image to the new major, then to the new
   Debian release, compare the counts, run the restore checks and `pg_amcheck`, delete it. Takes a
   few minutes per database and touches no live cluster.
6. Prepare one commit per database: `spec.imageName` and, under the barman plugin's parameters, a new
   `serverName` (for example `<cluster>-pg<major>`). Recovery points and restore drills read both from
   the cluster, so nothing else in the backup system changes. The majors that may run here are one list, the `allowedVersions`
   rule for PostgreSQL in `renovate.json`; releases within it arrive as pull requests, and CI refuses any
   other major. A new major is added to that list first, on both branches.

## The night

1. **Stop the writers** just before 01:00 (A6 in [backup-recovery.md](backup-recovery.md); suspend
   the CronJobs that write).
2. **Back up:** the 01:00 recovery points must be `VALIDATED` for every dataset being upgraded.
3. **Copy to the cloud:** run the promotion now instead of at 03:00, once per application. Each point
   must be `REMOTE_VERIFIED`.

   ```bash
   kubectl create -f - <<EOF
   apiVersion: argoproj.io/v1alpha1
   kind: Workflow
   metadata: {generateName: promote-keycloak-manual-, namespace: backup-system}
   spec:
     workflowTemplateRef: {name: promote}
     arguments: {parameters: [{name: application, value: keycloak}]}
   EOF
   ```

4. **Test the cloud copy:** set `dataset` in
   [`drill-cnpg-aws.yaml`](recovery/drill-cnpg-aws.yaml) and `kubectl create -f` it, once per database.
   Each restores from AWS on the image the database runs and applies the policy's restore checks. They
   can run at the same time; in December 2026 they took 3 minutes (Keycloak) to 10 (screener). The
   promotion's own verification reads indexes, not data, and is not enough.
5. **Upgrade,** one database at a time: squash-merge its pull request. Never rebase-merge: GitHub
   does not sign rebased commits, and Flux applies nothing while the head commit is unsigned. The
   operator stops the pod, runs the upgrade job and starts the new server. Wait for
   `Cluster in healthy state`.
6. **Check it:**
   - `select version()`, the dataset's restore checks against the live database;
   - `ANALYZE` (statistics are not carried over);
   - run `update_extensions.sql` if `pg_upgrade` wrote one;
   - `pg_amcheck --install-missing --heapallindexed -d <database>`, and `REINDEX` whatever it
     reports (see "Indexes a new major rejects");
   - use the application.
7. Only then the next database.
8. **Start the writers,** then take and promote a recovery point on the new major.

## Rollback

| When | How | Loses |
|---|---|---|
| The upgrade job fails | revert the commit; the operator deletes the job and starts the old data | nothing |
| The new server started and is wrong | recreate the cluster on the old image from the point of step 2 or 3 (`bootstrap.recovery`, old `serverName`) | writes since that point |

`pg_upgrade` links the old files into the new directory, so after the new server has started there is
no old data directory to go back to: the backup is the way back. For the filer's database that means
the AWS copy, because its local copies live in the store it indexes.

## Indexes a new major rejects

An index built by an older release can rely on something the new one no longer allows. The server
starts and the rows are all there; only `pg_amcheck` says so. Seen in December 2026: an index on a
`character(n)` column carried over from 16.15 to 18.7 was reported as "metapage incorrectly
indicates that deduplication is safe", which fits the `bpchar` deduplication fix of the November
2026 minor releases. `REINDEX INDEX` cleared it. Find candidates beforehand:

```sql
select distinct i.indexrelid::regclass from pg_index i
join pg_attribute a on a.attrelid = i.indexrelid
where a.atttypid = 'bpchar'::regtype;
```

## Extensions from separate images

The combined VectorChord image exists only for an older Debian release. From PostgreSQL 18 on, the
standard `minimal` image can load the extensions from their own images instead. Upgrade the major
on the combined image first (same Debian release), then switch in one commit:

```yaml
  imageName: ghcr.io/cloudnative-pg/postgresql:<18.x>-minimal-trixie@<digest>
  postgresql:
    shared_preload_libraries: [vchord.so]
    extensions:
      - name: pgvector
        image:
          reference: ghcr.io/cloudnative-pg/pgvector:<installed version>-18-trixie
      - name: vchord
        image:
          reference: ghcr.io/tensorchord/vchord-scratch:pg18-v<installed version>
        # This image keeps the PostgreSQL directory layout, not CloudNativePG's.
        extension_control_path: [usr/share/postgresql/18]
        dynamic_library_path: [usr/lib/postgresql/18/lib]
```

Check with a nearest-neighbour query that uses the index (`set vchordrq.probes = '1'`) and compare
the result with the one from before. Recovery points and the AWS drill copy the extension images from
the cluster. The same commit adds a Renovate manager for each `reference:` (in `renovate.json` on
both branches): no built-in manager reads that key, so without one the extensions stop being updated.

## Changing the Debian release

Within one major, this is an image change and a restart. Do it only when no index depends on a
collation other than `C` or `POSIX`, because a new C library can sort differently:

```sql
select count(*) from pg_index i, unnest(i.indcollation::oid[]) c
join pg_collation co on co.oid = c
where co.collname not in ('C', 'POSIX', 'ucs_basic') and co.collprovider <> 'd';
```

and the database's own collation (`datcollate`) is `C`. Revert the commit to go back.

## Afterwards

- Once no database is left on a major, remove it from the list in `renovate.json`.
- A point taken before the upgrade restores only on the old major's image, and point-in-time recovery
  does not cross a major. Write the date and both images into
  [backup-recovery.md](backup-recovery.md).
- The restore drills take the image from the running cluster, so they fail until a point taken on the
  new major is in AWS. Step 8 of the night does that; do not leave it for the next morning.
- Keep the old archive (`postgres/<old serverName>/`) until the new major has 14 days of validated
  points, then delete it.
