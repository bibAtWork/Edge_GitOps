"""The retrospector proposes general rules that replace narrow lessons."""

import sys

from cao_workflow import emit_output, step

sys.path.insert(0, "/config")
import lessons
from consolidation import prompt

INPUTS = {}
reply = step("opencode_cli", "retrospector", prompt(lessons.stored(), lessons.decisions()),
             recovery="idempotent", step_id="consolidate", timeout=600)
emit_output({"reply": str(reply)[-4000:]})
