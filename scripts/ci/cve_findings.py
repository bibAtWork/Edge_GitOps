"""Which CRITICAL and HIGH findings an update fixes, introduces and leaves open.

The image gate and the upgrade check compare the highest CVSS of both sides, which
stays the same for as long as one severe finding remains. This compares the findings
themselves, counted once per CVE or advisory id. It only informs: no decision reads it.
"""

RANK = {"HIGH": 1, "CRITICAL": 2}
SHOWN = 30

# What each scanned reference contained, so the report needs no second scan.
# A reference that could not be scanned has no entry, which is not the same as no finding.
SEEN = {}


def add(found, ident, severity):
    """Keep the worst severity an id was reported with."""
    severity = (severity or "").upper()
    if ident and RANK.get(severity, 0) > RANK.get(found.get(ident), 0):
        found[ident] = severity


def from_trivy(report):
    found = {}
    for result in report.get("Results") or []:
        for item in result.get("Vulnerabilities") or []:
            add(found, item.get("VulnerabilityID"), item.get("Severity"))
    return found


def union(*sets):
    """All findings of several sources; None when one of them was not read."""
    if any(found is None for found in sets):
        return None
    combined = {}
    for found in sets:
        for ident, severity in found.items():
            add(combined, ident, severity)
    return combined


def compare(old, new):
    """(fixed, introduced, still open); None when one side was not read."""
    if old is None or new is None:
        return None
    return ({ident: severity for ident, severity in old.items() if ident not in new},
            {ident: severity for ident, severity in new.items() if ident not in old},
            {ident: severity for ident, severity in new.items() if ident in old})


def count(found):
    if not found:
        return "0"
    critical = sum(severity == "CRITICAL" for severity in found.values())
    return f"{len(found)} ({critical} critical, {len(found) - critical} high)"


def listed(found):
    """The ids, critical ones first and in bold, cut off so the comment stays readable."""
    if not found:
        return "none"
    ids = sorted(found, key=lambda ident: (-RANK[found[ident]], ident))
    text = ", ".join(f"**{ident}**" if found[ident] == "CRITICAL" else ident for ident in ids[:SHOWN])
    return text + (f" and {len(ids) - SHOWN} more" if len(ids) > SHOWN else "")


def section(changes):
    """Markdown for (label, comparison) pairs; empty without any."""
    if not changes:
        return ""
    out = ["", "### Findings fixed and introduced", "",
           "CRITICAL and HIGH, once per id.", "",
           "| Update | Fixed | Introduced | Still open |", "|---|---|---|---|"]
    details = []
    for label, comparison in changes:
        if comparison is None:
            out.append(f"| {label} | not established | not established | not established |")
            continue
        fixed, introduced, still_open = comparison
        out.append(f"| {label} | {count(fixed)} | {count(introduced)} | {count(still_open)} |")
        if fixed or introduced:
            details += [f"{label}", "", f"- Fixed: {listed(fixed)}", f"- Introduced: {listed(introduced)}", ""]
    if details:
        out += ["", "<details><summary>Ids (critical in bold)</summary>", ""] + details + ["</details>"]
    return "\n".join(out) + "\n"
