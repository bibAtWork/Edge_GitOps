# Renovate rollout worker pilot

The pilot reports Renovate PR eligibility and checks a merged PR against the
exact Flux revision and the expected Deployment images. It shares the existing
major and manual review exclusions. Trivy and GitHub branch protection still
own the merge decision. The pilot makes read-only GitHub and Kubernetes calls.

The Trivy merge job waits for applicable pull-request workflows to finish
successfully for the exact PR head. A runner interruption can be retried once.
A retry still needs a successful result, and a failed test leaves the PR open.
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

## Cluster maintainer and private audit Project

The `cluster-maintainer/renovate-cluster-maintainer` CronJob checks the
deployment branch every 15 minutes. It records a timestamped history of
observed Renovate PR decisions in draft items in a private personal GitHub
Project. A record includes the PR link, reviewed head and base, outcome and
merge commit when available. Project editors can edit draft items, so use the
GitHub PR timeline and Actions run history as independent evidence of merges.

The pilot can merge modifications limited to the Renovate coverage npm
manifest and lockfile. It requires successful CI and Trivy for the reviewed
head and base, a clean GitHub merge state and a rebase onto that base. A
lockfile change also needs npm audit to pass. The worker holds changes to live
workloads for review until each rollout and rollback can be verified. Explicit
review holds, major updates and existing HIGH or CRITICAL image findings
also prevent a merge. Approval applies to a single PR revision and expires
whenever the branch or PR moves.

1. Create a private personal Project under `bibAtWork`. Record its Project
   number. Provision separate SOPS-encrypted Secrets in `cluster-maintainer`
   with the key `token` in each. `renovate-project-github` needs access to
   write personal Project items. `renovate-repository-github` needs repository
   access to read PRs, commit statuses and Actions runs. Use a short-lived,
   repository-scoped GitHub App or fine-grained token where supported.
2. Set `MAINTAINER_PROJECT` to the Project number, keep
   `MAINTAINER_MODE=audit` and unsuspend the CronJob through GitOps. Check
   that a scheduled run creates or updates the expected draft items and that
   no duplicate events are written on the next unchanged run.
3. Keep branch protection with required checks and up-to-date branches. Set
   the `Edge_GitOps` Actions variable `RENOVATE_MERGE_OWNER` to `cluster`.
   Drain earlier GitHub merge jobs. A fresh Trivy workflow can then attest
   successful CI and security checks for the exact base and PR head.
4. Verify the pilot in an isolated copy using a test dependency, including
   GitHub Project interruption and a failed required check. After a successful
   pilot, provision repository Contents write for the squash-merge endpoint
   and enable `MAINTAINER_MODE=merge` on the deployment branch. Keep token
   identities outside any branch-protection bypass list.

To pause cluster-managed merges, switch the CronJob to `audit` or suspend it
through GitOps. The worker records an intent before requesting a merge.
If the worker is interrupted, the next run compares the PR state with the
Project and records an observed merge or closure. Keep raw CAO evidence in
the cluster. Repository credentials and Project credentials should be rotated
independently.
