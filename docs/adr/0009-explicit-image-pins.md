# ADR-009: Every Image This Cluster Runs Is Pinned Explicitly

**Date:** 2026-09-08
**Status:** Proposed
**Related:** [ADR-008](0008-storage-mechanisms.md)

## Context

Container versions here are decided by whichever Helm chart deploys them. A chart ships an
`appVersion`, its templates render that as the image tag, and Renovate bumps the chart. Nothing
watches the images themselves.

That is the ordinary Helm model, and it holds only as long as each chart keeps up with the
application it packages. Measured on 2026-09-08, half do not: of eighteen charts checked, nine
ship an `appVersion` older than their application's latest release — two of them by a full major
version. The gap is silent. Nothing reports that a chart has stopped tracking its upstream, so
the cluster can sit on a superseded image indefinitely while every dependency signal reads green.

The pins that already existed made the second half of the case. One set an image tag with no
repository beside it, so nothing could resolve which image the version belonged to — and that tag
had been applied by hand to patch an active Critical CVE, which made the pin most in need of
tracking the one nothing could track. Another set an empty-string tag, which is not a pin at all:
it overrides the chart's own default and falls through to `.Chart.AppVersion`, so chart metadata
decided the version while the file appeared to. A mis-specified pin is worse than none, because
it reads as authoritative and is inert.

## Decision

**Every image this cluster actually runs is pinned explicitly in values — registry, repository
and tag together — at the version already running.**

Adopting a pin therefore changes no image. The pin states what is already true, and from that
point the version is decided in this repository rather than inferred from chart metadata.

This applies to all charts, not to a chosen subset. Where a chart deploys several images, all of
them are pinned.

### Limitations

These are properties of charts and registries, not exemptions granted to particular components.

**A chart that exposes no image tag value cannot be pinned.** Some charts render the image
entirely from templates with no override. There is nothing to set, and nothing to decide.

**A tag that cannot be ordered can be pinned but not updated.** Where an image's tags are not
semantic versions, a pin records what runs but no tooling can tell which of two tags is newer.
The pin is still worth having — it makes the version explicit — but it will not produce update
proposals, and that should not be mistaken for the image being current.

**A chart that already pins its images by digest is left alone.** Where a chart resolves images
by digest rather than by tag, the tag is decoration: the rendered reference carries both, and the
digest decides what runs. Setting a tag there produces `repository:newtag@olddigest` — a pin that
reads as an upgrade and delivers the previous image, which is precisely the mis-specified pin
this decision exists to eliminate. Pinning the digest instead would work, but it duplicates by
hand a guarantee the chart already provides and makes it stronger nowhere: a digest is the most
specific pin there is. The chart is doing more than this ADR asks, and taking it over would trade
a maintained guarantee for a hand-maintained one on components that tend to be the least
forgiving.

**Images belonging to a feature this cluster does not enable are out of scope.** Chart values
frequently carry images for optional subsystems that are never rendered here. Pinning them costs
maintenance, cannot be verified against a running pod, and protects nothing.

### Requirements that come with it

**A chart and the images it packages move in one change.** This is the mechanism that keeps a pin
from falling behind the chart, and it is not optional bookkeeping. In steady state a pin equals
the chart's `appVersion`; every subsequent chart bump therefore moves `appVersion` past the pin
unless the pin moves with it. Grouping the chart and its images into a single update proposal
makes them move together, so the divergence never arises in the normal path.

The same grouping covers images released together within one product. Bumping one alone produces
version skew inside a single application, which is a worse failure than being behind — and it is
a failure the chart maintainer currently prevents on our behalf. Grouping preserves that
guarantee once the versions are ours to set.

This repository already runs exactly this pattern for the Talos version, where two pins in
different files must agree: they share a group so one proposal changes both, and a separate check
fails any change where they disagree. The cost is one grouping rule per component, and the
failure mode when a rule is missing is benign — the chart and image arrive as two proposals, the
divergence check fails the second, and a human is told rather than the drift going unseen.

**Only patch updates for critical components may auto-merge after CI passes.** This covers the
platform paths declared in Renovate's `Patch-only critical platform manifests` rule: storage,
networking, DNS, access, identity, policy, upgrades, backup, monitoring, alerting, security
detection, and Immich's coupled chart and database. Critical tool updates outside those paths include Talos, Kubernetes,
Flux and Helm. The image gate reads the same path scope and compares actual version fields, so a
minor update cannot merge during a label-order race. PostgreSQL's two-part `16.15 -> 16.16`
maintenance release counts as a patch; a major database upgrade still requires review.

