#!/usr/bin/env python3
"""A GitHub issue on which the maintainer approves or rejects what the agents learned.

Runs as its own CronJob with no agent in it. It reads the lessons from CAO's state
volume, keeps one issue in a private repository up to date and writes the decisions
to a ConfigMap that only this job may change.

A lesson is decided once two runs in a row find the same boxes ticked, so a
misclick can be undone before the second. A tick counts only if every change to
the issue since this job last wrote it was made by the maintainer. The job keeps a
box ticked only after it has seen that tick itself, so one that someone else added
cannot pass.

`--preview` prints the issue text and changes nothing.
"""

import argparse
import html
import json
import os
import re
import ssl
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

import github_app
import lesson_report
import lessons
import recovery

REPOSITORY = os.environ.get("LESSON_REPOSITORY", "bibAtWork/cao-lessons")
OWNER = os.environ.get("LESSON_OWNER", "bibAtWork")
TITLE = "CAO lessons dashboard"
CONFIG_MAP = ("https://kubernetes.default.svc/api/v1/namespaces/cao-sre/configmaps/"
              "cao-lesson-decisions")
SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
DECISIONS_KEY, DASHBOARD_KEY = "lesson-decisions.json", "dashboard.json"
# GitHub refuses an issue body over 65536 characters.
PENDING_LIMIT, BODY_LIMIT = 52000, 62000
AGENTS = {"infra-rca-codex": "infrastructure investigator",
          "screener-rca-codex": "screener investigator"}
TICK = re.compile(
    r"^- \[([ xX])\] [^\n<]*<!-- (approve|reject|revoke):([0-9a-f]{64}) -->[ \t]*$", re.M)
VERDICTS = {"approve": "approved", "reject": "denied"}
# The stages that put lessons in front of an investigator.
SNAPSHOT = re.compile(r"((?:screener|infra)-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8})\.(?:triage|rca)\.json")
# What became of the symptom, by the recovery record's status; no record means no confirmed cause.
RESULTS = {"durable": "cause held", "recovered": "recovered, still watched", "recurred": "came back",
           "pending": "symptom still there", None: "no confirmed cause"}


class GraphQLError(Exception):
    def __init__(self, errors):
        super().__init__("; ".join(str(error.get("message")) for error in errors))
        self.types = {error.get("type") for error in errors}


def describe(name):
    """A lesson's title and the agent it affects."""
    parts = name.split("/")
    if parts[0] == "agent":
        agent = lessons.plain(parts[1])
        who = (f"{AGENTS[parts[1]]} ({agent})" if parts[1] in AGENTS
               else f"{agent} (the crews do not use it)")
    else:
        who = "all agents" if parts[0] == "global" else "all agents (project note)"
    return lessons.title(name), who


def parse(body):
    """Every box on the issue: fingerprint to the actions ticked for it."""
    boxes = {}
    for state, action, mark in TICK.findall(body.replace("\r\n", "\n")):
        ticked = boxes.setdefault(mark, set())
        if state != " ":
            ticked.add(action)
    return boxes


def trusted(issue, state, ticks, owner):
    """Whether these ticks are the maintainer's.

    Every change since this job last wrote the issue has to be the maintainer's.
    Without any change, only ticks the job saw in its last run may be there.
    """
    written_at = state.get("writtenAt")
    if not written_at:
        return False
    newer = [edit for edit in issue["edits"] if edit["at"] > written_at]
    if newer:
        return all(edit["by"] == owner for edit in newer)
    seen = state.get("seen", {})
    return all(actions <= set(seen.get(mark, [])) for mark, actions in ticks.items())


def _restore(result, rule):
    """Give back what a rule that is taken back had replaced."""
    for mark, entry in list(result["replaced"].items()):
        if entry["by"] == rule:
            del result["replaced"][mark]
            if entry["was"] == "approved":
                result["approved"][mark] = entry["lesson"]


