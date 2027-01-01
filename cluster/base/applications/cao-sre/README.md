# CAO SRE crews for screener and infrastructure alerts

It has its own `cao-sre` namespace,
ServiceAccount, network policy, state volume and SOPS-encrypted GHCR pull
Secret. The optional OpenCode model is free and requires no model API key.

The encrypted GHCR pull Secret has a manual rotation owner. On a trusted admin
machine with the cluster's offline age identity, use `sops set --value-stdin`
to replace `stringData[".dockerconfigjson"]` in `ghcr-pull-secret.yaml`. Pass a
JSON-encoded string on stdin and keep plaintext credentials outside this
repository. Rotate both the old and CAO copies when the shared upstream
credential changes.

## Runtime

The CAO, OpenCode and Codex CLI versions are pinned in
[Dockerfile](Dockerfile) and updated by Renovate. CAO runs
as one non-root pod with a 2 GiB Longhorn state volume. It mounts the GitOps
profile, flow, runbook and Python collector from a generated ConfigMap. The
terminal transcript retention worker checks every ten minutes and trims any
transcript above 16 MiB to its latest 2 MiB. Reports, handoffs, incident
records and native learning state are not trimmed. This bounds runaway terminal
output without changing the investigation record retained in those files.
Shared agent definitions in `profiles/` are rendered at startup with OpenCode
and Codex overlays. CAO installs `screener-triage` and `screener-rca` for
OpenCode, plus `screener-triage-codex` and `screener-rca-codex` for Codex.
The scheduled monitor starts a durable crew workflow: Codex triage followed
by Codex RCA. OpenCode RCA remains available for manual investigations; repeated
scheduled OpenCode RCA runs exhausted the 20-minute workflow deadline. Both harness variants
remain available for manual launches in the same UI. The isolated PR member
runs on a schedule for confirmed, completed RCAs using a scoped GitHub
credential.
OpenCode permits reading `/config` for the runbook and collector while denying
edits there; other external directories still require approval.
OpenCode's free model is hosted by OpenCode. The redacted incident packet and
agent prompts are sent to that service; free model availability and limits can
change. The pod copies its OpenCode permission config into the global config
path before CAO starts so terminal sessions inherit the intended rules.

The screener CAO scheduled flow runs every ten minutes. Its Python gate reads
only the `real-estate-screener` namespace and the application's internal health
endpoint. Startup installs both flow files on the state volume before adding
their schedules, so a ConfigMap rotation cannot leave a persisted schedule
pointing at a deleted timestamped mount. A local symptom must appear twice
before launch. Each active episode launches only one investigation and is
rearmed after two healthy observations. A recovered failed Job is not an active signal
when a newer Job succeeded. The gate saves a bounded incident packet under
`/home/cao/incidents`, then enqueues it on the existing state volume. The
one-minute controller starts the matching crew workflow, validates the
triage handoff before RCA, and validates the RCA handoff afterward. Reports
and handoffs are saved under `/home/cao/reports` and `/home/cao/handoffs`.
Only one scheduled crew run is active at a time. The gate and queue expose
aggregate metrics on port 9890. A warning fires if no successful gate
observation has occurred for 30 minutes plus a 10-minute hold. General
Kubernetes alerts cover pod and Deployment availability.

Grafana also sends `RealEstateScreenerUnavailable` and
`RealEstateScreenerFunctionalityFailed` to the internal, bearer-protected
`/alerts` webhook on port 9891. It sends them to Telegram in the same contact
point. The webhook accepts only the named screener and infrastructure alert
types, stores only bounded alert identity and target labels, and removes a
resolved alert. The screener gate uses only its two alert names; the separate
infrastructure gate uses only the four infrastructure names. The screener
gate confirms a functionality failure
against its fresh application observation; an unavailable scrape is also
investigated when the Deployment is healthy. A Grafana-confirmed signal starts
one crew run per active episode, while the existing two-observation gate remains
the fallback for Kubernetes and application symptoms. Correlated web and
functionality failures produce one incident. The webhook credential is one SOPS
source rendered into the monitoring and CAO namespaces; rotate that source and
reconcile both namespaces together. On a trusted admin machine with the
offline age identity, generate a new random token and use
`sops set --value-stdin cluster/base/secrets/cao-alert-webhook-source/secret.yaml '["stringData"]["token"]'`
with the JSON-encoded token on stdin. The CAO Secret and Grafana Secret are
rendered from the same encrypted source, so they cannot drift.

