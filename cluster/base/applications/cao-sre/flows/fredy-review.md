---
name: fredy-review
schedule: "15 5 * * *"
agent_profile: fredy-review-codex
provider: codex
script: /config/fredy_review.py
---

Review Fredy release {{tag}} using the public GitHub comparison for
`orangecoding/fredy` between `{{base}}` and `{{sha}}`. The local evidence file
is `{{candidate_path}}`. Assess whether the identified changes affect the
homelab screener's active providers, data contracts, or browser dependencies.
Save your decision to `{{review_path}}` as specified by your profile.
