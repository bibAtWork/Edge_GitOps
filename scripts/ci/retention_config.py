#!/usr/bin/env python3
"""retention.json matches retention.schema.json.

The counts decide which backups are deleted. A misspelled key must fail here,
not reach a cluster where it would be read as "keep none of those".

Only the schema keywords the retention schema uses are implemented, and any
other keyword is an error: a validator that skips what it does not understand
passes everything that keyword was meant to stop.
"""

import json
import sys
from pathlib import Path

DIRECTORY = Path(__file__).resolve().parents[2] / "cluster/base/infrastructure/37-backup-system/deferred"

ANNOTATIONS = {"$schema", "title", "description"}
KEYWORDS = {"type", "properties", "required", "additionalProperties", "minimum", "maximum"}
TYPES = {
    "object": lambda value: isinstance(value, dict),
    "string": lambda value: isinstance(value, str),
    "boolean": lambda value: isinstance(value, bool),
    # bool is an int in Python; `true` must not count as 1 backup.
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
}


def _reject_duplicates(pairs):
    keys = [key for key, _ in pairs]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise ValueError(f"duplicate key(s): {', '.join(repeated)}")
    return dict(pairs)


def _check(value, schema, path):
    unknown = sorted(set(schema) - KEYWORDS - ANNOTATIONS)
    if unknown:
        return [f"{path}: the schema uses unsupported keyword(s) {', '.join(unknown)}"]
    kind = schema.get("type")
    if kind not in TYPES:
        return [f"{path}: the schema needs a supported type, not {kind!r}"]
    if not TYPES[kind](value):
        return [f"{path}: expected {kind}, got {json.dumps(value)}"]
    found = []
    if kind == "integer":
        if "minimum" in schema and value < schema["minimum"]:
            found.append(f"{path}: {value} is below the minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            found.append(f"{path}: {value} is above the maximum {schema['maximum']}")
    if kind == "object":
        properties = schema.get("properties", {})
        found += [f"{path}: missing key {key!r}" for key in schema.get("required", []) if key not in value]
        for key, item in value.items():
            if key in properties:
                found += _check(item, properties[key], f"{path}.{key}")
            elif schema.get("additionalProperties", True) is False:
                found.append(f"{path}: unknown key {key!r}")
    return found


def problems(text, schema):
    """Everything wrong with the configuration text; empty means it is valid."""
    try:
        config = json.loads(text, object_pairs_hook=_reject_duplicates)
    except ValueError as error:
        return [f"not usable JSON: {error}"]
    return _check(config, schema, "retention")


def main():
    schema = json.loads((DIRECTORY / "retention.schema.json").read_text(encoding="utf-8"))
    found = problems((DIRECTORY / "retention.json").read_text(encoding="utf-8"), schema)
    for line in found:
        print(line, file=sys.stderr)
    if not found:
        print("retention.json matches its schema.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
