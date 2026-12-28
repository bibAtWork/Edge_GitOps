"""Publish a reviewed Fredy pin update as one draft PR in the screener repo."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote

from fredy_review import PIN, SHA, TAG, UPSTREAM, api, load, relevant_paths, review_candidate, save, stable_release

REPO = "bibAtWork/real-estate-screener"
SOURCE = Path("/fredy-review")
RECEIPTS = Path("/fredy-published")


def run(*args, cwd=None):
    result = subprocess.run(args, cwd=cwd, text=True, capture_output=True, timeout=90)
    if result.returncode:
        raise RuntimeError(f"Command failed: {args[0]} {args[1]}")
    return result.stdout.strip()


def patch_pin(repo, old, sha):
    version = repo / "src/version.js"
    text = version.read_text(encoding="utf-8")
    if PIN.findall(text) != [old]:
        raise ValueError("Unexpected screener pin")
    version.write_text(PIN.sub(f"export const FREDY_COMMIT = '{sha}';", text), encoding="utf-8")
    notice = repo / "NOTICE.md"
    text = notice.read_text(encoding="utf-8")
    if f"`{old}`" in text:
        notice.write_text(text.replace(f"`{old}`", f"`{sha}`", 1), encoding="utf-8")


def proposal_body(tag, paths, branch):
    checks = f"https://github.com/{REPO}/actions/workflows/build.yml?query={quote(f'branch:{branch}', safe='')}"
    return (f"Daily CAO review identified relevant upstream changes in Fredy {tag}.\n\n"
            f"[Upstream release](https://github.com/{UPSTREAM}/releases/tag/{tag})\n\n"
            + "\n".join(f"- `{path}`" for path in paths)
            + f"\n\nReview the adapter diff and the Fredy browser comparison in [CI]({checks}). "
            "The comparison records per-search Kleinanzeigen listing counts, success on paired detail URLs, "
            "and peak container memory. Review repeated regressions before merging. "
            "If the comparison is inconclusive, repeat it from a network that can reach the portal before deployment.\n")


def publish(candidate, paths):
    tag, sha = candidate["tag"], candidate["sha"]
    if stable_release() != (tag, sha) or not set(paths) <= set(relevant_paths(candidate["base"], sha)):
        raise ValueError("Fredy release evidence no longer matches GitHub")
    branch = f"cao-sre/fredy-{sha[:12]}"
    opens = run("gh", "pr", "list", "--repo", REPO, "--head", branch, "--state", "all", "--json", "url", "--jq", ".[0].url // empty")
    if opens:
        return {"status": "existing_pr", "url": opens}

    title = f"fix(deps): update Fredy to {tag}"
    body = proposal_body(tag, paths, branch)
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        repo = directory / "repo"
        run("git", "clone", "--depth", "1", "--branch", "main", "--no-tags", f"https://github.com/{REPO}.git", str(repo))
        found = PIN.findall((repo / "src/version.js").read_text(encoding="utf-8"))
        if len(found) != 1:
            raise ValueError("Could not establish the screener Fredy pin")
        old = found[0]
        if old == sha or api(f"compare/{old}...{sha}")["status"] != "ahead":
            return {"status": "not_an_upgrade"}
        if run("git", "ls-remote", "--heads", "origin", branch, cwd=repo):
            run("git", "fetch", "--depth", "2", "origin", branch, cwd=repo)
            changed = set(run("git", "diff-tree", "--no-commit-id", "--name-only", "-r", "FETCH_HEAD", cwd=repo).splitlines())
            version = run("git", "show", "FETCH_HEAD:src/version.js", cwd=repo)
            if PIN.findall(version) != [sha] or not changed or not changed <= {"src/version.js", "NOTICE.md"}:
                raise ValueError("Existing proposal branch differs from the verified update")
        else:
            patch_pin(repo, old, sha)
            run("git", "switch", "-c", branch, cwd=repo)
            run("git", "add", "src/version.js", "NOTICE.md", cwd=repo)
            run("git", "-c", "user.name=CAO SRE", "-c", "user.email=cao-sre@users.noreply.github.com",
                "commit", "-m", title, cwd=repo)
            run("git", "push", "origin", f"HEAD:refs/heads/{branch}", cwd=repo)
        body_file = directory / "body.md"
        body_file.write_text(body, encoding="utf-8")
        url = run("gh", "pr", "create", "--repo", REPO, "--base", "main", "--head", branch,
                  "--draft", "--title", title, "--body-file", str(body_file))
    return {"status": "draft_opened", "url": url}


def use_app_token():
    """A mounted GitHub App replaces GH_TOKEN for gh and git."""
    import github_app  # Mounted beside this script; only the publishing path needs it.

    app = github_app.installation([REPO])
    if app:
        os.environ["GH_TOKEN"] = app.token


def main():
    for path in sorted(SOURCE.glob("*.review.json")):
        sha = path.name.split(".", 1)[0]
        if not SHA.fullmatch(sha):
            continue
        receipt = RECEIPTS / f"{sha}.json"
        if receipt.is_file():
            continue
        candidate = load(SOURCE / f"{sha}.candidate.json")
        if not candidate or candidate.get("sha") != sha or not TAG.fullmatch(str(candidate.get("tag", ""))) \
                or not SHA.fullmatch(str(candidate.get("base", ""))):
            continue
        review = review_candidate(candidate, load(path))
        if review is None:
            continue
        needed, paths = review
        if not needed:
            save(receipt, {"status": "irrelevant"})
            continue
        if stable_release() != (candidate["tag"], sha):
            save(receipt, {"status": "superseded"})
            continue
        use_app_token()
        run("gh", "auth", "setup-git", "--hostname", "github.com")
        result = publish(candidate, paths)
        save(receipt, result)
        print(f"Fredy {candidate['tag']}: {result['status']}")


if __name__ == "__main__":
    os.environ["GH_PROMPT_DISABLED"] = "1"
    main()
