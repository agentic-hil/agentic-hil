"""Acceptance checks for issue #970: a user who installs the plugin without Agentic HIL yet.

The plugin ships the skill and registers no MCP server, so a user who does not have
the package needs the installer line before any tool exists. These checks read the
two documents that tell that user so: the shared skill section, in both of its
copies, and the README passage about the plugin marketplace.
"""

from __future__ import annotations

from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

PLUGIN_SKILL = REPOSITORY_ROOT / "plugins" / "agentic-hil" / "skills" / "agentic-hil" / "SKILL.md"
PACKAGED_SKILL = REPOSITORY_ROOT / "src" / "agentic_hil" / "skills" / "agentic-hil" / "SKILL.md"
README = REPOSITORY_ROOT / "README.md"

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


def _gives_the_install_line(text: str) -> bool:
    """Whether the shared section tells the two cases apart and gives each its step.

    The section checks `agentic-hil --version` first. When the server is not installed,
    the not-installed branch gives both installer lines and then a restart or a new
    session. When it is installed but not loaded, that branch asks for a restart and
    gives no installer line.
    """
    section = _section(text)
    if VERSION_CHECK not in section or INSTALLED_LABEL not in section or NOT_INSTALLED_LABEL not in section:
        return False
    if section.find(VERSION_CHECK) >= min(section.find(INSTALLED_LABEL), section.find(NOT_INSTALLED_LABEL)):
        return False
    absent = _branch(section, NOT_INSTALLED_LABEL)
    located = {line: absent.find(line) for line in INSTALL_LINES}
    if min(located.values()) == -1:
        return False
    tail = absent[max(at + len(line) for line, at in located.items()) :].lower()
    if not any(word in tail for word in RESTART_WORDS):
        return False
    installed = _branch(section, INSTALLED_LABEL)
    return "restart" in installed.lower() and not any(line in installed for line in INSTALL_LINES)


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


def test_the_skill_sends_a_machine_without_agentic_hil_to_the_install_line() -> None:
    """A plugin user with no package installed has no server to restart into.

    The section is shared by the plugin copy and the packaged copy, so both must tell
    the two cases apart: the installer line for a machine without the package, and a
    restart for a server that is installed but not loaded yet.
    """
    # Both copies are read before either is judged, so each declared document is read
    # in this call even when the first copy already fails.
    copies = (PLUGIN_SKILL.read_text(encoding="utf-8"), PACKAGED_SKILL.read_text(encoding="utf-8"))
    if not all(_gives_the_install_line(text) for text in copies):
        raise AssertionError("the skill does not give a machine without Agentic HIL the install line")


def test_the_readme_plugin_passage_states_the_skills_steps() -> None:
    """The README paragraph about the plugin marketplace states the same steps as the skill.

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
