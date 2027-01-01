#!/usr/bin/env python3
"""A GitHub issue on which the maintainer approves or rejects what the agents learned.

Runs as its own CronJob with no agent in it. It reads the lessons from CAO's state
volume, keeps one issue in a private repository up to date and writes the decisions
to a ConfigMap that only this job may change.

A tick counts only if every change to the issue since this job last wrote it was
made by the maintainer. The job never writes a ticked box, so a tick that someone
else added cannot pass.

`--preview` prints the issue text and changes nothing.
"""

import argparse
import html
import json
import os
import re
import ssl
from pathlib import Path
from urllib.request import Request, urlopen

import github_app
import lessons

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


class GraphQLError(Exception):
    def __init__(self, errors):
        super().__init__("; ".join(str(error.get("message")) for error in errors))
        self.types = {error.get("type") for error in errors}


def plain(value):
    """A name an agent chose, made safe to put in the issue's markdown."""
    return " ".join(re.sub(r"[^A-Za-z0-9._/-]", " ", value).split())


def describe(name):
    """A lesson's title and who gets it."""
    parts = name.split("/")
    if parts[0] == "agent":
        who = AGENTS.get(parts[1], f"{parts[1]}, which the crews do not use")
    else:
        who = "note for every agent" if parts[0] == "global" else "project note"
    return plain(parts[-1].replace("-", " ")), plain(who)


def parse(body):
    """Every box on the issue: fingerprint to the actions ticked for it."""
    boxes = {}
    for state, action, mark in TICK.findall(body.replace("\r\n", "\n")):
        ticked = boxes.setdefault(mark, set())
        if state != " ":
            ticked.add(action)
    return boxes


def trusted(issue, written_at, owner):
    """Whether every change since this job last wrote the issue is the maintainer's."""
    if not issue or not written_at:
        return False
    newer = [edit for edit in issue["edits"] if edit["at"] > written_at]
    return bool(newer) and all(edit["by"] == owner for edit in newer)


def apply(decided, boxes, names):
    """The decisions after the ticked boxes. Approve and reject together decide nothing."""
    result = {key: dict(decided[key]) for key in ("approved", "denied")}
    for mark, ticked in boxes.items():
        if "revoke" in ticked:
            for group in result.values():
                group.pop(mark, None)
            continue
        chosen = ticked & set(VERDICTS)
        if len(chosen) != 1 or mark not in names:
            continue
        if mark not in result["approved"] and mark not in result["denied"]:
            result[VERDICTS[chosen.pop()]][mark] = names[mark]
    return result


def _entry(item):
    title, who = describe(item["lesson"])
    text = "<br>".join(html.escape(line) for line in lessons.redact(item["text"]).splitlines())
    mark = item["fingerprint"]
    return (f"### {title}\n{who} · {plain(item['written'][:10])}\n\n"
            f"- [ ] approve <!-- approve:{mark} -->\n"
            f"- [ ] reject <!-- reject:{mark} -->\n\n"
            # One line of escaped HTML: nothing an agent wrote can become a box.
            f"<details><summary>Full text</summary><blockquote>{text}</blockquote></details>\n\n")


def render(waiting, decided):
    """The issue body. It never contains a ticked box."""
    order = sorted(waiting, key=lambda item: item["lesson"])
    body = ("Tick a box to decide. The list updates within 15 minutes, and only your own "
            "ticks count. Agents get only approved lessons.\n\n"
            f"## Waiting for you ({len(order)})\n\n")
    shown = 0
    for item in order:
        entry = _entry(item)
        if len(body) + len(entry) > PENDING_LIMIT:
            continue
        body += entry
        shown += 1
    if shown < len(order):
        body += f"{len(order) - shown} more appear once you have decided some of these.\n\n"
    for key, heading in (("approved", "Approved"), ("denied", "Rejected")):
        rows = sorted((name, mark) for mark, name in decided[key].items())
        body += f"## {heading} ({len(rows)})\n\n"
        for index, (name, mark) in enumerate(rows):
            title, who = describe(name)
            row = f"- [ ] take back · {title} ({who}) <!-- revoke:{mark} -->\n"
            if len(body) + len(row) > BODY_LIMIT:
                body += f"{len(rows) - index} more are not shown.\n"
                break
            body += row
        body += "\n"
    return body


