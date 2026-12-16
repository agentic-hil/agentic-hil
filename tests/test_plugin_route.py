"""Acceptance checks for issue #970: a user who installs the plugin without Agentic HIL yet.

The plugin ships its skill and its bundled local MCP server. These checks cover
the two skill copies, the plugin README, and the repository README.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import venv
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest
from support import (
    PUBLISH_ATOMICALLY_SOURCE,
    process_is_running,
    read_when_published,
    scaled_time_bound,
    wait_until_process_ended,
)

from agentic_hil import canbroker
from agentic_hil import process as process_module
from agentic_hil.knowledge import catalogue_entry

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

PLUGIN_ROOT = REPOSITORY_ROOT / "plugins"
PLUGIN_SKILL = REPOSITORY_ROOT / "plugins" / "agentic-hil" / "skills" / "agentic-hil" / "SKILL.md"
PLUGIN_README = REPOSITORY_ROOT / "plugins" / "agentic-hil" / "README.md"
PACKAGED_SKILL = REPOSITORY_ROOT / "src" / "agentic_hil" / "skills" / "agentic-hil" / "SKILL.md"
README = REPOSITORY_ROOT / "README.md"

REPOSITORY_BLOB = "https://github.com/agentic-hil/agentic-hil/blob/master/"
INSTALLATION_GUIDE = f"{REPOSITORY_BLOB}docs/installation.md"
REACH_HEADING = "## Reach the tools through the MCP server"
VERSION_CHECK = "agentic-hil --version"
INSTALLED_LABEL = "**Installed but not loaded:**"
UNREGISTERED_LABEL = "**Installed but not registered:**"
REGISTRATION_CHECK = "claude mcp get agentic-hil"
AGENT_INSTALL = "agentic-hil agent-install --agent claude"
NOT_INSTALLED_LABEL = "**Not installed:**"
MARKETPLACE_ADD = "/plugin marketplace add agentic-hil/agentic-hil"
MARKETPLACE_INSTALL = "/plugin install agentic-hil@agentic-hil"
PASSAGE_ENDS = ("\n## ", "\nSee [installation]")
RESTART_WORDS = ("restart", "new session")

# The installer one-liners exactly as README.md states them (lines 25 and 31).
INSTALL_LINES = (
    "curl -LsSf https://agentic-hil.github.io/install.sh | sh",
    "irm https://agentic-hil.github.io/install.ps1 | iex",
)

# A download piped into a shell or into Invoke-Expression, in any spelling. Exact
# strings would let the cmd.exe line from docs/installation.md, or the same command
# with other spacing, back into the plugin without a failing test.
FETCH_AND_EXECUTE = re.compile(
    r"\b(?:curl|wget)\b[^\n]*\|\s*(?:ba|da|z)?sh\b"
    r"|\b(?:irm|iwr|Invoke-RestMethod|Invoke-WebRequest)\b[^\n]*\|\s*(?:iex|Invoke-Expression)\b",
    re.IGNORECASE,
)
FETCH_AND_EXECUTE_SPELLINGS = (
    *INSTALL_LINES,
    'powershell -c "irm https://agentic-hil.github.io/install.ps1|iex"',
    "curl -fsSL https://agentic-hil.github.io/install.sh | bash",
    "wget -qO- https://agentic-hil.github.io/install.sh | sh",
    "Invoke-WebRequest https://agentic-hil.github.io/install.ps1 | Invoke-Expression",
)
# The name the skills gave the one-liner while they still printed it.
INSTALLER_LINE = "installer line"


def _section(text: str, heading: str = REACH_HEADING) -> str:
    """The section under `heading`, from it to the next level-two heading; empty if absent.

    The shared skill section by default. The plugin README's first-start section is the other one checked.
    """
    start = text.find(heading)
    if start == -1:
        return ""
    end = text.find("\n## ", start + 1)
    return text[start:] if end == -1 else text[start:end]


def _branch(section: str, label: str) -> str:
    """One branch of the section: from its label to the next branch label, or to the section end."""
    start = section.find(label)
    labels = (INSTALLED_LABEL, UNREGISTERED_LABEL, NOT_INSTALLED_LABEL)
    later = [at for at in (section.find(label) for label in labels) if at > start]
    return section[start : min(later, default=len(section))]


def _links_to_the_installation_guide(text: str) -> bool:
    """Whether the shared section tells the two cases apart and gives each its step.

    The section checks `agentic-hil --version` first. When the server is not installed,
    the branch links to the installation guide and then asks for a restart or a new
    session. A server that is installed but not loaded only needs a restart.
    """
    section = _section(text)
    if VERSION_CHECK not in section or INSTALLED_LABEL not in section or NOT_INSTALLED_LABEL not in section:
        return False
    if section.find(VERSION_CHECK) >= min(section.find(INSTALLED_LABEL), section.find(NOT_INSTALLED_LABEL)):
        return False
    absent = _branch(section, NOT_INSTALLED_LABEL)
    _, guide, after_guide = absent.partition(INSTALLATION_GUIDE)
    if not guide or not any(word in after_guide.lower() for word in RESTART_WORDS):
        return False
    installed = _branch(section, INSTALLED_LABEL)
    return "restart" in installed.lower() and INSTALLATION_GUIDE not in installed


def _sends_an_unregistered_server_to_agent_install(text: str) -> bool:
    """Whether the shared section checks the registration first and names agent-install for a missing one.

    `agentic-hil --version` only proves that a package is installed. The section checks
    `claude mcp get agentic-hil` before it, and the branch for an installed but
    unregistered server gives `agentic-hil agent-install --agent claude` and then a restart.
    """
    section = _section(text)
    if REGISTRATION_CHECK not in section or UNREGISTERED_LABEL not in section:
        return False
    if section.find(REGISTRATION_CHECK) > section.find(VERSION_CHECK):
        return False
    branch = _branch(section, UNREGISTERED_LABEL)
    at = branch.find(AGENT_INSTALL)
    if at == -1:
        return False
    return any(word in branch[at:].lower() for word in RESTART_WORDS)


def _readme_passage(text: str) -> str:
    """The paragraph holding the marketplace command, through to the next heading or the installation pointer."""
    at = text.find(MARKETPLACE_ADD)
    if at == -1:
        return ""
    paragraph_break = text.rfind("\n\n", 0, at)
    start = 0 if paragraph_break == -1 else paragraph_break + 2
    ends = [found for found in (text.find(marker, at) for marker in PASSAGE_ENDS) if found != -1]
    return text[start : min(ends, default=len(text))]


def _readme_passage_states_the_steps(text: str) -> bool:
    """Whether the passage gives the marketplace add, the plugin install, both installer lines, then a restart."""
    passage = _readme_passage(text)
    add_at = passage.find(MARKETPLACE_ADD)
    install_at = passage.find(MARKETPLACE_INSTALL)
    if add_at == -1 or install_at == -1 or install_at < add_at:
        return False
    after_install = passage[install_at:]
    located = {line: after_install.find(line) for line in INSTALL_LINES}
    if min(located.values()) == -1:
        return False
    tail = after_install[max(at + len(line) for line, at in located.items()) :].lower()
    return any(word in tail for word in RESTART_WORDS)


def test_the_skill_links_a_missing_package_to_the_installation_guide() -> None:
    for skill in (PLUGIN_SKILL, PACKAGED_SKILL):
        assert _links_to_the_installation_guide(skill.read_text(encoding="utf-8")), skill


def test_the_installation_guide_link_names_a_file_in_this_repository() -> None:
    """The guide the plugin and both skills link for a missing package exists.

    The link names the default branch on GitHub, so a guide that moves or is renamed
    turns it into a 404 that no other check reads.
    """
    guide = REPOSITORY_ROOT / INSTALLATION_GUIDE.removeprefix(REPOSITORY_BLOB)
    assert guide.is_file(), f"{INSTALLATION_GUIDE} names {guide}, which is not in this repository"


def test_plugin_files_link_to_the_guide_without_direct_installer_commands() -> None:
    install_steps = _readme_passage(PLUGIN_README.read_text(encoding="utf-8"))
    _, plugin_install, after_install = install_steps.partition(MARKETPLACE_INSTALL)
    _, guide, after_guide = after_install.partition(INSTALLATION_GUIDE)
    assert plugin_install and guide and "restart" in after_guide.lower()

    for path in _plugin_text_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            assert not FETCH_AND_EXECUTE.search(line), f"{path}:{number} pipes a download into a shell: {line.strip()}"


@pytest.mark.parametrize(
    ("error_type", "recovery_details"),
    [
        pytest.param("upgrade_failed", ("install.stderr", "`certificates`"), id="upgrade_failed"),
        pytest.param(
            "config_schema_invalid",
            ("src/agentic_hil/schemas/config.schema.json", "agentic-hil doctor"),
            id="config_schema_invalid",
        ),
    ],
)
def test_catalogue_repair_steps_link_to_the_guide_without_installer_pipelines(
    error_type: str, recovery_details: tuple[str, ...]
) -> None:
    entry = catalogue_entry(error_type)
    assert entry is not None
    remediation = "\n".join(entry["remediation"])

    for detail in recovery_details:
        assert detail in remediation
    if INSTALLATION_GUIDE not in remediation or FETCH_AND_EXECUTE.search(remediation):
        raise AssertionError(f"{error_type} remediation must link to the installation guide without piping a download into a shell")


def test_the_guard_catches_every_fetch_and_execute_spelling() -> None:
    """The plugin guard matches the installer in each spelling a reader could paste.

    The cmd.exe line in docs/installation.md has no spaces around its pipe, and the
    same command reads as well with `bash`, `wget` or the long PowerShell names. A
    guard that only knew the README's two lines would pass all of them.
    """
    missed = [spelling for spelling in FETCH_AND_EXECUTE_SPELLINGS if not FETCH_AND_EXECUTE.search(spelling)]
    assert not missed, f"the guard misses {missed}"


def test_no_plugin_text_refers_to_an_installer_line_it_no_longer_gives() -> None:
    """The skills point a missing package at the installation guide and print no installer line.

    A later sentence that still sends the agent to "the installer line in the section
    above" leads to a line that is not there, so neither skill copy and no plugin file
    may name one.
    """
    stale = [
        str(path)
        for path in (*_plugin_text_files(), PACKAGED_SKILL)
        if INSTALLER_LINE in path.read_text(encoding="utf-8").lower()
    ]
    assert not stale, f"these files still refer to an installer line: {stale}"


def _plugin_text_files() -> list[Path]:
    """Every Markdown and JSON file the plugin directory ships."""
    return sorted(path for path in PLUGIN_ROOT.rglob("*") if path.suffix in {".md", ".json"})


def test_the_root_readme_plugin_passage_states_the_install_steps() -> None:
    """The repository README gives installation steps in its plugin marketplace passage.

    The passage runs from the paragraph that holds the marketplace command to the next
    level-two heading or the installation pointer, whichever comes first. In it the
    marketplace add comes first, then the plugin install, then both installer lines, and
    then a restart or a new session.
    """
    text = README.read_text(encoding="utf-8")
    if not _readme_passage_states_the_steps(text):
        raise AssertionError("the README plugin passage does not state the install line")


def test_the_skill_sends_an_unregistered_server_to_agent_install() -> None:
    """A package without an MCP registration is not fixed by a restart.

    Both copies of the shared section check `claude mcp get agentic-hil` before
    `agentic-hil --version` and give `agentic-hil agent-install --agent claude` for a
    server that is installed but not registered, or registered with a command that
    does not start.
    """
    copies = (PLUGIN_SKILL.read_text(encoding="utf-8"), PACKAGED_SKILL.read_text(encoding="utf-8"))
    if not all(_sends_an_unregistered_server_to_agent_install(text) for text in copies):
        raise AssertionError("the skill does not send an unregistered server to agent-install")


def test_update_row_routes_plugin_and_standalone_servers() -> None:
    copies = (PLUGIN_SKILL.read_text(encoding="utf-8"), PACKAGED_SKILL.read_text(encoding="utf-8"))
    for text in copies:
        routing = _section(text, "## Route firmware work to these tools")
        row = re.search(r"^\|\s*Update Agentic HIL itself to the newest release\s*\|([^|\n]+)\|", routing, re.MULTILINE)
        route = " ".join(row[1].split()).lower() if row else ""
        launch = r"(?:if|when) the claude code plugin (?:started|launched) (?:this|the) server"
        if not re.fullmatch(rf"{launch}, (?:ask the operator to )?update the plugin(?: itself)?[.;] otherwise,? (?:use|call) `server_upgrade`\.?", route):
            raise AssertionError(
                "Both skills must direct the update request to a plugin update when the Claude Code plugin started "
                "the server and to server_upgrade otherwise."
            )


def test_the_installation_guide_does_not_call_the_plugin_launch_a_uvx_launch() -> None:
    """The guide's paragraph on a persisted launch does not call the plugin's bundled launch a uvx launch.

    The plugin starts the server with `python3` on the launcher bundled in its folder, which
    is not a `uvx` launch. The paragraph keeps the reason a persisted `uvx` launch is refused.
    """
    text = (REPOSITORY_ROOT / "docs" / "installation.md").read_text(encoding="utf-8")
    section = " ".join(_section(text, "## When `pip` is not the way").split())

    if "other `uvx` launch" in section:
        raise AssertionError("the installation guide still calls the plugin's bundled launch a uvx launch")
    assert "`uvx` launch resolves anew" in section


REFUSED_LAUNCHER_REASONS = (
    pytest.param(
        ("workspace virtual environment", "agent can edit"),
        "the installation guide gives no reason a workspace virtual environment is refused as the MCP launcher",
        id="workspace-virtual-environment",
    ),
    pytest.param(
        ("bare `PATH` name", "afresh", "`PATH`"),
        "the installation guide gives no reason a bare `PATH` name is refused as the MCP launcher",
        id="bare-path-name",
    ),
)


@pytest.mark.parametrize(("phrases", "message"), REFUSED_LAUNCHER_REASONS)
def test_the_installation_guide_gives_the_reason_each_launcher_is_refused(phrases: tuple[str, ...], message: str) -> None:
    """The plugin-exception paragraph of the guide gives the reason each refused launcher is refused.

    The paragraph that makes the plugin's own launch the one exception also has to say why a
    workspace virtual environment and a bare `PATH` name are refused, not only why `uvx` is.
    The sentence that forbids them, the one that starts "Never persist", does not count: it
    names them without a reason.
    """
    text = (REPOSITORY_ROOT / "docs" / "installation.md").read_text(encoding="utf-8")
    section = _section(text, "## When `pip` is not the way")
    paragraphs = [" ".join(block.split()) for block in re.split(r"\n\s*\n", section)]
    exception = next((paragraph for paragraph in paragraphs if "except the Claude Code plugin's own launch" in paragraph), "")
    sentences = [sentence for sentence in exception.split(". ") if "Never persist" not in sentence]
    if not any(all(phrase in sentence for phrase in phrases) for sentence in sentences):
        raise AssertionError(message)


def test_the_plugin_skill_gives_no_uv_cache_reason_for_a_persistent_install() -> None:
    """The plugin skill gives no uv's cache reason for a persistent install.

    The plugin's server is this release's code in the plugin folder, with its dependencies in a
    private environment that the first start creates. The unattended-bench sentence still sends
    the reader to a persistent copy pinned to this release.
    """
    text = PLUGIN_SKILL.read_text(encoding="utf-8")
    section = " ".join(_section(text, "## This plugin starts the server").split())

    if "uv's cache" in section:
        raise AssertionError("the plugin skill still gives uv's cache as the reason for a persistent install")
    start = section.find("unattended bench")
    assert start != -1, "the plugin skill no longer names an unattended bench"
    end = section.find(". ", start)
    sentence = section[start : end if end != -1 else len(section)]
    assert "persistent copy" in sentence and "pinned to this release" in sentence, sentence


def test_the_plugin_skill_names_where_the_environment_lives_in_the_persistent_install_reason() -> None:
    """The unattended-bench sentence gives the reason for a persistent install by where the plugin's environment lives.

    The plugin keeps its server's private environment in the plugin's data directory, or in
    `~/.cache/agentic-hil/plugin` when Claude Code names none, as the plugin README states. The
    sentence that gives the reason for a persistent install names both locations, so a reader is
    not given a reason that points at a place the plugin does not use.
    """
    text = PLUGIN_SKILL.read_text(encoding="utf-8")
    section = " ".join(_section(text, "## This plugin starts the server").split())
    start = section.find("unattended bench")
    sentence = ""
    if start != -1:
        end = section.find(". ", start)
        sentence = section[start : end if end != -1 else len(section)]

    if "plugin's data directory" not in sentence or "~/.cache/agentic-hil/plugin" not in sentence:
        raise AssertionError("the plugin skill's unattended-bench sentence does not name where the plugin's environment lives")


PLUGIN_LAUNCHER_VARIABLE = "AGENTIC_HIL_LAUNCHER"
PLUGIN_LAUNCHER = "claude-code-plugin"
USER_REGISTRATION = {"type": "stdio", "command": sys.executable, "args": ["-m", "agentic_hil", "mcp-stdio"]}
INITIALIZE = (
    '{"jsonrpc": "2.0", "id": 1, "method": "initialize", '
    '"params": {"protocolVersion": "2025-06-18", "capabilities": {}, '
    '"clientInfo": {"name": "plugin-route-test", "version": "0"}}}\n'
)


PLUGIN_ARGV = ["mcp-stdio", "--claude-code-plugin"]
BARE_ARGV = ["mcp-stdio"]
PLUGIN_MCP = PLUGIN_ROOT / "agentic-hil" / ".mcp.json"
BUNDLED_PACKAGE = PLUGIN_ROOT / "agentic-hil" / "server" / "agentic_hil"
BUNDLED_LOCK = PLUGIN_ROOT / "agentic-hil" / "server" / "requirements.txt"
SOURCE_PACKAGE = REPOSITORY_ROOT / "src" / "agentic_hil"
RUNTIME_LOCK = REPOSITORY_ROOT / "requirements" / "runtime.txt"
LAUNCH_ARGUMENT = "${CLAUDE_PLUGIN_ROOT}/server/launch.py"
BUNDLED_DOCUMENT = {
    "mcpServers": {
        "agentic-hil": {"command": "python3", "args": ["-I", LAUNCH_ARGUMENT, "mcp-stdio", "--claude-code-plugin"]},
    }
}
PLUGIN_SERVER_MISMATCH = "the plugin does not launch the server source and dependency lock of this commit"
FIRST_START_HEADING = "## What the plugin runs and fetches"
FIRST_START_WORDS = ("server/agentic_hil", "server/requirements.txt", "SHA-256", "Python 3.10", "python3", "files.pythonhosted.org")


def _serve_one_handshake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    argv: list[str],
    launcher: str | None,
    registration: dict | None,
    claude_config_dir: Path | None = None,
) -> tuple[int, str, str]:
    """Run the server through its command line in this process on one initialize request; return its status and both streams.

    `argv` is the command line the plugin's `.mcp.json` names, or the bare one. `launcher`
    sets the environment variable the plugin used to send, which must not mark a launch
    any more. The home is the isolated one from tests/conftest.py, so the user configuration
    written here belongs to this test alone.
    """
    from agentic_hil.cli import entrypoint

    if claude_config_dir is None:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_config_dir))
    if registration is not None:
        registration_path = (claude_config_dir or Path.home()) / ".claude.json"
        registration_path.write_text(json.dumps({"mcpServers": {"agentic-hil": registration}}), encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    if launcher is None:
        monkeypatch.delenv(PLUGIN_LAUNCHER_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(PLUGIN_LAUNCHER_VARIABLE, launcher)
    stdout, stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(INITIALIZE))
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    status = entrypoint(argv)
    return status, stdout.getvalue(), stderr.getvalue()


def _answers_the_handshake(stdout: str) -> bool:
    lines = stdout.splitlines()
    if not lines:
        return False
    reply = json.loads(lines[0])
    return isinstance(reply, dict) and reply.get("id") == 1 and "result" in reply


def _stderr_documents(stderr: str) -> list[dict]:
    documents = []
    for line in stderr.splitlines():
        try:
            document = json.loads(line)
        except ValueError:
            continue
        if isinstance(document, dict):
            documents.append(document)
    return documents


def test_the_plugin_launched_server_stands_down_for_a_user_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The plugin's server starts beside a user-level registration and must not answer as a second server.

    Claude Code would otherwise connect the user-level server and the plugin's server,
    and the user would have two working Agentic HIL servers. The plugin's launch passes
    `--claude-code-plugin`, which makes its server defer: it writes one JSON line that
    names the user configuration to stderr, exits 0 and never answers initialize.
    """
    status, stdout, stderr = _serve_one_handshake(tmp_path, monkeypatch, argv=PLUGIN_ARGV, launcher=None, registration=USER_REGISTRATION)

    if stdout:
        raise AssertionError("the plugin-launched server answered the MCP handshake beside a user-level registration")
    assert status == 0
    deferred = [document for document in _stderr_documents(stderr) if document.get("deferred") is True]
    assert deferred, stderr
    assert deferred[0].get("registration") == str(Path.home() / ".claude.json"), deferred[0]