`PlatformCanarySyntheticFailed`, `RecoveryPointStale`,
`RecoveryOffsiteStale`, `LonghornDiskNotReady`, and `LakehouseGoldStale` also go to Telegram and
the same authenticated webhook. The independent infrastructure gate accepts
only those names, captures a bounded status packet from the affected
namespace, and enqueues an `infra_crew` run. Its infrastructure RBAC permits
read-only access to canary Jobs/Pods, backup Workflows, one ConfigMap of
normalized recovery error codes, and Longhorn Nodes. Recovery investigations
include the alert's original age and threshold, matching failed workflow steps,
and VictoriaMetrics samples from the failure window. Alerts backed by the same
confirmed dependency failure in the same 15-minute window share an incident.
The ConfigMap contains no raw archived logs. The workflow uses separate infrastructure
triage/RCA profiles and records outcomes through CAO's native learning API.
No agent can mutate production; a proposed change still needs operator review.
The infrastructure gate and screener gate share a single-run controller, so
simultaneous incidents queue instead of launching parallel investigators.

### Application alerts

value-screener's alerts go to Telegram and the webhook too: `ValueScreenerRunMissing`
and `ApplicationBroken`, which covers a failed job, a broken pod and a failed
function check. The infrastructure gate makes one incident of what starts within
the same hour. Its packet holds the state of pods, jobs, CronJobs and deployments
and, for a failed or restarted container, the code lines and error types from its
log. Message text stays in the log. To add an application, add its namespace to
`APPLICATIONS` in `alert_webhook.py`, a reader Role in `access.yaml` and an
`ApplicationBroken` rule, and leave it out of `WorkloadBroken` and
`RecentFailedJobs`.

### Fredy upstream review

CAO runs `fredy-review` daily at 05:15 UTC. The gate checks the latest stable
release of `orangecoding/fredy` against the last reviewed release. Changes to
the screener adapters or their runtime dependencies start a Codex review. The
agent writes only a relevance decision and selected public source paths. The
separate PR publisher validates the release and its ancestry, then opens one
draft PR per relevant release in `bibAtWork/real-estate-screener`. The draft
updates the pinned commit and attribution. CI checks the adapter and browser
contracts and a maintainer reviews the result. Candidate files, decisions and
publication receipts are retained on the CAO volume. The initial watermark
is Fredy 31.6.0, which was reviewed before enabling the flow.

`LakehouseGoldStale` fires when the daily real-estate Gold publication is missing
or over 26 hours old for 15 minutes. Its packet carries the publication timestamp
at alert onset and at investigation time. Use those timestamps with Dagster's
Bronze, LLM and Silver/Gold outcomes to distinguish a pipeline failure from a
metrics publishing failure. A historical replay cannot clear this freshness alert.

The gate also reads `/health/ingestion`: it investigates a confirmed low-yield
search or at least two exact plot-extraction mismatches among 20 labeled recent
ImmoScout details. These are aggregate counts, not listing contents. Grafana
sends one warning after 30 more minutes; CAO keeps its two-sample gate and
episode deduplication to avoid duplicate investigations.
The rental importer investigation keys a known Landkreis Esslingen parser
assertion by edition, PDF hash and parser revision. The packet carries the
failed assertion and page evidence so it can be reproduced without retaining
the PDF in Git or opening a new case every month.

The incident packet and handoff format use `schema_version: 1`. The RCA profile
validates the triage handoff before use. The PR member consumes an RCA
handoff in a separate runtime with a scoped GitHub credential. CAO profiles are
behavioral guidance; Kubernetes RBAC and runtime separation enforce permissions.
The collector records GET receipts for seven required Kubernetes resource
lists and both application health endpoints. The controller checks these
receipts before starting an agent, and the workflow checks them on replay.
They describe what the PoC collector returned; they are not tamperproof audit
logs and do not cover API calls an agent makes independently.

CAO's workflow journal replays completed steps after interruption. The
controller waits five minutes after a recorded connection failure or five
hours after a usage-window failure, then resumes the journaled run only if the
overall runtime limit has not elapsed. It checks
bounded terminal logs when CAO's failed-run status omits the provider's quota
message. RCA has a 600-second step timeout, repair and retrospect turns have
180 seconds; the controller still cancels a run
that remains active at 20 minutes, including its in-flight terminal. It allows
three attempts within that deadline. Unknown failures and expired runs go to
`needs_review`. If the journal is unavailable, the controller retains the
running slot and retries cancellation at the deadline rather than starting a
second writer.
Records live in `/home/cao/crew-queue`. Before a retry, the controller rejects
packets older than two hours; the gate creates a new incident if the symptom
persists. An old waiting run becomes `needs_review` instead of replaying.
The controller requires a packet no older than 15 minutes for an initial run;
the workflow permits its journal to replay later without changing the evidence.
If triage or RCA ends with a missing or invalid artifact, the workflow gives
that stage one repair turn while the evidence is at most 30 minutes old and
the 20-minute run budget permits it. The controller checks both reports and
recorded handoff validations before completing the crew run. An unrepaired
failure records the stage and reason in the queue.

