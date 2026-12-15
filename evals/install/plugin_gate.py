"""Plugin install gate: the marketplace route, observed through the real Claude Code CLI.

Two cases, each in a fresh home with no network. The plugin is installed from a copy
of the marketplace in the image, and Claude Code is the only program that starts the
plugin's server. Claude Code runs as `claude -p` against a scripted loopback Messages
endpoint, which offers one tool, answers with a call to it and then with text. No
credential is supplied. Claude Code's stream-json output shows the server and its
tools. Files written by the import sentinels detect Python imports from the workspace.

- plugin-first-install: the plugin alone. Claude Code connects the plugin's server from
  a firmware project directory containing import sentinels. The server leaves the
  sentinels untouched, lists its tools, and answers project_config_describe for that workspace.
- plugin-over-user-install: a user-level installation exists first (pipx, then
  agent-install). Claude Code connects exactly one Agentic HIL server, the user-level
  one, and the plugin's server stands down.

Run with no arguments as the container entry point. It prints one line,
PLUGIN_GATE=<json>, and exits 0 only when both cases pass. No uv or other registry
launcher is in the image: the plugin's server is the copy bundled in its own folder,
and its dependencies are the hash-checked wheels that the plugin's server/requirements.txt
names. The `build` subcommand writes the wheelhouse from the checkout as it stands, and
those wheels; the image build runs it once.
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from pathlib import Path

REPORT_PREFIX = "PLUGIN_GATE="
PLUGIN = "agentic-hil"
SERVER = "agentic-hil"
PLUGIN_SERVER = f"plugin:{PLUGIN}:{SERVER}"
PLUGIN_TOOL_PREFIX = f"mcp__plugin_{PLUGIN}_{SERVER}__"
USER_TOOL_PREFIX = f"mcp__{SERVER}__"
TOOL = "project_config_describe"
CLAUDE = "/opt/agent-clis/node_modules/.bin/claude"
MARKETPLACE = Path("/opt/plugin-marketplace")
WHEELHOUSE = Path("/opt/plugin-wheels")
CASE_ROOT = Path("/home/eval/plugin-cases")
EXPECTED_TOOLS = Path(__file__).with_name("tools.list.expected")
PROMPT = f"Call {TOOL} once, then reply with the word done."
MODEL = "plugin-gate-scripted"
COMMAND_TIMEOUT_S = 600
BUILD_TIMEOUT_S = 1800


def require(condition: object, detail: str) -> None:
    if not condition:
        raise AssertionError(detail)


def checked(command: list[str], *, cwd: Path, env: dict[str, str]) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S, check=False)
    require(result.returncode == 0, f"{' '.join(command)} exited {result.returncode}:\n{result.stdout[-4000:]}\n{result.stderr[-4000:]}")
    return result.stdout


def version_of(command: list[str]) -> str:
    return subprocess.run(command, capture_output=True, text=True, timeout=60, check=True).stdout.strip()


def claude_version() -> str:
    """The Claude Code the image runs, which must be the version the lock pins."""
    pins = json.loads(Path("/opt/agent-clis/package.json").read_text(encoding="utf-8"))["dependencies"]
    reported = version_of([CLAUDE, "--version"])
    pinned = re.escape(pins["@anthropic-ai/claude-code"])
    require(re.search(rf"(?<![\d.]){pinned}(?![\d.])", reported) is not None, f"Claude Code reports {reported!r}, not the locked version")
    return reported


def launch_server(marketplace: Path = MARKETPLACE) -> dict:
    """The server entry the plugin's own .mcp.json launches, as the marketplace copy states it."""
    document = json.loads((marketplace / "plugins" / PLUGIN / ".mcp.json").read_text(encoding="utf-8"))
    return document["mcpServers"][SERVER]


def plugin_requirements(marketplace: Path) -> Path:
    """The hash-locked dependency list the plugin's first start installs, from the copy the image installs the plugin from."""
    return marketplace / "plugins" / PLUGIN / "server" / "requirements.txt"


def the_wheel() -> Path:
    """The Agentic HIL wheel of the checkout, as the build made it. The user-level install takes it."""
    wheels = sorted(WHEELHOUSE.glob("agentic_hil-*.whl"))
    require(len(wheels) == 1, f"expected one agentic_hil wheel in the wheelhouse, found {len(wheels)}")
    return wheels[0]


def build_wheelhouse(source: Path, marketplace: Path, wheelhouse: Path) -> None:
    """Build the checkout's Agentic HIL wheel as it stands, and the hash-locked dependency wheels the plugin's server needs."""
    wheelhouse.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plugin-build-") as scratch:
        tree = Path(scratch) / "agentic-hil"
        shutil.copytree(source, tree, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "build"))
        subprocess.run(
            [sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(wheelhouse), str(tree)],
            check=True,
            timeout=BUILD_TIMEOUT_S,
        )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--require-hashes",
            "--only-binary",
            ":all:",
            "-r",
            str(plugin_requirements(marketplace)),
            "--dest",
            str(wheelhouse),
        ],
        check=True,
        timeout=BUILD_TIMEOUT_S,
    )


