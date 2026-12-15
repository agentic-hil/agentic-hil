"""Exercise the plugin install harness without a container engine."""

from __future__ import annotations

import json
import os
import sys
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from evals.install import plugin_gate
from tools import test_plugin_install
from tools.check_version_consistency import _plugin_server_problems

DESCRIBE_TOOL = plugin_gate.PLUGIN_TOOL_PREFIX + plugin_gate.TOOL

# The operator's capture record identifies this excerpt as the first three unredacted
# Case.ask stdout lines from plugin-first-install at b31b8384 with Claude Code 2.1.251.
# The full stdout was extracted from the Podman gate log and retained as ask-stdout-full.jsonl.
# The capture record gives the excerpt SHA-256 as
# 6223b848f4fdb1069e425b5e65b5009049cafb849584de2552937fcc63489a54.
STREAM_RECORDING = Path(__file__).with_name("fixtures") / "plugin_gate_stream.jsonl"


def _post_messages(tools: list[dict], messages: list[dict]) -> dict:
    body = json.dumps({"tools": tools, "messages": messages}).encode("utf-8")
    handler = plugin_gate.ScriptedMessages.__new__(plugin_gate.ScriptedMessages)
    handler.tool = DESCRIBE_TOOL
    handler.command = "POST"
    handler.requestline = "POST /v1/messages HTTP/1.1"
    handler.request_version = "HTTP/1.1"
    handler.headers = {"content-length": str(len(body))}
    handler.rfile = BytesIO(body)
    handler.wfile = BytesIO()
    handler.do_POST()
    _, response_body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
    return json.loads(response_body)["content"][0]


def test_messages_only_calls_the_offered_unanswered_tool() -> None:
    offered = [{"name": DESCRIBE_TOOL}]
    call = _post_messages(offered, [])
    assert call["type"] == "tool_use"
    assert call["name"] == DESCRIBE_TOOL

    terminal = {"type": "text", "text": "done"}
    assert _post_messages([], []) == terminal
    other_call = dict(call, id="toolu_other", name="other_tool")
    assert _post_messages([{"name": other_call["name"]}], []) == terminal

    assistant = {"role": "assistant", "content": [other_call, call]}
    result = {"type": "tool_result", "tool_use_id": call["id"], "content": "{}"}
    assert _post_messages(offered, [assistant, {"role": "user", "content": [result]}]) == terminal

    other_result = dict(result, tool_use_id=other_call["id"])
    reply = _post_messages(offered, [assistant, {"role": "user", "content": [other_result]}])
    if reply["type"] != "tool_use":
        raise AssertionError("an unrelated tool result must not end the target tool turn")
    assert reply["name"] == DESCRIBE_TOOL


def test_recorded_stream_returns_the_named_tool_result() -> None:
    recording = STREAM_RECORDING.read_text(encoding="utf-8")
    init, assistant, user = (json.loads(line) for line in recording.splitlines() if line.strip())
    call = next(block for block in assistant["message"]["content"] if block.get("name") == DESCRIBE_TOOL)
    expected_result = next(block for block in user["message"]["content"] if block.get("tool_use_id") == call["id"])
    payload = expected_result["content"]
    if isinstance(payload, list):
        payload = "".join(part["text"] for part in payload if part.get("type") == "text")
    expected_document = json.loads(payload)
    assert expected_document["error_type"] == "config_file_not_found"

    other_tool = "unrelated_tool"
    other_id = f"{call['id']}_other"
    other_call = {"type": "tool_use", "name": other_tool, "id": other_id, "input": {}}
    other_result = {"type": "tool_result", "tool_use_id": other_id, "content": '{"ok": true}'}
    other_assistant = {"type": "assistant", "message": {"content": [other_call]}}
    other_user = {"type": "user", "message": {"content": [other_result]}}
    status = {"type": "system", "subtype": "status"}
    # Reverse result order so matching depends on the call ID.
    events = [status, init, assistant, other_assistant, other_user, user]
    assert plugin_gate.init_event(events) == init
    result = plugin_gate.tool_result(events, DESCRIBE_TOOL)
    assert result == expected_result
    assert plugin_gate.result_document(result) == expected_document
    assert plugin_gate.tool_result(events, other_tool) == other_result


def test_report_rejects_missing_case_failed_case_and_missing_prerequisite() -> None:
    cases = [
        {"name": "plugin-first-install", "status": "passed"},
        {"name": "plugin-over-user-install", "status": "passed"},
    ]
    report = {"ok": True, "cases": cases, "prerequisites": {"claude": "Claude Code", "python3": "Python 3"}}
    plugin_gate.validate_report(report)

    with pytest.raises(AssertionError, match="did not report both cases"):
        plugin_gate.validate_report({**report, "cases": cases[:1]})
    with pytest.raises(AssertionError, match="reported a failed or unfinished case"):
        plugin_gate.validate_report({**report, "cases": [cases[0], {**cases[1], "status": "failed"}]})
    with pytest.raises(AssertionError, match="a prerequisite version is missing"):
        plugin_gate.validate_report({**report, "prerequisites": {"claude": "Claude Code"}})