Talos and Kubernetes patch updates additionally wait for the path-scoped Talos image check on
the exact PR commit. Major updates require review. A new Talos or Kubernetes minor also waits
until it is 30 days old or scores lower on CVEs than the pinned release
(`scripts/ci/upgrade_readiness.py`, evaluated again daily). The image gate also
blocks unscannable images, worsening CVE posture, repository moves and downgrades. CI cannot
prove a CNI, CSI or remote-access update will work in the live datapath; recovery access outside
the cluster remains necessary.

**Every pin is verified against the running pod, not against the manifest.** Helm silently ignores
values it does not recognise, so a pin at the wrong key path leaves the chart's `appVersion` in
charge while the repository claims otherwise. This failure has occurred here repeatedly and is
invisible by inspection. A pin is not complete until the rendered image and the running image
have been compared and match.

**A pin that falls behind its chart must be detected.** An explicit tag overrides `appVersion`
permanently. While the pin is ahead of the chart it is a patch; the moment the chart's
`appVersion` passes it, the same line becomes a downgrade that nothing announces.

The PR image gate compares the proposed chart's `appVersion` with its explicit image pin.
It blocks a cross-major gap or an unorderable comparison; same-major lag can merge because
Renovate tracks the image pin separately. The deployed-cluster health check uses the same
major-version boundary: same-major lag is a warning, cross-major lag is critical. These
checks report compatibility risk, not proof that a one-patch lag is incompatible.

Detection compares the pinned tag against the `appVersion` the deployed release reports. Both
values are already present in the cluster, so the check needs no registry call, no API token and
no chart download. Tags that cannot be ordered are reported as unorderable rather than guessed
at. The check is required, not optional: without it this decision trades one silent staleness for
another.

**Only a divergence that crosses a major blocks the chart bump; a same-major lag does not.** The
first implementation of this check blocked every divergence outright, on any chart update, which
defeated the point of decoupling the two versions: a routine chart bump (a template fix, an RBAC
change) sat unmerged waiting on a human, for a gap the pin was going to close on its own. The pin
is not a one-time snapshot — it is an ordinary Renovate-tracked dependency in its own right, and a
same-major gap already produces its own update proposal on its own schedule, through the normal
minor/patch path. Blocking the chart on that gap holds back a change that is already safe in order
to enforce a coupling this decision exists to remove. A gap that crosses a major is different in
kind, not degree: it is the same case as any other major version step, already never auto-merged,
arriving by a different path — the chart moved to a new major application and the pin has not. That
one still needs a person. The result is the invariant this decision actually wants: the pin and the
appVersion stay within one major of each other automatically, and only a major step is a deliberate,
reviewed decision.

**An image that its publisher rebuilds between releases is maintained at the rebuild.** Longhorn
republishes its six CSI sidecars as dated rebuilds of the same upstream release
(`v4.13.1-20261210`) to pick up base-image fixes, and the chart ships whichever rebuild was current
at its release. Docker ordering cannot compare two tags with different suffixes, so Renovate never
proposed a rebuild, and a chart bump that did carry a new one could not be matched by the pin it
produced: the cohort check failed that update for fifteen days. The sidecars now have a versioning
that reads the rebuild date as a build number. They may run ahead of the chart's default by a newer
rebuild or a patch release, never behind it and never on another minor or major; the four
`longhorn-*` images, which are one release with the chart, still equal its defaults. The
rebuild is classified as a patch step by the image gate, so it keeps the review the critical
platform scope requires and no more.

## Consequences

**The chart/image pairing becomes this repository's responsibility.** Chart maintainers test that
their chart works with the application version they ship. Once versions are pinned here, that
testing no longer covers what runs. Grouping co-released images limits the exposure; it does not
remove it.

**Update volume increases, and that is the point.** A chart that stops keeping up with its
application now surfaces as an image update proposal instead of as silence. Most will be patch
and minor steps.

**Being pinned is not the same as being current.** Two of the components with the largest CVE
exposure lag by a major version, and no automatic image rule should cross a major unattended.
Those remain deliberate upgrades. This decision makes the gap visible and reviewable; it does not
close it.

**Pins age.** A pinned version that nobody advances is a freeze wearing the appearance of a
decision. The detection requirements above are what keep this honest, and they are load-bearing
rather than supplementary.

## Alternatives Considered

**Keep chart-only updating.** Rejected as incomplete: half the charts measured lag their
application and nothing reports it.

**Pin only where a chart deploys a single image.** Rejected. It leaves exactly the largest and
most consequential components unpinned, on the grounds that they are complicated — which inverts
the priority. The complication is real, and grouping is the answer to it rather than exclusion.

**Cap image updates at the current major as the primary mechanism.** Rejected as a substitute,
retained as policy for the pins this creates. Capping closes small gaps and misses large ones,
and the components carrying real exposure lag by majors.

**Alert on image age instead of pinning.** Rejected as a replacement, kept as a complement.
Age measured against our own pin misfires wherever an override already exists. Upstream project
liveness is the signal worth alerting on, and is tracked separately.