def _retire(result, rule, name, body, found, spoken_for):
    """Archive what a newly approved rule replaces, its own earlier versions included."""
    for lesson in [name] + lessons.replaced_by(name, body, found):
        marks = [lessons.fingerprint(lesson, text) for _, text in found[lesson]]
        for mark in dict.fromkeys(marks):
            if mark == rule or mark in spoken_for or mark in result["denied"] or mark in result["replaced"]:
                continue
            was = "approved" if mark in result["approved"] else ""
            # An undecided version matters only if it is the one still waiting.
            if not was and (lesson == name or mark != marks[-1]):
                continue
            result["approved"].pop(mark, None)
            result["replaced"][mark] = {"lesson": lesson, "by": rule, "was": was}


def apply(decided, boxes, found):
    """The decisions after the ticked boxes. Approve and reject together decide nothing."""
    versions = {lessons.fingerprint(name, body): (name, body)
                for name, items in found.items() for _, body in items}
    result = {group: dict(decided.get(group, {})) for group in lessons.GROUPS}
    spoken_for, rules = set(), []
    for mark, ticked in boxes.items():
        if "revoke" in ticked:
            for group in result.values():
                group.pop(mark, None)
            _restore(result, mark)
            continue
        chosen = ticked & set(VERDICTS)
        if len(chosen) != 1 or mark not in versions:
            continue
        spoken_for.add(mark)
        if not any(mark in result[group] for group in lessons.GROUPS):
            verdict = VERDICTS[chosen.pop()]
            result[verdict][mark] = versions[mark][0]
            if verdict == "approved":
                rules.append(mark)
    # After every box, so that a lesson ticked by hand keeps the answer given to it.
    for rule in rules:
        _retire(result, rule, *versions[rule], found, spoken_for)
    return result


def _box(action, mark, ticked, label=None):
    state = "x" if action in ticked.get(mark, ()) else " "
    return f"- [{state}] {label or action} <!-- {action}:{mark} -->\n"


def _entry(item, ticked):
    title, who = describe(item["lesson"])
    text = "<br>".join(html.escape(line) for line in lessons.redact(item["text"]).splitlines())
    mark = item["fingerprint"]
    archives = " · ".join(describe(name)[0] for name in item.get("replaces", []))
    archives = f"\n**Approving this archives:** {archives}" if archives else ""
    return (f"### {title}\n**Agent:** {who}\n**Written:** {lessons.plain(item['written'][:10])}{archives}\n\n"
            f"{_box('approve', mark, ticked)}{_box('reject', mark, ticked)}\n"
            # One line of escaped HTML: nothing an agent wrote can become a box.
            f"<details><summary>Full text</summary><blockquote>{text}</blockquote></details>\n\n")


def last_consolidation(home):
    """The day the retrospector was last asked for general rules, if it ever was."""
    try:
        ran = json.loads((home / "consolidation.json").read_text(encoding="utf-8"))["ranAt"]
        return datetime.fromtimestamp(int(ran), timezone.utc).date().isoformat()
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None


def _result(home, incident):
    try:
        status = recovery.status_of(lessons.read_state(home / "recovery" / f"{incident}.json", home))
    except (OSError, ValueError, AttributeError):
        return None
    return status if status in RESULTS else None


def usage(home):
    """Per lesson version, what became of the investigations that received it."""
    received = {}
    for path in (home / "lesson-snapshots").glob("*.json"):
        match = SNAPSHOT.fullmatch(path.name)
        if not match:
            continue
        try:
            for mark in lessons.read_state(path, home):
                received.setdefault(mark, set()).add(match.group(1))
        except (OSError, ValueError, TypeError):
            continue
    summaries = {}
    for mark, incidents in received.items():
        results = Counter(_result(home, incident) for incident in incidents)
        parts = ", ".join(f"{results[key]} {text}" for key, text in RESULTS.items() if results[key])
        plural = "" if len(incidents) == 1 else "s"
        summaries[mark] = f"sent to {len(incidents)} investigation{plural}: {parts}"
    return summaries


