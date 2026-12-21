#!/usr/bin/env python3
"""Refuse a push whose tree holds a Secret with data that is not SOPS-encrypted.

This is the CI rule of sops_enforcement.py applied to the commit being pushed, so the
hook and CI cannot disagree. It reads the pushed tree, not the working copy and not a
diff: the result does not depend on an upstream, on what other branches exist or on
how far this repository has diverged from another branch.

git runs the hook with one line per ref on stdin:
    <local ref> <local sha> <remote ref> <remote sha>
"""
import io
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sops_enforcement  # noqa: E402

ZERO = "0" * 40


def pushed_revisions(lines):
    """The commits being pushed. A delete (local sha all zeros) pushes nothing to check."""
    revisions = []
    for line in lines:
        parts = line.split()
        if len(parts) == 4 and set(parts[1]) != {"0"} and parts[1] not in revisions:
            revisions.append(parts[1])
    return revisions


def unencrypted_in_revision(revision, repository=None):
    """Secrets with data but no sops block in the cluster/ tree of a commit."""
    git = ["git", *(["-C", str(repository)] if repository else [])]
    if subprocess.run([*git, "cat-file", "-e", f"{revision}:cluster"], capture_output=True).returncode:
        return []
    archive = subprocess.run([*git, "archive", "--format=tar", revision, "cluster"],
                             check=True, capture_output=True).stdout
    with tempfile.TemporaryDirectory() as directory, tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar:
            parts = Path(member.name).parts
            if member.isfile() and member.name.endswith(".yaml") and ".." not in parts:
                target = Path(directory, *parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tar.extractfile(member).read())
        return sops_enforcement.unencrypted_secrets(Path(directory) / "cluster")


def main(lines=None, repository=None):
    failed = False
    for revision in pushed_revisions(sys.stdin if lines is None else lines):
        for path in unencrypted_in_revision(revision, repository):
            print(f"ERROR: {path} holds a Secret with data and no sops block ({revision[:8]})", file=sys.stderr)
            failed = True
    if failed:
        print("Push blocked: encrypt the Secrets above with SOPS.\n  sops --encrypt --in-place <file>",
              file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