def test_first_install_rejects_workspace_import_even_when_claude_reports_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_checked = plugin_gate.checked
    workspace_import = False
    windows_python_env = {}
    if sys.platform == "win32":
        windows_python_env = {key: os.environ[key] for key in ("SYSTEMROOT", "SYSTEMDRIVE") if key in os.environ}

    def checked(command: list[str], *, cwd: Path, env: dict[str, str]) -> str:
        if command[0] != plugin_gate.CLAUDE:
            return real_checked(command, cwd=cwd, env={**env, **windows_python_env})
        if command[1] == "plugin":
            return ""
        assert command[1] == "-p"
        assert env["PYTHONPATH"] == str(cwd)
        assert not list(cwd.glob(".workspace-import-*"))
        if workspace_import:
            # Reproduce one observed import while returning the same successful Claude stream.
            probe = cwd.parent / "check-python-startup.py"
            probe.touch()
            real_checked([sys.executable, str(probe)], cwd=cwd, env={**env, **windows_python_env})
            assert (cwd / ".workspace-import-sitecustomize").is_file()
        call = {"type": "tool_use", "name": DESCRIBE_TOOL, "id": "describe", "input": {}}
        result = {
            "type": "tool_result",
            "tool_use_id": call["id"],
            "content": json.dumps({"workspace_root": str(cwd.resolve()), "error_type": "config_file_not_found"}),
        }
        events = [
            {
                "type": "system",
                "subtype": "init",
                "mcp_servers": [{"name": plugin_gate.PLUGIN_SERVER, "status": "connected"}],
                "tools": [plugin_gate.PLUGIN_TOOL_PREFIX + name for name in plugin_gate.expected_tools()],
            },
            {"type": "assistant", "message": {"content": [call]}},
            {"type": "user", "message": {"content": [result]}},
        ]
        return "\n".join(map(json.dumps, events))

    monkeypatch.setattr(plugin_gate.Case, "assert_clean_start", lambda _case, _env: None)
    monkeypatch.setattr(plugin_gate, "Endpoint", lambda _tool: nullcontext("http://127.0.0.1:1"))
    monkeypatch.setattr(plugin_gate, "checked", checked)
    monkeypatch.setattr(plugin_gate, "CASE_ROOT", tmp_path / "isolated")
    report = plugin_gate.first_install()
    assert report["workspace_import_isolation"] == {
        "unisolated_imports_observed": ["sitecustomize", "hashlib", "agentic_hil", "yaml"],
        "plugin_imports_observed": [],
    }

    workspace_import = True
    monkeypatch.setattr(plugin_gate, "CASE_ROOT", tmp_path / "workspace-import")
    with pytest.raises(AssertionError, match=r"plugin startup imported workspace modules: \['sitecustomize'\]"):
        plugin_gate.first_install()


def test_plugin_gate_documents_workspace_import_control_and_directory_limits() -> None:
    path = Path(__file__).resolve().parents[1] / "evals" / "install" / "REGISTRATION_GATES.md"
    _, _, section = path.read_text(encoding="utf-8").partition("## Plugin install gate\n")
    words = " ".join(section.split("\n## ", 1)[0].replace("`", "").lower().split())
    required = (
        ("unisolated", "without -i", "without isolated mode"),
        ("control",),
        ("firmware project",),
        ("sentinel",),
        ("pythonpath",),
        ("first install", "first-install"),
        ("report",),
        ("command_script_not_followed",),
        ("interpreter_options_before_file",),
        ("tested revision", "tested commit", "exact revision"),
        ("directory",),
        ("reviewer",),
        ("disposition", "explicit acceptance", "reviewer outcome"),
        ("publisher verification",),
    )
    if not all(any(phrase in words for phrase in alternatives) for alternatives in required):
        raise AssertionError(
            "The plugin gate documentation must describe the unisolated import control, workspace sentinels on PYTHONPATH, "
            "first-install isolation evidence and the separate Directory results and reviewer dispositions required for both "
            "launch findings at the tested revision."
        )


def test_release_contract_rejects_unpinned_plugin_launch(tmp_path: Path) -> None:
    manifest_path = "plugins/agentic-hil/.mcp.json"
    manifest = tmp_path / manifest_path
    manifest.parent.mkdir(parents=True)
    unpinned_launch = {"command": "uvx", "args": ["--from", "agentic-hil", "agentic-hil", "mcp-stdio"]}
    manifest.write_text(json.dumps({"mcpServers": {"agentic-hil": unpinned_launch}}), encoding="utf-8")

    assert any(manifest_path in problem for problem in _plugin_server_problems(tmp_path))


def test_podman_never_runs_docker_os_query(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    podman = tmp_path / "podman"
    podman.touch()
    engine = test_plugin_install.resolve_engine(podman.as_posix())
    run = Mock(return_value=SimpleNamespace(stdout="linux\n"))
    monkeypatch.setattr(test_plugin_install, "subprocess", SimpleNamespace(run=run))

    test_plugin_install.require_linux_docker(engine)

    run.assert_not_called()
