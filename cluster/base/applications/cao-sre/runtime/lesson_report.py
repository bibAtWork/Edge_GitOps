#!/usr/bin/env python3
"""Tell the maintainer how the learning cycle did in each finished investigation.

The dashboard job calls this. It reads what an investigation left on the state
volume, which agents can write, so nothing read here is quoted unchecked.
"""

import json
import re
import textwrap
from datetime import datetime, timedelta, timezone

import lessons
from screener_context import redact

REPORTS_KEY = "investigations.json"
INCIDENT = re.compile(r"(screener|infra)-([0-9]{8}T[0-9]{6}Z)-[a-f0-9]{8}")
AGENT = {"screener": "screener-rca-codex", "infra": "infra-rca-codex"}
FINISHED = ("completed", "needs_review")
PER_COMMENT = 10
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def finished(home):
    """The investigations that are over, oldest first: incident ID to queue record."""
    records = {}
    for path in (home / "crew-queue").glob("*.json"):
        if not INCIDENT.fullmatch(path.stem):
            continue
        try:
            record = lessons.read_state(path, home)
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("state") in FINISHED:
            records[path.stem] = record
    return dict(sorted(records.items(), key=lambda item: INCIDENT.fullmatch(item[0]).group(2)))


def _listed(home, path):
    try:
        value = lessons.read_state(path, home)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, list) else None


def _validated(home, stem):
    try:
        path = home / "handoffs" / f"{stem}.validation.json"
        return lessons.read_state(path, home)["status"] == "validated"
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _written(incident, record, agent, found):
    """Titles of the lessons written for this investigator while it ran."""
    start = datetime.strptime(INCIDENT.fullmatch(incident).group(2), "%Y%m%dT%H%M%SZ")
    try:
        done = datetime.fromtimestamp(int(record["completed_at"]), timezone.utc) + timedelta(minutes=2)
        end = done.strftime(STAMP)
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        end = "9999"
    return [lessons.title(name) for name, items in sorted(found.items())
            if lessons.applies_to(name, agent)
            and any(start.strftime(STAMP) <= stamp <= end for stamp, _ in items)]


def _quoted(value, limit):
    """One line of an agent's text, unable to leave the code block that holds it."""
    text = " ".join(redact(value).replace("`", "'").split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def finding(home, incident):
    """What the root-cause step concluded. Shown as a code block: nothing in it renders."""
    try:
        handoff = lessons.read_state(home / "handoffs" / f"{incident}-rca.json", home)
        lines = [f"Summary: {_quoted(handoff['summary'], 600)}"]
        for hypothesis in handoff["hypotheses"][:1]:
            lines.append(f"Likely cause: {_quoted(hypothesis['cause'], 400)}")
        lines += [f"Check: {_quoted(step, 300)}" for step in handoff["recommended_checks"][:3]]
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    wrapped = "\n".join(textwrap.fill(line, 96, subsequent_indent="  ") for line in lines)
    return f"\nWhat the investigator found (an agent's words, not verified):\n```text\n{wrapped}\n```\n"


def check(incident, record, home, found, decided):
    """One investigation's part of the comment."""
    agent = AGENT[INCIDENT.fullmatch(incident).group(1)]
    snapshots = home / "lesson-snapshots"
    received = _listed(home, snapshots / f"{incident}.rca.json")
    retrospected = _listed(home, snapshots / f"{incident}.retrospect.json") is not None
    valid = _validated(home, incident) and _validated(home, f"{incident}-rca")
    confirmed = (home / "recovery" / f"{incident}.json").is_file()
    written = _written(incident, record, agent, found)
    approved = lessons.space(agent, found, decided)["sent"]
    problems = []
    if record["state"] != "completed":
        reason = lessons.plain(str(record.get("reason") or "no reason recorded"))
        problems.append(f"It did not complete and needs review: {reason}.")
    if received is None:
        problems.append("The root-cause step was never given the lessons.")
    elif not received and approved:
        problems.append(f"No approved lesson reached the root-cause step, although {approved} are approved.")
    if not valid:
        problems.append("The triage and root-cause files did not both pass validation.")
    if not retrospected:
        problems.append("The retrospective did not run.")
    text = (f"**Investigation {incident} finished**\n"
            f"- Approved lessons given to the root-cause step: {len(received or [])}\n"
            f"- Triage and root-cause files valid: {'yes' if valid else 'no'}\n"
            f"- Cause confirmed: {'yes' if confirmed else 'no'}\n"
            f"- Retrospective started: {'yes' if retrospected else 'no'}\n"
            f"- Lessons written while it ran: {', '.join(written) if written else 'none'}\n")
    if valid:
        text += finding(home, incident)
    if not problems:
        return text + "\nThe learning cycle worked from start to finish.\n"
    return text + "\n**Check this:**\n" + "".join(f"- {problem}\n" for problem in problems)


def announce(dashboard, store, home, found):
    """Comment on the investigations finished since the last run. Returns what happened."""
    decided, state = store.read()
    issue = dashboard.read(state["issue"]) if state.get("issue") else None
    if not issue:
        return "no issue to report investigations on yet"
    records = finished(home)
    reported = store.reported()
    if reported is None:
        # The first run only notes what is already over; it was never watched.
        store.write(REPORTS_KEY, sorted(records))
        return f"noted {len(records)} earlier investigations"
    new = [incident for incident in records if incident not in reported][:PER_COMMENT]
    if not new:
        return "no newly finished investigation"
    dashboard.comment(issue["id"], "\n".join(
        check(incident, records[incident], home, found, decided) for incident in new))
    store.write(REPORTS_KEY, sorted({*new, *(incident for incident in reported if incident in records)}))
    return f"reported {len(new)} investigations"
