"""Choose due retries using GitHub's durable workflow attempt history."""

from datetime import datetime, timedelta

from renovate_workflows import latest_runs, matching_runs, required_workflows


BACKOFF_MINUTES = (15, 30, 60, 120, 240)
RETRYABLE = {"failure", "timed_out", "startup_failure"}
VERIFIER = "trivy-automerge.yml"


def due_retries(runs, files, repo, branch, number, head, now):
    paths = {path for entry in files for path in (entry["filename"], entry.get("previous_filename")) if path}
    if not paths:
        return
    required = required_workflows(paths)
    history = [
        (name, run) for name, run in matching_runs(runs, required | {VERIFIER}, repo, branch, number, head)
        if name != VERIFIER or (
            (run.get("actor") or {}).get("login") == "renovate[bot]"
            and run.get("conclusion") not in {"skipped", "cancelled", "neutral"}
        )
    ]
    latest = latest_runs(history)
    ready = all(name in latest and latest[name]["status"] == "completed"
                and latest[name]["conclusion"] == "success" for name in required)
    for name, run in sorted(latest.items()):
        if run["status"] != "completed" or run["conclusion"] not in RETRYABLE:
            continue
        if name == VERIFIER and not ready:
            continue
        attempts = {}
        for prior_name, prior in history:
            if prior_name == name:
                attempts[prior["id"]] = max(attempts.get(prior["id"], 0), prior["run_attempt"] - 1)
        used = sum(attempts.values())
        if used >= len(BACKOFF_MINUTES):
            continue
        try:
            completed = datetime.fromisoformat(run["updated_at"])
        except (KeyError, TypeError, ValueError):
            continue
        if completed.tzinfo and now - completed >= timedelta(minutes=BACKOFF_MINUTES[used]):
            yield name, run, used + 1
