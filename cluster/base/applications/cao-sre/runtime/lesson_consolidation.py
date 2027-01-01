"""The retrospector proposes general rules that replace narrow lessons.

One step per investigator, so that a step that fails costs only its own rules.
"""

import sys

from cao_workflow import emit_output, step

sys.path.insert(0, "/config")
import lessons
from consolidation import mergeable, prompt

INPUTS = {}
found, decided = lessons.stored(), lessons.decisions()
replies, failed = {}, []
for agent in mergeable(found, decided):
    try:
        reply = step("opencode_cli", "retrospector", prompt(found, decided, agent),
                     recovery="idempotent", step_id=f"consolidate-{agent}", timeout=600)
        replies[agent] = str(reply)[-2000:]
    except Exception as exc:
        print(f"no rules for {agent}: {exc}", file=sys.stderr)
        failed.append(agent)
emit_output({"replies": replies, "failed": failed})
if failed:
    # The crew controller tries a failed run again.
    raise SystemExit(1)