def request_blocks(request: dict) -> list[dict]:
    blocks = []
    for message in request.get("messages") or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            blocks.extend(block for block in content if isinstance(block, dict))
    return blocks


def scripted_turn(request: dict, tool: str) -> dict:
    """The one content block the model returns: a call to the tool while it is offered and unanswered, else text."""
    offered = {entry.get("name") for entry in request.get("tools") or [] if isinstance(entry, dict)}
    done = {"type": "text", "text": "done"}
    if tool not in offered:
        return done

    target_call_ids: set[str] = set()
    for block in request_blocks(request):
        if block.get("type") == "tool_use" and block.get("name") == tool:
            call_id = block.get("id")
            if isinstance(call_id, str) and call_id:
                target_call_ids.add(call_id)
        elif block.get("type") == "tool_result":
            result_id = block.get("tool_use_id")
            if isinstance(result_id, str) and result_id in target_call_ids:
                return done

    return {"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex}", "name": tool, "input": {}}


def stop_reason(block: dict) -> str:
    return "tool_use" if block["type"] == "tool_use" else "end_turn"


def message_json(block: dict) -> dict:
    return {
        "id": f"msg_{uuid.uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [block],
        "stop_reason": stop_reason(block),
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


def message_events(block: dict) -> bytes:
    """The same turn as a Server-Sent Events stream, for a request that asked to stream."""
    if block["type"] == "tool_use":
        start = {**block, "input": {}}
        delta = {"type": "input_json_delta", "partial_json": "{}"}
    else:
        start = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": block["text"]}
    opening = {**message_json(block), "content": [], "stop_reason": None}
    events = [
        ("message_start", {"type": "message_start", "message": opening}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": start}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "message_delta",
            {"type": "message_delta", "delta": {"stop_reason": stop_reason(block), "stop_sequence": None}, "usage": {"output_tokens": 1}},
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode("utf-8")


class ScriptedMessages(http.server.BaseHTTPRequestHandler):
    """Answers each Messages request with one scripted turn for the tool this case checks."""

    tool = ""

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers.get("content-length", "0"))) or b"{}")
        block = scripted_turn(request, self.tool)
        if request.get("stream"):
            body = message_events(block)
            kind = "text/event-stream"
        else:
            body = json.dumps(message_json(block)).encode("utf-8")
            kind = "application/json"
        self.send_response(200)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Quiet: Claude Code's own stream is the evidence, not this log."""


class Endpoint:
    """A scripted Messages endpoint on loopback, for one case's tool, for as long as the with-block lasts."""

    def __init__(self, tool: str) -> None:
        handler = type("Handler", (ScriptedMessages,), {"tool": tool})
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self) -> str:
        self.thread.start()
        return self.url

    def __exit__(self, *_exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()


def case_environment(home: Path, endpoint: str) -> dict[str, str]:
    """The environment a case's commands run under: its own home, the wheelhouse, and the scripted endpoint. No credential."""
    return {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "USER": "eval",
        "PATH": f"{home}/.local/bin:/opt/agent-clis/node_modules/.bin:/usr/local/bin:/usr/bin:/bin",
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "PIPX_HOME": str(home / ".local/share/pipx"),
        "PIPX_BIN_DIR": str(home / ".local/bin"),
        "PIP_CONFIG_FILE": "/dev/null",
        "PIP_NO_INDEX": "1",
        "PIP_FIND_LINKS": str(WHEELHOUSE),
        "MCP_TIMEOUT": "120000",
        "MCP_CONNECTION_NONBLOCKING": "0",
        "MCP_CONNECT_TIMEOUT_MS": "120000",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "NO_COLOR": "1",
        "ANTHROPIC_BASE_URL": endpoint,
        "ANTHROPIC_API_KEY": "plugin-gate-no-credential",
    }


def event_blocks(event: dict) -> list[dict]:
    """The content blocks of a stream event's message; none when it carries no list of them."""
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, dict)]


def init_event(events: list[dict]) -> dict:
    inits = [event for event in events if event.get("type") == "system" and event.get("subtype") == "init"]
    require(len(inits) == 1, f"expected one init event from Claude Code, found {len(inits)}")
    return inits[0]


def connected_servers(init: dict) -> dict[str, str]:
    servers = init.get("mcp_servers") or []
    return {str(server.get("name")): str(server.get("status")) for server in servers if isinstance(server, dict)}


