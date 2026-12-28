# Renovate rollout worker pilot

The pilot reports Renovate PR eligibility and checks a merged PR against the
exact Flux revision and the expected Deployment images. It shares the existing
major-version and rollout-regression exclusions. Trivy and GitHub branch protection still
own the attestation. The pilot makes read-only GitHub and Kubernetes calls.

The Trivy merge job waits for applicable pull-request workflows to finish
successfully for the exact PR head. When GitHub Actions owns merges, it can
retry a runner interruption once. When the cluster owns merges, the
scheduled worker handles retries using the policy below.
If the target branch has moved since the scan, rerun the Trivy workflow so it
scans the current base before attempting a merge again.

From the repository root, list the open candidates:

```sh
python scripts/ci/renovate_rollout.py --context admin@homelab
```

To observe a merged Renovate PR, pass its number and a trusted JSON file
containing the affected deployments and images, for example:

```json
[{"namespace": "demo", "deployment": "web", "container": "web", "image": "example/web:1.0.2"}]
```

```sh
python scripts/ci/renovate_rollout.py --context admin@homelab --pr 123 --targets expected-rollout.json
```

`rollout_ready` means the expected image is declared and the updated replicas
are ready and available at the exact revision. `rollout_not_ready` needs another
sample. `unverified` means Flux has not proved the revision is live. Add a
functional smoke check for the affected service before using readiness as a
production rollout verdict.

## Pilot acceptance before enabling writes

Use a test repository, an isolated GitOps target, a scoped GitHub identity and
a stateless Deployment. Test one healthy upgrade and one deliberately failing
readiness probe. Re-run the worker after every transition to prove idempotency.

| Step | Evidence required |
| --- | --- |
| Select and merge | A Renovate-authored PR targets the managed branch, clears existing Trivy and required CI, and has no review or rollback hold. Record the previous healthy revision and PR head. Use GitHub’s merge protection with the recorded head. |
| Verify | Wait for Flux to reconcile that merge. Require the expected images, rollout readiness and a functional smoke test during a bounded observation window. Check one merge at a time. |
| Roll back | Require a healthy baseline, repeated failure specific to the changed workload and unchanged deployment-branch head. Flag the original PR, then create a revert PR through GitHub. Run required CI and verify restoration after Flux applies the revert. A conflict, missing evidence or unrelated deployment change goes to an operator. |
| Return to review | GitHub cannot reopen a merged PR. Link a new draft with the original update, label it `manual-review` and `rollout-regression`, and keep a durable hold on that Renovate update if the bot recreates it. Verify a second scheduled run skips the flagged update. |

The initial rollout policy should cover image updates with a known reversible
deployment and a defined smoke check. Talos and Kubernetes upgrades, storage,
databases and changes with migrations need an explicit rollback procedure.
Keep one merge owner for each PR when handing a pilot update from the Trivy
workflow to a rollout worker.

## Cluster maintainer pilot

The `cluster-maintainer/renovate-cluster-maintainer` CronJob checks the
deployment branch every 15 minutes. It runs in `merge` mode with the
repository credential. Each run logs a structured decision for every
reviewed PR and a scan summary. Find them in the CronJob's pod logs and in
VictoriaLogs under namespace `cluster-maintainer`. Kubernetes keeps the last
eight successful Jobs.

To add a private GitHub Project later, set `MAINTAINER_PROJECT` to the number
of a private Project under `bibAtWork` and provision the
`renovate-project-github` Secret. The worker will then append decision changes
to a draft item per PR, including the reviewed revisions and merge commit.
Project editors can edit draft items. The GitHub PR timeline and Actions history
retain independent evidence of merges.

### What merges

With `MAINTAINER_SCOPE=non-major` (set on the CronJob) the worker merges every Renovate
update that is not a major version, one at a time. It needs the CI and image-gate
attestation for the exact head and base, a clean merge state, and a cluster in which every
Flux Kustomization and HelmRelease, Deployment, StatefulSet, DaemonSet, CloudNativePG
cluster, Longhorn volume and node is healthy. After the merge the same must hold again, at
the merged revision, for two minutes in a row.

