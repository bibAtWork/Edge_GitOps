# Claude Code Instructions

## Git Commits

Always use atomic commits following the Single Responsibility Principle:

- One commit per logical change (one feature, one fix, one config update, one doc change, etc.)
- Never bundle unrelated changes into a single commit
- Commit message body must explain **why**, not just what
- Use conventional commit prefixes: `feat`, `fix`, `chore`, `docs`, `refactor`, `test`
- Scope the prefix when helpful: `feat(cilium):`, `fix(seaweedfs):`, `docs(readme):`

If multiple files belong to the same logical change (e.g., a new resource + its kustomization entry), they go in one commit. If they represent different concerns, split them.

## Architecture Decisions

### SeaweedFS authentication

SeaweedFS S3 access is restricted by a **Cilium network policy** that opens port 8333 to authorized pods only (`allow-seaweedfs-internal.yaml`). The network policy is the primary auth boundary inside the cluster; the credential is a second layer for defence-in-depth. Never switch to anonymous access.

Which credential a workload gets depends on whose it is:

- Platform components use the **admin credential** (`seaweedfs-s3-secret`).
- An application that archives its database into a bucket of its own gets **an identity limited to that bucket** (`Read`, `Write`, `List` on it): `screener-recovery`, `lakehouse`, `value-screener-recovery`. Its namespace then never holds the admin credential, which reaches every bucket, the backup repository included.

Add an identity only for that second case, one per application bucket.

If the credential needs rotating, use:
```bash
./scripts/rotate-secrets.py credential \
  --file cluster/base/infrastructure/01-seaweedfs/s3-secret.yaml \
  --key admin_access_key_id
```

### CI checks are scripts, not workflow YAML

Logic for a CI guardrail lives in `scripts/` (the workflow-lint and Talos checks in `scripts/ci/`), never inline in a workflow's `run:` block. A workflow step is one line that runs the script. Inline shell and Python cannot be run locally or tested, and that is where every defect in this repo's guardrails has turned out to be: a `grep` that missed list items and passed on everything for months, a schedule guard that "checked" nothing when a name changed.

For a check in `scripts/ci/`: write the rule as a pure function over what it checks, keep `main()` to rendering and printing, and add a test in `scripts/ci/tests/` for each failure the check exists to catch and each false pass it once had. Then break the rule on purpose and confirm a test fails. A check that has only ever been seen passing has not been shown to work. Job ids and `name:` values in `gitops-lint.yml` are the required status checks' names; renaming one leaves the ruleset waiting on a check that never reports.
