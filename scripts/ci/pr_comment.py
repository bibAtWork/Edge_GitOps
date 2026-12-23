#!/usr/bin/env python3
"""Keep one bot report per pull request: update it instead of posting it again.

A report is recognised by its first line, its heading, and by its author. A gate that
reruns on every push therefore rewrites its own comment, including one it posted before
this script existed. Standard library only: the workflow runs a copy taken from the base
branch, so nothing next to it in the repository is available.
"""

import argparse
import json
import subprocess
import sys

BOT = "github-actions[bot]"


def heading(body):
    lines = body.strip().splitlines()
    return lines[0].strip() if lines else ""


def decide(comments, body, author=BOT):
    """("create" | "update" | "keep", comment id or None) for the report `body`."""
    title = heading(body)
    if not title:
        raise ValueError("the report is empty")
    mine = [c for c in comments if c["login"] == author and heading(c["body"] or "") == title]
    if not mine:
        return "create", None
    # The newest one, where earlier runs left several behind.
    latest = max(mine, key=lambda c: c["id"])
    # GitHub returns CRLF for a comment someone saved in the web editor.
    same = latest["body"].replace("\r\n", "\n").strip() == body.replace("\r\n", "\n").strip()
    return ("keep" if same else "update"), latest["id"]


def gh(*args, payload=None):
    stdin = None if payload is None else json.dumps(payload).encode("utf-8")
    return subprocess.run(["gh", "api", *args], input=stdin, check=True,
                          stdout=subprocess.PIPE).stdout.decode("utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--body-file", required=True)
    args = parser.parse_args(argv)
    with open(args.body_file, encoding="utf-8") as handle:
        body = handle.read()

    # One JSON object per line, so that pages concatenate.
    listing = gh(f"repos/{args.repo}/issues/{args.pr}/comments?per_page=100", "--paginate",
                 "--jq", ".[] | {id, body, login: .user.login}")
    action, comment = decide([json.loads(line) for line in listing.splitlines() if line.strip()], body)
    if action == "create":
        gh(f"repos/{args.repo}/issues/{args.pr}/comments", "--input", "-", payload={"body": body})
    elif action == "update":
        gh("-X", "PATCH", f"repos/{args.repo}/issues/comments/{comment}", "--input", "-", payload={"body": body})
    print(f"report comment: {action}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