def test_the_plugin_answers_beside_a_registration_with_a_missing_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registration = {**USER_REGISTRATION, "command": str(tmp_path / "missing-agentic-hil")}
    status, stdout, _ = _serve_one_handshake(tmp_path, monkeypatch, argv=PLUGIN_ARGV, launcher=None, registration=registration)

    if status != 0 or not _answers_the_handshake(stdout):
        raise AssertionError("plugin did not answer initialize beside a user registration with a missing command")


def test_the_plugin_stands_down_for_a_user_registration_in_claude_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    claude_config_dir = Path.home() / "claude-config"
    claude_config_dir.mkdir()
    status, stdout, stderr = _serve_one_handshake(
        tmp_path, monkeypatch, argv=PLUGIN_ARGV, launcher=None, registration=USER_REGISTRATION, claude_config_dir=claude_config_dir
    )

    registration_path = str(claude_config_dir / ".claude.json")
    deferred = any(
        document.get("deferred") is True and document.get("registration") == registration_path for document in _stderr_documents(stderr)
    )
    if status != 0 or stdout or not deferred:
        raise AssertionError("plugin did not stand down for the usable user registration in CLAUDE_CONFIG_DIR")


def test_without_the_plugin_marker_the_server_answers_beside_a_user_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server started without the plugin's argument keeps answering, whatever user registration exists.

    The environment variable the plugin used to send is set here, and it marks nothing:
    only the argument makes a launch the plugin's.
    """
    _, stdout, _ = _serve_one_handshake(tmp_path, monkeypatch, argv=BARE_ARGV, launcher=PLUGIN_LAUNCHER, registration=USER_REGISTRATION)

    if not _answers_the_handshake(stdout):
        raise AssertionError("the server stood down beside a user-level registration without the --claude-code-plugin argument")


def test_the_plugin_marker_without_a_user_registration_answers_the_handshake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With no user registration the plugin's server is the only Agentic HIL server, so it answers."""
    _, stdout, _ = _serve_one_handshake(tmp_path, monkeypatch, argv=PLUGIN_ARGV, launcher=None, registration=None)

    assert _answers_the_handshake(stdout), stdout