CAO's native self-learning is enabled for this repeated workflow. Once the RCA
handoff validates, the workflow writes one redacted, replay-safe outcome to
CAO's SQLite outcome store and hands its session to the built-in retrospector.
The retrospector may store an evidence-based investigation lesson in the RCA
agent's memory; it can also store none.

### Lesson approval

No agent decides what it learns. A stored lesson reaches an investigation only
after the maintainer approved that exact text on the lessons dashboard, an issue
titled "CAO lessons dashboard" in the private repository `bibAtWork/cao-lessons`.
Tick `approve` or `reject`. A box counts once two runs in a row have seen it, 15
to 30 minutes later; untick it before that to undo a misclick. The lesson then
moves to the issue's archive, where `take back` returns it to the waiting list. A rewritten lesson counts as a new
one.

A general rule may end with `Replaces: <key>, <key>.`, naming lessons of the same
agent that it covers. The dashboard lists them on the rule's entry, and approving
the rule archives them and any earlier version of the rule; the line itself is not
sent to the agent. Taking the rule back returns each to where it was. A rule cannot
retire another agent's lessons, and a lesson you answer by hand in the same run
keeps that answer.

The issue also shows how much of each investigator's 8,000 characters the
approved lessons use, which are left out because newer ones fill it, and which
are approved but no longer in CAO's memory. Each approved lesson says how many
investigations received it and what became of their symptom. As every lesson that
fits goes to every investigation, that is no proof that a lesson helped.

When an investigation ends, the same job comments once on the issue: how many
approved lessons its root-cause step got, whether its files passed validation,
whether the cause was confirmed, whether the retrospective ran and what was
written meanwhile, and what of that did not work. It also quotes what the
root-cause step concluded, as a code block and only if that file passed
validation.

Such rules are looked for at most once a week. The crew controller starts the
`lesson_consolidation` workflow while no investigation is open, and only after a
lesson was approved that it has not looked at yet. The retrospector proposes; the
rule waits on the dashboard like any lesson. Each investigator with at least four
lessons is asked on its own. A run counts only once it finished;
one that a rollout cut off is tried again, three times at most.

The retrospector is told to write a lesson as a general rule without incident
IDs, dates or values, and is shown the stored lessons so it does not repeat them.
This is an instruction to a model, not a check: the approval is what decides.

The `cao-lesson-dashboard` CronJob rewrites the issue every 15 minutes. No agent
runs in it. It takes over a tick only if every change to the issue since it last
wrote it was made by the maintainer, keeps a box ticked only after it has seen
that tick itself, and writes the decisions to the ConfigMap
`cao-lesson-decisions`, which the agents' pod mounts read-only. After a cluster
rebuild the ConfigMap is empty again and every lesson waits for a new decision.

The crew workflow adds the approved lessons to the agent's prompt; CAO's own v2
injection stays off. Before a run starts, the controller moves global and project
notes, which CAO would add on its own, out of its memory into
`/home/cao/lessons-held`.

The job acts as the proposer GitHub App (`github-proposer-app`), which needs
Issues read and write and must be installed on `bibAtWork/cao-lessons`. Until
then it only reports that it is not set up. To see what waits without GitHub:

```sh
kubectl -n cao-sre exec deploy/cao-sre -- python3 /config/lessons.py
```

The separate deterministic recovery check stores only counters: a confirmed
RCA cause appears as `verified_prior_causes` in a later packet only after two
complete observations find its symptom absent. The cause and evidence are read
from the original handoff, not copied into another learning store. Both native
lessons and prior causes remain hypotheses for a new incident.

The RCA outcome only records that the agent claimed a cause. The recovery check
therefore reports later evidence to the same CAO session as separate outcomes:
`recovered` (score 60, symptom absent twice), then either `recurred` (failure,
score 0, symptom back within 14 days) or `durable` (score 100, absent for 14
days). The gates only update counters; the detached crew controller posts each
outcome once and keeps it for its next minute if CAO is unavailable, so a gate
never calls back into the CAO server that is running it. Notes are fixed text,
so no incident data leaves the counters.
Prior causes carry the same `verification` value. Use `recurred` outcomes when
reviewing native lessons before `cao memory promote`.

