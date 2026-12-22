"""What the PostgreSQL image pins must look like, without naming a release.

Renovate moves the patch release and the digest in every manifest at once. A test that spells
out the release fails on every such update although nothing is wrong, and each of those
updates then waits for someone to edit the test. What must stay true is the major, one of the
list renovate.json allows, and for a database the shape of the pin: the minimal build on a
known Debian release, fixed by digest.

The list lives in renovate.json only, so that what Renovate may propose and what may be
deployed cannot drift apart.
"""
import json
from pathlib import Path
import re

STOCK = "ghcr.io/cloudnative-pg/postgresql"
# Immich needs VectorChord: its own image per major until it moves to the stock image with
# extension images.
VECTORCHORD_IMAGE = "ghcr.io/tensorchord/cloudnative-vectorchord"
CLIENT = "docker.io/library/postgres"
REPOSITORIES = (STOCK, VECTORCHORD_IMAGE, CLIENT)
# Every place a manifest or a script names one of them, with its tag.
REFERENCE = re.compile("(" + "|".join(map(re.escape, REPOSITORIES)) + r"):([A-Za-z0-9._-]+)")


def allowed(config):
    """The expression of the one renovate.json rule that lists the majors."""
    rules = [r for r in config["packageRules"]
             if "allowedVersions" in r and set(REPOSITORIES) & set(r.get("matchPackageNames", []))]
    if len(rules) != 1 or not set(REPOSITORIES) <= set(rules[0]["matchPackageNames"]):
        raise ValueError("renovate.json needs exactly one allowedVersions rule, naming all of "
                         + ", ".join(REPOSITORIES))
    return re.compile(rules[0]["allowedVersions"].strip("/"))


def unlisted(text, versions):
    """The PostgreSQL references in a text whose major is not on the list."""
    return [f"{repository}:{tag}" for repository, tag in REFERENCE.findall(text) if not versions.match(tag)]


ALLOWED = allowed(json.loads((Path(__file__).resolve().parents[3] / "renovate.json").read_text(encoding="utf-8")))

PINNED = re.compile("^" + re.escape(STOCK) + r":(\d+\.\d+)-minimal-(bookworm|trixie)@sha256:[0-9a-f]{64}$")
VECTORCHORD = re.compile("^" + re.escape(VECTORCHORD_IMAGE) + r":(\d+-\d+\.\d+\.\d+)(@sha256:[0-9a-f]{64})?$")


def approved(cluster, image, versions=ALLOWED):
    """Whether this cluster may run this image."""
    match = (cluster == "immich-pg" and VECTORCHORD.match(image)) or PINNED.match(image)
    return bool(match and versions.match(match.group(1)))