def test_the_plugin_marker_beside_an_unreadable_user_configuration_answers_the_handshake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A user configuration that cannot be read is no registration, so the plugin's server answers.

    Standing down on a corrupt ~/.claude.json would leave a user who has only the plugin
    with no working Agentic HIL server. The file holds a registration cut off before its
    closing braces, so it is not valid JSON, yet it names the server as a registration would.
    """
    truncated = '{"mcpServers": {"agentic-hil": {"type": "stdio", "command": "/opt/agentic-hil/bin/agentic-hil", "args": ["mcp-stdio"]'
    (Path.home() / ".claude.json").write_text(truncated, encoding="utf-8")
    _, stdout, _ = _serve_one_handshake(tmp_path, monkeypatch, argv=PLUGIN_ARGV, launcher=PLUGIN_LAUNCHER, registration=None)

    if not _answers_the_handshake(stdout):
        raise AssertionError("the plugin-launched server stood down beside a user configuration that is not valid JSON")


def test_the_plugin_runs_the_server_source_of_this_commit() -> None:
    """The plugin starts a copy of this commit's server, with its hash-locked dependency list, from its own folder.

    A reviewer reads the files a user's first start runs: the launch in `.mcp.json`, the
    Python modules, schemas and templates under `server/agentic_hil`, and the dependency
    list `server/requirements.txt`. Each copy must be the same bytes as the source it
    copies, and the launch file must be in the plugin. `tools/sync_plugin_server.py`
    writes the copy.
    """
    findings: list[str] = []
    document = json.loads(PLUGIN_MCP.read_text(encoding="utf-8"))
    lock = RUNTIME_LOCK.read_bytes()
    if document != BUNDLED_DOCUMENT:
        findings.append("plugins/agentic-hil/.mcp.json is not the bundled launch of this commit's server")
    launcher = PLUGIN_ROOT / "agentic-hil" / LAUNCH_ARGUMENT.removeprefix("${CLAUDE_PLUGIN_ROOT}/")
    if not launcher.is_file():
        findings.append(f"{launcher.relative_to(REPOSITORY_ROOT).as_posix()} is missing")
    if not BUNDLED_LOCK.is_file() or BUNDLED_LOCK.read_bytes() != lock:
        findings.append("plugins/agentic-hil/server/requirements.txt is not a copy of requirements/runtime.txt")

    source = _package_files(SOURCE_PACKAGE, shipped_only=True)
    copied = _package_files(BUNDLED_PACKAGE, shipped_only=False)
    missing = sorted(source.keys() - copied.keys())
    extra = sorted(copied.keys() - source.keys())
    changed = sorted(name for name in source.keys() & copied.keys() if source[name] != copied[name])
    if missing:
        findings.append(f"the plugin copy lacks {len(missing)} files of src/agentic_hil, for example {missing[:3]}")
    if extra:
        findings.append(f"the plugin copy holds {len(extra)} files src/agentic_hil does not, for example {extra[:3]}")
    if changed:
        findings.append(f"the plugin copy differs from src/agentic_hil in {len(changed)} files, for example {changed[:3]}")
    if findings:
        findings.append("write the copy with: python tools/sync_plugin_server.py")
        print("\n".join(findings), file=sys.stderr)
        raise AssertionError(PLUGIN_SERVER_MISMATCH)


def _package_files(package: Path, *, shipped_only: bool) -> dict[str, bytes]:
    """The files of a package by their path under it, with the bytes of each. `__pycache__` is never part of it.

    The source side is what the plugin copies: the Python modules and the JSON schemas
    and templates the package loads. The plugin side is every file it holds, so a stray
    file there is a difference too.
    """
    if not package.is_dir():
        return {}
    files: dict[str, bytes] = {}
    for path in sorted(package.rglob("*")):
        relative = path.relative_to(package)
        if not path.is_file() or "__pycache__" in relative.parts:
            continue
        if shipped_only and not _is_shipped(relative):
            continue
        files[relative.as_posix()] = path.read_bytes()
    return files


def _is_shipped(relative: Path) -> bool:
    return relative.suffix == ".py" or (relative.suffix == ".json" and relative.parts[0] in {"schemas", "templates"})


PLUGIN_SERVER_HEADING = "## This plugin starts the server"
PLUGIN_SERVER_NAME = "plugin:agentic-hil:agentic-hil"
README_PENDING_WORDS = ("pending", "install", "/mcp", "plugin:agentic-hil:agentic-hil", "connected")
SKILL_PENDING_WORDS = ("pending", "install", "/mcp", "connected", "broken")


def _one_paragraph_holds(section: str, words: tuple[str, ...]) -> bool:
    """Whether one paragraph of the section, between blank lines, contains every one of the words."""
    return any(all(word in paragraph for word in words) for paragraph in section.split("\n\n"))


def test_the_plugin_readme_says_the_first_session_can_show_the_server_pending() -> None:
    """The first-start section says the first session may show the server as pending, and how to check it connected.

    One paragraph of the section has to carry the pending state, the dependency install,
    the `/mcp` check and the connected status under the plugin's name, so a user who sees
    the server listed as pending can find the reason and the check here.
    """
    text = PLUGIN_README.read_text(encoding="utf-8")
    section = _section(text, FIRST_START_HEADING)
    if not _one_paragraph_holds(section, README_PENDING_WORDS):
        raise AssertionError(
            "the plugin README's first-start section does not say the first session can show the server as pending, "
            "or how to check that it connected"
        )


def test_the_plugin_skill_says_a_pending_server_is_installing_not_broken() -> None:
    """The plugin-only section says a pending server in the first session is installing, not broken.

    One paragraph of the section has to carry the pending state, the install, the `/mcp`
    check, the connected status and the word broken, so the agent does not report an
    installing server as broken or missing before it has checked it.
    """
    text = PLUGIN_SKILL.read_text(encoding="utf-8")
    section = _section(text, PLUGIN_SERVER_HEADING)
    if not _one_paragraph_holds(section, SKILL_PENDING_WORDS):
        raise AssertionError(
            "the plugin skill does not tell the agent that a pending server in the first session is installing, "
            "not broken, and how to check that it connected"
        )


PYTHON3_GUIDANCE_SENTENCE = "the `python3` guidance above applies to it"
# One case per observed cause of a failed plugin server: the signature the server or the launcher shows,
# the words the paragraph that carries it must hold (the step), the words it must not hold, and the
# message raised when no paragraph does. The signatures are the strings observed on Claude Code on Linux
# with the default layout, and the launcher's own log lines.
FAILED_SERVER_CASES = (
    pytest.param(
        'Executable not found in $PATH: "stdio"',
        (INSTALLATION_GUIDE, "restart"),
        (),
        "the plugin skill does not send a failed server with no usable python3 to the installation guide and a restart",
        id="no-usable-python3",
    ),
    pytest.param(
        '"deferred": true',
        ("CONNECTION_CLOSED", "Connected", "intended"),
        (INSTALLATION_GUIDE,),
        "the plugin skill does not tell a stand-down beside a user-level registration apart as the intended result",
        id="stand-down",
    ),
    pytest.param(
        "connection timed out",
        ("restart",),
        (INSTALLATION_GUIDE,),
        "the plugin skill does not send a timed-out first start to a restart",
        id="timed-out-first-start",
    ),
    pytest.param(
        '"step": "install"',
        ("CONNECTION_CLOSED", "pypi.org", "files.pythonhosted.org"),
        (INSTALLATION_GUIDE,),
        "the plugin skill does not send a first-start install that could not reach the package index "
        "to restoring network access",
        id="failed-install-network",
    ),
    pytest.param(
        '"step": "venv"',
        ("python3-venv",),
        (INSTALLATION_GUIDE,),
        "the plugin skill does not send a first-start install without python3-venv to installing python3-venv",
        id="missing-python3-venv",
    ),
)


def _normalised_paragraphs(section: str) -> list[str]:
    """The section's paragraphs, split on blank lines first, then with each one's whitespace collapsed and case folded."""
    return [" ".join(block.split()).lower() for block in section.split("\n\n")]


FIRST_START_DEFAULT_TIMEOUT = r"\b30(?:\s*|-)(?:seconds?|s)\b"
FIRST_START_TIMEOUT_RISK = r"\bslower\b.*\b(?:can|may|could)\b.*\b(?:time out|exceed|outlast)\b"


def test_plugin_readme_records_clean_first_start_measurements() -> None:
    section = _section(PLUGIN_README.read_text(encoding="utf-8"), FIRST_START_HEADING).replace("`", "").lower()
    paragraphs = _normalised_paragraphs(section)
    record = " ".join(paragraphs)
    conditions = (
        "2026-12-13", "jarvisserver", "linux", "x86_64", "python 3.12",
        "claude code 2.1.337", "6a810d80", "marketplace", "home broadband",
        "fresh temporary home", "pypi.org",
    )
    row_pattern = re.compile(
        r"\s*\|?\s*(?:start\s+)?([123])\s*\|\s*(\d+\.\d+)\s*(?:s|seconds?)\s*\|"
        r"\s*(\d+)\s*ms\s*\|\s*connected\s*\|?\s*"
    )
    observations = {
        row.groups()
        for line in section.splitlines()
        if (row := row_pattern.fullmatch(line))
    }
    clean_defaults = all(re.search(pattern, record) for pattern in (
        r"\bmcp_timeout\s+(?:was\s+)?(?:left\s+)?unset\b|\bunset\s+mcp_timeout\b",
        r"\b(?:no|without)\s+(?:a\s+)?(?:existing\s+)?pip cache\b",
        r"\b(?:no|without)\s+(?:pip cache\s+(?:or|and)\s+)?(?:an?\s+)?(?:existing\s+)?(?:server\s+)?environments?\b",
    ))
    explains_observation = any(
        "claude mcp list" in paragraph
        and "/mcp" in paragraph
        and "same" in paragraph
        and "timeout" in paragraph
        and re.search(r"\b(?:login|log(?:ged)?[ -]in|authenticat\w*)\b", paragraph)
        for paragraph in paragraphs
    )
    explains_logged_timing = any(
        "jsonl" in paragraph and "connection" in paragraph and "install" in paragraph
        for paragraph in paragraphs
    )
    records_install_outcome = any(
        all(term in paragraph for term in ("11 wheels", "files.pythonhosted.org", "28 mb", "server-412aa119650a4a29-py312"))
        and re.search(r"\b(?:left|existed|remained)\b", paragraph)
        for paragraph in paragraphs
    )
    compares_to_default = any(
        "default" in paragraph
        and re.search(FIRST_START_DEFAULT_TIMEOUT, paragraph)
        and re.search(r"\b(?:within|under|below)\b", paragraph)
        for paragraph in paragraphs
    )
    if not (
        all(term in record for term in conditions)
        and clean_defaults
        and explains_observation
        and explains_logged_timing
        and records_install_outcome
        and observations == {("1", "6.8", "6321"), ("2", "6.9", "6443"), ("3", "6.8", "6411")}
        and compares_to_default
        and any(re.search(FIRST_START_TIMEOUT_RISK, paragraph) for paragraph in paragraphs)
    ):
        raise AssertionError(
            "The plugin README must pair each clean PyPI first start with its CLI elapsed time, logged connection time "
            "and Connected status, and record the conditions, downloads, resulting environment and limits of the "
            "30-second comparison."
        )


def test_plugin_readme_explains_forced_timeout_and_recovery() -> None:
    section = _section(PLUGIN_README.read_text(encoding="utf-8"), FIRST_START_HEADING).replace("`", "")
    paragraphs = _normalised_paragraphs(section)
    forced_failure = any(
        re.search(r"\bmcp_timeout\s*=\s*1500\b", paragraph)
        and "failed to connect" in paragraph
        and ".partial-<pid>" in paragraph
        and re.search(r"\b(?:left|leaving)\b", paragraph)
        for paragraph in paragraphs
    )
    retry = _one_paragraph_routes_the_cause(
        section, "connection timed out", ("restart", "claude code", "/mcp", PLUGIN_SERVER_NAME, "connected"), ()
    )
    explains_partial_cleanup = any(
        "partial" in paragraph
        and ("next start" in paragraph or "restart" in paragraph)
        and re.search(r"\b(?:remov\w*|clean\w*)\b", paragraph)
        and re.search(r"\b(?:rebuild\w*|recreat\w*|(?:build|install)\w*\b[^.!?]*\bagain)\b", paragraph)
        for paragraph in paragraphs
    )
    if not (forced_failure and retry and explains_partial_cleanup):
        raise AssertionError(
            "The plugin README must distinguish the forced 1500 ms connection failure and abandoned partial environment "
            "from a pending start, explain cleanup and rebuilding, and direct the user to restart Claude Code and check "
            "/mcp for the connected plugin."
        )


def test_plugin_skill_summarizes_first_start_timings_and_timeout_risk() -> None:
    section = _section(PLUGIN_SKILL.read_text(encoding="utf-8"), PLUGIN_SERVER_HEADING)
    paragraphs = _normalised_paragraphs(section)
    compares_measured_starts = any(
        re.search(r"\b(?:three|3)\b[^.!?]*\bclean\b[^.!?]*\bstarts\b", paragraph)
        and re.search(r"\bconnected\b[^.!?]*\b6\.4\s*(?:seconds?|s)\b", paragraph)
        and "default" in paragraph
        and re.search(FIRST_START_DEFAULT_TIMEOUT, paragraph)
        and re.search(r"\b(?:within|under|below)\b", paragraph)
        for paragraph in paragraphs
    )
    if not (compares_measured_starts and any(re.search(FIRST_START_TIMEOUT_RISK, paragraph) for paragraph in paragraphs)):
        raise AssertionError(
            "The plugin skill must say that three measured clean starts connected in about 6.4 seconds within the "
            "30-second default and that slower machines or connections can still time out."
        )


def _one_paragraph_routes_the_cause(
    section: str, signature: str, required: tuple[str, ...], forbidden: tuple[str, ...]
) -> bool:
    """Whether one paragraph of the section holds the signature and every required word, and none of the forbidden ones."""
    return any(
        signature.lower() in paragraph
        and all(word.lower() in paragraph for word in required)
        and not any(word.lower() in paragraph for word in forbidden)
        for paragraph in _normalised_paragraphs(section)
    )


@pytest.mark.parametrize(("signature", "required", "forbidden", "message"), FAILED_SERVER_CASES)
def test_the_plugin_skill_routes_a_failed_server_by_its_cause(
    signature: str, required: tuple[str, ...], forbidden: tuple[str, ...], message: str
) -> None:
    """Each observed cause of a failed plugin server has a paragraph that gives its signature and its step.

    The section is split into paragraphs on blank lines, and the whitespace inside each paragraph is
    normalised afterwards, so a signature the text wraps across lines still matches. The paragraph has
    to carry the step's words, and must not send the user to the installation guide where the cause
    does not need a reinstall.
    """
    text = PLUGIN_SKILL.read_text(encoding="utf-8")
    section = _section(text, PLUGIN_SERVER_HEADING)
    if not _one_paragraph_routes_the_cause(section, signature, required, forbidden):
        raise AssertionError(message)


def test_the_plugin_skill_says_the_log_holds_the_launchers_line_escaped() -> None:
    """Claude Code writes the server's stderr into the `debug` text of a JSON log line, so its quotes are escaped.

    A search for `"deferred": true` as the cause paragraphs print it finds nothing in that file. Observed
    on the bench host for PR #1100: the stand-down's log holds `\\"deferred\\": true`. The section has
    to say so once, with the escaped form of both lines it tells the agent to look for.
    """
    text = PLUGIN_SKILL.read_text(encoding="utf-8")
    section = " ".join(_section(text, PLUGIN_SERVER_HEADING).split())
    for escaped in ('\\"deferred\\": true', '\\"step\\": \\"install\\"'):
        if escaped not in section:
            raise AssertionError(f"the plugin skill does not give the log's escaped form {escaped}")

def test_the_plugin_skill_no_longer_sends_every_failed_server_to_the_python3_guidance() -> None:
    """The plugin-only section no longer sends every failed server to the python3 guidance.

    That guidance is right only for a server with no usable python3. The sentence that applied it to
    every failed server must be gone from every paragraph of the section, including where the text wraps.
    """
    text = PLUGIN_SKILL.read_text(encoding="utf-8")
    section = _section(text, PLUGIN_SERVER_HEADING)
    if any(PYTHON3_GUIDANCE_SENTENCE.lower() in paragraph for paragraph in _normalised_paragraphs(section)):
        raise AssertionError("the plugin skill still sends every failed server to the python3 guidance")


def _names_the_scoped_server(text: str) -> bool:
    """Whether the plugin-only section of this skill text names the server as Claude Code lists it."""
    return PLUGIN_SERVER_NAME in _section(text, PLUGIN_SERVER_HEADING)


def test_the_plugin_skill_names_the_server_as_claude_code_lists_it() -> None:
    """The plugin-only section names the server as Claude Code lists it, `plugin:agentic-hil:agentic-hil`.

    The registration check `claude mcp get agentic-hil` does not list a plugin server, so the
    agent has to look for this name among the session's MCP servers. The pending-server
    guidance in the same section tells it to check `/mcp` for that name; without the name the
    guidance points at nothing.
    """
    text = PLUGIN_SKILL.read_text(encoding="utf-8")
    if not _names_the_scoped_server(text):
        raise AssertionError(
            "the plugin skill's 'This plugin starts the server' section does not name the server as "
            "Claude Code lists it, plugin:agentic-hil:agentic-hil"
        )


def test_the_scoped_name_check_fails_when_the_section_loses_the_name() -> None:
    """The check fails when the section loses the name, and when the section's heading is gone.

    The test above passes on the current text, so it shows only that the check passes there.
    These two variants of the real skill text show that the same check fails in each way the
    section can lose the name. A name moved out of the section, where a search of the whole
    file would still find it, must still fail. A heading that is gone leaves the section empty.
    """
    text = PLUGIN_SKILL.read_text(encoding="utf-8")
    section = _section(text, PLUGIN_SERVER_HEADING)
    assert PLUGIN_SERVER_NAME in section, "the real plugin skill's section does not name the server"

    moved = text.replace(
        section, f"{PLUGIN_SERVER_NAME}\n\n" + section.replace(PLUGIN_SERVER_NAME, "agentic-hil"), 1
    )
    assert PLUGIN_SERVER_NAME in moved, "the variant lost the name it keeps outside the section"
    assert not _names_the_scoped_server(moved), "the check still passes when the section no longer names the server"

    headless = text.replace(PLUGIN_SERVER_HEADING, "## This plugin runs the server", 1)
    assert PLUGIN_SERVER_NAME in headless, "the variant without the heading lost the name"
    assert not _names_the_scoped_server(headless), "the check still passes when the section's heading is gone"


def _check_plugin_readme_first_start(text: str) -> None:
    section = _section(text, FIRST_START_HEADING)
    if not all(word in section for word in FIRST_START_WORDS) or "uvx" in text:
        raise AssertionError("the plugin README does not state what the bundled server's first start needs and downloads")

    sentences = " ".join(section.lower().split()).replace("`", "").split(". ")
    install = "and installs the dependencies named in server/requirements.txt from the pypi package index at pypi.org"
    if not any(s.startswith("on the first start ") and s.partition(",")[0].endswith(install) for s in sentences):
        raise AssertionError("the plugin README does not name pypi.org as the first-start package index")
    if "on debian and ubuntu it also needs the python3-venv package" not in sentences:
        raise AssertionError("the plugin README does not say Debian and Ubuntu need python3-venv")


def test_the_plugin_readme_states_what_the_first_start_needs_and_downloads() -> None:
    """The plugin README says what the bundled server's first start needs and downloads, and names no launcher.

    Its section gives the files the start runs from the plugin folder, the hash-checked
    wheels it downloads from the package index and where they come from, and the Python
    it needs. The README names no `uvx`, the registry launcher the Directory refuses.
    """
    _check_plugin_readme_first_start(PLUGIN_README.read_text(encoding="utf-8"))


def test_plugin_readme_traces_isolated_startup_for_directory_review() -> None:
    """The shipped README explains the startup path a Directory reviewer can inspect."""
    document = PLUGIN_README.read_text(encoding="utf-8")
    section = " ".join(_section(document, FIRST_START_HEADING).replace("`", "").lower().split())
    required = (
        (".mcp.json",),
        ("server/launch.py",),
        ("before imports", "before the first import", "before any import", "before importing"),
        ("isolated mode", "isolated python"),
        ("sys.path", "import path"),
        ("server/agentic_hil/cli.py",),
        ("server/requirements.txt",),
        ("sha-256",),
        ("virtual environment",),
        ("reuse",),
        ("re-enters", "re-entry", "starts the server", "launches the server"),
        ("working directory",),
        ("firmware project", "firmware workspace"),
        ("posix",),
        ("execve", "replaces the launcher", "replaces its own process"),
        ("sigterm",),
    )
    if not all(any(phrase in section for phrase in alternatives) for alternatives in required):
        raise AssertionError(
            "The plugin README must trace isolated Python startup before imports, the bundled server path, locked first "
            "installation and reuse, isolated server re-entry, firmware workspace binding and POSIX process replacement."
        )


@pytest.mark.parametrize(
    ("prerequisite", "replacement"),
    [
        pytest.param("pypi.org", "index.example.invalid", id="index-host-changed-network-mention-retained"),
        pytest.param("python3-venv", "python3-dev", id="debian-and-ubuntu-package-changed"),
    ],
)
def test_the_plugin_readme_check_rejects_a_changed_first_start_prerequisite(
    prerequisite: str, replacement: str
) -> None:
    """Change one prerequisite in a copy, leaving the separate network-access mention intact."""
    text = PLUGIN_README.read_text(encoding="utf-8")
    section = _section(text, FIRST_START_HEADING)
    changed = section.replace(prerequisite, replacement, 1)
    assert changed != section
    if prerequisite == "pypi.org":
        assert changed.count("pypi.org") == section.count("pypi.org") - 1 > 0, "the variant lost the network-access mention"
    with pytest.raises(AssertionError, match=re.escape(prerequisite)):
        _check_plugin_readme_first_start(text.replace(section, changed, 1))


PLUGIN_SERVER_KEPT_RUNNING = "the plugin's server kept running after its launcher took SIGTERM"
BUNDLED_LAUNCHER = PLUGIN_ROOT / "agentic-hil" / "server" / "launch.py"
BUNDLED_REQUIREMENTS = PLUGIN_ROOT / "agentic-hil" / "server" / "requirements.txt"
# The server the launcher starts in this test: a program at the interpreter path of the
# launcher's environment. It publishes its own pid, then reads standard input until the test
# closes it. The alarm is only the bound on a leak; it never ends a healthy run.
STAND_IN_SERVER = """#!{python}
{publish}
import os
import signal
import sys

