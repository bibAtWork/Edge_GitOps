"""What the PostgreSQL image pins must look like, without naming a release.

Renovate moves the patch release and the digest in every manifest at once. A test that spells
out the release fails on every such update although nothing is wrong, and each of those
updates then waits for someone to edit the test. What must stay true is the shape of the pin:
an approved major on an approved Debian release, the minimal build, fixed by digest. A new
major is a decision for a person (docs/runbooks/database-major-upgrade.md), so it must fail here.
"""
import re

# 16 is what runs; 18 is what the runbook upgrades to, first on the same Debian release and then
# on the newer one. Drop 16 once no cluster is left on it.
PINNED = re.compile(r"^ghcr\.io/cloudnative-pg/postgresql:"
                    r"(16\.\d+-minimal-bookworm|18\.\d+-minimal-(bookworm|trixie))"
                    r"@sha256:[0-9a-f]{64}$")
# Immich needs VectorChord: its own image per major until it moves to the stock image with
# extension images.
VECTORCHORD = re.compile(r"^ghcr\.io/tensorchord/cloudnative-vectorchord:(17|18)-\d+\.\d+\.\d+"
                         r"(@sha256:[0-9a-f]{64})?$")


def approved(cluster, image):
    """Whether this cluster may run this image."""
    if cluster == "immich-pg" and VECTORCHORD.match(image):
        return True
    return bool(PINNED.match(image))