def _titles(names, limit=20):
    text = " · ".join(describe(name)[0] for name in names[:limit])
    return text + (f" · and {len(names) - limit} more" if len(names) > limit else "")


def space_section(found, decided):
    """How full each investigator's prompt is, and which approved lessons it misses."""
    text = "## Space in the investigators' prompts\n\n"
    for agent, label in AGENTS.items():
        use = lessons.space(agent, found, decided)
        count = f"{use['sent']} lesson{'' if use['sent'] == 1 else 's'}"
        text += f"- {label}: {use['used']:,} of {lessons.PROMPT_BUDGET:,} characters, {count} sent\n"
        if use["left_out"]:
            text += f"  - **Left out for lack of space:** {_titles(use['left_out'])}\n"
        if use["gone"]:
            text += f"  - **Approved but no longer stored:** {_titles(use['gone'])}\n"
    return text + "\n"


def render(waiting, decided, ticked=None, consolidated=None, found=None, used=None):
    """The issue body. Only the ticks still waiting for their second run are ticked."""
    ticked = ticked or {}
    order = sorted(waiting, key=lambda item: item["lesson"])
    body = ("Tick a box to decide. It counts once two runs in a row have seen it, after 15 to "
            "30 minutes, and the lesson then moves to the archive. Untick it before that to "
            "undo. Only your own ticks count, and agents get only approved lessons.\n\n")
    if consolidated:
        body += f"The agent last looked for general rules to replace narrow lessons on {consolidated}.\n\n"
    if found is not None:
        body += space_section(found, decided)
    body += f"## Waiting for you ({len(order)})\n\n"
    shown = 0
    for item in order:
        entry = _entry(item, ticked)
        if len(body) + len(entry) > PENDING_LIMIT:
            continue
        body += entry
        shown += 1
    if shown < len(order):
        body += f"{len(order) - shown} more appear once you have decided some of these.\n\n"
    replaced = decided.get("replaced", {})
    names = {**decided["approved"], **{mark: entry["lesson"] for mark, entry in replaced.items()}}
    body += f"## Archive ({sum(len(decided.get(group, {})) for group in lessons.GROUPS)} decided)\n\n"
    for key, heading in (("approved", "Approved"), ("denied", "Rejected"), ("replaced", "Replaced")):
        rows = sorted((entry["lesson"] if key == "replaced" else entry, mark)
                      for mark, entry in decided.get(key, {}).items())
        body += f"<details><summary>{heading} ({len(rows)})</summary>\n\n"
        if key == "approved" and used is not None and rows:
            body += ("Every lesson that fits goes to every investigation, so the results say how "
                     "things went while it was in use, not that it caused them.\n\n")
        for index, (name, mark) in enumerate(rows):
            title, who = describe(name)
            label = f"take back · {title} · agent: {who}"
            if key == "replaced" and replaced[mark]["by"] in names:
                label += f" · replaced by {describe(names[replaced[mark]['by']])[0]}"
            if used is not None and (mark in used or key == "approved"):
                label += f" · {used.get(mark, 'not used yet')}"
            row = _box("revoke", mark, ticked, label)
            if len(body) + len(row) > BODY_LIMIT:
                body += f"{len(rows) - index} more are not shown.\n"
                break
            body += row
        body += "\n</details>\n\n"
    return body