| Component | When | If the cluster does not recover |
| --- | --- | --- |
| Cilium | 01:00-02:40 UTC | reverted |
| Longhorn, CloudNativePG, PostgreSQL images | 01:00-02:40 UTC, after that night's recovery points | held, not reverted |
| Immich, Paperless, Keycloak | any time | held, not reverted: a newer version may have migrated data |
| everything else | any time | reverted |
| only `.github/` or `bootstrap/` files | any time | nothing runs in the cluster, so nothing is checked |

While a `strict-local` Longhorn volume still exists, the data and network components wait:
the one-off volume migration stops databases in the same window.

A revert is a pull request restoring the exact parent tree, merged once its CI passes. A
held update gets `rollout-regression`, and the unhealthy cluster blocks further merges until
someone has looked. Waiting (for CI, the window or a healthy cluster) does not add
`human-review`; that label means a person is needed. If a maintenance run stops a workload
during verification, nothing is concluded and nothing reverted. A run cut off between merge
and verdict is finished by the next one.

The check sees crashes and workloads that are not ready. It does not see a function that is
broken while its pods are ready, such as a login.

To stop one update, add the `human-review` label to its PR. To go back to merging only the
diffs with a check of their own, set `MAINTAINER_SCOPE` to `pilot`; the rules below then
apply alone.

### Checks of their own

The worker can merge Renovate coverage npm updates, version-only updates to
the OPA CLI used by the RBAC guardrail and matching version bumps in both
Trivy CI installers, and same-major updates to the
node-exporter Helm chart. It requires successful CI for the exact head
and base, a clean GitHub merge state and a rebase onto that base. Coverage
updates also require the image gate and npm audit when the lockfile changes.

In pilot scope a `manual-review` label routes a PR to component-specific checks. For
node-exporter, CI verifies that the PR changes only the chart version, then
renders both versions with the repository values and pinned Kubernetes version.
The two renders must produce the same DaemonSet, Service and ServiceAccount
configuration apart from chart and application version labels. The worker
needs a healthy Flux and node-exporter baseline before merging. It then
verifies Flux applied the merge revision, Helm deployed the attested chart
version and the DaemonSet finished rolling with the same images. Flux Helm
remediation handles failed upgrades. The worker reports a verification failure
in its audit log. Reverting the Git change remains an operator action.

The pilot also merges workload image updates whose diff qualifies under
`scripts/ci/renovate_workload_policy.py`. A diff qualifies when it touches
exactly the files of one profile (today Dagster, the OTel collector, the S3
bucket-init Job and the local-path provisioner) and changes only that
profile's image: forward, within the same major and minor version (the
bucket-init Job and the local-path provisioner: the same major), on every image
line of the profile. CI and the maintainer apply that
one file, so the attestation never depends on a PR number. The worker then
requires the isolated preflight, the CI and security attestation for the exact
head and base, and a healthy baseline, and verifies after the merge that Flux
applied the revision and every target runs the image the diff named. A minor
of Dagster or OTel does not qualify here: in non-major scope it merges as an
ordinary update, once its preflight passed, and is judged by the cluster's
health. A major stays with a human, and a Renovate branch whose earlier merge
regressed returns to a human.

The local-path provisioner is verified by what it does, not by its pods. CI
replaces the provisioner of an isolated cluster with the PR's manifests,
creates a volume through the canary CronJob in `local-path-storage` and
deletes it again; the volume must really disappear. The worker requires the
canary to be passing before the merge. After the merge it waits for the
Deployment to finish rolling out and then for a canary that began on the new
pod: the Job must succeed and one of its volumes must have been created and
deleted since. A failed canary after the rollout counts as a failed rollout.
The worker reads the canary's Jobs and the cluster's PersistentVolumes and
cannot create or delete anything. The provisioner's helper image
(`config/helperPod.yaml`) is not part of the profile and stays with a human,
and so does any change to the canary.

