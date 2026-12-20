"""What the PostgreSQL image pins must look like, without naming a release.

Renovate moves the patch release and the digest in every manifest at once. A test that spells
out the release fails on every such update although nothing is wrong, and each of those
updates then waits for someone to edit the test. What must stay true is the shape of the pin
(PostgreSQL 16, the minimal build, fixed by digest) and that the cluster and its restore
drills run the same image. A new major version is a decision for a person, so it must fail here.
"""
import re

PINNED = re.compile(r"^ghcr\.io/cloudnative-pg/postgresql:16\.\d+-minimal-bookworm@sha256:[0-9a-f]{64}$")
