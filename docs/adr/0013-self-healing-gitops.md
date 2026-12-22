# ADR-013: Self-healing GitOps with one definition of "broken"

**Date:** 2026-12-22
**Status:** Accepted, partly implemented

## Goal

1. Every update that is not a major version merges by itself.
2. Critical components are merged and verified automatically, including whether they answer.
3. Failure signals start an investigation that collects evidence.
4. A separate agent proposes a mitigation as a pull request; a person reviews and merges it.
5. Each mitigation leaves a lesson, and lessons form a knowledge base.

## Decisions

**Declare, don't code.** Adding an application takes YAML only. No agent or script learns its
name.

**One definition of "broken".** Sensors record into one series, `homelab:broken`
(`namespace`, `target`, `signal`), with a heartbeat `homelab:sensors_up`. Alerting, merge
verification and investigation read that series. A new kind of failure is one more rule. An
empty series without a heartbeat means "unknown", never "healthy".

**An agent's judgement is never the only thing that authorizes a change.** Merging, verifying
and reverting follow testable rules. An agent may always block or propose. It may merge only
when the change can be undone, is low in risk, and the rule-based checks pass; otherwise a
person approves. This follows OWASP's distinction between actions that can be undone and those
that cannot (LLM risk "excessive agency"), applied here to GitOps.

**Restore first, investigate second.** A rollout that breaks something is reverted before
anyone asks why. Components whose newer version may already have rewritten data are held
instead.

**Judge new rules before enforcing them.** A new gate first runs in report mode and logs what
it would have blocked.

## The contracts

| Contract | Where | Adding an application |
| --- | --- | --- |
| Component rules: night window, revert or hold, critical | `cluster-maintainer/apps.json`, checked by CI | one line |
| Readiness: can this pod serve? It does not test dependencies | the workload's manifest | a probe |
| Function check: does the application answer? | `38-function-checks/` | a `VMProbe` and one allow rule |
| Sensors | `04-grafana/config/homelab-broken.yaml` | nothing |

## How it fits together

```mermaid
flowchart LR
  P[Probes] --> B[(homelab:broken)]
  W[Workload metrics] --> B
  B --> A[Grafana alert]
  B --> M[Merge gate]
  A -. later .-> I[Investigator, read-only]
  I -. later .-> F[Fixer: draft PR]
  F -. later .-> H[Human review]
  H -. later .-> L[(Lessons, private repository)]
```

## State

| Part | State |
| --- | --- |
| Non-major updates merge, one rebase at a time | implemented |
| Cluster health before and after, revert or hold | implemented |
| Sensors, heartbeat and one generic alert | implemented |
| Component catalog | implemented |
| Function checks (HTTP) for seven applications | implemented |
| Merge gate reads `homelab:broken` | implemented in report mode (`MAINTAINER_SIGNALS=report`) |
| Enforcing that gate, with a soak time per component | after the report mode has been judged |
| Login, upload and search checks | needs test users |
| Error-log signal | needs a trial of the collector's `count` connector |
| Generic intake, evidence collector, investigator and fixer | needs a decision on what evidence may leave the cluster |
| Knowledge base | needs a private repository; this one is public |

## Consequences

- The alert reports failures for every workload, including ones nobody wrote a rule for.
- A function check can reach only the health ports listed for it. Object storage is left out,
  because its access policy is the primary boundary there.
- Sensors see crashes, unready pods and unanswered requests. A wrong answer with status 200
  is not seen until a scripted check exists.
- There is one node and mostly single instances, so a rollout is verified after it is complete,
  not on a share of the traffic first.