def plugin_tools(init: dict) -> list[str]:
    names = init.get("tools") or []
    return sorted(name.removeprefix(PLUGIN_TOOL_PREFIX) for name in names if isinstance(name, str) and name.startswith(PLUGIN_TOOL_PREFIX))


def expected_tools() -> list[str]:
    return sorted(line.strip() for line in EXPECTED_TOOLS.read_text(encoding="utf-8").splitlines() if line.strip())


def tool_result(events: list[dict], tool: str) -> dict:
    """The result Claude Code reports for the one call of `tool` in the run."""
    calls = {
        block.get("id")
        for event in events
        if event.get("type") == "assistant"
        for block in event_blocks(event)
        if block.get("type") == "tool_use" and block.get("name") == tool
    }
    require(len(calls) == 1, f"expected one call of {tool}, saw {len(calls)}")
    results = [
        block
        for event in events
        if event.get("type") == "user"
        for block in event_blocks(event)
        if block.get("type") == "tool_result" and block.get("tool_use_id") in calls
    ]
    require(len(results) == 1, f"expected one result for {tool}, saw {len(results)}")
    return results[0]


def result_document(block: dict) -> dict:
    """The JSON object in the tool's text, which is the server's compact result."""
    content = block.get("content")
    text = content if isinstance(content, str) else "".join(part.get("text", "") for part in content or [] if isinstance(part, dict))
    document = json.loads(text)
    require(isinstance(document, dict), f"the tool result is not a JSON object: {text[:200]!r}")
    return document