Infrastructure RCAs use the same check. Their symptom is the alert name with
its `application` and `dataset` labels, so a new firing episode of the same
target counts as a recurrence. Because Grafana repeats a firing notification
only every six hours, an infrastructure cause counts as recovered only after
the alert has been absent for an hour across at least two gate ticks. If the
webhook store cannot be read, the gate does not count anything as absent.
New infrastructure packets carry `verified_prior_causes` for every affected
target.
Outcomes and lessons are advisory, not authorization to remediate. Automatic
promotion of lessons into standing profile instructions remains disabled.
To add another harness, add its pinned CLI and a small profile overlay. The
handoff format does not depend on the harness. Codex uses a named CLI config
profile with no interactive approvals. The pod's `RuntimeDefault` seccomp policy
blocks Codex's nested bubblewrap sandbox, so Codex runs commands without its
own sandbox inside the constrained pod. Kubernetes RBAC, read-only mounts,
non-root UID, and network policy are the enforced boundary. The OpenCode
profiles use explicit `allowedTools`; the old undefined custom roles caused
CAO to warn about an unrestricted fallback. CAO's `allowedTools`
list is omitted from Codex profiles because those CAO tool names do not map to
Codex tools and CAO cannot enforce this list for Codex. The same pod user can
access both harnesses' credentials.

## Weekly report

The `cao-app-report` CronJob comments every Monday at 06:00 UTC on the issue
"Screener apps weekly report" in the private `bibAtWork/cao-lessons` repository:
page requests, server errors, response time, function check, jobs and restarts
per screener app against the week before, what failed or was broken, and how
often each type of error was logged, marking those not seen the week before. It
runs fixed queries and no agent, and copies no log text. Rules detect problems
and start investigations; this report is for errors that break nothing. To see it
now, or to add it once more:

```sh
kubectl -n cao-sre create job app-report-now --from=cronjob/cao-app-report
kubectl -n cao-sre logs job/app-report-now
```

## Workflow approval

CAO 2.7.0 and later run a script workflow only after its plan is approved. The
maintainer turned this off (`workflow.require_approval` is `false`, set by the
entrypoint): the crew scripts reach the pod through reviewed pull requests, and
agents run as the same user as CAO, so the step would not hold them back. Lessons
have their own approval, described above.

## Build and deployment

1. The included `.github/workflows/cao-sre-image.yml` builds the image and
   prints its immutable reference in the job summary. For a manual rebuild,
   the registry account must have package write access:

   ```sh
   docker buildx build --platform linux/amd64 -t ghcr.io/bibatwork/cao-sre:poc-1 .
   docker push ghcr.io/bibatwork/cao-sre:poc-1
   ```

   Builds on `ops/talos_linux` are tagged `v1.0.<run number>`. Renovate raises a
   newer version as a pull request and merges it once its checks pass.

2. The version and digest are pinned in `workloads.yaml` and `pr-worker.yaml`; the Deployment uses the
   independent `ghcr-pull` Secret in `cao-sre` to pull it. Reconcile through
   Flux, which decrypts the SOPS Secrets. Do not directly
   `kubectl apply -k` the encrypted source: that would install ciphertext as
   the model key. Check the RoleBinding and UI:

   ```sh
   kubectl auth can-i list jobs -n real-estate-screener --as=system:serviceaccount:cao-sre:cao-sre
   kubectl auth can-i get secrets -n real-estate-screener --as=system:serviceaccount:cao-sre:cao-sre
   kubectl -n cao-sre rollout status deployment/cao-sre
   kubectl -n cao-sre port-forward service/cao-sre 9889:9889
   ```

   Open `https://cao-sre.homelab.data-harness.org` through the cluster Gateway.
   It uses the shared Keycloak OIDC client and OPA's app-operator/platform-admin
   gate, including for the WebSocket terminal. The port forward remains useful
   for local administration at `http://localhost:9889`. CAO trusts the exact
   Gateway hostname; its WebSocket client IP filter accepts the Gateway's
   changing pod IPs, so the Gateway authentication and Cilium ingress policy
   are the external access boundary. Do not expose the Service directly.