class Dashboard:
    """The one issue, reached through GitHub's GraphQL API."""

    FIELDS = ("id number body createdAt lastEditedAt "
              "userContentEdits(first: 100) { nodes { editedAt editor { login } } }")

    def __init__(self, graphql, repository=REPOSITORY, title=TITLE):
        self.graphql, self.title = graphql, title
        self.owner, _, self.name = repository.partition("/")

    def _repository(self, fields, declare="", **variables):
        query = (f"query($owner: String!, $name: String!{declare}) "
                 f"{{ repository(owner: $owner, name: $name) {{ {fields} }} }}")
        return self.graphql(query, {"owner": self.owner, "name": self.name, **variables})["repository"]

    def read(self, number):
        """The issue with this number, or None once it has been deleted."""
        try:
            found = self._repository(f"issue(number: $number) {{ {self.FIELDS} }}",
                                     ", $number: Int!", number=number)["issue"]
        except GraphQLError as exc:
            if "NOT_FOUND" not in exc.types:
                raise
            return None
        return {"id": found["id"], "number": found["number"], "body": found["body"],
                "changed": found["lastEditedAt"] or found["createdAt"],
                "edits": [{"at": node["editedAt"], "by": (node["editor"] or {}).get("login")}
                          for node in found["userContentEdits"]["nodes"]]}

    def find(self, app):
        """An open dashboard this app made earlier, for a cluster that lost its state."""
        nodes = self._repository("issues(first: 50, states: OPEN) "
                                 "{ nodes { number title author { login } } }")["issues"]["nodes"]
        for node in nodes:
            if node["title"] == self.title and (node["author"] or {}).get("login") in (app, f"{app}[bot]"):
                return self.read(node["number"])
        return None

    def create(self, body):
        repository = self._repository("id")["id"]
        made = self.graphql(
            "mutation($repository: ID!, $title: String!, $body: String!) { createIssue(input: "
            "{repositoryId: $repository, title: $title, body: $body}) { issue { number createdAt } } }",
            {"repository": repository, "title": self.title, "body": body})["createIssue"]["issue"]
        return made["number"], made["createdAt"]

    def update(self, issue_id, body):
        return self.graphql(
            "mutation($id: ID!, $body: String!) { updateIssue(input: {id: $id, body: $body}) "
            "{ issue { lastEditedAt } } }",
            {"id": issue_id, "body": body})["updateIssue"]["issue"]["lastEditedAt"]

    def comments(self, number):
        """The text of the latest comments on an issue."""
        found = self._repository("issue(number: $number) { comments(last: 10) { nodes { body } } }",
                                 ", $number: Int!", number=number)["issue"]
        return [node["body"] for node in found["comments"]["nodes"]]

    def comment(self, issue_id, text):
        self.graphql("mutation($id: ID!, $body: String!) { addComment(input: "
                     "{subjectId: $id, body: $body}) { clientMutationId } }",
                     {"id": issue_id, "body": text})


def run(dashboard, store, stored, owner=OWNER, app="", consolidated=None, used=None):
    """Take over the confirmed ticks, then bring the issue up to date. Returns what happened."""
    decided, state = store.read()
    issue = dashboard.read(state["issue"]) if state.get("issue") else None
    # What is known about an issue found another way is nothing.
    known = state if issue else {}
    issue = issue or dashboard.find(app)
    ticks = {mark: actions for mark, actions in parse(issue["body"]).items() if actions} if issue else {}
    refused = bool(ticks) and not trusted(issue, known, ticks, owner)
    if refused:
        ticks = {}
    seen = known.get("seen", {})
    confirmed = {mark: actions for mark, actions in ticks.items() if set(seen.get(mark, [])) == actions}
    held = {mark: actions for mark, actions in ticks.items() if mark not in confirmed}
    changed = apply(decided, confirmed, stored)
    waiting = lessons.waiting(stored, changed)
    body = render(waiting, changed, held, consolidated, stored, used)
    remember = {mark: sorted(actions) for mark, actions in held.items()}
    summary = f"{len(waiting)} lessons waiting" + (f", {len(held)} ticked once" if held else "")
    if not issue:
        number, written = dashboard.create(body)
        store.write(DASHBOARD_KEY, {"issue": number, "writtenAt": written, "seen": {}})
        return f"created issue {number} with {summary}"
    if issue["body"].replace("\r\n", "\n") == body:
        # Every tick in it was checked, so this text is as good as one just written.
        baseline = {"issue": issue["number"], "writtenAt": issue["changed"], "seen": remember}
        if state != baseline:
            store.write(DASHBOARD_KEY, baseline)
        return f"unchanged, {summary}"
    latest = dashboard.read(issue["number"])
    if not latest or latest["changed"] != issue["changed"]:
        return "the issue changed while it was being read; the next run takes it"
    if changed != decided:
        store.write(DECISIONS_KEY, changed)
    written = dashboard.update(issue["id"], body)
    store.write(DASHBOARD_KEY, {"issue": issue["number"], "writtenAt": written, "seen": remember})
    new = [mark for mark in parse(body) if mark not in parse(issue["body"])]
    if refused:
        dashboard.comment(issue["id"], "Ticks were not taken over, because the issue had been "
                          "changed by someone else since it was last written. Please tick again.")
    elif new:
        dashboard.comment(issue["id"], f"New lessons are waiting for you: {len(new)}.")
    return f"updated, {summary}" + (", ticks refused" if refused else "")

