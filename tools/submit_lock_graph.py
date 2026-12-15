"""Submit the requirements and documentation locks to the dependency graph.

Dependabot's graph job for the repository root records requirements/*.txt, but
it runs only after a push that changes pyproject.toml. A push that changes only
the locks leaves their graph entries at the versions they pinned before, so an
alert that a lock update resolves stays open until pyproject.toml next changes
(issue #1027). A snapshot submitted through the dependency submission API takes
priority over the graph job's entry for the same manifest path, so the
dependency-graph workflow submits the locks after every push that changes them.

Each hash-pinned lock has a `name==version` line per resolved package,
optionally with extras and an environment marker, followed by its
hashes and the `# via` comment block. A package is direct when a `# via` entry
names a requirements input (`-r ...`) or the project itself
(`... (pyproject.toml)`).

Run with `--dry-run` to print the snapshot instead of submitting it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK_GLOBS = ("requirements/*.txt", "docs/requirements.txt")
CORRELATOR = "requirements-locks"
DETECTOR = {
    "name": "agentic-hil requirements locks",
    "version": "1",
    "url": "https://github.com/agentic-hil/agentic-hil/blob/master/tools/submit_lock_graph.py",
}

PIN = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==(?P<version>[^\s;\\]+)")
VIA = re.compile(r"^\s+#\s+(?:via\s+)?(?P<entry>\S.*?)\s*$")


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(text: str) -> dict[str, dict[str, str]]:
    """Return the snapshot's `resolved` mapping for one lock file."""
    resolved: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for line in text.splitlines():
        pin = PIN.match(line)
        if pin:
            name = normalize(pin["name"])
            version = pin["version"]
            current = {
                "package_url": f"pkg:pypi/{name}@{version}",
                "relationship": "indirect",
                "scope": "runtime",
            }
            # A universal lock can pin one package at two versions under
            # different markers; both belong in the graph.
            resolved[f"{name}@{version}"] = current
            continue
        if current is None or not line.startswith((" ", "\t")):
            continue
        via = VIA.match(line)
        if via and via["entry"] != "via":
            entry = via["entry"]
            if entry.startswith("-r ") or entry.endswith("(pyproject.toml)"):
                current["relationship"] = "direct"
    return resolved


def build_snapshot(root: Path, sha: str, ref: str, run_id: str, scanned: str) -> dict:
    manifests = {}
    for path in sorted(path for pattern in LOCK_GLOBS for path in root.glob(pattern) if path.is_file()):
        relative = path.relative_to(root).as_posix()
        manifests[relative] = {
            "name": relative,
            "file": {"source_location": relative},
            "resolved": parse_lock(path.read_text(encoding="utf-8")),
        }
    return {
        "version": 0,
        "sha": sha,
        "ref": ref,
        "job": {"correlator": CORRELATOR, "id": run_id},
        "detector": DETECTOR,
        "scanned": scanned,
        "manifests": manifests,
    }


def submit(snapshot: dict, repository: str, token: str, api_url: str) -> dict:
    request = urllib.request.Request(
        f"{api_url}/repos/{repository}/dependency-graph/snapshots",
        data=json.dumps(snapshot).encode("utf-8"),
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the snapshot instead of submitting it")
    args = parser.parse_args(argv)

    environment = os.environ
    snapshot = build_snapshot(
        ROOT,
        sha=environment.get("GITHUB_SHA", "0" * 40),
        ref=environment.get("GITHUB_REF", "refs/heads/master"),
        run_id=environment.get("GITHUB_RUN_ID", "local"),
        scanned=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    if not snapshot["manifests"]:
        print(f"No lock matched {', '.join(LOCK_GLOBS)}.", file=sys.stderr)
        return 1
    if args.dry_run:
        json.dump(snapshot, sys.stdout, indent=2, sort_keys=True)
        print()
        return 0

    token = environment.get("GITHUB_TOKEN")
    repository = environment.get("GITHUB_REPOSITORY")
    if not token or not repository:
        print("Set GITHUB_TOKEN and GITHUB_REPOSITORY, or pass --dry-run.", file=sys.stderr)
        return 1
    result = submit(snapshot, repository, token, environment.get("GITHUB_API_URL", "https://api.github.com"))
    packages = sum(len(manifest["resolved"]) for manifest in snapshot["manifests"].values())
    print(
        f"Submitted {packages} pins from {len(snapshot['manifests'])} locks: "
        f"snapshot {result.get('id')}, {result.get('result')}, {result.get('message', '')}".rstrip(", ")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