3. In the UI, launch `screener-triage-codex` with a manual prompt, or check
   `cao schedule list` in the pod. To rehearse the historical recovered
   collector failure, prompt the agent to compare the failed Job with the most
   recent successful Job; it should identify recovery rather than claim an
   ongoing outage. Do not trigger a synthetic production failure for this test.

4. To use the Codex variants with a ChatGPT subscription, sign in once inside
   the pod with `kubectl -n cao-sre exec -it deploy/cao-sre -- codex login
   --device-auth`, then check `kubectl -n cao-sre exec deploy/cao-sre -- codex
   login status`. Device-code login must be enabled in the ChatGPT account or
   workspace. The login cache lives in `/home/cao/.codex` on the persistent
   volume and contains sensitive tokens; do not put it in GitOps or a ConfigMap.
   You can then select `screener-triage-codex` or `screener-rca-codex` in CAO.
   The pod's 3 GiB memory limit covers all concurrent sessions, so start with
   one active Codex session while observing memory use.

5. Inspect automatic crew state with `cao schedule list`, `cao workflow runs`,
   and the JSON records in `/home/cao/crew-queue`. A `needs_review` record
   requires an operator to inspect the CAO journal; the controller does not
   automatically reset it.

## Isolated PR worker

`cao-sre-pr-worker` runs every 15 minutes. It has an ephemeral checkout, no
Kubernetes service-account token, and DNS/HTTPS egress. It reads only the
completed crew queue, RCA handoffs, reports, and PR markers from the CAO PVC.
It ignores incidents completed before 2026-11-29 13:00 UTC or more than 24
hours ago. A failed attempt waits one hour before retry and stops after three
attempts; an unsupported or empty patch is recorded once for review.
It opens at most one draft PR per incident after the RCA confirms a root cause,
provides evidence, and proposes a concrete code change. Screener incidents
target the private `bibAtWork/real-estate-screener` repository; infrastructure
incidents target the public `bibAtWork/Edge_GitOps` repository. A public GitOps
PR cannot be made private, so the agent must omit private incident details.

The Job selects an RCA, clones a pristine checkout, runs Codex in a separate
init container without the GitHub token or Git metadata, then validates the
resulting files and publishes the patch from the pristine checkout. The
credentialed source and publisher stages have separate home volumes; the
author cannot read their GitHub credential. The worker uses Secret
`cao-sre-pr-github` (key `token`). That
credential must read and write both repositories' Contents and Pull requests.
Keep it outside Git; the live Secret is provisioned separately. If the token
cannot access the private repository, the Job fails closed and retries the
same candidate rather than writing a public PR for it.

With a `github-proposer-app` Secret in `cao-sre` (keys `client-id` and
`private-key.pem`), the source and publisher stages act as that GitHub App
instead: each fetches a one-hour token for both repositories. The app needs
Contents and Pull requests read/write and Actions, Checks and Commit statuses
read, and must be installed on both repositories. Remove the Secret to go back
to the token. To rotate the key, generate a new one in the app's settings, put it
into `github-proposer-app-secret.yaml` with `sops`, then delete the old key there.

Only private screener PRs can merge automatically. A second deterministic pass
requires both the RCA's leading hypothesis and the author's tested fix to
have numeric confidence at least 0.95, the exact recorded PR head and
expected base, a diff of at most three
files and 120 changed lines under `src/`, `test/`, or `web/`, and successful
`tests / test` and `container` checks with no failed or pending checks. It
then marks the draft ready and merges by squash with head-SHA matching.
Public GitOps PRs and any other changes require human review. A green CI run
alone does not prove that production recovered; later observations remain the
source of recovery evidence.

## Scope and future crew

The first step is triage, not remediation. The agent can list and read selected
Kubernetes objects, check application health, and examine bounded redacted error
lines. It has no Secret, exec, patch, delete, GitHub, or deployment permission.
The incident packet includes ReplicaSet revisions and image timestamps as a
change timeline. It does not yet query Flux reconciliation history or historical
VictoriaMetrics data; those can be added to this collector if the first incident
review shows a concrete gap.

For a crew, use `incident_id` and the versioned handoff file as the boundary:

1. Triage decides whether there is an active incident and records evidence.
2. RCA rechecks the evidence, tests hypotheses, and produces a cause analysis.
3. The PR member receives a completed RCA handoff and Git checkout in a
   scheduled pod with no Kubernetes token. It may open a draft PR; the narrow
   private-repository gate decides whether a high-confidence fix can merge.

The `config` Flux inventory includes this Kustomization. Keep its image digest
pinned; a new build requires a digest update before Flux adopts it.