class ConfigMapStore:
    """The decisions and the issue's bookkeeping, in the one ConfigMap this job may patch."""

    def __init__(self, url=CONFIG_MAP, account=SERVICE_ACCOUNT):
        self.url, self.account = url, account

    def _call(self, method, payload=None):
        headers = {"Authorization": f"Bearer {(self.account / 'token').read_text().strip()}",
                   "Content-Type": "application/merge-patch+json"}
        data = None if payload is None else json.dumps(payload).encode()
        context = ssl.create_default_context(cafile=str(self.account / "ca.crt"))
        request = Request(self.url, data=data, headers=headers, method=method)
        with urlopen(request, context=context, timeout=10) as response:
            return json.load(response)

    def read(self):
        data = self._call("GET").get("data") or {}
        decided = json.loads(data.get(DECISIONS_KEY) or "{}")
        return ({key: dict(decided.get(key, {})) for key in lessons.GROUPS},
                json.loads(data.get(DASHBOARD_KEY) or "{}"))

    def write(self, key, value):
        self._call("PATCH", {"data": {key: json.dumps(value, indent=2, sort_keys=True)}})

    def reported(self):
        """The investigations already commented on, or None before the first report."""
        value = (self._call("GET").get("data") or {}).get(lesson_report.REPORTS_KEY)
        return None if value is None else json.loads(value)


def graphql_client(token, send=github_app.send):
    def call(query, variables):
        answer = send("/graphql", token, {"query": query, "variables": variables})
        if answer.get("errors"):
            raise GraphQLError(answer["errors"])
        return answer["data"]

    return call


def not_set_up(error):
    """The app was not yet given the repository or the right to its issues."""
    if isinstance(error, GraphQLError):
        return bool(error.types & {"FORBIDDEN", "NOT_FOUND"})
    return "HTTP 404" in str(error) or "HTTP 422" in str(error)


def main(arguments=None, store=None, connect=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--preview", action="store_true", help="print the issue text, change nothing")
    options = parser.parse_args(arguments)
    store = store or ConfigMapStore()
    stored = lessons.stored()
    if options.preview:
        decided, _ = store.read()
        print(render(lessons.waiting(stored, decided), decided,
                     consolidated=last_consolidation(lessons.HOME), found=stored,
                     used=usage(lessons.HOME)))
        return 0
    _, state = store.read()
    try:
        if connect:
            dashboard, app = connect()
        else:
            installation = github_app.installation([REPOSITORY])
            if not installation:
                print("No GitHub App is mounted")
                return 1
            dashboard, app = Dashboard(graphql_client(installation.token)), installation.slug
        print(run(dashboard, store, stored, app=app,
                  consolidated=last_consolidation(lessons.HOME), used=usage(lessons.HOME)))
        print(lesson_report.announce(dashboard, store, lessons.HOME, stored))
    except (github_app.AppError, GraphQLError) as exc:
        # Until the first issue exists, a missing grant is a step left to do, not a failure.
        if state.get("issue") or not not_set_up(exc):
            raise
        print(f"Not set up yet. Give the app Issues read and write on {REPOSITORY}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
