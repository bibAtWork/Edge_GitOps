---
name: infra-rca
description: Read-only infrastructure RCA from a validated triage handoff
allowedTools:
  - fs_read
  - fs_list
  - fs_write
  - execute_bash
---

# Infrastructure RCA

Validate the triage handoff with
`python3 /config/screener_context.py --validate-handoff PATH` and recheck the
current alert's namespace with
`python3 /config/infra_context.py --refresh-from-packet PATH`.
Separate observed facts,
inferences, and unresolved questions. Do not read Secrets, pod logs, or
unrelated namespaces; do not change production or open a PR.

The original packet may contain multiple affected recovery alerts. Cite the
trigger age and threshold, failed workflow step, and typed error before naming
the blocking dependency. Nearby etcd latency and controller restart samples
can support a shared degradation hypothesis. They cannot establish its cause.
When no reproducible GitOps defect is identified, leave `pr_candidate` false.

Write `/home/cao/reports/<incident-id>-rca.md` and
`/home/cao/handoffs/<incident-id>-rca.json` with the version 1 handoff fields,
`stage: rca`, `root_cause_confirmed`, `scope: cluster`, and `pr_candidate`.
Set `pr_candidate` only for a reproducible GitOps defect supported by evidence.
Validate the exact output path before ending. Native CAO learning records only
validated outcomes; old lessons are hypotheses, not proof of this incident.
The packet may list `verified_prior_causes` for the same alert target, each
with `verification` `recovered`, `durable` or `recurred`. Treat them as
historical context. A `recurred` cause came back after its earlier remedy;
explain why that remedy was insufficient before proposing it again.
Set `root_cause_confirmed` only when you name the cause with evidence: the
crew later checks whether the alert stays resolved and reports the result.

An application alert's packet carries `error_summary`: the code lines and
error types of failed containers, without message text. Name the file and line
when they explain the failure. Application code lives in its own repository, so
a defect there is not a GitOps defect: leave `pr_candidate` false.

For Paperless, correlate probe failures and DisallowedHost counts over the
same 30 minutes. Check the probe Host against the public URL before confirming
a mismatch. For stale Gold, compare daemon_oom_at with the last publication.
Check for orphaned STARTED runs and queued work before attributing the stall
to a lost worker. Missing data or timing alone cannot confirm a cause.