class Dashboard:
    """The one issue, reached through GitHub's GraphQL API."""

    FIELDS = ("id number body createdAt lastEditedAt "
              "userContentEdits(first: 100) { nodes { editedAt editor { login } } }")

    def __init__(self, graphql, repository=REPOSITORY):
        self.graphql = graphql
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
            if node["title"] == TITLE and (node["author"] or {}).get("login") in (app, f"{app}[bot]"):
                return self.read(node["number"])
        return None

    def create(self, body):
        repository = self._repository("id")["id"]
        made = self.graphql(
            "mutation($repository: ID!, $title: String!, $body: String!) { createIssue(input: "
            "{repositoryId: $repository, title: $title, body: $body}) { issue { number createdAt } } }",
            {"repository": repository, "title": TITLE, "body": body})["createIssue"]["issue"]
        return made["number"], made["createdAt"]

    def update(self, issue_id, body):
        return self.graphql(
            "mutation($id: ID!, $body: String!) { updateIssue(input: {id: $id, body: $body}) "
            "{ issue { lastEditedAt } } }",
            {"id": issue_id, "body": body})["updateIssue"]["issue"]["lastEditedAt"]

    def comment(self, issue_id, text):
        self.graphql("mutation($id: ID!, $body: String!) { addComment(input: "
                     "{subjectId: $id, body: $body}) { clientMutationId } }",
                     {"id": issue_id, "body": text})


def run(dashboard, store, stored, owner=OWNER, app=""):
    """Take over the ticks, then bring the issue up to date. Returns what happened."""
    decided, state = store.read()
    issue = dashboard.read(state["issue"]) if state.get("issue") else None
    written_at = state.get("writtenAt") if issue else None
    issue = issue or dashboard.find(app)
    boxes = parse(issue["body"]) if issue else {}
    refused = False
    if any(boxes.values()):
        if trusted(issue, written_at, owner):
            names = {lessons.fingerprint(name, body): name
                     for name, items in stored.items() for _, body in items}
            changed = apply(decided, boxes, names)
            if changed != decided:
                decided = changed
                store.write(DECISIONS_KEY, decided)
        else:
            refused = True
    waiting = lessons.waiting(stored, decided)
    body = render(waiting, decided)
    if not issue:
        number, written = dashboard.create(body)
        store.write(DASHBOARD_KEY, {"issue": number, "writtenAt": written})
        return f"created issue {number} with {len(waiting)} lessons waiting"
    if issue["body"].replace("\r\n", "\n") == body:
        # No box is ticked, so this text is as good as one this job has just written.
        baseline = {"issue": issue["number"], "writtenAt": issue["changed"]}
        if state != baseline:
            store.write(DASHBOARD_KEY, baseline)
        return f"unchanged, {len(waiting)} lessons waiting"
    latest = dashboard.read(issue["number"])
    if not latest or latest["changed"] != issue["changed"]:
        return "the issue changed while it was being read; the next run takes it"
    written = dashboard.update(issue["id"], body)
    store.write(DASHBOARD_KEY, {"issue": issue["number"], "writtenAt": written})
    new = [mark for mark in parse(body) if mark not in parse(issue["body"])]
    if refused:
        dashboard.comment(issue["id"], "Ticks were not taken over, because the issue had been "
                          "changed by someone else since it was last written. Please tick again.")
    elif new:
        dashboard.comment(issue["id"], f"New lessons are waiting for you: {len(new)}.")
    return f"updated, {len(waiting)} lessons waiting" + (", ticks refused" if refused else "")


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
        return ({key: dict(decided.get(key, {})) for key in ("approved", "denied")},
                json.loads(data.get(DASHBOARD_KEY) or "{}"))

    def write(self, key, value):
        self._call("PATCH", {"data": {key: json.dumps(value, indent=2, sort_keys=True)}})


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
        print(render(lessons.waiting(stored, decided), decided))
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
        print(run(dashboard, store, stored, app=app))
    except (github_app.AppError, GraphQLError) as exc:
        # Until the first issue exists, a missing grant is a step left to do, not a failure.
        if state.get("issue") or not not_set_up(exc):
            raise
        print(f"Not set up yet. Give the app Issues read and write on {REPOSITORY}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
