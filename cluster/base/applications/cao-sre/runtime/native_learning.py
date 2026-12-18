"""Small adapter from validated RCA handoffs to CAO's native outcome API."""

import json
import urllib.parse
import urllib.request

from screener_context import redact

OUTCOMES_URL = "http://127.0.0.1:9889/outcomes"
CREWS = {"screener": ("screener_crew", "screener-rca-codex"),
         "infra": ("infra_crew", "infra-rca-codex")}


def _post_once(incident_id, label, document):
    """Post one outcome per session and label; safe to call again after a replay."""
    query = urllib.parse.urlencode({"session_name": incident_id, "limit": 50})
    with urllib.request.urlopen(f"{OUTCOMES_URL}?{query}", timeout=5) as response:
        existing = json.load(response)["outcomes"]
    if any(item.get("task_label") == label for item in existing):
        return
    payload = json.dumps(dict(document, session_name=incident_id, task_label=label)).encode("utf-8")
    request = urllib.request.Request(OUTCOMES_URL, data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=5) as response:
        json.load(response)


def report_outcome(incident_id, handoff, workflow_name="screener_crew", agent_profile="screener-rca-codex"):
    """Record one native CAO outcome, including after a journal replay."""
    confirmed = handoff.get("root_cause_confirmed") is True
    note = redact(str(handoff.get("summary", ""))).replace("\n", " ")[:600]
    _post_once(incident_id, f"{incident_id}: rca",
               {"success": confirmed, "workflow_name": workflow_name,
                "agent_profile": agent_profile, "friction_notes": note})


def report_verification(incident_id, result, success, score, note):
    """Record what later deterministic observations showed about a confirmed RCA.

    The RCA outcome only says the agent claimed a cause. This second outcome,
    written days later against the same session, says whether the symptom
    actually stayed away. The note is fixed text: no incident data leaves the
    recovery counters.
    """
    workflow_name, agent_profile = CREWS[incident_id.split("-", 1)[0]]
    _post_once(incident_id, f"{incident_id}: {result}",
               {"success": bool(success), "score": int(score), "workflow_name": workflow_name,
                "agent_profile": agent_profile, "friction_notes": note})