signal.alarm({fallback_s})
publish_atomically({pid_file!r}, str(os.getpid()))
sys.stdin.buffer.read()
"""
STAND_IN_FALLBACK_S = 120
SERVER_START_S = 10.0
SERVER_END_S = 5.0


def _ended_within(pid: int, timeout_s: float) -> bool:
    """Whether `pid` has ended within `timeout_s`, by the helper that counts a zombie as ended."""
    try:
        wait_until_process_ended(pid, timeout_s)
    except AssertionError:
        return False
    return True


@pytest.mark.skipif(os.name == "nt", reason="POSIX-only")
def test_a_sigterm_to_the_plugin_launcher_ends_its_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A SIGTERM sent to the plugin's launcher ends the server process it started.

    The server may hold a device lease, so it must end with its launcher. The test starts the
    launcher the way the plugin's `.mcp.json` does, on a pre-made environment whose interpreter
    is a stand-in server, so no install and no network are involved. It sends SIGTERM to the
    launcher and requires that the stand-in server has ended. The stand-in is started with the
    launcher's own arguments, and the test does not assert how the launcher reaches it.
    """
    # The launcher's text is read here and run, so the environment directory and interpreter
    # are the launcher's own rules, and the stand-in lands exactly where the launcher looks.
    launcher_source = BUNDLED_LAUNCHER.read_text(encoding="utf-8")
    launcher = {"__name__": "agentic_hil_plugin_launcher_under_test", "__file__": str(BUNDLED_LAUNCHER)}
    exec(compile(launcher_source, str(BUNDLED_LAUNCHER), "exec"), launcher)

    digest = hashlib.sha256(BUNDLED_REQUIREMENTS.read_bytes()).hexdigest()
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    interpreter = launcher["interpreter"](launcher["environment_directory"](digest))
    interpreter.parent.mkdir(parents=True)
    pid_file = tmp_path / "server.pid"
    interpreter.write_text(
        STAND_IN_SERVER.format(
            python=sys.executable,
            publish=PUBLISH_ATOMICALLY_SOURCE,
            fallback_s=int(scaled_time_bound(STAND_IN_FALLBACK_S)),
            pid_file=str(pid_file),
        ),
        encoding="utf-8",
    )
    interpreter.chmod(0o755)

    launcher_process = subprocess.Popen(
        [sys.executable, "-I", str(BUNDLED_LAUNCHER), "mcp-stdio", "--claude-code-plugin"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=tmp_path,
    )
    try:
        server_pid = int(read_when_published(pid_file, scaled_time_bound(SERVER_START_S)))
        launcher_process.send_signal(signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            launcher_process.wait(timeout=scaled_time_bound(SERVER_END_S))
        if not _ended_within(server_pid, scaled_time_bound(SERVER_END_S)):
            raise AssertionError(PLUGIN_SERVER_KEPT_RUNNING)
    finally:
        # Closing standard input ends the stand-in's read. Its alarm bounds its lifetime
        # if it does not exit on its own.
        if launcher_process.stdin is not None:
            launcher_process.stdin.close()
        if launcher_process.poll() is None:
            launcher_process.kill()
            launcher_process.wait(timeout=scaled_time_bound(SERVER_END_S))


def test_the_launcher_guard_rejects_direct_nonzero_signals_and_forwards_zero_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run the launcher test's guard with recording signal functions."""
    import conftest

    process_signals: list[tuple[int, int]] = []
    group_signals: list[tuple[int, int]] = []
    recording_os = SimpleNamespace(
        name=os.name,
        path=os.path,
        kill=lambda pid, sig: process_signals.append((pid, sig)),
        killpg=lambda pgid, sig: group_signals.append((pgid, sig)),
    )
    module = SimpleNamespace(os=recording_os, process_is_running=process_is_running)
    item = SimpleNamespace(
        nodeid="tests/test_plugin_route.py::test_a_sigterm_to_the_plugin_launcher_ends_its_server",
        module=module,
    )
    # Both the test module and the guard start with recording functions.
    monkeypatch.setattr(conftest, "os", recording_os)
    all_nonzero_signals_rejected = True
    with contextlib.closing(conftest.pytest_runtest_call(item)) as guard:
        next(guard)
        for send_signal, target in ((module.os.kill, 123), (module.os.killpg, 456)):
            for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", 9), signal.SIGINT):
                try:
                    send_signal(target, sig)
                except AssertionError:
                    pass
                else:
                    all_nonzero_signals_rejected = False
            send_signal(target, 0)

    if not all_nonzero_signals_rejected or any(sig != 0 for _, sig in process_signals + group_signals):
        raise AssertionError("the launcher guard failed to reject a direct nonzero signal through os.kill or os.killpg before delivery")
    assert process_signals == [(123, 0)]
    assert group_signals == [(456, 0)]


LAUNCHER = PLUGIN_ROOT / "agentic-hil" / "server" / "launch.py"


def _load_launcher():
    """The plugin's launch file loaded as a module, the way tests/test_bench_diagnostic.py loads its helper.

    The launch file is a standalone script, not a package module, so nothing imports it.
    """
    spec = importlib.util.spec_from_file_location("launch", LAUNCHER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(os.name == "nt", reason="a dangling interpreter link needs a symlink, which Windows makes only with privileges")
def test_a_start_beside_an_environment_whose_interpreter_link_dangles_installs_it_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start that finds its environment directory with a dangling interpreter link installs the environment again.

    A base Python that is upgraded or removed leaves the environment's `bin/python` link
    pointing nowhere. Every later start then found the environment unusable, and the
    rename into its place failed on the old directory, so the launcher reported that it
    could not move the environment and never ran the server. Here the venv, pip and
    server calls are stand-ins, so nothing is downloaded or run: the start must install
    again, leave a working interpreter in the environment, and run the server from it.
    """
    launch = _load_launcher()
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    environment = launch.environment_directory(hashlib.sha256(launch.LOCK.read_bytes()).hexdigest())
    (environment / "bin").mkdir(parents=True)
    launch.interpreter(environment).symlink_to(tmp_path / "removed-base-python" / "bin" / "python")

    status, commands = _start_with_stand_ins(launch, monkeypatch)

    interpreter = launch.interpreter(environment)
    venv_ran = any(command[2:4] == ["-m", "venv"] for command in commands)
    served_from = [command[0] for command in commands if launch.SERVE in command]
    if status not in (0, None) or not venv_ran or served_from != [str(interpreter)] or not interpreter.is_file():
        raise AssertionError("a start beside an environment whose interpreter link dangles did not install it again and run the server from it")


# Bounds on the child processes the partial-directory tests start. Every wait on a child goes through
# `scaled_time_bound`, as CONTRIBUTING.md requires for every wall-clock bound.
PARTIAL_CHILD_WAIT_S = 10.0
RUNNING_CHILD_LIFETIME_S = 60


def _partial_beside(environment: Path, pid: int) -> Path:
    """The partial environment a start with this pid builds beside `environment`, named as the launcher names it."""
    return environment.with_name(f"{environment.name}.partial-{pid}")


def _stand_in_for_managed_probe(launch, monkeypatch, spawn, terminate=lambda *_args, **_options: None):
    monkeypatch.setattr(process_module, "spawn_managed_process", spawn)
    monkeypatch.setattr(process_module, "terminate_process_tree", terminate)
    if hasattr(launch, "spawn_managed_process"):
        monkeypatch.setattr(launch, "spawn_managed_process", spawn)
        monkeypatch.setattr(launch, "terminate_process_tree", terminate)


def _start_with_stand_ins(
    launch, monkeypatch: pytest.MonkeyPatch, *, accepts: Callable[[list[str], Mapping[str, str]], bool] | None = None,
) -> tuple[object, list[list[str]]]:
    """Run `launch.bootstrap` with its venv, pip and server calls stood in; return what it returned and every command it ran.

    Nothing is downloaded or run. The venv stand-in creates the interpreter file where a real venv
    would, the pip stand-in only records its command, and the server start is recorded where the
    launcher makes it. On POSIX the process replacement stand-in records the server's status.
    """
    commands: list[list[str]] = []
    replaced_status = None

    def exit_status(command, env):
        argv = [str(part) for part in command]
        commands.append(argv)
        effective = os.environ if env is None else env
        return 1 if accepts is not None and not accepts(argv, effective) else 0

    def stand_in(command, *, env=None, check=False, **_options):
        status = exit_status(command, env)
        if status:
            if check:
                raise subprocess.CalledProcessError(status, command)
            return subprocess.CompletedProcess(command, status)
        if command[2:4] == ["-m", "venv"]:
            python = launch.interpreter(Path(command[4]))
            python.parent.mkdir(parents=True)
            python.write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    def exec_stand_in(path, command, env=None):
        nonlocal replaced_status
        replaced_status = exit_status(command, env)

    def spawn_probe(command, *, env=None, **_options):
        status = exit_status(command, env)
        return SimpleNamespace(returncode=status, wait=lambda timeout=None: status)

    monkeypatch.setattr(launch.subprocess, "run", stand_in)
    _stand_in_for_managed_probe(launch, monkeypatch, spawn_probe)
    monkeypatch.setattr(launch.os, "execv", exec_stand_in)
    monkeypatch.setattr(launch.os, "execve", exec_stand_in)
    status = launch.bootstrap([])
    return (replaced_status if status is None else status), commands


@pytest.mark.parametrize(
    "concurrent_install",
    [
        pytest.param(False, id="nonzero-probe-rebuild"),
        pytest.param(True, id="probe-oserror-concurrent-install"),
    ],
)
def test_windows_bootstrap_recovers_a_present_but_unusable_interpreter(
    concurrent_install: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A present Windows interpreter can fail to start even though its file is still there."""
    launch = _load_launcher()
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    environment = launch.environment_directory(hashlib.sha256(launch.LOCK.read_bytes()).hexdigest())
    interpreter = environment / "Scripts" / "python.exe"
    stale, rebuilt, concurrent = b"stale", b"rebuilt", b"concurrent"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_bytes(stale)
    expected_image = concurrent if concurrent_install else rebuilt
    expected_status = 23 if concurrent_install else 0
    steps = []
    argv = ["mcp-stdio", "--claude-code-plugin"]
    server_command = [str(interpreter), "-I", "-B", str(launch.THIS_FILE), launch.SERVE, *argv]

    def rename(source: Path, destination: Path) -> None:
        # Publish another start's usable interpreter just before our rename collides with it.
        if (
            concurrent_install and destination == environment
            and interpreter.is_file() and interpreter.read_bytes() == stale
        ):
            winner = tmp_path / "concurrent-environment"
            winner_interpreter = winner / "Scripts" / "python.exe"
            winner_interpreter.parent.mkdir(parents=True)
            winner_interpreter.write_bytes(concurrent)
            os.rename(environment, tmp_path / "environment-moved-by-concurrent-start")
            os.rename(winner, environment)
        os.rename(source, destination)

    def probe_status(command):
        assert command == [str(interpreter), "-I", "-c", "pass"]
        if interpreter.read_bytes() == stale:
            if concurrent_install:
                raise OSError("the Windows interpreter could not start")
            return 1
        return 0

    def spawn_probe(command, **_options):
        status = probe_status(command)
        return SimpleNamespace(returncode=status, wait=lambda timeout=None: status)

    def stand_in(command, *, check=False, **_options):
        status = 0
        if command[2:4] == ["-m", "venv"]:
            python = Path(command[4]) / "Scripts" / "python.exe"
            python.parent.mkdir(parents=True)
            python.write_bytes(rebuilt)
            steps.append("venv")
        elif command[2:4] == ["-m", "pip"]:
            if Path(command[0]).read_bytes() == rebuilt and command[-2:] == ["-r", str(launch.LOCK)]:
                steps.append("locked install")
        elif launch.SERVE in command:
            image = Path(command[0]).read_bytes()
            steps.append(("serve", command, image))
            status = 97 if image == stale else expected_status
        else:
            status = probe_status(command)
        if status and check:
            raise subprocess.CalledProcessError(status, command)
        return subprocess.CompletedProcess(command, status)

    # Keep Path and pytest on the host's real OS even when exercising Windows on POSIX.
    monkeypatch.setattr(launch, "os", SimpleNamespace(**(vars(os) | {"name": "nt", "rename": rename})))
    monkeypatch.setattr(launch, "subprocess", SimpleNamespace(**(vars(subprocess) | {"run": stand_in})))
    _stand_in_for_managed_probe(launch, monkeypatch, spawn_probe)

    status = launch.bootstrap(argv)

    expected_steps = ["venv", "locked install", ("serve", server_command, expected_image)]
    if (
        status == expected_status
        and steps == expected_steps
        and interpreter.is_file()
        and interpreter.read_bytes() == expected_image
    ):
        return
    if concurrent_install:
        raise AssertionError(
            "Windows bootstrap did not retain the usable concurrent installation "
            "and return the server's nonzero exit status without reinstalling"
        )
    raise AssertionError(
        "Windows bootstrap did not replace the unusable interpreter, install the locked dependencies "
        "and serve once from the replacement during the same startup"
    )


def test_windows_bootstrap_terminates_a_stalled_probe_and_serves_from_the_rebuilt_environment_without_a_server_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled Windows interpreter is terminated so the same start can rebuild and serve."""
    launch = _load_launcher()
    monkeypatch.setattr(launch, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    environment = launch.environment_directory(hashlib.sha256(launch.LOCK.read_bytes()).hexdigest())
    interpreter = launch.interpreter(environment)
    stale, rebuilt = b"stale", b"rebuilt"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_bytes(stale)
    steps = []
    real_popen = subprocess.Popen
    real_spawn = process_module.spawn_managed_process
    real_terminate = process_module.terminate_process_tree
    owned_probes = set()
    # Use the base interpreter directly so the test owns the stalled process on Windows too.
    probe_python = getattr(sys, "_base_executable", None) or sys.executable
    stalled_command = [probe_python, "-I", "-c", "import threading\nthreading.Event().wait()"]

    def require_bounded_timeout(timeout):
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise AssertionError("Windows interpreter probe requires a finite positive timeout")

    def run_stalled_probe(timeout, options):
        child = None

        def capture_child(*args, **kwargs):
            nonlocal child
            child = real_popen(*args, **kwargs)
            return child

        try:
            with monkeypatch.context() as probe_patch:
                probe_patch.setattr(subprocess, "Popen", capture_child)
                subprocess.run(stalled_command, timeout=scaled_time_bound(min(timeout, 0.2)), **options)
        except subprocess.TimeoutExpired:
            assert child is not None and child.poll() is not None, "timed-out interpreter probe was still running"
            steps.append("probe terminated")
            raise
        finally:
            if child is not None and child.poll() is None:
                child.kill()
                child.wait(timeout=scaled_time_bound(5.0))
        raise AssertionError("the stalled interpreter probe returned before timing out")

    def spawn_probe(command, **options):
        assert command == [str(interpreter), "-I", "-c", "pass"]
        if interpreter.read_bytes() == rebuilt:
            def wait_for_rebuilt_probe(timeout=None):
                require_bounded_timeout(timeout)
                return 0

            return SimpleNamespace(returncode=0, wait=wait_for_rebuilt_probe)

        child = real_spawn(stalled_command, **options)
        owned_probes.add(child)
        wait = child.wait
        waiting_for_timeout = True

        def wait_for_stalled_probe(timeout=None):
            nonlocal waiting_for_timeout
            if not waiting_for_timeout:
                return wait(timeout=timeout)
            waiting_for_timeout = False
            require_bounded_timeout(timeout)
            wait(timeout=scaled_time_bound(min(timeout, 0.2)))
            raise AssertionError("the stalled interpreter probe returned before timing out")

        child.wait = wait_for_stalled_probe
        return child

    def terminate_probe(child, *args, **options):
        if isinstance(child, subprocess.Popen) and child in owned_probes:
            real_terminate(child, *args, **options)
            assert child.poll() is not None, "timed-out interpreter probe was still running"
            owned_probes.remove(child)
            steps.append("probe terminated")

    def stand_in(command, *, timeout=None, **options):
        if command[2:4] == ["-m", "venv"]:
            replacement = launch.interpreter(Path(command[4]))
            replacement.parent.mkdir(parents=True)
            replacement.write_bytes(rebuilt)
        elif command[2:4] == ["-m", "pip"]:
            assert Path(command[0]).read_bytes() == rebuilt
            assert command[-2:] == ["-r", str(launch.LOCK)]
            steps.append("locked install")
        elif launch.SERVE in command:
            assert command[0] == str(interpreter) and interpreter.read_bytes() == rebuilt
            assert timeout is None, "the plugin server inherited the interpreter probe timeout"
            steps.append("serve")
        else:
            assert command == [str(interpreter), "-I", "-c", "pass"]
            require_bounded_timeout(timeout)
            if interpreter.read_bytes() == stale:
                run_stalled_probe(timeout, options)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(launch, "subprocess", SimpleNamespace(**(vars(subprocess) | {"run": stand_in})))
    _stand_in_for_managed_probe(launch, monkeypatch, spawn_probe, terminate_probe)

    try:
        status = launch.bootstrap(["mcp-stdio", "--claude-code-plugin"])
    finally:
        for child in owned_probes:
            real_terminate(child, scaled_time_bound(5.0))

    # The first rename collides with the existing environment, provoking a second stale probe.
    assert steps == ["probe terminated", "locked install", "probe terminated", "serve"]
    assert status == 0


def test_windows_bootstrap_reaps_the_redirector_and_its_stalled_interpreter_before_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = _load_launcher()
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    native_windows = os.name == "nt"
    environment = launch.environment_directory(hashlib.sha256(launch.LOCK.read_bytes()).hexdigest())
    redirector = environment / "Scripts" / "python.exe"
    release = tmp_path / "release-probes"
    expired = tmp_path / "probe-stall-expired"
    partial = _partial_beside(environment, os.getpid())
    if native_windows:
        venv.create(environment, with_pip=False, symlinks=False)
        startup = environment / "Lib" / "site-packages" / "sitecustomize.py"
    else:
        startup = tmp_path / "stalled_probe.py"
        redirector.parent.mkdir(parents=True)
        redirector.write_text(
            f'#!/bin/sh\n{shlex.quote(sys.executable)} -I {shlex.quote(str(startup))} "$@" &\nwait "$!"\n', encoding="utf-8",
        )
        redirector.chmod(0o755)

    # Record the pair from inside the interpreter while both processes are alive.
    # The release file lets teardown end a survivor without signalling a reused PID.
    startup.write_text(
        f"""\
import json
import os
import sys
import time
from pathlib import Path

{PUBLISH_ATOMICALLY_SOURCE}
sys.path.insert(0, {str(REPOSITORY_ROOT / 'src')!r})
from agentic_hil.process import process_creation_time, snapshot_process_images

assert sys.orig_argv[-3:] == ['-I', '-c', 'pass'], sys.orig_argv
pid, parent_pid = os.getpid(), os.getppid()
record = {{'child': [pid, process_creation_time(pid)], 'parent': [parent_pid, process_creation_time(parent_pid)]}}
if os.name == 'nt':
    images = {{entry.pid: entry for entry in snapshot_process_images() or ()}}
    if pid in images and parent_pid in images:
        child, parent = images[pid], images[parent_pid]
        record.update(child_image=child.image, parent_image=parent.image,
                      child_parent=child.parent_pid, parent_parent=parent.parent_pid)
directory = Path({str(tmp_path)!r})
publish_atomically(directory / f'probe-{{pid}}-{{time.monotonic_ns()}}.json', json.dumps(record))
deadline = time.monotonic() + {scaled_time_bound(120.0)!r}
while not Path({str(release)!r}).exists():
    if time.monotonic() >= deadline:
        Path({str(expired)!r}).touch()
        break
    time.sleep(0.02)
""",
        encoding="utf-8",
    )

    seen = set()
    steps = []
    first_probe_survived = False
    argv = ["mcp-stdio", "--claude-code-plugin"]

    def running_members(record):
        return [
            pid for pid, created in (record["child"], record["parent"])
            if pid != os.getpid() and created is not None and process_module.process_creation_time(pid) == created
        ]

    def observe_stalled_pair():
        publications = set(tmp_path.glob("probe-*.json")) - seen
        assert len(publications) == 1, "the stalled probe did not publish exactly one process pair"
        (publication,) = publications
        seen.add(publication)
        record = json.loads(publication.read_text(encoding="utf-8"))
        child_pid, child_created = record["child"]
        parent_pid, parent_created = record["parent"]
        assert child_pid != parent_pid and child_created and parent_created, record
        assert parent_pid != os.getpid(), "the scratch interpreter started without a redirector"
        if native_windows:
            assert record.get("child_parent") == parent_pid and record.get("parent_parent") == os.getpid(), record
            assert Path(record["parent_image"]).resolve() == redirector.resolve(), record
            assert not Path(record["child_image"]).resolve().is_relative_to(environment.resolve()), record
        assert not expired.exists(), "a probe reached the fixture's own stall deadline"
        return running_members(record)

    def rename(source, destination):
        if source == environment:
            survivors = observe_stalled_pair()
            assert not survivors, f"the second timed-out probe was still running during stale replacement: {survivors}"
            steps.append("second probe ended")
        os.rename(source, destination)

    def stand_in(command, **options):
        nonlocal first_probe_survived
        if command[2:4] == ["-m", "venv"]:
            assert Path(command[4]) == partial and options.get("check")
            first_probe_survived = bool(observe_stalled_pair())
            if first_probe_survived:
                raise subprocess.CalledProcessError(1, command)
            steps.append("first probe ended")
            if native_windows:
                venv.create(partial, with_pip=False, symlinks=False)
            else:
                replacement = partial / "Scripts" / "python.exe"
                replacement.parent.mkdir(parents=True)
                replacement.symlink_to(sys.executable)
        elif command[2:4] == ["-m", "pip"]:
            assert Path(command[0]) == launch.interpreter(partial)
            assert "--require-hashes" in command and command[-2:] == ["-r", str(launch.LOCK)]
            (partial / "locked-install").touch()
            steps.append("locked install")
        elif launch.SERVE in command:
            assert command == [str(redirector), "-I", "-B", str(launch.THIS_FILE), launch.SERVE, *argv]
            assert (environment / "locked-install").is_file(), "the server did not start from the replacement"
            assert options.get("timeout") is None, "the plugin server inherited the interpreter probe timeout"
            steps.append("serve")
        else:
            assert command == [str(redirector), "-I", "-c", "pass"], command
            return subprocess.run(command, **options)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(launch, "os", SimpleNamespace(**(vars(os) | {"name": "nt", "rename": rename})))
    monkeypatch.setattr(launch, "subprocess", SimpleNamespace(**(vars(subprocess) | {"run": stand_in})))
    monkeypatch.setattr(launch, "_WINDOWS_INTERPRETER_PROBE_TIMEOUT_S", scaled_time_bound(launch._WINDOWS_INTERPRETER_PROBE_TIMEOUT_S))
    try:
        status = launch.bootstrap(argv)
        if status and first_probe_survived:
            raise AssertionError("Windows bootstrap could not recover while a timed-out interpreter probe process was still running")
        assert status == 0, f"Windows bootstrap unexpectedly failed with status {status}"
        assert steps == ["first probe ended", "locked install", "second probe ended", "serve"]
        assert not expired.exists()
    finally:
        release.touch()
        deadline = time.monotonic() + scaled_time_bound(5.0)
        while True:
            survivors = [
                pid for publication in tmp_path.glob("probe-*.json")
                for pid in running_members(json.loads(publication.read_text(encoding="utf-8")))
            ]
            if not survivors:
                break
            assert time.monotonic() < deadline, f"the stalled probe fixture could not release its processes: {survivors}"
            time.sleep(0.02)


def test_plugin_bootstrap_succeeds_with_venv_pip_and_server_stand_ins_that_reject_ambient_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = _load_launcher()
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    wheelhouse = {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(tmp_path / "wheelhouse")}
    server_config = {"AGENTIC_HIL_CONFIG": str(tmp_path / "bench.yaml"), "CLAUDE_CONFIG_DIR": str(tmp_path / "claude")}
    credentials = {"AGENTIC_HIL_BENCH_TOKEN": "fixture-plugin-bench-token", "OPENAI_API_KEY": "fixture-plugin-api-key"}
    for name, value in {**wheelhouse, **server_config, **credentials}.items():
        monkeypatch.setenv(name, value)
    settings_seen: dict[str, dict[str, str | None]] = {}
    refused = []

    def accepts(command: list[str], effective: Mapping[str, str]) -> bool:
        if launch.SERVE in command:
            kind = "server"
        else:
            assert command[2:4] in (["-m", "venv"], ["-m", "pip"])
            kind = command[3]
        settings = {"pip": wheelhouse, "server": server_config}
        settings_seen[kind] = {name: effective.get(name) for name in settings.get(kind, {})}
        if not set(credentials.values()).isdisjoint(effective.values()):
            refused.append(kind)
            return False
        return True

    status, commands = _start_with_stand_ins(launch, monkeypatch, accepts=accepts)

    if refused:
        raise AssertionError("The plugin bootstrap forwarded an unrelated credential to the environment installer or bundled server.")
    assert status == 0
    assert len(commands) == 3
    assert list(settings_seen) == ["venv", "pip", "server"]
    assert settings_seen["pip"] == wheelhouse
    assert settings_seen["server"] == server_config


def test_plugin_bootstrap_forwards_pip_settings_only_to_locked_dependency_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = _load_launcher()
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    pip_settings = {
        "PIP_INDEX_URL": "https://fixture:synthetic-plugin@index.example.invalid/simple",
        "PIP_EXTRA_INDEX_URL": "https://fixture:synthetic-extra@extra.example.invalid/simple",
        "PIP_CLIENT_CERT": "fixture-plugin-client.pem",
        "PIP_KEYRING_PROVIDER": "subprocess",
        "PIP_TIMEOUT": "41",
        "PIP_DEFAULT_TIMEOUT": "42",
        "PIP_RETRIES": "3",
        "PIP_RESUME_RETRIES": "4",
    }
    unrelated = {
        "AGENTIC_HIL_BENCH_TOKEN": "fixture-plugin-bench-token",
        "OPENAI_API_KEY": "fixture-plugin-api-key",
        "UV_INDEX_FIXTURE_1_PASSWORD": "fixture-uv-password",
    }
    for name, value in (pip_settings | unrelated).items():
        monkeypatch.setenv(name, value)
    environments: dict[str, dict[str, str]] = {}

    def observe(command: list[str], effective: Mapping[str, str]) -> bool:
        if launch.SERVE in command:
            stage = "server"
        else:
            assert command[2:4] in (["-m", "venv"], ["-m", "pip"])
            stage = command[3]
        if stage == "pip":
            assert "--require-hashes" in command
            assert command[-2:] == ["-r", str(launch.LOCK)]
        environments[stage] = dict(effective)
        return True

    status, commands = _start_with_stand_ins(launch, monkeypatch, accepts=observe)

    assert status == 0
    assert len(commands) == 3
    assert tuple(environments) == ("venv", "pip", "server")
    if (
        not pip_settings.items() <= environments["pip"].items()
        or any(pip_settings.keys() & environments[stage].keys() for stage in ("venv", "server"))
        or any(unrelated.keys() & effective.keys() for effective in environments.values())
    ):
        raise AssertionError(
            "Only locked pip installation may receive pip index authentication, PIP_TIMEOUT, PIP_DEFAULT_TIMEOUT, "
            "PIP_RETRIES and PIP_RESUME_RETRIES during plugin bootstrap, and unrelated credentials must remain excluded throughout."
        )


@pytest.mark.parametrize("runtime_kind", ["valid", "absent", "empty", "relative", "nonexistent"])
def test_plugin_bootstrap_can_broker_socket_root(
    runtime_kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = _load_launcher()
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    # Use the suite's short per-test sandbox so both filesystem addresses fit.
    temp_root = Path(tempfile.gettempdir())
    runtime_root = temp_root.with_name("run")
    runtime_root.mkdir(mode=0o700)
    monkeypatch.chdir(runtime_root.parent)
    runtime_values = {
        "valid": str(runtime_root),
        "empty": "",
        "relative": runtime_root.name,
        "nonexistent": str(temp_root.with_name("missing")),
    }
    if runtime_kind == "absent":
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    else:
        monkeypatch.setenv("XDG_RUNTIME_DIR", runtime_values[runtime_kind])

    server_environments: list[dict[str, str]] = []

    def capture_server(command: list[str], effective: Mapping[str, str]) -> bool:
        if launch.SERVE in command:
            server_environments.append(dict(effective))
        return True

    status, _ = _start_with_stand_ins(launch, monkeypatch, accepts=capture_server)
    assert status == 0
    (server_environment,) = server_environments
    with monkeypatch.context() as server:
        server.setattr(os, "environ", server_environment)
        server.setattr(tempfile, "tempdir", None)
        endpoint = canbroker.endpoint_address("bench", tmp_path)

    if os.name == "nt":
        assert endpoint.startswith(r"\\.\pipe\agentic-hil-can-")
    elif runtime_kind == "valid":
        if Path(endpoint).parent.parent != runtime_root:
            raise AssertionError("The plugin-launched CAN broker did not select the valid XDG_RUNTIME_DIR for its socket.")
    else:
        assert Path(endpoint).parent.parent == temp_root


@pytest.mark.parametrize("state", ["absent", "ready"])
def test_a_start_removes_the_partial_environment_of_an_ended_start_and_keeps_a_running_ones(
    state: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start removes the partial environment of a start that has ended, and leaves a running start's alone.

    The start under test is the next one after both starts. It either builds the environment
    (`absent`) or finds it ready (`ready`), so the sweep is shown on both paths. The running start
    is a child process the test keeps alive; the ended start is a child that has exited and been
    reaped. The running child is ended by its own handle in `finally`.
    """
    launch = _load_launcher()
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    environment = launch.environment_directory(hashlib.sha256(launch.LOCK.read_bytes()).hexdigest())
    environment.parent.mkdir(parents=True)
    if state == "ready":
        ready_interpreter = launch.interpreter(environment)
        ready_interpreter.parent.mkdir(parents=True)
        ready_interpreter.write_text("", encoding="utf-8")

    # The running child is started first, so its pid cannot be one the ended child has already had.
    running_lifetime = scaled_time_bound(RUNNING_CHILD_LIFETIME_S)
    running = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({running_lifetime})"])
    try:
        if not process_is_running(running.pid):
            raise AssertionError("the child standing in for a running start had already ended")
        running_partial = _partial_beside(environment, running.pid)
        running_partial.mkdir()
        (running_partial / "marker").write_text("a running start's partial environment", encoding="utf-8")

        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait(timeout=scaled_time_bound(PARTIAL_CHILD_WAIT_S))
        if process_is_running(ended.pid):
            raise AssertionError("the child standing in for an ended start was still running")
        ended_partial = _partial_beside(environment, ended.pid)
        ended_partial.mkdir()
        (ended_partial / "marker").write_text("an ended start's partial environment", encoding="utf-8")

        status, commands = _start_with_stand_ins(launch, monkeypatch)
        interpreter = launch.interpreter(environment)
        if status not in (0, None):
            raise AssertionError("a start beside leftover partial environments did not run the server")
        if [command[0] for command in commands if launch.SERVE in command] != [str(interpreter)]:
            raise AssertionError("a start beside leftover partial environments did not serve from the environment's interpreter")
        if not (running_partial / "marker").is_file():
            raise AssertionError("a start removed the partial environment of a start that was still running")
        if ended_partial.exists():
            raise AssertionError("a start left the partial environment of an ended start beside its environment")
    finally:
        if running.poll() is None:
            running.kill()
        running.wait(timeout=scaled_time_bound(PARTIAL_CHILD_WAIT_S))


def test_a_first_start_without_a_data_directory_builds_the_environment_and_serves_from_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first start whose data directory does not exist yet builds the environment and serves from it.

    The sweep runs before the first install and must not fail on a parent directory that is not
    there yet. The environment is built as before: a venv under this start's own partial name, the
    locked wheels installed with hashes required and binaries only, renamed into place, and the
    server run from the environment's interpreter. No partial directory is left beside it.
    """
    launch = _load_launcher()
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    environment = launch.environment_directory(hashlib.sha256(launch.LOCK.read_bytes()).hexdigest())
    own_partial = _partial_beside(environment, os.getpid())

    status, commands = _start_with_stand_ins(launch, monkeypatch)

    interpreter = launch.interpreter(environment)
    venv = [command for command in commands if command[2:4] == ["-m", "venv"]]
    pip = [command for command in commands if command[2:4] == ["-m", "pip"]]
    served_from = [command[0] for command in commands if launch.SERVE in command]
    if status not in (0, None):
        raise AssertionError("a first start without a data directory did not run the server")
    if [command[:5] for command in venv] != [[sys.executable, "-I", "-m", "venv", str(own_partial)]]:
        raise AssertionError("a first start did not build its venv beside the environment under its own partial name")
    locked = pip[0] if len(pip) == 1 else []
    installed_as_locked = bool(
        locked
        and locked[0] == str(launch.interpreter(own_partial))
        and "--require-hashes" in locked
        and "--only-binary" in locked
        and locked[locked.index("--only-binary") + 1] == ":all:"
        and locked[-2:] == ["-r", str(launch.LOCK)]
    )
    if not installed_as_locked:
        raise AssertionError("a first start did not install the locked wheels with hashes required and binaries only")
    if not interpreter.is_file():
        raise AssertionError("a first start did not leave a working interpreter in the environment")
    if served_from != [str(interpreter)]:
        raise AssertionError("a first start did not serve from the environment's interpreter")
    leftovers = [entry.name for entry in environment.parent.iterdir() if ".partial-" in entry.name]
    if leftovers:
        raise AssertionError("a first start left a partial environment beside its environment")