Each merge moves the target branch, which leaves every other candidate behind with an
attestation bound to the old base. Renovate rebases only on a conflict
(`rebaseWhen: conflicted` in `renovate.json`; the worker depends on it), because rebasing
every open PR after every merge restarts all of their CI and the queue never drains. The
worker asks instead, by adding Renovate's `rebase` label to one stale PR at a time: after a
merge, or at the end of a scan that merged nothing. It takes the one whose head commit is
oldest, so every update gets its turn, except that one with a failed check gets it at most
every 20 hours (the merge gate's reporting jobs do not count). It does not ask while a request is pending or while a
rebased PR's checks are still running (for up to two hours). Audit mode never adds the
label, and the audit trail records `rebase requested`.

In pilot scope other components stay open with the outstanding verification requirement
recorded in the audit. Major updates and rollout-regression holds prevent
merges in either scope. The image gate withholds approval when the proposed image has a
higher maximum HIGH or CRITICAL CVSS than the base image. A `cvss-high`
label records remaining findings for review. An approval expires whenever
the branch or PR moves.

In merge mode the worker can rerun failed jobs in applicable CI workflows for
an open Renovate PR at its current head and up-to-date base. Each workflow
gets up to five retries per PR head, with minimum delays of 15, 30, 60, 120
and 240 minutes after the last attempt. The 15-minute schedule can make the
actual wait longer. The worker retries a failed Trivy verifier only after the
required CI passes. A successful verifier that withholds approval remains a
policy hold.

The repository token needs GitHub Actions read and write permission for
retries. Check the worker logs for `renovate_ci_retry_requested` and
`renovate_ci_retry_rejected` and use the run ID to inspect GitHub's attempt
history. After the fifth retry fails, the PR remains subject to the same
merge checks and review feedback.

The **Renovate workload review** workflow tests exact Git revisions for
ExternalDNS, AWS CLI, Keycloak Config CLI, Node Exporter, Dagster and
OpenTelemetry. It accepts only the files and version fields defined by the
component profile. Check the `Run the workload preflight` step for the result.
The images run with synthetic credentials and fixtures on isolated Docker
networks, and ExternalDNS schema validation uses a disposable Kubernetes API.

The Dagster fixture runs a synthetic job against PostgreSQL, first with the
deployed release and then with the candidate on the storage that one created:
a release that needs a schema migration fails there. The collector
fixture validates both deployed configurations and observes synthetic delivery
through both collectors. ExternalDNS and Node Exporter compare rendered charts,
AWS CLI exercises create and HEAD against disposable SeaweedFS, and the
Keycloak CLI imports the same test realm twice. The preflight provides
review evidence. Production rollout approval and the major-version hold
remain separate.

The operator approved the exact version-only patches in #1365 and #1401.
The maintainer checks their patch fingerprints and requires a current
workload preflight, non-regressing Trivy scan, successful CI and a healthy
cluster baseline. It verifies Flux and the named workloads at the merge
revision. A failed verification records a rollout regression for review.

Zot uses the same workload-review workflow and the shared chart reader. CI
attests a version-only chart change with equivalent renders of the old and
new chart with the deployed values. The maintainer verifies the old chart
and StatefulSet are ready, then confirms Flux, Helm and the StatefulSet
converged on the merged revision with the same container images.

The attestation is evidence, not a limit. A chart update of any size that
changes what the chart renders, or that arrives together with other changes,
has nothing to attest: the preflight passes it on, and it merges like any
other chart, judged by the image gate and the cluster's health.

ExternalDNS, node-exporter and Zot also take a pull request that moves only
`values.image.tag`. The tag has to go forward within its major, and the chart's two renders
may differ in that image and nothing else. There is no run of the new image
before the merge: the image gate judges it, and the cluster's health after
the merge. Such an update is an ordinary one to the maintainer, not a chart
update: it needs a healthy cluster beforehand, and an unhealthy one
afterwards is reverted.

A profile's test covers its own image. A pull request that moves only another
image in the same file (the busybox init container of the bucket-init Job),
forward within its major, needs no profile test; when the profile's image
moves with it, that one is still tested.

If Helm reports an upgrade failure twice for the same Zot version and Flux
revision, the worker applies the review hold and opens a revert PR that
restores the exact parent Git tree. It pauses further merges while that
revert is open, requires all applicable CI on the revert head, then checks
Flux restored the previous chart. A moved base, unexpected tree, failed CI
or ambiguous rollout stays with an operator. Renovate proposals on the
same dependency branch stay in review while the prior regression label is
present.

A workload update follows the same recovery. When the verification after the
merge fails, the worker holds the update (`rollout-regression`,
`human-review`) and opens a revert PR that restores the exact parent tree. It
pauses further merges while that PR is open, requires all applicable CI on the
revert head, merges it and checks that the previous image runs again (for the
provisioner: a canary that began after the revert's rollout). Only then does
it record `rollout restored`. A later scheduled run skips the held update. A
moved base, an unexpected tree, a failed CI or a revert that is not the exact
inverse stays with an operator, who sees `revert needs operator review` in the
audit log.

There was no staged drill with a deliberately broken update: the guards above
are what make the rollback safe, and the first real rollback is read in the
audit log. A rollout that went wrong shows, in order, `merged (rollout
pending)`, `rollout verification failed`, `revert PR #n opened` and, after the
revert merges, `rollout restored`. To leave the merge of workload reverts to an
operator again, set `WORKLOAD_REVERT_MERGE` in `maintainer.py` to `False`; the
worker then opens the revert PR, pauses merges and records `revert open for
operator decision`.

1. Check that a scheduled audit run completes and reports a reason for each
   open Renovate PR.
2. Keep the `Require current CI on ops/talos_linux` ruleset active. It applies
   the required status checks to the current branch head without bypass
   actors. Keep the `Edge_GitOps` Actions variable `RENOVATE_MERGE_OWNER` set to
   `cluster` so Actions attests CI and security for the reviewed revisions.
3. Verify the pilot in an isolated copy using a test dependency and a failed
   required check. After a successful pilot, provision an SOPS-encrypted
   `renovate-repository-github` Secret in `cluster-maintainer` with key `token`.
   Scope the fine-grained token to `bibAtWork/Edge_GitOps`. Grant Pull requests
   read/write for PR feedback, Actions read/write for evidence and retries,
   Commit statuses read for attestations, and Contents read/write for squash
   merges. Keep the identity
   subject to the up-to-date checks. The cluster administrator rotates
   `cluster/base/secrets/renovate-repository-github/secret.yaml` using the
   repository's SOPS age recipient. Verify a successful scheduled run with the
   replacement before revoking the old token.

### Acting as a GitHub App

The worker acts as a GitHub App instead of the token above as soon as the
`github-merger-app` Secret exists in `cluster-maintainer`, with the keys
`client-id` and `private-key.pem`. It then fetches a one-hour token for this
repository on every run. The app needs Contents, Pull requests, Actions and
Workflows read/write and Commit statuses read.

Commit the Secret SOPS-encrypted, add it to the worker's `kustomization.yaml`
and register it in `scripts/ci/secret_bootstrap_coverage.py`. Keep this key in
the cluster only. A next run that merges or comments as `<app>[bot]` shows the
switch; a Secret with only one of the two keys fails the run.

To rotate the key, generate a new one in the app's settings, put it into
`github-merger-app-secret.yaml` with `sops`, then delete the old key there.

To go back, remove the Secret from the `kustomization.yaml`; the worker uses the
token again. It only trusts the app's own comments and revert PRs while the app
is mounted. So afterwards, expect one new review comment on a pull request the
app had commented on, and merge a revert PR the app had opened by hand.

Set `MAINTAINER_MODE=review` to publish feedback, or `merge` to publish feedback
and merge eligible updates. Both modes require the repository credential.
The worker maintains one comment per Renovate PR and applies `human-review`
when approval or a prerequisite is missing. It updates that comment when
the decision changes and clears a label it applied once the PR qualifies.
An existing operator-applied `human-review` label holds the PR until an
operator clears it. GitHub comments contain the review reason. Internal
rollout observations stay in cluster logs.

To pause cluster-managed merges and keep feedback enabled, switch the CronJob
to `review` through GitOps. The worker records an intent before requesting a merge. With a
Project configured, the next run also reconciles merges and closures observed
on GitHub. Keep raw CAO evidence in the cluster and rotate any optional
credentials independently.
