"""Acceptance checks for issue #970: a user who installs the plugin without Agentic HIL yet.

The plugin ships the skill and registers no MCP server, so a user who does not have
the package needs installation guidance before any tool exists. These checks cover
the two skill copies, the plugin README, and the repository README.
"""

from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

import pytest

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


def _section(text: str) -> str:
    """The shared skill section, from its heading to the next level-two heading; empty if absent."""
    start = text.find(REACH_HEADING)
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


PLUGIN_LAUNCHER_VARIABLE = "AGENTIC_HIL_LAUNCHER"
PLUGIN_LAUNCHER = "claude-code-plugin"
USER_REGISTRATION = {"type": "stdio", "command": "/opt/agentic-hil/bin/agentic-hil", "args": ["mcp-stdio"]}
INITIALIZE = (
    '{"jsonrpc": "2.0", "id": 1, "method": "initialize", '
    '"params": {"protocolVersion": "2025-06-18", "capabilities": {}, '
    '"clientInfo": {"name": "plugin-route-test", "version": "0"}}}\n'
)


def _serve_one_handshake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    launcher: str | None,
    registration: dict | None,
) -> tuple[int, str, str]:
    """Run the stdio server in this process on one initialize request; return its status and both streams.

    The home is the isolated one from tests/conftest.py, so the user configuration
    written here belongs to this test alone.
    """
    from agentic_hil.cli import run_mcp_stdio

    if registration is not None:
        (Path.home() / ".claude.json").write_text(json.dumps({"mcpServers": {"agentic-hil": registration}}), encoding="utf-8")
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
    status = run_mcp_stdio()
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
    and the user would have two working Agentic HIL servers. The plugin launch marker
    makes the plugin's server defer: it writes one JSON line that names the user
    configuration to stderr, exits 0 and never answers initialize.
    """
    status, stdout, stderr = _serve_one_handshake(tmp_path, monkeypatch, launcher=PLUGIN_LAUNCHER, registration=USER_REGISTRATION)

    if stdout:
        raise AssertionError("the plugin-launched server answered the MCP handshake beside a user-level registration")
    assert status == 0
    deferred = [document for document in _stderr_documents(stderr) if document.get("deferred") is True]
    assert deferred, stderr
    assert ".claude.json" in json.dumps(deferred[0]), deferred[0]


def test_without_the_plugin_marker_the_server_answers_beside_a_user_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that is not the plugin's keeps answering, whatever user registration exists."""
    _, stdout, _ = _serve_one_handshake(tmp_path, monkeypatch, launcher=None, registration=USER_REGISTRATION)

    assert _answers_the_handshake(stdout), stdout


def test_the_plugin_marker_without_a_user_registration_answers_the_handshake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With no user registration the plugin's server is the only Agentic HIL server, so it answers."""
    _, stdout, _ = _serve_one_handshake(tmp_path, monkeypatch, launcher=PLUGIN_LAUNCHER, registration=None)

    assert _answers_the_handshake(stdout), stdout
