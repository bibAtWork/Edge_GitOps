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