class Case:
    """One case's home and firmware project, and the Claude Code steps that run in them."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.home = CASE_ROOT / name / "home"
        self.project = self.home / "firmware project"
        self.home.mkdir(parents=True, mode=0o700)
        self.project.mkdir()

    def assert_clean_start(self, env: dict[str, str]) -> None:
        require(shutil.which(PLUGIN, path=env["PATH"]) is None, f"{PLUGIN} is already on PATH")
        for launcher in ("uv", "uvx"):
            require(shutil.which(launcher, path=env["PATH"]) is None, f"{launcher} is on PATH: the plugin must start without a registry launcher")
        require(not (self.home / ".local/bin" / PLUGIN).exists(), "a user-local launcher already exists")
        require(not (self.home / ".claude.json").exists(), "a Claude Code user configuration already exists")
        registered = subprocess.run(
            [CLAUDE, "mcp", "get", SERVER], cwd=self.project, env=env, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S, check=False
        )
        require(registered.returncode != 0, f"Claude Code already registers the {SERVER} server")

    def install_plugin(self, env: dict[str, str]) -> None:
        checked([CLAUDE, "plugin", "marketplace", "add", str(MARKETPLACE)], cwd=self.home, env=env)
        checked([CLAUDE, "plugin", "install", f"{PLUGIN}@{PLUGIN}"], cwd=self.home, env=env)

    def install_user_level(self, env: dict[str, str]) -> None:
        checked(["pipx", "install", f"--pip-args=--no-index --find-links={WHEELHOUSE}", str(the_wheel())], cwd=self.home, env=env)
        launcher = self.home / ".local/bin" / PLUGIN
        require(launcher.is_file(), "pipx did not place the launcher in the user's bin directory")
        document = json.loads(checked([str(launcher), "agent-install", "--agent", "claude-code", "--json"], cwd=self.project, env=env))
        require(document.get("ok") is True, f"agent-install did not register the server: {document}")

    def ask(self, tool: str, env: dict[str, str]) -> list[dict]:
        output = checked(
            [CLAUDE, "-p", PROMPT, "--output-format", "stream-json", "--verbose", "--allowedTools", tool],
            cwd=self.project,
            env=env,
        )
        return [json.loads(line) for line in output.splitlines() if line.strip()]

    def check_describe(self, events: list[dict], tool: str) -> dict:
        document = result_document(tool_result(events, tool))
        require(document.get("error_type") == "config_file_not_found", f"{tool} did not report an unconfigured workspace: {document}")
        require(
            document.get("workspace_root") == str(self.project.resolve()),
            f"the server bound {document.get('workspace_root')!r}, not the firmware project {str(self.project)!r}",
        )
        return {"tool": tool, "error_type": document["error_type"], "workspace_root": document["workspace_root"]}


def prepare_workspace_import_check(project: Path, env: dict[str, str]) -> dict[str, Path]:
    """Prove the fixture detects imports before starting Claude with the same PYTHONPATH."""
    modules = {
        "sitecustomize": "sitecustomize.py",  # Python startup, before launch.py
        "hashlib": "hashlib.py",  # first-stage launcher import
        "agentic_hil": "agentic_hil/__init__.py",
        "yaml": "yaml.py",  # server dependency
    }
    markers = {}
    for name, relative in modules.items():
        marker = project / f".workspace-import-{name}"
        source = project / relative
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            f"with open({str(marker)!r}, 'w', encoding='utf-8') as marker:\n"
            "    marker.write('imported\\n')\n",
            encoding="utf-8",
        )
        markers[name] = marker

    # Keep the control script outside the project so it exercises PYTHONPATH.
    control = project.parent / "check-workspace-imports.py"
    control.write_text("import hashlib\nimport agentic_hil\nimport yaml\n", encoding="utf-8")
    checked([sys.executable, str(control)], cwd=project, env=env)
    missing = [name for name, marker in markers.items() if not marker.is_file()]
    require(not missing, f"unisolated Python did not activate workspace import sentinels: {missing}")
    for marker in markers.values():
        marker.unlink()
    return markers


def first_install() -> dict:
    case = Case("plugin-first-install")
    tool = PLUGIN_TOOL_PREFIX + TOOL
    with Endpoint(tool) as endpoint:
        env = case_environment(case.home, endpoint)
        case.assert_clean_start(env)
        case.install_plugin(env)
        launch_env = {**env, "PYTHONPATH": str(case.project)}
        markers = prepare_workspace_import_check(case.project, launch_env)
        events = case.ask(tool, launch_env)
        workspace_imports = [name for name, marker in markers.items() if marker.exists()]
        require(not workspace_imports, f"plugin startup imported workspace modules: {workspace_imports}")
    init = init_event(events)
    servers = connected_servers(init)
    require(servers.get(PLUGIN_SERVER) == "connected", f"{PLUGIN_SERVER} is not connected: {servers}")
    tools = plugin_tools(init)
    require(tools == expected_tools(), f"the plugin's tools differ from tools.list.expected: {tools}")
    return {
        "name": case.name,
        "server": PLUGIN_SERVER,
        "tools": len(tools),
        "workspace_import_isolation": {
            "unisolated_imports_observed": list(markers),
            "plugin_imports_observed": workspace_imports,
        },
        **case.check_describe(events, tool),
    }


def over_user_install() -> dict:
    case = Case("plugin-over-user-install")
    tool = USER_TOOL_PREFIX + TOOL
    with Endpoint(tool) as endpoint:
        env = case_environment(case.home, endpoint)
        case.assert_clean_start(env)
        case.install_user_level(env)
        case.install_plugin(env)
        events = case.ask(tool, env)
    init = init_event(events)
    servers = connected_servers(init)
    connected = sorted(name for name, status in servers.items() if status == "connected" and SERVER in name)
    require(connected == [SERVER], f"expected the user-level server as the one connected Agentic HIL server: {servers}")
    require(not plugin_tools(init), f"the plugin's server listed tools beside the user-level server: {plugin_tools(init)}")
    return {"name": case.name, "server": SERVER, **case.check_describe(events, tool)}


CASES = (("plugin-first-install", first_install), ("plugin-over-user-install", over_user_install))


def run_cases() -> list[dict]:
    rows = []
    for name, runner in CASES:
        started = time.monotonic()
        try:
            row = runner()
            row["status"] = "passed"
        except Exception:
            row = {"name": name, "status": "failed", "detail": traceback.format_exc()}
        row["seconds"] = round(time.monotonic() - started, 2)
        rows.append(row)
    return rows


def validate_report(report: dict) -> None:
    """A green report names both cases, each passed, and the prerequisites it ran with."""
    rows = report.get("cases")
    require(isinstance(rows, list) and [row.get("name") for row in rows] == [name for name, _ in CASES], "the plugin gate did not report both cases, in order")
    require(report.get("ok") is True and all(row.get("status") == "passed" for row in rows), "the plugin gate reported a failed or unfinished case")
    prerequisites = report.get("prerequisites") or {}
    require(all(prerequisites.get(key) for key in ("claude", "python3")), "a prerequisite version is missing from the report")


def gate() -> int:
    require(os.getuid() != 0, "the plugin gate requires its non-root container user")
    prerequisites = {
        "claude": claude_version(),
        "python3": version_of(["/usr/bin/python3", "--version"]),
    }
    rows = run_cases()
    report = {
        "ok": all(row.get("status") == "passed" for row in rows),
        "prerequisites": prerequisites,
        "launch": launch_server(),
        "cases": rows,
    }
    print(REPORT_PREFIX + json.dumps(report), flush=True)
    return 0 if report["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    build = commands.add_parser("build", help="write the wheelhouse: the checkout's wheel and the plugin's locked dependency wheels")
    build.add_argument("--source", type=Path, required=True)
    build.add_argument("--marketplace", type=Path, required=True)
    build.add_argument("--wheelhouse", type=Path, required=True)
    arguments = parser.parse_args(argv)
    if arguments.command == "build":
        build_wheelhouse(arguments.source, arguments.marketplace, arguments.wheelhouse)
        return 0
    return gate()


if __name__ == "__main__":
    raise SystemExit(main())
