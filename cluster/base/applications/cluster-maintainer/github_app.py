#!/usr/bin/env python3
"""Short-lived installation tokens for a GitHub App. Standard library and openssl only.

The app is mounted as two files, `client-id` and `private-key.pem`. Without them
nothing here does anything and the caller keeps the token it already has.

As a command, `github_app.py owner/repo ...` prints a token for those
repositories, or nothing where no app is mounted.
"""

import base64
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


DIRECTORY = "/github-app"
CLIENT_ID_FILE = "client-id"
KEY_FILE = "private-key.pem"


class AppError(Exception):
    pass


class Installation(NamedTuple):
    token: str
    slug: str


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def credentials(directory=DIRECTORY):
    """The client ID and the key's path, or None where no app is mounted.

    Half an app is an error: falling back to the old token would hide that the
    switch never happened.
    """
    client_id, key = Path(directory) / CLIENT_ID_FILE, Path(directory) / KEY_FILE
    present = client_id.is_file(), key.is_file()
    if not any(present):
        return None
    if not all(present):
        raise AppError(f"A GitHub App needs both {CLIENT_ID_FILE} and {KEY_FILE} in {directory}")
    value = client_id.read_text(encoding="utf-8").strip()
    if not value:
        raise AppError(f"{CLIENT_ID_FILE} is empty")
    return value, key


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def assertion(client_id, key, now=None):
    """The JWT with which the app proves it holds its key."""
    now = int(time.time() if now is None else now)
    # A minute in the past tolerates clock drift. GitHub refuses one that lives over ten minutes.
    parts = ({"alg": "RS256", "typ": "JWT"}, {"iat": now - 60, "exp": now + 540, "iss": client_id})
    message = b".".join(encode(json.dumps(part, separators=(",", ":")).encode()) for part in parts)
    signed = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key)], input=message,
                            capture_output=True, timeout=30, check=False)
    if signed.returncode:
        raise AppError("openssl could not sign with the app's private key")
    return (message + b"." + encode(signed.stdout)).decode("ascii")


def send(path, bearer, payload=None):
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {bearer}",
        "Content-Type": "application/json",
        "User-Agent": "homelab-github-app",
    }
    data = None if payload is None else json.dumps(payload).encode()
    request = Request(f"https://api.github.com{path}", data=data, headers=headers)
    try:
        with build_opener(NoRedirect()).open(request, timeout=12) as response:
            return json.loads(response.read())
    except HTTPError as exc:
        raise AppError(f"GitHub HTTP {exc.code} for {path}") from None
    except (URLError, TimeoutError):
        raise AppError(f"GitHub connection failed for {path}") from None


def installation(repositories, directory=DIRECTORY, call=send):
    """A token limited to `repositories` (owner/name, one owner) and the app's slug.

    None where no app is mounted. The token is valid for one hour.
    """
    found = credentials(directory)
    if not found:
        return None
    owners = {repository.partition("/")[0] for repository in repositories}
    names = [repository.partition("/")[2] for repository in repositories]
    if len(owners) != 1 or not all(names):
        raise AppError("Name the repositories as owner/name, all of one owner")
    proof = assertion(*found)
    slug = call("/app", proof)["slug"]
    number = call(f"/repos/{repositories[0]}/installation", proof)["id"]
    token = call(f"/app/installations/{number}/access_tokens", proof, {"repositories": names})["token"]
    return Installation(token, slug)


def main(arguments, directory=DIRECTORY):
    if not arguments:
        print("usage: github_app.py owner/repo ...", file=sys.stderr)
        return 2
    try:
        found = installation(arguments, directory)
    except AppError as exc:
        print(f"GitHub App: {exc}", file=sys.stderr)
        return 1
    if found:
        print(found.token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
