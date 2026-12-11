#!/usr/bin/env python3
"""Minimal MCP stdio probe: assert the installed server exposes exactly the
expected tool surface (install-integrity check). Lease-free -- it only does
`initialize` + `tools/list`, no hardware tool calls. The server discovers its
policy from AGENTIC_HIL_CONFIG (inherited from the environment), so no
repository-controlled --config argument is given.

Usage: mcp_probe.py [FIXTURE_DIR]
"""
from __future__ import annotations

import contextlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

FIXTURE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.home() / "fixture"
HARNESS = Path(__file__).resolve().parent
# The repository keeps one tool contract, under `evals/install/`, and the
# shipped tool tables are already held against that file in both directions. A
# second copy next to this script would be the next thing to drift, so this
# reads the existing one. It used to read `HARNESS / "tools.list.expected"`,
# which has never existed: the comparison below raised FileNotFoundError every
# time rather than running.
TOOL_CONTRACT = HARNESS.parent / "install" / "tools.list.expected"
# Named rather than written into the call, so the probe can be pointed at a
# stand-in server on a machine with no board and no installation. Nothing else
# about the exchange changes when it is.
SERVER_COMMAND = ["agentic-hil", "mcp-stdio"]
RESPONSE_TIMEOUT_S = 10.0
# A configured server lists only the tools its configuration can use (#1056), so a contract name with
# one of these prefixes may be absent from its list. An unconfigured server lists every tool, exactly.
CONFIGURATION_GATED_PREFIXES = ("debug_", "can_", "power_supply_")


def dig(obj, *path):
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def main() -> int:
    # Read before the server is started: a contract this probe cannot find is a
    # fault in the probe, and it should say so without leaving a process behind.
    expected = {x.strip() for x in TOOL_CONTRACT.read_text(encoding="utf-8").split() if x.strip()}
    env = dict(os.environ)
    env["PATH"] = str(Path.home() / ".local" / "bin") + os.pathsep + env.get("PATH", "")
    # The server is configured when it is started with one: AGENTIC_HIL_CONFIG is inherited from here.
    configured = bool(env.get("AGENTIC_HIL_CONFIG"))
    proc = subprocess.Popen(
        list(SERVER_COMMAND),
        cwd=str(FIXTURE),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
        env=env,
    )
    response_lines: queue.Queue[str | None] = queue.Queue()

    def read_stdout() -> None:
        try:
            for line in proc.stdout:
                response_lines.put(line)
        finally:
            response_lines.put(None)

    stdout_thread = threading.Thread(target=read_stdout, name="mcp-probe-stdout", daemon=True)
    stdout_thread.start()

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def recv():
        deadline = time.monotonic() + RESPONSE_TIMEOUT_S
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"MCP response timed out after {RESPONSE_TIMEOUT_S:g}s")
            try:
                line = response_lines.get(timeout=remaining)
            except queue.Empty as error:
                raise TimeoutError(f"MCP response timed out after {RESPONSE_TIMEOUT_S:g}s") from error
            if line is None:
                raise RuntimeError("mcp server closed stdout")
            line = line.strip()
            if line:
                return json.loads(line)

    checks: list[dict] = []
    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "hil-probe", "version": "1"}}})
        init = recv()
        server = dig(init, "result", "serverInfo", "name")
        checks.append({"name": "initialize", "ok": server == "agentic-hil", "detail": str(dig(init, "result", "serverInfo", "version"))})
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listed = recv()
        tools = dig(listed, "result", "tools") or []
        names = {t["name"] for t in tools}
        required = {name for name in expected if not (configured and name.startswith(CONFIGURATION_GATED_PREFIXES))}
        missing, added = required - names, names - expected
        checks.append({"name": "tool surface matches snapshot", "ok": not missing and not added,
                       "detail": f"count={len(names)} missing={sorted(missing)} added={sorted(added)}"})
        # A host decides from these which calls pass without a prompt; a build
        # that ships the table bare is the failure the annotations prevent.
        bare = sorted(t["name"] for t in tools if not isinstance(t.get("annotations"), dict) or not str(t["annotations"].get("title", "")).strip())
        checks.append({"name": "every tool carries annotations", "ok": not bare, "detail": f"without annotations={bare}"})
    finally:
        with contextlib.suppress(Exception):
            proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        stdout_thread.join(timeout=1)

    for c in checks:
        print(("PASS" if c["ok"] else "FAIL") + f": {c['name']} ({c['detail']})")
    ok = all(c["ok"] for c in checks)
    (HARNESS / "mcp_probe.json").write_text(json.dumps({"overall": "PASS" if ok else "FAIL", "ok": ok, "checks": checks}, indent=2))
    print("MCP PROBE:", "ALL PASS" if ok else "FAILURES PRESENT")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
