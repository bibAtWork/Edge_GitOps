#!/usr/bin/env python3
"""Run each tool in a built cao-sre image and compare it with the version the Dockerfile pins."""
import pathlib
import re
import subprocess
import sys

DOCKERFILE = pathlib.Path(__file__).resolve().parents[2] / "cluster/base/applications/cao-sre/Dockerfile"
# Build argument -> command that prints the installed version.
TOOLS = {
    "CAO_VERSION": ["python3", "-c", "import importlib.metadata as m; print(m.version('cli-agent-orchestrator'))"],
    "OPENCODE_VERSION": ["opencode", "--version"],
    "CODEX_VERSION": ["codex", "--version"],
    "SETUPTOOLS_VERSION": ["python3", "-c", "import importlib.metadata as m; print(m.version('setuptools'))"],
}


def pins(dockerfile):
    return dict(re.findall(r"^ARG (\w+_VERSION)=(\S+)$", dockerfile, re.M))


def failures(pinned, results):
    """One line per tool that is unpinned, did not run, or reports another version."""
    found = []
    for name in TOOLS:
        code, output = results.get(name, (None, ""))
        want = pinned.get(name)
        if not want:
            found.append(f"{name}: no pin in the Dockerfile")
        elif code != 0:
            found.append(f"{name}: command did not succeed (exit {code}): {output.strip()}")
        elif not re.search(rf"(?<![\d.]){re.escape(want)}(?![\d.])", output):
            found.append(f"{name}: expected {want}, got {output.strip()!r}")
    return found


def main(image):
    results = {}
    for name, command in TOOLS.items():
        run = subprocess.run(["docker", "run", "--rm", "--network", "none", "--entrypoint", command[0], image,
                              *command[1:]], capture_output=True, text=True, timeout=300)
        results[name] = (run.returncode, run.stdout + run.stderr)
    found = failures(pins(DOCKERFILE.read_text(encoding="utf-8")), results)
    print("\n".join(found) or "All pinned tools start and report their pinned version.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
