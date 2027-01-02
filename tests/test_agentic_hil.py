from __future__ import annotations

import ast
import hashlib
import importlib.util
import inspect
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

import pytest
import support
import yaml
from conftest import (
    DEFAULT_TEST_PERMISSIONS,
    ESPTOOL_COM_PORTS_YAML,
    FAKE_OPENOCD,
    FAKE_OPENOCD_NO_TARGET,
    FAKE_STLINK,
    FAKE_STLINK_HALT_UNCONFIRMED,
    FAKE_STLINK_UNCONFIRMED,
    read_the_release_index,
    write_authoritative_config,
    write_config,
)
from fixtures import fake_openocd
from parameter_rows import check_parameter_rows, combine_parameter_rows, parameter_rows
from support import (
    PUBLISH_ATOMICALLY_SOURCE,
    publish_atomically,
    read_when_published,
    scaled_time_bound,
    trusted_launcher,
)

from agentic_hil import __version__
from agentic_hil import process as process_module
from agentic_hil.artifacts import ArtifactManager
from agentic_hil.backends import openocd as openocd_backend
from agentic_hil.backends.common import CompletedCommand, command_for_log
from agentic_hil.backends.pyocd import parse_pyocd_probes
from agentic_hil.backends.stlink import stlink_empty_result, stlink_probe_ids
from agentic_hil.can import CanFrame, ProcessCanAdapterSession, open_python_can_adapter
from agentic_hil.cli import (
    _posix_filesystem_path,
    _smooth_user_permissions,
    _verify_mcp_command_startup,
    build_parser,
    debugger_probes,
    doctor,
    entrypoint,
    init_config,
    init_project,
    initialized_config_path,
    install_agent,
    install_skill,
    is_agentic_hil_setup_skill,
    load_cli_authoritative_config,
    mcp_config,
    mcp_server_command,
    register_agent_mcp,
    resolve_skill_agent,
    restrict_agent_write_access,
    schema,
    setup_project,
    skill_version,
    test_schema,
    uninstall_agent_integration,
    upgrade_installation,
)
from agentic_hil.comports import ComPortService
from agentic_hil.config import (
    CONFIG_ENV,
    ConfigError,
    authoritative_config_target,
    config_schema,
    debugger_is_placeholder,
    is_user_private_group,
    load_authoritative_config,
    load_config,
    project_config_directory,
    project_config_path,
    tighten_launcher_write_access,
    untrusted_launcher_directory,
    untrusted_launcher_file,
    user_file_lock_path,
    user_state_root,
    vetted_persistent_executable,
)
from agentic_hil.gdbmi import intel_hex_record
from agentic_hil.mcp import (
    MCP_PROTOCOL_VERSION,
    MCP_TOOL_NAMES,
    MCP_TOOLS,
    SERVER_INSTRUCTIONS,
    UNPROVISIONED_SERVER_INSTRUCTIONS,
    handle_mcp_message,
)
from agentic_hil.process import ProcessImage, spawn_managed_process, terminate_process_tree
from agentic_hil.report import logs_directory
from agentic_hil.tools import AgenticHILToolService, UnprovisionedToolService, listing_board_tool
from agentic_hil.types import CURRENT_CONFIG_VERSION

# One Nucleo's virtual COM port, exactly as pyserial reports it on a Linux host:
# the ST-Link's own USB vendor and product ids, and the serial the probe
# published, which is the string OpenOCD's `adapter serial` takes. The probe
# listing on an OpenOCD bench is read out of a reading shaped like this one.
NUCLEO_VCP_PORT: dict = {
    "device": "/dev/ttyACM0",
    "name": "ttyACM0",
    "description": "STM32 STLink - ST-Link VCP Ctrl",
    "manufacturer": "STMicroelectronics",
    "product": "STM32 STLink",
    "serial_number": "066BFF505050505050505050",
    "vid": 0x0483,
    "pid": 0x374B,
    "stable_device": "/dev/serial/by-id/usb-STMicroelectronics_STM32_STLink_066BFF505050505050505050-if02",
}


def mcp_tool_call(service: AgenticHILToolService, name: str, arguments: dict | None = None) -> dict:
    response = handle_mcp_message(
        {"jsonrpc": "2.0", "id": name, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}},
        service,
    )
    assert isinstance(response, dict)
    return response["result"]["structuredContent"]


def test_init_config_writes_a_deterministic_external_config_that_grants_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    config_path = initialized_config_path(workspace)

    result = init_config()

    assert result["ok"] is True, json.dumps(result)
    assert result["path"] == str(config_path)
    config_text = config_path.read_text(encoding="utf-8")
    assert f"workspace_root: {json.dumps(str(workspace.resolve()))}" in config_text
    # Born on the read-free model: reading has no key to set, so every
    # permission line a fresh config carries is about writing, and since
    # 0.8.0 every one of them that grants a capability is granted, so the
    # bench this writes is workable without anybody opening it.
    assert f"version: {CURRENT_CONFIG_VERSION}\n" in config_text
    assert "allow_probe: " not in config_text
    assert "allow_flash: true" in config_text
    assert "allow_reset: true" in config_text
    assert "allow_upload: true" in config_text
    assert "allow_config_permissions_write: true" in config_text
    # The two exceptions, and the reason the bench above is workable: either one
    # true refuses flash_firmware on that probe, and neither has a tool behind it
    # to trade for that.
    assert "allow_raw_debugger_commands: false" in config_text
    assert "allow_mass_erase: false" in config_text
    # And nothing else in the file it wrote is off, whatever the key is called: a
    # generation decides the permission state completely rather than half.
    document = yaml.safe_load(config_text)

    def denied(node: object, prefix: str = "") -> list[str]:
        if not isinstance(node, dict):
            return []
        found: list[str] = []
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if str(key).startswith("allow_") and value is not True:
                found.append(path)
            found += denied(value, path)
        return found

    assert denied(document) == [
        "debuggers.dut.permissions.allow_raw_debugger_commands",
        "debuggers.dut.permissions.allow_mass_erase",
    ]
    assert initialized_config_path(workspace) == config_path


def test_setup_runs_all_steps_in_one_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    home = Path.home()
    command = _trusted_test_mcp_command(monkeypatch)
    config_path = project_config_path(workspace)
    assert not config_path.exists(), "setup must bootstrap before any project config exists"

    real_which = shutil.which
    monkeypatch.setattr("agentic_hil.upgrade.shutil.which", lambda name: None if name == "claude" else real_which(name))

    result = setup_project(agent="claude-code")

    assert result["ok"] is True, result
    assert result["steps"]["config"]["ok"] is True
    assert result["steps"]["skill_install"]["ok"] is True
    assert result["steps"]["mcp_config"]["ok"] is True
    # Nothing is attached on this host, so the file this command just wrote
    # describes a bench with no hardware behind it. `doctor` says so rather than
    # reporting green (#433), and `setup` keeps the file anyway: rolling back the
    # documented outcome of the documented first command would be the worse of
    # the two answers.
    assert result["steps"]["doctor"]["ok"] is False
    assert result["steps"]["doctor"]["unhealthy"] == ["bench_binding"]
    assert result["steps"]["doctor"]["bench_binding"]["ok"] is False
    # MCP registration is USER-level, never written into the (untrusted) repo.
    assert not (workspace / ".mcp.json").exists()
    claude_json = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert "agentic-hil" in claude_json["mcpServers"]
    assert claude_json["mcpServers"]["agentic-hil"]["command"] == command
    assert (home / ".claude" / "skills" / "agentic-hil" / "SKILL.md").is_file()
    assert config_path.is_file()
    # This run wrote a registration, so the session that ran it is looking at
    # tools that cannot appear until it restarts, and the result says so.
    assert result["restart_required"] is True
    assert "Claude Code" in result["restart_notice"]


def _one_attached_stlink(monkeypatch: pytest.MonkeyPatch) -> None:
    """One ST-Link on this host, seen through the real discovery path.

    Only the two ST-Link processes and the host's port inventory are replaced,
    so enumeration, selection and the COM correlation all run for real. The
    autouse fixture that hides this machine's own toolchain is what every other
    test in this file leaves in place, which is why a setup here normally finds
    nothing at all."""

    def fake_spawn(command: list[str], cwd: str, timeout_s: float) -> CompletedCommand:
        listing = "ST-LINK SN : STLINK123\n"
        return CompletedCommand(listing if "-l" in command else f"{listing}Device name : STM32F446RE\n", "", 0, False, False)

    monkeypatch.setattr("agentic_hil.bootstrap.find_stm32_programmer_cli", lambda: FAKE_STLINK.as_posix())
    monkeypatch.setattr("agentic_hil.bootstrap.spawn_command", fake_spawn)
    monkeypatch.setattr(
        "agentic_hil.bootstrap.list_available_com_ports",
        lambda tool: {"ok": True, "tool": tool, "ports": [{"device": "COM7", "serial_number": "STLINK123"}]},
    )


def _no_attached_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """STM32CubeProgrammer is on this host and enumerates no ST-Link.

    This is the one discovery result "No attached bench was found" describes: the
    programmer ran, listed zero probes and said so, which discovery reports as
    `adapter_not_found`. The autouse fixture hides the toolchain by default, so a
    test that wants the empty-bench result rather than a missing-tool one has to
    hand discovery a programmer that answers."""

    def fake_spawn(command: list[str], cwd: str, timeout_s: float) -> CompletedCommand:
        return CompletedCommand("No ST-LINK detected\n", "", 0, False, False)

    monkeypatch.setattr("agentic_hil.bootstrap.find_stm32_programmer_cli", lambda: FAKE_STLINK.as_posix())
    monkeypatch.setattr("agentic_hil.bootstrap.spawn_command", fake_spawn)
    monkeypatch.setattr(
        "agentic_hil.bootstrap.list_available_com_ports",
        lambda tool: {"ok": True, "tool": tool, "ports": []},
    )


def _two_attached_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two ST-Links on this host, which discovery refuses to choose between.

    A bench that is attached -- two of it -- so the placeholder written here is
    not one an operator should be told to plug a board in for; discovery reports
    it as `ambiguous_hardware`."""

    def fake_spawn(command: list[str], cwd: str, timeout_s: float) -> CompletedCommand:
        return CompletedCommand("ST-LINK SN : STLINK111\nST-LINK SN : STLINK222\n", "", 0, False, False)

    monkeypatch.setattr("agentic_hil.bootstrap.find_stm32_programmer_cli", lambda: FAKE_STLINK.as_posix())
    monkeypatch.setattr("agentic_hil.bootstrap.spawn_command", fake_spawn)
    monkeypatch.setattr(
        "agentic_hil.bootstrap.list_available_com_ports",
        lambda tool: {"ok": True, "tool": tool, "ports": []},
    )


def test_setup_headline_names_a_discovery_failure_that_is_not_an_absent_bench(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#416, refined: not every placeholder means the bench is absent.

    The default run here has neither STM32CubeProgrammer nor OpenOCD -- the
    autouse fixture hides both -- so discovery fails with `debugger_not_found`,
    a missing tool and not a missing board. The headline used to answer every such failure with "No
    attached bench was found", telling an operator to plug in a board that may
    already be there. It now names what discovery reported, so a green run's most
    prominent line agrees with the reason its `config` step carries."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)

    result = setup_project(agent="claude-code")

    assert result["ok"] is True, result
    assert result["steps"]["config"]["hardware_discovery"]["error_type"] == "debugger_not_found"
    assert result["steps"]["config"]["summary"].startswith(
        "Hardware discovery did not configure a bench (Neither STM32CubeProgrammer's CLI (STM32_Programmer_CLI) nor "
        "OpenOCD (openocd) was found on this host"
    )
    # `startswith`, because a run that registered an MCP server appends the
    # restart notice to this same field; what is pinned is the headline itself.
    assert result["summary"].startswith(
        "Agentic HIL project set up. Hardware discovery did not configure a bench "
        "(Neither STM32CubeProgrammer's CLI (STM32_Programmer_CLI) nor OpenOCD (openocd) was found on this host"
    )
    # And it does not tell an operator their attached toolchain's board is gone.
    assert "No attached bench was found" not in result["summary"]
    # The nested config step's first next step is matched to the reason too:
    # install the toolchain, not attach a board.
    first_step = result["steps"]["config"]["next_steps"][0]
    assert "OpenOCD is the smaller of the two" in first_step
    assert "Attach the bench" not in first_step


def test_setup_headline_reserves_absent_bench_for_the_empty_probe_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one failure "No attached bench was found" is allowed to describe.

    A programmer that ran and listed no probe is `adapter_not_found`, and there
    the friendly wording is exactly right: attach the board. It stays reserved
    for that result so it means something when it appears."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)
    _no_attached_probe(monkeypatch)

    result = setup_project(agent="claude-code")

    assert result["ok"] is True, result
    assert result["steps"]["config"]["hardware_discovery"]["error_type"] == "adapter_not_found"
    assert result["summary"].startswith(
        "Agentic HIL project set up. No attached bench was found, so the project configuration written is the placeholder."
    )


def test_setup_headline_over_two_probes_does_not_report_an_absent_bench(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two attached probes are the sharpest case: the bench is doubly present.

    `ambiguous_hardware` writes a placeholder because discovery will not choose a
    board, not because none is there, so the headline names that reason rather
    than sending the operator to plug in what is plugged in twice. The first next
    step is matched to the same reason: it asks the operator to name one of the
    attached probes, not to attach one."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)
    _two_attached_probes(monkeypatch)

    result = setup_project(agent="claude-code")

    assert result["ok"] is True, result
    assert result["steps"]["config"]["hardware_discovery"]["error_type"] == "ambiguous_hardware"
    assert result["summary"].startswith(
        "Agentic HIL project set up. Hardware discovery did not configure a bench "
        "(More than one ST-Link probe is attached; discovery will not choose a board), "
        "so the project configuration written is the placeholder."
    )
    assert "No attached bench was found" not in result["summary"]
    # The remedy is matched too: name one of the probes that is attached, not
    # attach a board. The two-probe case is where "attach the bench" would be
    # most plainly wrong.
    first_step = result["steps"]["config"]["next_steps"][0]
    assert "adopt-hardware --probe-id" in first_step
    assert "Attach the bench" not in first_step


def test_setup_headline_over_a_discovered_bench_is_the_plain_sentence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other side of the same clause: a run that found a board says nothing.

    The clause is a finding, so it may not become standing text on exactly the
    runs the README is describing."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)
    _one_attached_stlink(monkeypatch)

    result = setup_project(agent="claude-code")

    assert result["steps"]["config"]["hardware_discovery"]["ok"] is True
    assert result["steps"]["config"]["summary"].startswith("Attached hardware was discovered and configured")
    assert result["summary"].startswith("Agentic HIL project set up.")
    assert "placeholder" not in result["summary"]


def test_setup_force_preserves_existing_authoritative_config_byte_for_byte(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)
    assert init_config()["ok"] is True
    config_path = initialized_config_path(workspace)
    before = config_path.read_bytes()

    result = setup_project(agent="claude-code", force=True)

    assert result["ok"] is True, result
    assert result["steps"]["config"]["skipped"] is True
    assert config_path.read_bytes() == before
    # And the headline says nothing about placeholders. A kept file is not this
    # run's to describe: it was never read for a bench, and calling it a
    # placeholder would be a claim about somebody else's configuration.
    assert result["summary"].startswith("Agentic HIL project set up.")
    assert "placeholder" not in result["summary"]


def test_setup_rolls_back_new_config_skill_registration_and_mcp_config_on_late_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentic_hil import cli as cli_module

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)
    real_register = cli_module.register_agent_mcp

    def write_then_fail(*args: object, **kwargs: object) -> dict:
        written = real_register(*args, **kwargs)
        assert written["ok"] is True
        return {"ok": False, "error_type": "injected_failure", "summary": "late MCP failure"}

    monkeypatch.setattr("agentic_hil.cli.register_agent_mcp", write_then_fail)
    config_path = initialized_config_path(workspace)
    skill_path = Path.home() / ".codex" / "skills" / "agentic-hil" / "SKILL.md"
    agents_path = Path.home() / ".codex" / "AGENTS.md"
    mcp_path = Path.home() / ".codex" / "config.toml"

    result = setup_project(agent="codex")

    assert result["ok"] is False
    assert result["rollback"]["ok"] is True
    assert not config_path.exists()
    assert not skill_path.exists()
    assert not agents_path.exists()
    assert not mcp_path.exists()


def test_setup_keeps_a_skill_it_did_not_install_and_says_so(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollback undoes setup's own writes, not a command that already succeeded.

    Measured: a model ran the documented `skill-install` first and `setup`
    second, setup refused the operator's config exactly as it should, and the
    skill from the earlier command survived. Removing it would mean setup
    undoing work it never did; saying nothing would leave a skill pointing
    hardware work at tools no longer registered.
    """
    from agentic_hil import cli as cli_module

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)
    assert install_skill("codex")["ok"] is True
    skill_path = Path.home() / ".codex" / "skills" / "agentic-hil" / "SKILL.md"
    before = skill_path.read_bytes()
    real_register = cli_module.register_agent_mcp

    def write_then_fail(*args: object, **kwargs: object) -> dict:
        real_register(*args, **kwargs)
        return {"ok": False, "error_type": "injected_failure", "summary": "late MCP failure"}

    monkeypatch.setattr("agentic_hil.cli.register_agent_mcp", write_then_fail)

    result = setup_project(agent="codex")

    assert result["ok"] is False
    assert result["rollback"]["ok"] is True
    assert skill_path.read_bytes() == before
    assert result["left_behind"]["skill"] == str(skill_path)
    assert str(skill_path) in result["left_behind"]["next_step"]
    assert not initialized_config_path(workspace).exists()


def test_doctor_reports_an_editable_installation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An editable install points the gate at a tree that can change under it.

    Measured: two models fell back to `uv tool install --editable` after pip
    refused, and nothing in the product said a word about it.
    """
    from agentic_hil.cli import _doctor_installation_report

    class Editable:
        def read_text(self, name: str) -> str:
            assert name == "direct_url.json"
            return json.dumps({"url": "file:///workspace/source", "dir_info": {"editable": True}})

    monkeypatch.setattr("importlib.metadata.distribution", lambda name: Editable())

    report = _doctor_installation_report()

    assert report["editable"] is True
    assert "reinstall it" in report["summary"]
    assert report["package_path"].endswith("agentic_hil")


def test_doctor_calls_a_copied_installation_what_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentic_hil.cli import _doctor_installation_report

    class Copied:
        def read_text(self, name: str) -> str:
            return json.dumps({"url": "file:///tmp/agentic_hil-0.4.0.tar.gz"})

    monkeypatch.setattr("importlib.metadata.distribution", lambda name: Copied())

    report = _doctor_installation_report()

    assert report["editable"] is False
    assert "summary" not in report


# The four subprocesses one `agentic-hil upgrade` can run, and canned answers
# for each. The resolution query is first and is the one that decides whether
# any of the others happen at all: pip's own `--dry-run --report -`, whose
# `install` list is empty exactly when pip would install nothing.
PIP_UPGRADE_COMMAND = [sys.executable, "-m", "pip", "install", "--upgrade", "agentic-hil"]
UV_PIP_UPGRADE_COMMAND = ["uv.exe", "pip", "install", "--python", sys.executable, "--upgrade", "agentic-hil"]
PIP_WOULD_INSTALL_NOTHING = subprocess.CompletedProcess[str]([], 0, json.dumps({"version": "1", "install": []}), "")
PIP_WOULD_INSTALL_A_RELEASE = subprocess.CompletedProcess[str]([], 0, json.dumps({"version": "1", "install": [{"metadata": {"name": "agentic-hil", "version": "9.9.9"}}]}), "")
UV_PIP_WOULD_CHANGE_NOTHING = subprocess.CompletedProcess[str]([], 0, "Resolved 8 packages in 12ms\nChecked 8 packages in 1ms\nWould make no changes\n", "")
MANAGER_INSTALLED = subprocess.CompletedProcess[str]([], 0, "installed\n", "")
AGENT_INSTALL_DONE = subprocess.CompletedProcess[str]([], 0, json.dumps({"ok": True, "steps": {"skill_install": {"ok": True}, "mcp_config": {"ok": True}}}), "")


def _version_answer(version: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess[str]([], 0, f"{version}\n", "")


def _recording_manager(
    monkeypatch: pytest.MonkeyPatch,
    *,
    answers: dict[str, subprocess.CompletedProcess[str]],
    manager: str = "pip",
    command: list[str] | None = None,
) -> list[tuple[list[str], str | None]]:
    """Every subprocess this upgrade runs, recorded, with one canned answer per kind.

    The kinds are `resolution` (the non-mutating `--dry-run` query),
    `install` (the one command that can replace this installation),
    `version` (the import check) and `agent-install` (the refresh). A kind with
    no answer fails the test where it is run rather than defaulting to
    something, which is what lets a test assert that a mutating command was
    never reached by simply not offering an answer for it.
    """
    calls: list[tuple[list[str], str | None]] = []

    def kind_of(invoked: list[str]) -> str:
        if "--dry-run" in invoked:
            return "resolution"
        if invoked[-1] == "--version":
            return "version"
        if "agent-install" in invoked:
            return "agent-install"
        return "install"

    def run(invoked: list[str], *, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        calls.append((invoked, cwd))
        kind = kind_of(invoked)
        if kind not in answers:
            pytest.fail(f"the upgrade ran a {kind} subprocess it was not supposed to reach: {invoked}")
        return answers[kind]

    monkeypatch.setattr("agentic_hil.upgrade._upgrade_command", lambda: (manager, command or PIP_UPGRADE_COMMAND))
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", list)
    monkeypatch.setattr("agentic_hil.upgrade._run_upgrade_process", run)
    return calls


def _place_agent_skill(agent_id: str) -> Path:
    """The skill file a previous `agentic-hil agent-install` left for this agent."""
    from agentic_hil.cli import _agent_skill_target

    agent = resolve_skill_agent(agent_id)
    assert agent is not None
    target = _agent_skill_target(agent)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# installed by an earlier release\n", encoding="utf-8")
    return target


def test_every_upgrade_child_builds_pyyaml_without_a_compiler(tmp_path: Path) -> None:
    """The installers' PYYAML_FORCE_LIBYAML=0, on the runner every upgrade command goes through.

    `agentic-hil upgrade` runs the same `pip install` and `uv tool upgrade` the
    installers do, so on a Python PyYAML publishes no wheel for it meets the
    same source build, whose optional C extension stops the build on a Windows
    machine without Microsoft C++. Every child gets the switch, the one that
    inherits this environment and the certificate retry that is handed a copy
    of it, an operator's own value wins, and this process's environment is left
    as it was.
    """

    def check_row(_workspace, monkeypatch, operator_setting: str | None, handed_an_environment: bool) -> None:
        from agentic_hil.upgrade import _run_upgrade_process

        if operator_setting is None:
            monkeypatch.delenv("PYYAML_FORCE_LIBYAML", raising=False)
        else:
            monkeypatch.setenv("PYYAML_FORCE_LIBYAML", operator_setting)
        before = dict(os.environ)
        command = [sys.executable, "-c", "import os; print(os.environ.get('PYYAML_FORCE_LIBYAML', 'unset'))"]

        completed = _run_upgrade_process(command, env={**os.environ, "UV_SYSTEM_CERTS": "1"} if handed_an_environment else None)

        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == (operator_setting or "0")
        assert dict(os.environ) == before

    rows = parameter_rows([(None, False), (None, True), ("1", False)], multiple=True, ids=['None-False', 'None-True', '1-False'])
    check_parameter_rows(tmp_path, rows, check_row)


def test_upgrade_uses_running_python_and_refreshes_the_agent_it_had_set_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _place_agent_skill("opencode")
    calls = _recording_manager(
        monkeypatch,
        answers={
            "resolution": PIP_WOULD_INSTALL_A_RELEASE,
            "install": MANAGER_INSTALLED,
            "version": _version_answer("9.9.9"),
            "agent-install": AGENT_INSTALL_DONE,
        },
    )

    result = upgrade_installation(["opencode"])

    assert result["ok"] is True
    assert result["version"] == "9.9.9"
    # Nothing is running out of this installation here, and the restart is asked
    # for because the refresh found an agent host with the server registered.
    assert result["restart_required"] is True
    # The one outcome that may claim an upgrade, and it says which two numbers
    # it moved between rather than asserting movement in the abstract.
    assert result["summary"].startswith(f"Agentic HIL upgraded from {__version__} to 9.9.9 on disk.")
    assert "restart" in result["summary"]
    assert "error_type" not in result
    # The resolution query comes first and is not a command that could replace
    # anything; only then the manager, the import check, and the refresh.
    assert calls[0][0][:3] == [sys.executable, "-m", "pip"] and "--dry-run" in calls[0][0]
    assert calls[1][0] == PIP_UPGRADE_COMMAND
    assert calls[2] == ([sys.executable, "-m", "agentic_hil", "--version"], None)
    assert calls[3][0] == [sys.executable, "-m", "agentic_hil", "agent-install", "--agent", "opencode", "--force", "--json"]
    assert calls[3][1] is not None


def test_upgrade_stops_before_the_agent_refresh_when_the_package_manager_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manager that failed on the network, over an installation that survived it.

    The refresh is not reached, because there is no new package to refresh out
    of, and the result says the installation is intact rather than leaving a
    reader to assume it either way."""
    _place_agent_skill("opencode")
    _recording_manager(
        monkeypatch,
        answers={
            "resolution": PIP_WOULD_INSTALL_A_RELEASE,
            "install": subprocess.CompletedProcess([], 1, "", "network failed"),
            "version": _version_answer(__version__),
        },
    )

    result = upgrade_installation(["opencode"])

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_failed"
    assert result["install"]["stderr"] == "network failed"
    assert result["installation_intact"] is True
    assert result["version"] == __version__
    assert result["restart_required"] is False
    assert "refreshed" not in result


def test_a_manager_failure_that_changed_the_version_on_disk_is_reported_as_half_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed run that replaced files before it stopped is neither of the two it used to be.

    `_failed_upgrade` measures what the installation loads after the manager
    stops. The reported defect was reading any loadable version as intact and
    `was not replaced`: with the manager failed and the on-disk package now a
    different release, that states the opposite of what the probe found. Here the
    post-failure import answers a version other than the running one, so the
    result names both numbers, refuses the restart, and points at the same
    known-good reinstall a broken installation gets.
    """
    from agentic_hil.knowledge import ERROR_CATALOGUE

    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "pip")
    _recording_manager(
        monkeypatch,
        answers={
            "resolution": PIP_WOULD_INSTALL_A_RELEASE,
            "install": subprocess.CompletedProcess([], 1, "", "post-install step failed"),
            "version": _version_answer("9.9.9"),
        },
    )

    result = upgrade_installation(["opencode"])

    assert result["ok"] is False
    assert result["error_type"] == "installation_changed_after_failed_upgrade"
    assert result["installation_intact"] is False
    assert result["changed_on_disk"] is True
    assert result["previous_version"] == __version__
    assert result["version"] == "9.9.9"
    assert result["previous_version"] != result["version"]
    assert result["restart_required"] is False
    assert result["installed_extras"] == ["can"]
    assert "agentic-hil[can]" in result["reinstall_command"]
    assert result["reinstall_command"] in result["summary"]
    assert "9.9.9" in result["summary"] and __version__ in result["summary"]
    assert "was not replaced" not in result["summary"]
    assert result["remediation"] == list(ERROR_CATALOGUE["installation_changed_after_failed_upgrade"].remediation)
    # The refresh is never reached: there is no trustworthy new package to
    # refresh out of, only a half-changed tree the reinstall has to replace.
    assert "refreshed" not in result


# The line `uv tool upgrade` wrote on the reporter's Linux box, beside the exit
# code 0 that was read as success while the installation stayed on 0.7.1.
_UV_EXACT_PIN_HINT = (
    "hint: `agentic-hil` is pinned to `0.7.1` (installed with an exact version pin); "
    "reinstall with `uv tool install agentic-hil@latest` to upgrade to a new version."
)


def _uv_said_nothing_to_upgrade(hint: str = "") -> subprocess.CompletedProcess[str]:
    """The transcript `uv tool upgrade` leaves when it has nothing to install.

    Recorded with uv 0.12.10 on 2026-09-06: stdout is empty, and everything uv
    says, the sentence and whatever hint stands beside it, arrives on stderr
    with one blank line between them. Every fixture in this file goes through
    here, because a fixture that put the sentence on stdout would pin a stream
    placement uv has never used, and a reader narrowed to one stream would keep
    passing against it and fail on a bench instead.
    """
    return subprocess.CompletedProcess([], 0, "", f"Nothing to upgrade\n\n{hint}\n" if hint else "Nothing to upgrade\n")


def _upgrade_reporting(
    monkeypatch: pytest.MonkeyPatch,
    *,
    manager: str,
    command: list[str],
    installed: subprocess.CompletedProcess[str],
    version_after: str,
    resolution: subprocess.CompletedProcess[str] | None = None,
) -> list[list[str]]:
    """Drive one upgrade with a fixed manager outcome and a fixed resulting version.

    `resolution` answers the unpinned `--dry-run` currency query the pin branch
    runs through `_installed_release_is_current`. Only a pin naming the installed
    version reaches it; left None, that query gets the same `installed` outcome as
    the upgrade, which -- carrying no `Would make no changes` -- the currency check
    reads as 'not the newest' and the pin stays reported as a block.
    """
    calls: list[list[str]] = []

    def run(invoked: list[str], *, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(invoked)
        if invoked[-1] == "--version":
            return subprocess.CompletedProcess(invoked, 0, f"{version_after}\n", "")
        if "skill-install" in invoked:
            return subprocess.CompletedProcess(invoked, 0, '{"ok": true}\n', "")
        if "--dry-run" in invoked and resolution is not None:
            return resolution
        return installed

    monkeypatch.setattr("agentic_hil.upgrade._upgrade_command", lambda: (manager, command))
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", list)
    monkeypatch.setattr("agentic_hil.upgrade._run_upgrade_process", run)
    return calls


def test_upgrade_blocked_by_an_exact_pin_names_the_pin_and_keeps_the_extras(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`uv tool upgrade` cannot move an exact pin and exits 0 saying so on stderr.

    The reported defect in one result: `previous_version` and `version` both
    0.7.1, `ok: true`, `restart_required: true`, and uv's plain-text reason
    passed through unread. The operator restarted onto the same release and
    carried on believing they were on 0.8.0.

    The suggested command has to carry the extras, because uv's own hint does
    not: `agentic-hil@latest` re-resolves the bare distribution and uninstalls
    what `[can]` brought in, which takes CAN support off a bench that has it.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    calls = _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=subprocess.CompletedProcess([], 0, "", _UV_EXACT_PIN_HINT),
        version_after=__version__,
    )

    result = upgrade_installation(["opencode"])

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_blocked_by_pin"
    assert result["restart_required"] is False
    assert result["previous_version"] == __version__
    assert result["version"] == __version__
    assert result["pinned_version"] == "0.7.1"
    assert result["installed_extras"] == ["can"]
    assert result["reinstall_command"] == 'uv tool install "agentic-hil[can]@latest"'
    assert result["install"]["stderr"] == _UV_EXACT_PIN_HINT
    # Nothing was replaced, so refreshing the skills out of it would be work
    # with no effect reported under a result whose content is that nothing moved.
    assert not any("skill-install" in call for call in calls)
    assert any("reinstall_command" in step for step in result["remediation"])
    assert any("agentic-hil@latest" in step for step in result["do_not"])


def _uv_tool_receipt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str) -> Path:
    """A uv tool environment whose receipt says `body`, with this process inside it.

    The receipt sits inside the tool environment, so pointing `sys.prefix` at a
    directory shaped like one is the whole of what the reader needs: nothing
    runs `uv`, and the operator's own installation is never read.
    """
    environment = tmp_path / "uv" / "tools" / "agentic-hil"
    environment.mkdir(parents=True)
    (environment / "uv-receipt.toml").write_text(body, encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(environment))
    return environment


_RECEIPT_WITH_PYTEST = """
[tool]
requirements = [
    { name = "agentic-hil", extras = ["can"] },
    { name = "pytest", specifier = "==9.1.1" },
]
entrypoints = [
    { name = "agentic-hil", install-path = "/bench/.local/bin/agentic-hil" },
]
"""


def _quoted(value: str) -> str:
    """One receipt value as the shell of the host running this suite takes it.

    The same split the printed line makes: PowerShell on Windows, where a
    single-quoted string is literal, and `shlex.quote` everywhere else, which
    leaves a value needing no quotes bare. Written out here rather than imported
    so that the test states the expected shape and does not agree with the code
    by construction.
    """
    return "'" + value.replace("'", "''") + "'" if os.name == "nt" else shlex.quote(value)


def test_the_pin_refusal_keeps_the_with_packages_uv_recorded_beside_this_one(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The reported defect: the promised repair uninstalled what the operator added.

    A uv installation pinned to an exact version and carrying `--with pytest`
    was told `reinstall_command  uv tool install "agentic-hil[can]@latest"`,
    which "clears the pin and keeps the installation's extras". Run verbatim, uv
    answered `Uninstalled 5 packages`, pytest among them. The receipt records
    every `--with` package, so the line carries each one back and the result
    names them beside `installed_extras` rather than leaving the loss to be
    discovered by the next test run.
    """
    _uv_tool_receipt(monkeypatch, tmp_path, _RECEIPT_WITH_PYTEST)
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=subprocess.CompletedProcess([], 0, "", _UV_EXACT_PIN_HINT),
        version_after=__version__,
    )

    result = upgrade_installation([])

    assert result["error_type"] == "upgrade_blocked_by_pin"
    assert result["reinstall_command"] == f'uv tool install --with {_quoted("pytest==9.1.1")} "agentic-hil[can]@latest"'
    assert result["with_packages"] == ["pytest==9.1.1"]
    assert result["installed_extras"] == ["can"]
    # In words, on the line an operator reads first: what running uv's own hint
    # instead of this one costs them.
    assert "pytest==9.1.1" in result["summary"]
    assert "it removes" in result["summary"]
    assert 'uv tool install "agentic-hil@latest"' in result["summary"]


def test_the_pin_refusal_says_whose_words_the_relayed_block_is_before_printing_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """uv's hint was relayed unlabelled and then contradicted several lines later.

    `install.stderr` carries `reinstall with uv tool install agentic-hil@latest`
    in among this program's own fields, reading as advice from here, with the
    Do-not bullet that answers it below the What-to-do list. The words stay,
    because they are the operator's own machine's, and the sentence that says
    whose they are and what following them costs is printed above the block.
    """
    _uv_tool_receipt(monkeypatch, tmp_path, _RECEIPT_WITH_PYTEST)
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=subprocess.CompletedProcess([], 0, "", _UV_EXACT_PIN_HINT),
        version_after=__version__,
    )

    from agentic_hil.humanize import render_result

    result = upgrade_installation([])
    rendered = render_result(result, "upgrade")

    # Still in the document, whole and unedited, for a caller reading --json.
    assert result["install"]["stderr"] == _UV_EXACT_PIN_HINT
    assert "carries uv's own output, printed as uv wrote it and not as advice from here" in result["manager_hint_note"]
    # And on the screen the label comes first, the block after it. Read through
    # the wrapping, which is what puts the sentence on the page in pieces.
    flat = " ".join(rendered.split())
    assert "printed as uv wrote it and not as advice from here" in flat
    assert flat.index("printed as uv wrote it") < flat.index("reinstall with `uv tool install agentic-hil@latest`")


# What uv writes into `python` when an installation was created with an
# explicit interpreter: the absolute path of that interpreter, never a version
# number. Which shape it is is not this file's to decide, and
# tests/container/test_uv_receipt.py asserts it against the real tool on the
# same branch; these fixtures carry the same shape so that the two tiers
# cannot disagree about what a receipt looks like.
_RECORDED_INTERPRETER = "/usr/local/bin/python3.12"


def test_the_pin_refusal_replays_the_interpreter_the_receipt_recorded(tmp_path: Path) -> None:
    """A recorded `--python` is part of the installation, so the line carries it.

    A reinstall without it resolves an interpreter of uv's own choosing, which is
    a different installation wearing the same name.

    Both levels are read, `[tool]` first, because uv moved it: current uv writes
    `python` directly under `[tool]`, and a reader that looked only under
    `[tool.options]` found nothing on such a receipt. Measured on a bench, where
    the printed line carried no `--python` at all while the sentence beside it
    promised to rebuild the installation as it stands.
    """

    def check_row(tmp_path, monkeypatch, body: str) -> None:
        _uv_tool_receipt(monkeypatch, tmp_path, body)
        monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
        _upgrade_reporting(
            monkeypatch,
            manager="uv",
            command=["uv.exe", "tool", "upgrade", "agentic-hil"],
            installed=subprocess.CompletedProcess([], 0, "", _UV_EXACT_PIN_HINT),
            version_after=__version__,
        )

        result = upgrade_installation([])

        assert result["reinstall_command"] == f'uv tool install --python {_quoted(_RECORDED_INTERPRETER)} "agentic-hil@latest"'
        assert result["recorded_python"] == _RECORDED_INTERPRETER
        assert "with_packages" not in result
        assert f"the interpreter {_RECORDED_INTERPRETER} this installation was created with" in result["summary"]

    rows = parameter_rows([
        pytest.param(
            f'[tool]\nrequirements = [{{ name = "agentic-hil" }}]\n\n[tool.options]\npython = "{_RECORDED_INTERPRETER}"\n',
            id="recorded-under-tool-options",
        ),
        pytest.param(
            f'[tool]\npython = "{_RECORDED_INTERPRETER}"\nrequirements = [{{ name = "agentic-hil" }}]\n',
            id="recorded-under-tool-the-way-uv-writes-it-now",
        ),
        pytest.param(
            f'[tool]\npython = "{_RECORDED_INTERPRETER}"\nrequirements = [{{ name = "agentic-hil" }}]\n\n[tool.options]\npython = ""\n',
            id="recorded-under-tool-beside-an-empty-options-entry",
        ),
    ])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_receipt_with_nothing_to_replay_leaves_the_reinstall_line_as_it_was(tmp_path: Path) -> None:
    """The neighbouring behaviour, unchanged, including where the receipt is unreadable.

    A requirement recorded as a git, url or path source does not rebuild into
    the PEP 508 string a `--with` takes, so replaying it would hand the operator
    a line that installs something else. It is left out rather than guessed at,
    and the line stays the one this command always printed.
    """

    def check_row(tmp_path, monkeypatch, body: str) -> None:
        _uv_tool_receipt(monkeypatch, tmp_path, body)
        monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
        _upgrade_reporting(
            monkeypatch,
            manager="uv",
            command=["uv.exe", "tool", "upgrade", "agentic-hil"],
            installed=subprocess.CompletedProcess([], 0, "", _UV_EXACT_PIN_HINT),
            version_after=__version__,
        )

        result = upgrade_installation([])

        assert result["reinstall_command"] == 'uv tool install "agentic-hil[can]@latest"'
        assert "with_packages" not in result
        assert "recorded_python" not in result
        assert "[can]" in result["summary"]

    rows = parameter_rows([
        pytest.param('[tool]\nrequirements = [{ name = "agentic-hil" }]\n', id="nothing-recorded-beside-it"),
        pytest.param('[tool]\nrequirements = [{ name = "agentic-hil" }, { name = "x", git = "https://x" }]\n', id="a-source-this-cannot-respell"),
        pytest.param("this is not toml at all\n", id="a-receipt-that-does-not-parse"),
    ])
    check_parameter_rows(tmp_path, rows, check_row)


@pytest.mark.parametrize(
    ("extras", "receipt", "expected"),
    [
        pytest.param(
            ("can",),
            _RECEIPT_WITH_PYTEST,
            "it removes the [can] extra and everything it installed and the package uv's receipt records beside it (pytest==9.1.1).",
            id="one-extra-and-one-recorded-package",
        ),
        pytest.param(
            ("can", "pyocd"),
            '[tool]\nrequirements = [{ name = "agentic-hil" }, { name = "pytest" }, { name = "ruff" }]\n',
            "it removes the [can], [pyocd] extras and everything they installed and the packages uv's receipt records beside it (pytest, ruff).",
            id="two-extras-and-two-recorded-packages",
        ),
    ],
)
def test_the_sentence_about_uvs_bare_hint_reads_as_a_sentence(
    extras: tuple[str, ...],
    receipt: str,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Measured on a bench, on the ordinary one-extra one-package installation.

    "it removes the [can] extra and everything they installed and pytest": one
    extra with a plural pronoun pointing back at it, and a package name arriving
    at the end of a series with nothing saying what it is. Each loss is a phrase
    that has to read on its own, because they are joined into a series.
    """
    _uv_tool_receipt(monkeypatch, tmp_path, receipt)
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: extras)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=subprocess.CompletedProcess([], 0, "", _UV_EXACT_PIN_HINT),
        version_after=__version__,
    )

    summary = str(upgrade_installation([])["summary"])

    assert expected in summary
    assert "everything they installed and pytest" not in summary


def test_the_rendered_pin_note_prints_the_line_it_tells_the_reader_to_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The reported defect: the only `uv tool install` on the screen was uv's hint.

    The pin note's summary names `reinstall_command` as the line to run, says
    what it carries, and warns against the bare line uv prints beside it. The
    renderer printed `previous_version`, `version`, `manager`, `command` and
    `upgraded_on_disk`, and none of `reinstall_command`, `installed_extras`,
    `with_packages`, `recorded_python`, `pinned_version`, `already_current` or
    `newest_release` -- the last of which TROUBLESHOOTING.md sends a reader to
    look at. So the reader met one runnable command, uv's, under a paragraph
    telling them not to run it.
    """
    _uv_tool_receipt(monkeypatch, tmp_path, _RECEIPT_WITH_PYTEST + f'\n[tool.options]\npython = "{_RECORDED_INTERPRETER}"\n')
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )

    from agentic_hil.humanize import render_result

    result = upgrade_installation([])
    flat = " ".join(render_result(result, "upgrade").split())

    assert str(result["reinstall_command"]) in flat
    assert "installed_extras can" in flat
    assert "with_packages pytest==9.1.1" in flat
    assert f"recorded_python {_RECORDED_INTERPRETER}" in flat
    assert f"pinned_version {__version__}" in flat
    assert "already_current yes" in flat
    assert f"newest_release {__version__}" in flat


def test_the_rendered_note_prints_what_the_reinstall_line_leaves_behind(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """And the two lists that explain the line, which a success never had printed.

    A withdrawn note is `ok: true`, so it is rendered by the upgrade renderer
    rather than by the refusal renderer that dumps every key: what holds the
    installation where it is, and which recorded requirements the line does not
    carry, would otherwise be readable only with `--json`.
    """
    _uv_tool_receipt(
        monkeypatch,
        tmp_path,
        '[tool]\nrequirements = [{ name = "agentic-hil" }, { name = "somepkg", git = "https://example.invalid/x" }]\n'
        '\n[tool.options]\nexclude-newer = "2026-09-01T00:00:00Z"\n',
    )
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "9.9.9")

    from agentic_hil.humanize import render_result

    result = upgrade_installation([])
    flat = " ".join(render_result(result, "upgrade").split())

    assert result["ok"] is True
    assert "newest_release 9.9.9" in flat
    assert "the recorded option `exclude-newer = 2026-09-01T00:00:00Z`" in flat
    assert "somepkg, recorded under git" in flat


def test_a_recorded_marker_is_replayed_rather_than_dropped_in_silence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The reported defect: `--with "pytest; python_version>='3.10'"` vanished.

    uv writes a `marker` member for such a requirement, and the reader accepted
    only `name`, `extras` and `specifier`, so the entry disappeared from
    `reinstall_command` while the summary beside it said the line rebuilds the
    installation as it stands. A marker is part of the requirement a `--with`
    takes, so it is replayed, and the whole value is quoted for the shell the
    line is pasted into rather than dropped into a double-quoted slot.
    """
    _uv_tool_receipt(
        monkeypatch,
        tmp_path,
        '[tool]\nrequirements = [\n'
        '  { name = "agentic-hil" },\n'
        '  { name = "pytest", extras = ["testing"], specifier = ">=8,<9", marker = "python_version >= \'3.10\'" },\n'
        "]\n",
    )
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=subprocess.CompletedProcess([], 0, "", _UV_EXACT_PIN_HINT),
        version_after=__version__,
    )

    result = upgrade_installation([])

    replayed = "pytest[testing]>=8,<9; python_version >= '3.10'"
    assert result["with_packages"] == [replayed]
    assert result["reinstall_command"] == f'uv tool install --with {_quoted(replayed)} "agentic-hil@latest"'
    assert "with_packages_not_replayed" not in result


def test_a_requirement_the_line_cannot_replay_is_named_rather_than_dropped(tmp_path: Path) -> None:
    """Two defects with one answer: the silent drop, and the unquoted interpolation.

    A recorded requirement that a `--with` cannot spell without installing
    something else is still left out of the line, which is right. What was wrong
    is that nothing said so, under a summary promising the line rebuilds this
    installation as it stands, so the operator lost the package by following the
    remediation. And a value that is not a requirement at all used to reach the
    line as it stood: a recorded name of `pytest" ; echo pwned #` rendered as
    `uv tool install --with "pytest" ; echo pwned #" "agentic-hil@latest"`.
    """

    def check_row(tmp_path, monkeypatch, entry: str, requirement: str, receipt_key: str) -> None:
        _uv_tool_receipt(monkeypatch, tmp_path, f'[tool]\nrequirements = [{{ name = "agentic-hil" }}, {entry}]\n')
        monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
        _upgrade_reporting(
            monkeypatch,
            manager="uv",
            command=["uv.exe", "tool", "upgrade", "agentic-hil"],
            installed=subprocess.CompletedProcess([], 0, "", _UV_EXACT_PIN_HINT),
            version_after=__version__,
        )

        result = upgrade_installation([])

        assert result["reinstall_command"] == 'uv tool install "agentic-hil@latest"'
        assert "--with" not in result["reinstall_command"]
        assert "echo pwned" not in result["reinstall_command"]
        assert result["with_packages_not_replayed"] == [{"requirement": requirement, "receipt_key": receipt_key}]
        assert "with_packages" not in result
        assert requirement in result["summary"] and f"recorded under `{receipt_key}`" in result["summary"]

    rows = parameter_rows([
        pytest.param('{ name = "x", git = "https://example.invalid/x" }', "x", "git", id="a-git-source"),
        pytest.param('{ name = "x", url = "https://example.invalid/x.whl" }', "x", "url", id="a-url-source"),
        pytest.param('{ name = "x", editable = true }', "x", "editable", id="an-editable-source"),
        pytest.param('{ name = "pytest\\" ; echo pwned #" }', 'pytest" ; echo pwned #', "name", id="a-name-that-is-not-a-name"),
        pytest.param('{ name = "pytest", specifier = "; echo pwned" }', "pytest", "specifier", id="a-specifier-that-is-not-one"),
        pytest.param('{ name = "pytest", marker = "$(echo pwned)" }', "pytest", "marker", id="a-marker-that-is-not-one"),
        # A marker and a specifier are still one to a resolver with a newline in
        # them, and a `reinstall_command` carrying one is a pasted line that ends
        # where the operator did not mean it to.
        pytest.param("""{ name = "pytest", marker = "python_version >= '3.10'\\nrm -rf ." }""", "pytest", "marker", id="a-marker-carrying-a-newline"),
        pytest.param('{ name = "pytest", specifier = "==1.0\\n" }', "pytest", "specifier", id="a-specifier-carrying-a-newline"),
        pytest.param('{ name = "pytest", extras = ["a b"] }', "pytest", "extras", id="an-extra-that-is-not-a-name"),
    ], multiple=True)
    check_parameter_rows(tmp_path, rows, check_row)


def test_no_receipt_is_read_for_an_installation_uv_tool_does_not_own(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A pipx or pip prefix has no uv receipt, and a file that sits there is not one.

    The reader is gated on the manager that owns this installation rather than
    on the file being present, so a leftover `uv-receipt.toml` in an environment
    uv does not manage never shapes a command for a manager that would not take
    it.
    """
    from agentic_hil.upgrade import _recorded_install, _uv_receipt

    environment = tmp_path / "pipx" / "venvs" / "agentic-hil"
    environment.mkdir(parents=True)
    (environment / "uv-receipt.toml").write_text(_RECEIPT_WITH_PYTEST, encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(environment))

    assert _uv_receipt() is None
    assert _recorded_install().with_requirements == ()


def test_upgrade_that_finds_nothing_newer_succeeds_without_asking_for_a_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Already current is a success: nothing to do, and nothing wrong.

    Told apart from the pinned case by what the manager said, not by the exit
    code, which is 0 for both. The two answers differ in what they cost the
    operator: this one costs nothing, while a pin means the release they wanted
    is not the one they are running. Refusing both would make
    `agentic-hil upgrade` exit non-zero on every up-to-date machine and break
    the provisioning scripts that run it unconditionally -- the defect was
    about claiming an upgrade that never happened, not about reporting that
    there was none to make.
    """
    calls = _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(),
        version_after=__version__,
    )

    result = upgrade_installation(["opencode"])

    assert result["ok"] is True
    assert result["already_current"] is True
    assert "error_type" not in result
    # The success that matters: it does not claim an upgrade and does not send
    # anyone to a restart that would reload the same release.
    assert result["restart_required"] is False
    assert "upgraded" not in result["summary"]
    assert result["previous_version"] == __version__
    assert result["version"] == __version__
    assert "reinstall_command" not in result
    assert "pinned_version" not in result
    assert not any("skill-install" in call for call in calls)
    # Claimed only because the index was asked and answered this same number.
    assert result["newest_release"] == __version__


# ---------------------------------------------------------------------------
# What the manager calls "nothing to upgrade", checked against the index.
#
# The reported defect, measured on a bench whose receipt carried an
# `exclude-newer`: `agentic-hil upgrade` answered `already_current: true` two
# hours after the release it was missing, on uv's `Nothing to upgrade` alone,
# and pointed the operator at the recorded *requirement*, which was unpinned.
# uv resolves through the option it recorded and offers no command that clears
# it, so the claim was wrong and the next step was missing with it.


_RECEIPT_WITH_EXCLUDE_NEWER = """
[tool]
requirements = [{ name = "agentic-hil", extras = ["can"] }]

[tool.options]
exclude-newer = "2026-09-01T00:00:00Z"
"""


def _nothing_to_upgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `uv tool upgrade` that ran, moved nothing, and said so."""
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(),
        version_after=__version__,
    )


def test_a_recorded_option_that_holds_a_release_back_is_named_and_never_called_current(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The claim is withdrawn, the option is named, and the line that clears it is given.

    uv records `exclude-newer` whether it was given as a flag or through the
    environment, resolves through it forever, and has no command that clears it.
    So the receipt is read, the recorded option is named beside the release it
    is holding out, and the only line that records the installation again
    without it is on the result. Nothing is refused: the manager had already run
    and changed nothing.
    """
    _uv_tool_receipt(monkeypatch, tmp_path, _RECEIPT_WITH_EXCLUDE_NEWER)
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _nothing_to_upgrade(monkeypatch)
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "9.9.9")

    result = upgrade_installation([])

    assert "already_current" not in result
    assert result["error_type"] == "upgrade_blocked_by_recorded_option"
    assert result["newest_release"] == "9.9.9"
    assert result["held_back_by"] == ['the recorded option `exclude-newer = 2026-09-01T00:00:00Z`']
    assert result["reinstall_command"] == 'uv tool install "agentic-hil[can]@latest"'
    assert result["installed_extras"] == ["can"]
    assert result["version"] == __version__
    assert "9.9.9" in result["summary"] and "exclude-newer" in result["summary"]
    assert any("reinstall_command" in step for step in result["remediation"])
    assert any("already current" in step for step in result["do_not"])


def test_a_recorded_exact_requirement_is_read_off_the_receipt_as_well(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The other half of the receipt that keeps a resolution where it is.

    `uv tool upgrade` names a pin in words on some paths and says nothing at all
    on others, so the recorded requirement is read rather than waited for.
    """
    _uv_tool_receipt(
        monkeypatch,
        tmp_path,
        '[tool]\nrequirements = [{ name = "agentic-hil", specifier = "==0.21.2" }]\n',
    )
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _nothing_to_upgrade(monkeypatch)
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "9.9.9")

    result = upgrade_installation([])

    assert result["error_type"] == "upgrade_blocked_by_recorded_option"
    assert result["held_back_by"] == ["the recorded requirement `agentic-hil==0.21.2`"]
    assert result["reinstall_command"] == 'uv tool install "agentic-hil@latest"'
    # The one path this refusal is reserved for: an exact requirement, on the
    # unpinned route, demonstrably keeping an older release in place. It is a
    # refusal, so it exits non-zero, and the pinned route's withdrawn note is
    # not one and does not.
    assert result["ok"] is False
    assert entrypoint(["upgrade", "--json"]) == 1


def test_a_recorded_floor_is_never_reported_as_holding_a_release_back(tmp_path: Path) -> None:
    """The reported defect: an installation's own `>=` was named as its blocker.

    `uv tool install "agentic-hil[can]>=0.21"` is the line AI_AGENT_QUICKSTART.md
    recommends, and uv records that specifier verbatim. Reading any recorded
    specifier as a pin refused the upgrade `upgrade_blocked_by_recorded_option`
    with exit 1 and `held_back_by` naming that floor, on every run where the index
    published something the local resolution did not take -- against a
    requirement that by construction moves with the index. A floor now falls to
    the branch that states both numbers and invents no cause, which is `ok: true`
    and exit 0.
    """

    def check_row(tmp_path, monkeypatch, specifier: str) -> None:
        _uv_tool_receipt(
            monkeypatch,
            tmp_path,
            f'[tool]\nrequirements = [{{ name = "agentic-hil", specifier = "{specifier}" }}]\n',
        )
        monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
        _nothing_to_upgrade(monkeypatch)
        monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "9.9.9")

        result = upgrade_installation([])

        assert result["ok"] is True
        assert "error_type" not in result
        assert "held_back_by" not in result
        assert "already_current" not in result
        assert result["newest_release"] == "9.9.9"
        assert specifier not in result["summary"]
        assert entrypoint(["upgrade", "--json"]) == 0

    rows = parameter_rows([
        pytest.param(">=0.21", id="the-floor-the-quickstart-recommends"),
        pytest.param("~=0.21.0", id="a-compatible-release-clause"),
        pytest.param("<1.0", id="a-ceiling"),
        pytest.param(">=0.21,<0.22", id="a-range"),
        pytest.param("!=0.21.1", id="an-exclusion"),
    ])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_recorded_option_still_holds_a_release_back_beside_a_floor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The neighbouring behaviour a floor must not take with it.

    `exclude-newer` holds a resolution wherever the requirement is a floor, an
    exact pin or nothing at all, so a receipt carrying both is still refused and
    still names the option -- and only the option, because the floor is not
    holding anything.
    """
    _uv_tool_receipt(
        monkeypatch,
        tmp_path,
        '[tool]\nrequirements = [{ name = "agentic-hil", specifier = ">=0.21" }]\n\n[tool.options]\nexclude-newer = "2026-09-01T00:00:00Z"\n',
    )
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _nothing_to_upgrade(monkeypatch)
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "9.9.9")

    result = upgrade_installation([])

    assert result["error_type"] == "upgrade_blocked_by_recorded_option"
    assert result["held_back_by"] == ["the recorded option `exclude-newer = 2026-09-01T00:00:00Z`"]


def test_an_installation_above_the_index_is_not_told_it_is_on_the_release_below_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same sentence on the unpinned path, where the bench actually met it.

    A bench carrying the chain wheel, 0.21.4.dev0, against an index at 0.21.3
    read "0.21.3 is the newest release the index publishes, and this
    installation is on it". It is not on it; it is a build above it, and the
    number in the sentence is the one release the machine is certainly not
    running.
    """
    _nothing_to_upgrade(monkeypatch)
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "0.0.1")

    result = upgrade_installation([])

    assert result["ok"] is True
    assert result["already_current"] is True
    assert result["newest_release"] == "0.0.1"
    assert f"ahead of it at {__version__}" in result["summary"]
    assert "this installation is on it" not in result["summary"]


def test_an_index_that_cannot_be_reached_takes_the_claim_away_rather_than_making_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Offline, air-gapped or behind a proxy: the field goes, the sentence says why.

    The claim is about the whole index and the manager only ever spoke about
    this installation's own recorded resolution. Where the index did not answer,
    nothing here knows which release is the newest, so the result says that
    instead of asserting one. Nothing is refused and nothing failed.
    """
    _nothing_to_upgrade(monkeypatch)
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: None)

    result = upgrade_installation([])

    assert result["ok"] is True
    assert "already_current" not in result
    assert "newest_release" not in result
    assert "error_type" not in result
    assert "The newest release could not be checked" in result["summary"]
    assert result["restart_required"] is False


def test_a_newer_release_with_nothing_recorded_to_explain_it_states_both_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No receipt, no recorded option, and the index still publishes something newer.

    A private index, or a release this interpreter cannot take. Nothing here
    knows which, so nothing here says which: the claim is withdrawn, both
    numbers are named, and no cause is invented.
    """
    _recording_manager(monkeypatch, answers={"resolution": PIP_WOULD_INSTALL_NOTHING})
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "9.9.9")

    result = upgrade_installation([])

    assert result["ok"] is True
    assert "already_current" not in result
    assert "error_type" not in result
    assert result["newest_release"] == "9.9.9"
    assert result["install_skipped"] is True
    assert "9.9.9" in result["summary"] and __version__ in result["summary"]


def test_an_upgrade_that_moved_the_installation_says_nothing_about_the_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The neighbouring behaviour: the check belongs to the outcome that claims currency.

    A manager with something to install has answered the question this exists to
    ask, so the index is left alone and the result gains no field from it."""
    _recording_manager(
        monkeypatch,
        answers={"resolution": PIP_WOULD_INSTALL_A_RELEASE, "install": MANAGER_INSTALLED, "version": _version_answer("9.9.9")},
    )
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: pytest.fail("the index must not be asked when something is being installed"))

    result = upgrade_installation([])

    assert result["upgraded_on_disk"] is True
    assert "newest_release" not in result


def test_the_index_reader_answers_only_what_the_payload_states(tmp_path: Path) -> None:
    """One request, and anything it cannot read is None rather than a guess."""

    def check_row(_workspace, monkeypatch, payload: bytes, expected: str | None) -> None:
        monkeypatch.setattr("agentic_hil.upgrade.urlopen", lambda _request, timeout=None: _FakeIndexResponse(payload))

        assert read_the_release_index() == expected

    rows = parameter_rows([
        pytest.param(b'{"info": {"version": " 1.2.3 "}}', "1.2.3", id="the-version-the-index-publishes"),
        pytest.param(b'{"info": {}}', None, id="a-payload-without-one"),
        pytest.param(b"not json", None, id="a-payload-that-does-not-parse"),
    ], multiple=True)
    check_parameter_rows(tmp_path, rows, check_row)


class _FakeIndexResponse:
    """A response that hands its body out in pieces, the way a socket does.

    `per_read` bytes at a time, and an empty bytes object once the body is
    exhausted, which is how a stream says it has ended. `clock_step` is what one
    read costs on the fake clock, so a trickling endpoint is a response with a
    small `per_read` and a step of its own.
    """

    def __init__(self, body: bytes, *, per_read: int | None = None, clock_step: float = 0.0) -> None:
        self._body = body
        self._per_read = per_read
        self._clock_step = clock_step
        self.reads = 0
        self.elapsed = 0.0

    def read(self, limit: int) -> bytes:
        self.reads += 1
        self.elapsed += self._clock_step
        taken = self._body[: min(limit, self._per_read or limit)]
        self._body = self._body[len(taken) :]
        return taken

    def __enter__(self) -> _FakeIndexResponse:
        return self

    def __exit__(self, *_exception: object) -> None:
        return None


def test_an_index_that_trickles_bytes_is_read_as_silence_once_the_deadline_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`timeout=` is a socket timeout, and a byte at a time resets it forever.

    `response.read(limit)` loops inside the socket until the limit or the end of
    the stream, so an endpoint that sends one byte every few seconds held
    `agentic-hil upgrade` and the `server_upgrade` MCP tool for as long as it
    liked, against a comment promising a short request. The body is read in
    bounded pieces against a monotonic clock now, and a deadline that passes is
    the answer an unreachable index gives.
    """
    response = _FakeIndexResponse(b'{"info": {"version": "1.2.3"}}' + b" " * 4096, per_read=1, clock_step=1.0)
    monkeypatch.setattr("agentic_hil.upgrade.urlopen", lambda _request, timeout=None: response)
    monkeypatch.setattr("agentic_hil.upgrade.monotonic", lambda: response.elapsed)

    assert read_the_release_index() is None
    # It kept reading while the budget lasted, and stopped on the budget rather
    # than on the byte limit: ten one-byte reads, not the eight million the size
    # cap allows and not the single read that would take one byte for the body.
    assert 1 < response.reads < 100
    assert response.elapsed >= 10.0


def test_a_body_already_here_is_not_thrown_away_by_the_deadline_behind_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline can land between the last chunk and the read that sees the end.

    A whole answer had arrived and only the read that would have reported the end
    of the stream was still owed, so discarding what was in hand would report an
    index that answered as one that did not. What has arrived is parsed; a body
    that is genuinely half here does not parse and lands on the same wording an
    unreachable index does.
    """
    response = _FakeIndexResponse(b'{"info": {"version": "1.2.3"}}', clock_step=11.0)
    monkeypatch.setattr("agentic_hil.upgrade.urlopen", lambda _request, timeout=None: response)
    monkeypatch.setattr("agentic_hil.upgrade.monotonic", lambda: response.elapsed)

    assert read_the_release_index() == "1.2.3"
    assert response.reads == 1


def test_an_index_that_answers_in_several_pieces_is_still_read_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The neighbouring direction: a chunked answer inside the budget is an answer.

    A real payload arrives in more than one read, and a reader that took the
    first piece for the whole body would report every index as unparseable.
    """
    response = _FakeIndexResponse(b'{"info": {"version": "1.2.3"}}', per_read=4, clock_step=0.001)
    monkeypatch.setattr("agentic_hil.upgrade.urlopen", lambda _request, timeout=None: response)
    monkeypatch.setattr("agentic_hil.upgrade.monotonic", lambda: response.elapsed)

    assert read_the_release_index() == "1.2.3"
    assert response.reads > 1


def test_an_index_that_does_not_answer_is_not_an_error_the_upgrade_carries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused connection, a timeout, a proxy: all of them answer None here."""

    def refuse(_request: object, timeout: object = None) -> object:
        raise OSError("no route to host")

    monkeypatch.setattr("agentic_hil.upgrade.urlopen", refuse)

    assert read_the_release_index() is None


# The pair uv actually prints on an installation pinned to the release it is
# already running: the resolution came back with nothing, and the hint names the
# pin at the version that is installed. Both halves reach this code, and it took
# only the second one.
_UV_PIN_AT_CURRENT_HINT = (
    f"hint: `agentic-hil` is pinned to `{__version__}` (installed with an exact version pin); "
    "reinstall with `uv tool install agentic-hil@latest` to upgrade to a new version."
)


# What `uv tool upgrade` really writes on a pinned installation, recorded with
# uv 0.12.10 on 2026-09-06: stdout is empty, and the whole of it, the sentence
# and the hint, arrives on stderr with one blank line between them. This is the
# same bytes every other fixture here now carries, named once so the test below
# can say in its assertions which stream it is reading. The reader joins both
# streams today and would keep passing if it were narrowed to one; this is the
# case that would then fail here rather than on a bench.
_UV_PINNED_UPGRADE_STDERR = _uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT).stderr


def test_the_pin_note_is_read_off_the_stream_real_uv_writes_it_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recorded transcript, stdout empty, read to the same outcome as the typed one.

    Nothing here is new behaviour: it is the same already-current note as the
    test below, asked of the bytes uv actually produced. What it holds is that
    the sentence and the hint are found where uv puts them, so the note, the
    pin and the line that clears it survive a reader that stops guessing which
    stream carries them.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=subprocess.CompletedProcess([], 0, "", _UV_PINNED_UPGRADE_STDERR),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )

    result = upgrade_installation([])

    assert result["ok"] is True
    assert "error_type" not in result
    assert result["already_current"] is True
    assert result["pinned_version"] == __version__
    assert result["reinstall_command"] == 'uv tool install "agentic-hil[can]@latest"'
    assert "note rather than as a refusal" in result["summary"]
    # The premise of the test, kept in the result the operator reads: the
    # manager said all of it on stderr and nothing on stdout.
    assert "stdout" not in result["install"], result["install"]
    assert "Nothing to upgrade" in result["install"]["stderr"], result["install"]


def test_a_pin_at_the_release_that_is_installed_is_a_note_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pin holding nothing back is not a blocked upgrade (#450).

    The reported run: an installation pinned to the current release answered
    `Refused: upgrade_blocked_by_pin` and exit 1, with `previous_version`,
    `version` and `pinned_version` all the same number and uv's own `Nothing to
    upgrade` nested inside it. The outcome was that the installation is current,
    and a script running `agentic-hil upgrade` unconditionally read a failure.

    The note is reported only once an independent, unpinned resolution confirms
    the installed release is the newest the index offers -- here `Would make no
    changes` -- because the manager's own pin-bound `Nothing to upgrade` is true of
    a stale pin too (round 1, finding 1). The pin still reaches the operator,
    because somebody who wants later releases picked up automatically has to clear
    it: same `pinned_version`, same `reinstall_command`, same extras. What goes is
    the error type and the exit code, which claimed a release was being withheld
    when none was.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    calls = _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )

    result = upgrade_installation(["opencode"])

    assert result["ok"] is True
    assert "error_type" not in result
    assert result["already_current"] is True
    assert result["restart_required"] is False
    assert result["version"] == __version__
    # The pin is carried, and named as a note rather than as a block.
    assert result["pinned_version"] == __version__
    assert result["reinstall_command"] == 'uv tool install "agentic-hil[can]@latest"'
    assert result["installed_extras"] == ["can"]
    assert "note rather than as a refusal" in result["summary"]
    # An unpinned currency resolution was run and is what let the note stand.
    assert any("--dry-run" in call for call in calls)
    # Nothing was replaced, so nothing is refreshed out of it.
    assert not any("skill-install" in call for call in calls)


def test_the_pin_note_carries_the_with_packages_the_same_line_replays(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The note prints the same `reinstall_command`, so it owes the same account.

    An installation pinned to the release it is already running is told the line
    that clears the pin all the same, and that line replays every `--with`
    package uv recorded. Naming those only on the refusal would leave the reader
    of the note, who follows uv's bare hint instead, losing exactly what the
    refusal warns about, from a result that had the receipt in front of it.
    """
    _uv_tool_receipt(monkeypatch, tmp_path, _RECEIPT_WITH_PYTEST)
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )

    result = upgrade_installation([])

    assert result["ok"] is True
    assert result["already_current"] is True
    assert "note rather than as a refusal" in result["summary"]
    assert result["with_packages"] == ["pytest==9.1.1"]
    assert result["reinstall_command"] == f'uv tool install --with {_quoted("pytest==9.1.1")} "agentic-hil[can]@latest"'
    assert "pytest==9.1.1" in result["summary"]


def test_the_pin_note_is_withdrawn_when_the_index_publishes_a_newer_release(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Two checks, and an installation is current only while neither says otherwise.

    The unpinned `--dry-run` resolution moved nothing, which is what tells a pin
    at the newest release from a pin below one, and the index publishes a release
    above the one installed. A receipt carrying `exclude-newer` is one thing that
    produces exactly that pair: uv resolves through the recorded option and finds
    nothing whatever the pin says. The note keeps `ok` and its exit code, because
    nothing was withheld from a run that asked for it, and loses the currency
    claim, because the release that is out there is newer than the one here.

    What it used to do instead was route the note through the refusal that
    answers the unpinned path: `ok: false`, a `Refused:` heading and exit 1 over
    an outcome whose own summary said "reported here as a note rather than as a
    refusal", with the account of `reinstall_command` and the do-not-run warning
    printed twice apiece because the second sentence was appended to the first.
    """
    _uv_tool_receipt(monkeypatch, tmp_path, _RECEIPT_WITH_EXCLUDE_NEWER)
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "9.9.9")

    result = upgrade_installation([])

    assert "already_current" not in result
    assert result["ok"] is True
    assert "error_type" not in result
    assert entrypoint(["upgrade", "--json"]) == 0
    assert result["newest_release"] == "9.9.9"
    assert result["held_back_by"] == ["the recorded option `exclude-newer = 2026-09-01T00:00:00Z`"]
    # The pin is still on the result: it is what the manager said, and it is read
    # off the hint rather than dropped because another check spoke last.
    assert result["pinned_version"] == __version__
    assert result["reinstall_command"] == 'uv tool install "agentic-hil[can]@latest"'
    # And the withdrawal is stated where a person reads it.
    assert "9.9.9" in result["summary"] and "not the newest release there is" in result["summary"]
    assert "exclude-newer" in result["summary"]


def test_the_withdrawn_pin_note_carries_every_sentence_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The summary was two summaries, one appended to the other.

    The index judgement ran over a finished sentence, so the reader of a
    withdrawn note met two accounts of what `reinstall_command` rebuilds and two
    copies of the warning about uv's own bare hint, on one screen. It is composed
    from parts now: each sentence appears once, whichever way the index answered.
    """
    _uv_tool_receipt(monkeypatch, tmp_path, _RECEIPT_WITH_PYTEST + '\n[tool.options]\nexclude-newer = "2026-09-01T00:00:00Z"\n')
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "9.9.9")

    summary = str(upgrade_installation([])["summary"])

    assert summary.count("Do not run the bare") == 1
    assert summary.count("rebuilds this installation as it stands") == 1
    assert summary.count("Running it is the operator's decision.") == 1
    assert summary.count("`reinstall_command`") == 1
    assert "No restart is needed." in summary
    assert summary.count("No restart is needed.") == 1


def test_a_withdrawn_note_does_not_name_the_pin_the_resolution_just_cleared(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Two sentences of one summary would otherwise contradict each other.

    A receipt recording an exact pin at the installed release, on a bench whose
    own index is behind the public one: the unpinned resolution moved nothing, so
    the pin demonstrably holds nothing back and the note says exactly that, and
    naming the same pin under `held_back_by` in the next sentence would take it
    back. A recorded option, which no resolution here has cleared, is still
    named.
    """
    _uv_tool_receipt(
        monkeypatch,
        tmp_path,
        f'[tool]\nrequirements = [{{ name = "agentic-hil", specifier = "=={__version__}" }}]\n',
    )
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "9.9.9")

    result = upgrade_installation([])

    assert result["ok"] is True
    assert "held_back_by" not in result
    assert "the recorded requirement" not in result["summary"]
    assert "The pin holds no release back" in result["summary"]
    assert "What a resolution reaches is the installation's own" in result["summary"]


def test_a_pin_note_above_the_index_says_it_is_ahead_and_not_that_it_is_on_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bench measurement: 0.21.4.dev0 installed, 0.21.3 published.

    "0.21.3 is the newest release the index publishes, and this installation is
    on it" was hard-coded in the not-behind branch and is true only where the two
    numbers are equal. A development build is a build ahead of the index, not a
    build on it, and every bench running the chain wheel read the wrong sentence.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "0.0.1")

    result = upgrade_installation([])

    assert result["ok"] is True
    assert result["already_current"] is True
    assert result["newest_release"] == "0.0.1"
    assert f"this installation is ahead of it at {__version__}" in result["summary"]
    assert "this installation is on it" not in result["summary"]


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        pytest.param("0.21.4.dev0", "which is a development build of the release that follows it", id="a-development-build"),
        pytest.param("0.22.0", "which is not a release this index publishes", id="a-release-this-index-never-had"),
    ],
)
def test_the_sentence_above_the_index_names_what_the_installed_build_actually_is(
    installed: str,
    expected: str,
) -> None:
    """Above the index has two causes and neither of them is a guess."""
    from agentic_hil.upgrade import _index_agrees_sentence, _NewestRelease

    sentence = _index_agrees_sentence(_NewestRelease("0.21.3", False, True, (), ""), installed)

    assert expected in sentence
    assert "is on it" not in sentence


def test_the_sentence_at_the_index_is_still_the_one_that_says_on_it() -> None:
    """The third of the three, unchanged: the two numbers are the same one."""
    from agentic_hil.upgrade import _index_agrees_sentence, _NewestRelease

    assert _index_agrees_sentence(_NewestRelease("0.21.3", False, False, (), ""), "0.21.3") == (
        "0.21.3 is the newest release the index publishes, and this installation is on it."
    )


def test_the_refused_pin_names_the_release_the_index_publishes_beside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The index rides along on the refusal; the resolution is what earns it.

    The unpinned resolution would install 9.9.9, so the pin is holding a release
    back and the refusal stands on that alone. The index answering the same
    number is reported beside it, which is the release the operator is being kept
    off, rather than being asked and thrown away.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=subprocess.CompletedProcess([], 0, "Resolved 8 packages in 12ms\nWould install agentic-hil==9.9.9\n", ""),
    )
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: "9.9.9")

    result = upgrade_installation([])

    assert result["error_type"] == "upgrade_blocked_by_pin"
    assert result["newest_release"] == "9.9.9"
    assert result["pinned_version"] == __version__


def test_an_index_that_did_not_answer_leaves_the_pin_note_standing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the pinned path the unpinned resolution is the check, and it answered.

    An air-gapped bench, or one whose proxy passes `uv` and not this one request.
    The unpinned `--dry-run` put the question to the index this installation is
    actually pointed at and came back with nothing to change, so the note stands
    on it: withdrawing the claim here would put a pinned, current bench back on
    the wording #450 removed, over a request that says nothing either way. No
    `newest_release` is invented for it.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )
    monkeypatch.setattr("agentic_hil.upgrade._newest_released_version", lambda: None)

    result = upgrade_installation([])

    assert result["ok"] is True
    assert result["already_current"] is True
    assert "error_type" not in result
    assert "newest_release" not in result


def test_the_pinned_installation_that_exits_zero_exits_zero_at_the_command_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The half the reporter's script reads: the status, not the document."""
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )

    assert entrypoint(["upgrade", "--json"]) == 0


def test_a_pin_naming_a_version_other_than_the_installed_one_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first guard on the note: the pin must name the version that is installed.

    The hint names a version other than the one this installation runs, so the pin
    is not a record of where the installation is, and the note that a pin holds
    nothing back cannot be made about it whatever the index says. It keeps the
    error type, the exit code and the reinstall line, and it never reaches the
    currency resolution, which is why none is supplied here.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_EXACT_PIN_HINT),
        version_after=__version__,
    )

    result = upgrade_installation(["opencode"])

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_blocked_by_pin"
    assert result["pinned_version"] == "0.7.1"
    assert result["reinstall_command"] == 'uv tool install "agentic-hil[can]@latest"'
    assert entrypoint(["upgrade", "--json"]) == 1


def test_a_stale_pin_at_the_installed_release_is_refused_when_the_index_offers_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real stale-pin state, which the manager's own output cannot show (round 1, finding 1).

    Previous, installed and pinned are all one release, and `uv tool upgrade` --
    which resolves under the pin -- says `Nothing to upgrade` and names that same
    version in its hint. Both halves the earlier code read as currency are present,
    and they are present on every pinned installation whether or not a newer
    release exists; an installation genuinely below the latest looks exactly like
    one pinned at it. The independent unpinned resolution is what tells them apart:
    here it would install `9.9.9`, so the pin is holding a release back and keeps
    the refusal rather than being reported as `already_current` and exit 0.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    calls = _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=subprocess.CompletedProcess([], 0, "Resolved 8 packages in 12ms\nWould install agentic-hil==9.9.9\n", ""),
    )

    result = upgrade_installation(["opencode"])

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_blocked_by_pin"
    assert "already_current" not in result
    # Previous, installed and pinned are the one release; the newer one is only in
    # the independent resolution, which is what earns the refusal.
    assert result["previous_version"] == result["version"] == result["pinned_version"] == __version__
    assert result["reinstall_command"] == 'uv tool install "agentic-hil[can]@latest"'
    assert any("--dry-run" in call for call in calls)
    assert entrypoint(["upgrade", "--json"]) == 1


def test_the_currency_probe_upgrades_only_agentic_hil_so_a_stale_dependency_is_no_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A current pin carrying one older-but-compatible dependency is not a block (round 1, finding 1).

    `uv pip install --upgrade` re-resolves the *whole* dependency set to the newest
    each constraint allows, so an installation already at the newest Agentic HIL
    release but carrying an older compatible dependency had the dry run offer only
    that dependency's update, come back without `Would make no changes`, and be
    refused as `upgrade_blocked_by_pin` over an Agentic HIL that was exactly
    current. The probe now scopes the upgrade to the one distribution the question
    is about, `--upgrade-package agentic-hil`, so uv is asked whether *Agentic HIL*
    has a newer release and a stale dependency is left where it is.

    The stub answers the query with whatever is handed to it whatever the command,
    so the guard against the regression is the command's own shape: a global
    `--upgrade` is what re-resolved the dependency set, and it must not be what
    runs. With the scoped probe answering `Would make no changes`, the pin at the
    current release is the note it is rather than the refusal it was.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    calls = _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )

    result = upgrade_installation(["opencode"])

    assert result["ok"] is True
    assert result["already_current"] is True
    assert "error_type" not in result
    # The one query is scoped to the top-level distribution: `--upgrade-package
    # agentic-hil`, never the global `--upgrade` that would re-resolve the whole
    # set and let a stale dependency mask the pin's currency.
    probe = next(call for call in calls if "--dry-run" in call)
    assert "--upgrade-package" in probe
    assert probe[probe.index("--upgrade-package") + 1] == "agentic-hil"
    assert "--upgrade" not in probe


def test_a_pin_the_manager_did_not_resolve_against_the_index_is_still_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both halves are needed, and the resolution is the one that carries weight.

    The pin naming the installed version says where the installation is; it does
    not say that nothing newer exists. What says that is the manager putting the
    requirement to the index and coming back with nothing to upgrade. Without
    that line in its output this run knows only that a pin is recorded, which is
    the refusal's own case.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=subprocess.CompletedProcess([], 0, "", _UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
    )

    result = upgrade_installation(["opencode"])

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_blocked_by_pin"
    assert result["pinned_version"] == __version__


def test_a_pin_whose_version_cannot_be_read_is_still_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Saying the pin names the installed release needs the pin's version.

    A hint whose wording this cannot parse leaves that unanswerable, and inventing
    the number from the installed one would make the claim true whatever the pin
    says. So an unreadable pin falls to the refusal, which is where it fell
    before.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade("hint: this tool was installed with an exact version pin."),
        version_after=__version__,
    )

    result = upgrade_installation(["opencode"])

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_blocked_by_pin"


# ---------------------------------------------------------------------------
# Already current, decided before anything can be replaced.
#
# The reported defect, measured on a pip `--user` installation that was already
# at the newest release: `agentic-hil upgrade` ran the manager anyway, the
# manager failed, and the failure took the installation with it. The manager
# ran because nothing had asked whether it needed to. `uv tool upgrade` and
# `pipx upgrade` answer that question inside themselves and exit without
# touching anything; the two pip-shaped routes answer it while they are already
# replacing files, so it has to be put to them first, as the same install with
# `--dry-run`.


def test_an_already_current_pip_installation_runs_no_command_that_could_replace_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tooth of the idempotence half: no answer is offered for `install`.

    `_recording_manager` fails the test on any subprocess kind it was not given
    an answer for, so the assertion that the mutating command never ran is made
    by its absence from the answers rather than by counting calls afterwards.
    The refresh is absent for the same reason: nothing moved, so there is
    nothing to rewrite anybody's skill file out of."""
    _place_agent_skill("opencode")
    calls = _recording_manager(monkeypatch, answers={"resolution": PIP_WOULD_INSTALL_NOTHING})

    result = upgrade_installation(["opencode"])

    assert result["ok"] is True
    assert result["already_current"] is True
    assert result["install_skipped"] is True
    assert result["restart_required"] is False
    assert result["previous_version"] == result["version"] == __version__
    assert "upgraded_on_disk" not in result
    assert "refreshed" not in result
    assert "error_type" not in result
    # One subprocess, and it is a question rather than an install.
    assert len(calls) == 1
    assert calls[0][0] == [*PIP_UPGRADE_COMMAND, "--dry-run", "--quiet", "--report", "-"]
    # The summary is what an operator reads, so it carries the fact the fields
    # carry: nothing was installed, and nothing needs restarting.
    assert "no command that could replace it was run" in result["summary"]


def test_the_uv_pip_route_is_short_circuited_by_its_own_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`uv pip install --upgrade` shares the shape and therefore the defect.

    It is the other route that hands a bare requirement to a resolver, so it is
    asked the same way. uv publishes no machine-readable report for `uv pip`, so
    the answer is read out of the line it prints, exactly as the exact-pin hint
    is. `uv tool upgrade` and `pipx upgrade` are not asked: both read the
    requirement they recorded and exit without touching the environment, which
    is the check itself, one level down."""
    calls = _recording_manager(
        monkeypatch,
        answers={"resolution": UV_PIP_WOULD_CHANGE_NOTHING},
        manager="uv",
        command=UV_PIP_UPGRADE_COMMAND,
    )

    result = upgrade_installation([])

    assert result["already_current"] is True
    assert result["install_skipped"] is True
    assert calls[0][0] == [*UV_PIP_UPGRADE_COMMAND, "--dry-run"]


def test_a_resolution_this_program_cannot_read_upgrades_exactly_as_before(tmp_path: Path) -> None:
    """An old pip, a changed report, a query that failed: none of them is an answer.

    The check exists to stop an upgrade that has nothing to do, never to invent
    one. Anything it cannot read falls through to the upgrade this command
    always ran, so a machine with a pip too old for `--report` is slower to
    answer and never wrong."""

    def check_row(_workspace, monkeypatch, unreadable: subprocess.CompletedProcess[str]) -> None:
        _recording_manager(
            monkeypatch,
            answers={"resolution": unreadable, "install": MANAGER_INSTALLED, "version": _version_answer("9.9.9")},
        )

        result = upgrade_installation([])

        assert result["ok"] is True
        assert result["upgraded_on_disk"] is True
        assert result["version"] == "9.9.9"

    rows = parameter_rows([
        subprocess.CompletedProcess[str]([], 2, "", "no such option: --report"),
        subprocess.CompletedProcess[str]([], 0, "not json at all", ""),
        subprocess.CompletedProcess[str]([], 0, json.dumps({"version": "1"}), ""),
    ], ids=['unreadable0', 'unreadable1', 'unreadable2'])
    check_parameter_rows(tmp_path, rows, check_row)


# ---------------------------------------------------------------------------
# A failed upgrade, and whether it left an installation behind.


def test_an_upgrade_that_destroyed_the_installation_names_the_command_that_repairs_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second half of the report: the shim survived and the package did not.

    An `upgrade_failed` on its own told the operator that a package manager
    returned non-zero. It did not tell them that `agentic-hil` would now die
    with a ModuleNotFoundError on the next call, and it named no way back. The
    difference is measured rather than assumed: the same import the console
    script performs, run after the manager stopped.

    The extras are read before the manager runs, which is what the fading fake
    below pins. By the time this result is written the distribution metadata
    that names them is part of what is missing, so a repair command built then
    would name the bare distribution and take `[can]` off a bench that had it.
    """
    from agentic_hil.knowledge import ERROR_CATALOGUE

    seen: list[int] = []

    def fading_extras() -> tuple[str, ...]:
        seen.append(1)
        return ("can",) if len(seen) == 1 else ()

    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", fading_extras)
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "pip")
    _recording_manager(
        monkeypatch,
        answers={
            "resolution": PIP_WOULD_INSTALL_A_RELEASE,
            "install": subprocess.CompletedProcess([], 1, "", "could not install"),
            "version": subprocess.CompletedProcess([], 1, "", "ModuleNotFoundError: No module named 'agentic_hil'"),
        },
    )

    result = upgrade_installation([])

    assert result["ok"] is False
    assert result["error_type"] == "installation_broken"
    assert result["installation_broken"] is True
    assert result["installed_extras"] == ["can"]
    assert "agentic-hil[can]" in result["reinstall_command"]
    assert result["reinstall_command"] in result["summary"]
    assert "installation is now broken" in result["summary"]
    assert result["restart_required"] is False
    assert "installation_intact" not in result
    assert result["remediation"] == list(ERROR_CATALOGUE["installation_broken"].remediation)
    assert result["verification"]["stderr"].startswith("ModuleNotFoundError")


def test_a_manager_that_exited_zero_and_left_nothing_loadable_is_the_same_broken_installation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other door to the same end state, and it used to have its own name.

    `upgrade_verification_failed` said something could not be loaded and
    stopped there. The fact is the installation is gone and the fix is one
    command, so it is reported as the one thing it is."""
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "pip")
    _recording_manager(
        monkeypatch,
        answers={
            "resolution": PIP_WOULD_INSTALL_A_RELEASE,
            "install": MANAGER_INSTALLED,
            "version": subprocess.CompletedProcess([], 1, "", "ModuleNotFoundError: No module named 'agentic_hil.cli'"),
        },
    )

    result = upgrade_installation([])

    assert result["error_type"] == "installation_broken"
    assert result["installation_broken"] is True
    assert result["install"]["returncode"] == 0
    assert result["reinstall_command"]
    assert "-m pip install --upgrade" in result["reinstall_command"]


def test_a_per_user_pip_installation_is_upgraded_inside_its_own_scheme(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--user` is what keeps pip replacing in place instead of moving the package.

    Without it, pip uninstalls the distribution from the per-user site and
    installs the replacement into the interpreter's default site: two
    directories, so a failure between them leaves the console script in the
    per-user Scripts directory with no package under it. That is the reported
    end state, reached without this program asking for a reinstall or an
    uninstall of its own, and the flag is the whole of the difference."""
    from agentic_hil.upgrade import _upgrade_command, reinstall_command_with_extras

    monkeypatch.setattr(sys, "prefix", "C:/Python313")
    monkeypatch.setattr(sys, "executable", "PYTHON")
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "pip")
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    monkeypatch.setattr("agentic_hil.upgrade._user_site_installation", lambda: True)

    assert _upgrade_command() == ("pip", ["PYTHON", "-m", "pip", "install", "--upgrade", "--user", "agentic-hil"])
    # And the line this program prints for a person to run says the same thing,
    # because a repair that puts the package back somewhere else is not one.
    assert reinstall_command_with_extras(("can",)) == '"PYTHON" -m pip install --upgrade --user "agentic-hil[can]"'


def _installation_located_at(
    monkeypatch: pytest.MonkeyPatch,
    *,
    distribution_at: Path,
    user_site: Path,
    preferred_user_scheme: str | None = None,
    other_schemes: dict[str, Path] | None = None,
) -> None:
    """One per-user site, and one place the distribution sits, both stated.

    Stated rather than read off whichever interpreter the suite happens to be
    running under. The first version of this asked the running one and asserted
    that it was a virtual environment, which is true under `.venv` and false in
    the Linux CI container, where the suite runs against the system Python at
    `/usr/local`: an assertion about the test host rather than about the code,
    and the container is where it was caught.

    The purelib answer is per scheme name, and an unnamed scheme is refused,
    because which name is asked for is the whole question on a machine whose
    schemes disagree: a stand-in that answered one directory whatever it was
    handed would pass code that asked for the wrong one. `user_site` belongs to
    `preferred_user_scheme`, the scheme pip installs a `--user` install into;
    `other_schemes` carries any further scheme the machine also has, with the
    different directory it names.
    """
    preferred = preferred_user_scheme or f"{os.name}_user"
    sites = {preferred: user_site, **(other_schemes or {})}
    preferred_scheme_of = sysconfig.get_preferred_scheme

    def get_path(name: str, scheme: str | None = None, *_args: object, **_kwargs: object) -> str:
        if name != "purelib":
            return ""
        assert scheme is not None, "the caller has to say which scheme it means"
        return str(sites[scheme])

    monkeypatch.setattr("sysconfig.get_path", get_path)
    monkeypatch.setattr("sysconfig.get_preferred_scheme", lambda key: preferred if key == "user" else preferred_scheme_of(key))
    monkeypatch.setattr("importlib.metadata.distribution", lambda _name: SimpleNamespace(locate_file=lambda _relative: distribution_at))


def test_a_distribution_in_the_per_user_site_is_the_one_that_keeps_its_scheme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--user` is earned by the location, and by nothing else.

    Adding it to a system-wide installation would scatter the package into a
    per-user directory nothing on PATH points at, which is the same class of
    damage from the other side, so the flag follows where the distribution
    actually is."""
    from agentic_hil.upgrade import _user_site_installation

    user_site = tmp_path / "user-site"
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "python"))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "python"))

    _installation_located_at(monkeypatch, distribution_at=user_site, user_site=user_site)
    assert _user_site_installation() is True

    _installation_located_at(monkeypatch, distribution_at=tmp_path / "python" / "site-packages", user_site=user_site)
    assert _user_site_installation() is False


def test_a_virtual_environment_is_never_called_a_per_user_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pip refuses `--user` inside a virtual environment, so the check does too.

    Decided by the two prefixes differing and nothing else: a distribution
    sitting exactly where the per-user site is still answers False here,
    because the command the flag would be added to fails outright there."""
    from agentic_hil.upgrade import _user_site_installation

    user_site = tmp_path / "user-site"
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "python"))
    _installation_located_at(monkeypatch, distribution_at=user_site, user_site=user_site)

    assert _user_site_installation() is False


def test_a_framework_macos_installation_is_read_off_the_scheme_pip_installs_into(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-user scheme on a python.org or Homebrew macOS Python is not `posix_user`.

    `os.name` is `posix` there, so a lookup built out of it asks for
    `posix_user`, `~/.local/lib/python3.13/site-packages`. pip asks
    `sysconfig.get_preferred_scheme("user")` instead, gets
    `osx_framework_user`, and that is the directory `pip install --user
    agentic-hil` wrote into. Reading the other name finds nothing of ours
    there, calls the installation system-wide, and drops `--user` from the
    upgrade. pip then uninstalls the copy it does find, in the framework
    per-user site, and installs the replacement into the system site: the live
    console script over a missing package that `_user_site_installation` exists
    to prevent, on the one platform where the two names differ.

    The real Homebrew framework layout is kept in
    `tests/fixtures/macos_installer_environment_recording.json`; this test
    roots its two captured scheme paths under its temporary directory so the
    same regression runs on every host OS.
    """
    from agentic_hil.upgrade import _user_site_installation

    recording_path = (
        Path(__file__).resolve().parents[1]
        / "tests"
        / "fixtures"
        / "macos_installer_environment_recording.json"
    )
    recording = json.loads(recording_path.read_text(encoding="utf-8"))
    python = recording["python"]
    framework_scheme = python["preferred_user_scheme"]
    framework_path = PurePosixPath(python["schemes"][framework_scheme]["purelib"]["path"])
    posix_path = PurePosixPath(python["schemes"]["posix_user"]["purelib"]["path"])
    # Keep the captured layout's version and suffix while rooting it under this
    # test's temp directory, because this regression runs on every host OS.
    framework_user_site = tmp_path.joinpath(*framework_path.parts[-6:])
    other_user_site = tmp_path.joinpath(*posix_path.parts[-5:])
    monkeypatch.setattr(sys, "prefix", python["prefix"])
    monkeypatch.setattr(sys, "base_prefix", python["base_prefix"])
    _installation_located_at(
        monkeypatch,
        distribution_at=framework_user_site,
        user_site=framework_user_site,
        preferred_user_scheme=framework_scheme,
        other_schemes={"posix_user": other_user_site},
    )
    assert _user_site_installation() is True

    # And the other direction on the same machine: a copy sitting in the scheme
    # pip does not install into is not this installation, so the flag stays off.
    _installation_located_at(
        monkeypatch,
        distribution_at=other_user_site,
        user_site=framework_user_site,
        preferred_user_scheme="osx_framework_user",
        other_schemes={"posix_user": other_user_site},
    )
    assert _user_site_installation() is False


def _installed_at(monkeypatch: pytest.MonkeyPatch, *, distribution_at: Path, site_packages: Path) -> None:
    monkeypatch.setattr("importlib.metadata.distribution", lambda _name: SimpleNamespace(locate_file=lambda _relative: distribution_at))
    monkeypatch.setattr("sysconfig.get_path", lambda name, scheme=None, *_args, **_kwargs: str(site_packages) if name in {"purelib", "platlib"} else "")


def test_installed_package_directory_names_a_real_copy_inside_site_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wheel's installed copy, sitting where `locate_file` and the site scheme agree."""
    from agentic_hil.upgrade import installed_package_directory

    site_packages = tmp_path / "site-packages"
    package_directory = site_packages / "agentic_hil"
    package_directory.mkdir(parents=True)
    _installed_at(monkeypatch, distribution_at=package_directory, site_packages=site_packages)

    assert installed_package_directory() == str(package_directory)


def test_installed_package_directory_never_names_a_checkout_outside_site_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An editable install's checkout must never be handed back as a cleanup path.

    `locate_file("agentic_hil")` resolves to the checkout itself for an editable
    install, and the directory is really there, so `.is_dir()` alone cannot tell
    it apart from a wheel's installed copy: this project's own dev container
    hits exactly this, since its `setup.py develop`-style install writes no
    `direct_url.json` at all. Only sitting outside every site-packages directory
    tells the two apart, and a checkout is never inside one.
    """
    from agentic_hil.upgrade import installed_package_directory

    site_packages = tmp_path / "site-packages"
    site_packages.mkdir()
    checkout = tmp_path / "checkout" / "src" / "agentic_hil"
    checkout.mkdir(parents=True)
    _installed_at(monkeypatch, distribution_at=checkout, site_packages=site_packages)

    assert installed_package_directory() is None


def test_installed_package_directory_is_none_when_the_located_path_does_not_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing to clean up if the directory `locate_file` names was never occupied."""
    from agentic_hil.upgrade import installed_package_directory

    site_packages = tmp_path / "site-packages"
    site_packages.mkdir()
    _installed_at(monkeypatch, distribution_at=site_packages / "agentic_hil", site_packages=site_packages)

    assert installed_package_directory() is None


def test_removing_only_pycache_leaves_the_stale_import_succeeding(tmp_path: Path) -> None:
    """The gap in the old `next_step` wording, proven against a clean interpreter.

    A `pip uninstall` that leaves `__pycache__` behind leaves an
    `agentic_hil` directory with nothing else in it. Removing only that
    `__pycache__` (what `next_step` used to say was the whole fix) leaves the
    directory itself, and Python still imports that as a PEP 420 namespace
    package: `import agentic_hil` succeeds with `__spec__.origin` of `None`.
    """
    site_packages = tmp_path / "site-packages"
    package_directory = site_packages / "agentic_hil"
    pycache = package_directory / "__pycache__"
    pycache.mkdir(parents=True)
    (pycache / "stale.pyc").write_bytes(b"")

    shutil.rmtree(pycache)

    result = _import_agentic_hil_in_a_clean_interpreter(site_packages)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "None"


def test_pycache_then_rmdir_together_finish_what_next_step_now_advises(tmp_path: Path) -> None:
    """The complete `next_step` instruction, proven to actually stop the import.

    Following it to the end (remove `__pycache__`, then `rmdir` the now-empty
    `agentic_hil` directory itself) leaves nothing for a namespace package to
    form around, so the stale `import agentic_hil` this whole hint exists for
    fails instead of quietly continuing to succeed.
    """
    site_packages = tmp_path / "site-packages"
    package_directory = site_packages / "agentic_hil"
    pycache = package_directory / "__pycache__"
    pycache.mkdir(parents=True)
    (pycache / "stale.pyc").write_bytes(b"")

    shutil.rmtree(pycache)
    package_directory.rmdir()

    result = _import_agentic_hil_in_a_clean_interpreter(site_packages)
    assert result.returncode != 0
    assert "ModuleNotFoundError" in result.stderr


def _import_agentic_hil_in_a_clean_interpreter(site_packages: Path) -> subprocess.CompletedProcess:
    """`import agentic_hil` with only `site_packages` offered, `-S` and a bare
    environment so this suite's own editable install (found via `PYTHONPATH`,
    not a `.pth` file, in this project's dev container) cannot shadow it."""
    script = f"import sys; sys.path.insert(0, {str(site_packages)!r}); import agentic_hil; print(agentic_hil.__spec__.origin)"
    # A bare environment, but not barer than the interpreter itself can stand:
    # on Windows, CPython's startup asks the CryptoAPI for hash randomization,
    # and that call fails without SYSTEMROOT ("failed to get random numbers"),
    # observed on the Python 3.10 CI runner.
    environment = {"PATH": os.environ.get("PATH", "")}
    for name in ("SYSTEMROOT", "SYSTEMDRIVE"):
        if name in os.environ:
            environment[name] = os.environ[name]
    return subprocess.run(
        [sys.executable, "-S", "-c", script],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


def test_empty_directory_removal_command_quotes_a_posix_path_with_spaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unquoted path with spaces splits into several `rmdir` arguments and finishes nothing."""
    from agentic_hil.upgrade import empty_directory_removal_command

    monkeypatch.setattr("agentic_hil.upgrade._host_rmdir_refuses_nonempty_directories", lambda: True)

    command = empty_directory_removal_command("/opt/my venv/site-packages/agentic_hil")

    assert command == "rmdir '/opt/my venv/site-packages/agentic_hil'"
    assert shlex.split(command) == ["rmdir", "/opt/my venv/site-packages/agentic_hil"]


def test_empty_directory_removal_command_uses_dotnet_delete_where_rmdir_would_not_refuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where `rmdir` is PowerShell's `Remove-Item` in disguise, it does not refuse a non-empty directory
    the way POSIX's does -- it can prompt to remove it and everything inside instead. The line for that
    host must be one that actually refuses, `[System.IO.Directory]::Delete` with `recursive: false`."""
    from agentic_hil.upgrade import empty_directory_removal_command

    monkeypatch.setattr("agentic_hil.upgrade._host_rmdir_refuses_nonempty_directories", lambda: False)

    command = empty_directory_removal_command(r"C:\Users\me\AppData\Local\Programs\agentic_hil")

    assert command == r"[System.IO.Directory]::Delete('C:\Users\me\AppData\Local\Programs\agentic_hil', $false)"


def test_empty_directory_removal_command_escapes_a_single_quote_for_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    """A literal PowerShell string doubles an embedded `'` rather than ending the string early."""
    from agentic_hil.upgrade import empty_directory_removal_command

    monkeypatch.setattr("agentic_hil.upgrade._host_rmdir_refuses_nonempty_directories", lambda: False)

    command = empty_directory_removal_command("C:\\Users\\o'brien\\agentic_hil")

    assert command == "[System.IO.Directory]::Delete('C:\\Users\\o''brien\\agentic_hil', $false)"


# ---------------------------------------------------------------------------
# What an upgrade leaves behind outside the package: the agent skills and the
# MCP registrations this installation wrote. Neither is inside the package, so
# replacing the package leaves both describing a release that is gone, and the
# registration names a launcher an upgrade is entitled to move.


def _upgrade_with_refresh(
    monkeypatch: pytest.MonkeyPatch,
    *,
    agent_install: subprocess.CompletedProcess[str] = AGENT_INSTALL_DONE,
) -> list[tuple[list[str], str | None]]:
    return _recording_manager(
        monkeypatch,
        answers={
            "resolution": PIP_WOULD_INSTALL_A_RELEASE,
            "install": MANAGER_INSTALLED,
            "version": _version_answer("9.9.9"),
            "agent-install": agent_install,
        },
    )


def test_a_successful_upgrade_refreshes_only_the_agents_this_installation_had_set_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rule that keeps a maintenance command from registering MCP servers.

    An agent with a skill or a registration already there had this installation
    set up for it, and both files describe a release that has just been
    replaced. An agent with neither was never set up, and an upgrade that
    installed for it would be adding a server to somebody's machine on the
    strength of `agentic-hil upgrade`."""
    _place_agent_skill("opencode")
    calls = _upgrade_with_refresh(monkeypatch)

    result = upgrade_installation([])

    assert result["ok"] is True
    refreshed = {entry["agent"]: entry for entry in result["refreshed"]}
    assert set(refreshed) == {"opencode", "claude-code", "codex"}
    assert refreshed["opencode"]["skill"] is True
    assert refreshed["opencode"]["registration"] is True
    for untouched in ("claude-code", "codex"):
        assert refreshed[untouched]["skill"] is False
        assert refreshed[untouched]["registration"] is False
        assert "Nothing to refresh" in refreshed[untouched]["summary"]
    # Exactly one refresh, run out of the new package rather than in this
    # process, which still holds the release that was just replaced.
    invocations = [command for command, _cwd in calls if "agent-install" in command]
    assert invocations == [[sys.executable, "-m", "agentic_hil", "agent-install", "--agent", "opencode", "--force", "--json"]]


def test_a_registration_that_exists_without_a_skill_is_refreshed_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Either half being present is what marks an agent as one of ours.

    A registration alone is the state an operator reaches by removing a skill
    file, and it is the half that names the launcher, so it is the one an
    upgrade most has to rewrite."""
    registration = Path.home() / ".claude.json"
    registration.write_text(json.dumps({"mcpServers": {"agentic-hil": {"type": "stdio", "command": "agentic-hil", "args": ["mcp-stdio"]}}}), encoding="utf-8")
    calls = _upgrade_with_refresh(monkeypatch)

    result = upgrade_installation([])

    invocations = [command for command, _cwd in calls if "agent-install" in command]
    assert invocations == [[sys.executable, "-m", "agentic_hil", "agent-install", "--agent", "claude-code", "--force", "--json"]]
    assert "Claude Code has this server registered, so restart it to load the new release." in result["summary"]
    assert result["summary"].endswith("The MCP registration was rewritten for Claude Code, so that restart is also what picks up the launcher this upgrade resolved.")


def test_naming_an_agent_narrows_the_refresh_and_never_widens_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--agent` selects among the agents that are set up, and adds none.

    Naming an agent that has neither half still installs nothing for it and
    says so, which is the same rule the unnamed case follows: an upgrade does
    not decide that somebody wants a new agent integration."""
    _place_agent_skill("opencode")
    calls = _upgrade_with_refresh(monkeypatch)

    result = upgrade_installation(["codex"])

    assert [entry["agent"] for entry in result["refreshed"]] == ["codex"]
    assert result["refreshed"][0]["registration"] is False
    assert not [command for command, _cwd in calls if "agent-install" in command]


def test_a_refresh_that_failed_is_reported_and_does_not_fail_the_upgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The package moved, which is what this command promises.

    What did not is a file maintained for somebody else's program, so it is
    reported per agent with the exact line that finishes it, and the upgrade
    that did succeed is not turned into a failure by it."""
    _place_agent_skill("opencode")
    _upgrade_with_refresh(monkeypatch, agent_install=subprocess.CompletedProcess([], 1, "", "could not write the skill"))

    result = upgrade_installation([])

    assert result["ok"] is True
    assert result["upgraded_on_disk"] is True
    entry = result["refreshed"][0]
    assert entry["agent"] == "opencode"
    assert entry["ok"] is False
    assert entry["skill"] is False
    assert entry["registration"] is False
    assert entry["command"] == [sys.executable, "-m", "agentic_hil", "agent-install", "--agent", "opencode", "--force", "--json"]
    assert "could not be refreshed for opencode" in result["summary"]


def test_a_registration_that_was_already_current_asks_for_no_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a rewrite is something an agent host has to be restarted to pick up.

    `agent-install` reports an entry that already named this launcher as
    skipped. It is in place and current, so the refresh succeeded; nothing
    changed in the file, so naming the agent in a restart sentence would send
    an operator to close a host for no reason."""
    _place_agent_skill("opencode")
    already = subprocess.CompletedProcess[str]([], 0, json.dumps({"ok": True, "steps": {"skill_install": {"ok": True}, "mcp_config": {"ok": True, "skipped": True}}}), "")
    _upgrade_with_refresh(monkeypatch, agent_install=already)

    result = upgrade_installation([])

    entry = result["refreshed"][0]
    assert entry["ok"] is True
    assert entry["registration"] is True
    assert entry["registration_rewritten"] is False
    assert "restart opencode" not in result["summary"]


def test_the_command_that_clears_a_pin_exists_only_where_a_pin_can_be_recorded(tmp_path: Path) -> None:
    """Only `uv tool` and `pipx` reinstall from a requirement of their own.

    The `uv pip` and `pip` paths take the requirement from the command line this
    program builds, which never pins, so there is no pin for a command to clear
    and none is invented. A pin nobody can name a fix for is reported as the
    plain unchanged outcome, never as advice that does not exist.
    """

    def check_row(_workspace, monkeypatch, manager: str, command: list[str], expected: str | None) -> None:
        from agentic_hil.upgrade import _unpinned_reinstall_command

        monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))

        assert _unpinned_reinstall_command(manager, command) == expected

    rows = parameter_rows([
        ("uv", ["uv.exe", "tool", "upgrade", "agentic-hil"], 'uv tool install "agentic-hil[can]@latest"'),
        ("pipx", ["pipx.exe", "upgrade", "agentic-hil"], 'pipx install --force "agentic-hil[can]"'),
        ("uv", ["uv.exe", "pip", "install", "--python", "PYTHON", "--upgrade", "agentic-hil[can]"], None),
        ("pip", ["PYTHON", "-m", "pip", "install", "--upgrade", "agentic-hil[can]"], None),
    ], multiple=True, ids=['uv-command0-uv tool install "agentic-hil[can]@latest"', 'pipx-command1-pipx install --force "agentic-hil[can]"', 'uv-command2-None', 'pip-command3-None'])
    check_parameter_rows(tmp_path, rows, check_row)


def test_upgrade_rejects_unknown_agent_before_mutating_installation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agentic_hil.upgrade._run_upgrade_process", lambda *_args, **_kwargs: pytest.fail("must not run"))

    result = upgrade_installation(["unknown"])

    assert result["ok"] is False
    assert result["error_type"] == "unsupported_agent"


def test_upgrade_selects_manager_owning_running_installation(tmp_path: Path) -> None:
    def check_row(_workspace, monkeypatch, prefix: str, installer: str, manager: str, expected: list[str]) -> None:
        from agentic_hil.upgrade import _upgrade_command

        monkeypatch.setattr(sys, "prefix", prefix)
        monkeypatch.setattr(sys, "executable", "PYTHON")
        monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: installer)
        monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
        monkeypatch.setattr("agentic_hil.upgrade.shutil.which", lambda name: f"{name}.exe")

        selected_manager, command = _upgrade_command()

        assert selected_manager == manager
        assert command == expected

    rows = parameter_rows([
        ("C:/Users/op/AppData/Roaming/uv/tools/agentic-hil", "uv", "uv", ["uv.exe", "tool", "upgrade", "agentic-hil"]),
        ("C:/Users/op/.local/pipx/venvs/agentic-hil", "pip", "pipx", ["pipx.exe", "upgrade", "agentic-hil"]),
        ("C:/Users/op/venv", "uv", "uv", ["uv.exe", "pip", "install", "--python", "PYTHON", "--upgrade", "agentic-hil"]),
        ("C:/Python313", "pip", "pip", ["PYTHON", "-m", "pip", "install", "--upgrade", "agentic-hil"]),
    ], multiple=True, ids=['C:/Users/op/AppData/Roaming/uv/tools/agentic-hil-uv-uv-expected0', 'C:/Users/op/.local/pipx/venvs/agentic-hil-pip-pipx-expected1', 'C:/Users/op/venv-uv-uv-expected2', 'C:/Python313-pip-pip-expected3'])
    check_parameter_rows(tmp_path, rows, check_row)


# The receipt of an installation created with an exact requirement, in the shape
# `uv tool install "agentic-hil[can]==0.7.1"` writes it. The version matches the
# one uv's own pin hint names above, so a run driven by both is one machine.
_RECEIPT_PINNED_EXACTLY = """
[tool]
requirements = [
    { name = "agentic-hil", extras = ["can"], specifier = "==0.7.1" },
]
"""


def _relocated_uv_tool_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str) -> Path:
    """A uv tool environment somewhere other than uv's default tool directory.

    Where uv keeps its tool directory is a setting, and `UV_TOOL_DIR` moves it:
    the environment is then `<that directory>/agentic-hil`, with no `uv/tools`
    component in the path at all. Everything else is unchanged, and the receipt
    uv writes into every tool environment is still sitting inside it.
    """
    environment = tmp_path / "relocated-tools" / "agentic-hil"
    environment.mkdir(parents=True)
    (environment / "uv-receipt.toml").write_text(body, encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(environment))
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "uv")
    return environment


def test_a_uv_tool_installation_outside_the_default_tool_directory_is_still_uv_tool(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The reported defect: the manager was read off the shape of the path.

    `owning_manager()` recognised a uv tool installation by the substring
    `/uv/tools/agentic-hil` in `sys.prefix` and by nothing else, so an
    installation made under a relocated tool directory fell through to the
    `INSTALLER` file, answered `uv-pip`, and every surface that reads the answer
    was wrong at once: the upgrade ran `uv pip install --upgrade`, the receipt
    beside it was never read, the removal line named `uv pip uninstall` (which
    leaves the environment, the receipt and the launcher standing), and the
    environment stopped counting as this package's own.

    The definitive marker is the file uv writes into every tool environment and
    nothing else writes.
    """
    from agentic_hil.upgrade import (
        _dedicated_environment_root,
        _recorded_install,
        _upgrade_command,
        _uv_receipt,
        owning_manager,
        reinstall_command_with_extras,
        removal_command,
    )

    environment = _relocated_uv_tool_environment(monkeypatch, tmp_path, _RECEIPT_PINNED_EXACTLY)
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    monkeypatch.setattr("agentic_hil.upgrade.shutil.which", lambda name: f"{name}.exe")

    assert owning_manager() == "uv-tool"
    assert _upgrade_command() == ("uv", ["uv.exe", "tool", "upgrade", "agentic-hil"])
    # The receipt is read, so the pin it records can be reported at all.
    assert _uv_receipt() is not None
    assert _recorded_install().exact_pin == "==0.7.1"
    assert removal_command() == "uv tool uninstall agentic-hil"
    assert reinstall_command_with_extras(("can",)) == 'uv tool install "agentic-hil[can]@latest"'
    assert _dedicated_environment_root() == environment


def _upgrade_through_the_manager_this_installation_names(
    monkeypatch: pytest.MonkeyPatch,
    *,
    installed: subprocess.CompletedProcess[str],
    version_after: str,
    resolution: subprocess.CompletedProcess[str] | None = None,
) -> list[list[str]]:
    """One upgrade with the manager choice left to the code under test.

    `_upgrade_reporting` hands the manager and the command in, which is what
    every outcome test wants and exactly what a test about the choice itself must
    not do. Here only the subprocesses are answered, so the command that runs is
    the one `_upgrade_command()` built out of this installation.
    """
    calls: list[list[str]] = []

    def run(invoked: list[str], *, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(invoked)
        if invoked[-1] == "--version":
            return subprocess.CompletedProcess(invoked, 0, f"{version_after}\n", "")
        if "--dry-run" in invoked and resolution is not None:
            return resolution
        return installed

    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", list)
    monkeypatch.setattr("agentic_hil.upgrade._run_upgrade_process", run)
    monkeypatch.setattr("agentic_hil.upgrade.shutil.which", lambda name: f"{name}.exe")
    return calls


def test_a_relocated_uv_tool_installation_is_not_upgraded_across_its_recorded_pin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The whole of the reported defect, end to end.

    On a relocated tool directory `agentic-hil upgrade` ran
    `uv pip install --upgrade`, which uninstalls the pinned release, installs the
    newest one, exits 0 and leaves uv's receipt still recording the old exact
    requirement. The run reported `ok: true` and `upgraded_on_disk: true` over an
    installation the operator had deliberately pinned, and said nothing about the
    requirement it had just overridden.

    The command that runs is `uv tool upgrade`, which honours the pin, and the
    refusal that already exists for a pin is the one this reaches.
    """
    _relocated_uv_tool_environment(monkeypatch, tmp_path, _RECEIPT_PINNED_EXACTLY)
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    calls = _upgrade_through_the_manager_this_installation_names(
        monkeypatch,
        installed=_uv_said_nothing_to_upgrade(_UV_EXACT_PIN_HINT),
        version_after=__version__,
    )

    result = upgrade_installation()

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_blocked_by_pin"
    assert result["pinned_version"] == "0.7.1"
    assert result["reinstall_command"] == 'uv tool install "agentic-hil[can]@latest"'
    # The one command that could have replaced this installation, and the shape
    # it must never have here.
    assert ["uv.exe", "tool", "upgrade", "agentic-hil"] in calls
    assert not any("pip" in invoked for invoked in calls if invoked[0] == "uv.exe")


def test_a_uv_tool_installation_in_the_default_directory_still_upgrades(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The neighbour: nothing about the ordinary installation moves.

    The default tool directory keeps answering `uv-tool`, the manager it runs is
    still `uv tool upgrade`, and an unpinned installation is still replaced and
    reported as replaced.
    """
    from agentic_hil.upgrade import owning_manager

    _uv_tool_receipt(monkeypatch, tmp_path, _RECEIPT_WITH_PYTEST)
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "uv")
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    calls = _upgrade_through_the_manager_this_installation_names(
        monkeypatch,
        installed=MANAGER_INSTALLED,
        version_after="9.9.9",
    )

    assert owning_manager() == "uv-tool"

    result = upgrade_installation()

    assert result["ok"] is True
    assert result["upgraded_on_disk"] is True
    assert result["version"] == "9.9.9"
    assert ["uv.exe", "tool", "upgrade", "agentic-hil"] in calls


def test_a_leftover_receipt_in_a_pipx_environment_does_not_make_it_a_uv_tool_one(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The guarantee the receipt read must not take away.

    A `uv-receipt.toml` that ended up inside a pipx venv is a file in a place
    that is not uv's, and reading it as ownership would send an operator to
    rebuild or empty an environment pipx is holding. The pipx prefix is decided
    before the receipt is looked for, exactly as it was before.
    """
    from agentic_hil.upgrade import _uv_receipt, owning_manager, removal_command

    environment = tmp_path / "pipx" / "venvs" / "agentic-hil"
    environment.mkdir(parents=True)
    (environment / "uv-receipt.toml").write_text(_RECEIPT_PINNED_EXACTLY, encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(environment))
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "uv")

    assert owning_manager() == "pipx"
    assert _uv_receipt() is None
    assert removal_command() == "pipx uninstall agentic-hil"


def test_an_ordinary_environment_uv_pip_installed_into_is_still_a_uv_pip_one(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The other neighbour: no receipt is no tool installation, and that is right.

    `uv pip install agentic-hil` into a virtual environment writes `INSTALLER` =
    `uv` and no receipt, because there is no tool installation to record. That
    environment keeps the `uv pip` answer it had, and it has to: `uv tool
    upgrade` would refuse to act on an environment uv does not manage as a tool.
    """
    from agentic_hil.upgrade import _dedicated_environment_root, owning_manager

    environment = tmp_path / "venv"
    environment.mkdir()
    monkeypatch.setattr(sys, "prefix", str(environment))
    monkeypatch.setattr(sys, "executable", "PYTHON")
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "uv")

    assert owning_manager() == "uv-pip"
    assert _dedicated_environment_root() is None


def test_a_prefix_whose_receipt_cannot_be_looked_for_refuses_instead_of_guessing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manager that cannot be established is not a manager to hand the machine to.

    "The receipt is not there" and "nobody here can tell whether it is" are
    different facts, and only the first says this is not a uv tool installation.
    Answering the second with `uv-pip` is what runs `uv pip install --upgrade`
    over a receipt that is lying right there, which is the defect itself with one
    extra step. So the upgrade refuses and nothing that could replace the
    installation is run.
    """
    from agentic_hil.config import ConfigError
    from agentic_hil.upgrade import _upgrade_command, owning_manager

    monkeypatch.setattr("agentic_hil.upgrade._uv_tool_receipt_present", lambda: None)
    monkeypatch.setattr(sys, "prefix", "PREFIX")
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "uv")
    monkeypatch.setattr("agentic_hil.upgrade._run_upgrade_process", lambda *_args, **_kwargs: pytest.fail("no manager was established, so none may run"))

    assert owning_manager() == "unknown"
    with pytest.raises(ConfigError) as refusal:
        _upgrade_command()
    assert refusal.value.error_type == "upgrade_manager_not_established"


@pytest.mark.skipif(os.name == "nt", reason="a directory that refuses to be listed needs POSIX permission bits")
def test_a_prefix_that_refuses_to_be_listed_is_not_read_as_having_no_receipt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The reader itself: absent and unreadable are two answers, not one.

    `Path.is_file()` swallows the refusal and answers False for both, which is
    the answer "this is not a uv tool installation" given about a directory
    nobody looked inside.
    """
    from agentic_hil.upgrade import _uv_tool_receipt_present

    environment = tmp_path / "relocated-tools" / "agentic-hil"
    environment.mkdir(parents=True)
    (environment / "uv-receipt.toml").write_text(_RECEIPT_PINNED_EXACTLY, encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(environment))
    environment.chmod(0o000)
    try:
        if os.access(environment, os.R_OK):
            pytest.skip("this user reads a directory with no read bit, so the refusal cannot be reproduced here")
        assert _uv_tool_receipt_present() is None
    finally:
        environment.chmod(0o700)


def test_the_removal_line_comes_from_the_manager_that_owns_the_installation(tmp_path: Path) -> None:
    """`uninstall` ends on this line, and it has to name the same manager an
    upgrade would have run.

    The four branches are the upgrade's own, through `owning_manager`, so a
    machine can never be told to empty an environment a different manager is
    holding. No PATH lookup: this is a line to print, and a `uv` that is missing
    right now says nothing about whether the operator will have one when they
    run it. No extras either, because a removal takes the distribution whole.
    """

    def check_row(_workspace, monkeypatch, prefix: str, installer: str, expected: str) -> None:
        from agentic_hil.upgrade import removal_command

        monkeypatch.setattr(sys, "prefix", prefix)
        monkeypatch.setattr(sys, "executable", "PYTHON")
        monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: installer)
        monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can", "pyocd"))
        monkeypatch.setattr("agentic_hil.upgrade.shutil.which", lambda _name: pytest.fail("a line to print needs no manager on PATH"))

        assert removal_command() == expected

    rows = parameter_rows([
        ("C:/Users/op/AppData/Roaming/uv/tools/agentic-hil", "uv", "uv tool uninstall agentic-hil"),
        ("C:/Users/op/.local/pipx/venvs/agentic-hil", "pip", "pipx uninstall agentic-hil"),
        ("C:/Users/op/venv", "uv", 'uv pip uninstall --python "PYTHON" agentic-hil'),
        ("C:/Python313", "pip", '"PYTHON" -m pip uninstall agentic-hil'),
    ], multiple=True, ids=['C:/Users/op/AppData/Roaming/uv/tools/agentic-hil-uv-uv tool uninstall agentic-hil', 'C:/Users/op/.local/pipx/venvs/agentic-hil-pip-pipx uninstall agentic-hil', 'C:/Users/op/venv-uv-uv pip uninstall --python "PYTHON" agentic-hil', 'C:/Python313-pip-"PYTHON" -m pip uninstall agentic-hil'])
    check_parameter_rows(tmp_path, rows, check_row)


@pytest.mark.parametrize(
    ("prefix", "installer", "expected"),
    [
        ("C:/Users/op/venv", "uv", ["uv.exe", "pip", "install", "--python", "PYTHON", "--upgrade", "agentic-hil[can,pyocd]"]),
        ("C:/Python313", "pip", ["PYTHON", "-m", "pip", "install", "--upgrade", "agentic-hil[can,pyocd]"]),
    ],
)
def test_upgrade_asks_for_the_extras_that_are_installed(
    prefix: str,
    installer: str,
    expected: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pip paths take the requirement from here, so it has to name the extras.

    Measured against a real installation: an upgrade requesting the bare
    distribution re-resolves without `can` or `pyocd`, so whatever the extra
    installed is never moved with the release that now depends on it. The uv
    tool and pipx paths need nothing here because both reinstall from a
    requirement their own receipt already records with its extras.
    """
    from agentic_hil.upgrade import _upgrade_command

    monkeypatch.setattr(sys, "prefix", prefix)
    monkeypatch.setattr(sys, "executable", "PYTHON")
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: installer)
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can", "pyocd"))
    monkeypatch.setattr("agentic_hil.upgrade.shutil.which", lambda name: f"{name}.exe")

    _manager, command = _upgrade_command()

    assert command == expected


def test_installed_extras_names_only_the_extras_whose_requirements_are_present() -> None:
    """Read against the real distribution metadata, not a fixture of it.

    `can` is a requirement of this suite, so it must be reported. `pyocd` is what
    tells the two apart on the canonical development environment, which does not
    install it, but an environment that does is legitimate, and is the only one
    where the pyOCD phrase tests run at all, so pinning its absence outright
    would make installing the extra fail the suite. What is pinned instead is
    that the answer tracks what is installed, asked here through the import
    system rather than through the metadata the function itself reads.
    """
    from importlib.util import find_spec

    from agentic_hil.upgrade import _installed_extras

    extras = _installed_extras()

    assert "can" in extras
    assert ("pyocd" in extras) is (find_spec("pyocd") is not None)


def _fake_process(pid: int, parent_pid: int, image: str, created_ns: int = 100) -> ProcessImage:
    return ProcessImage(pid=pid, parent_pid=parent_pid, image=image, created_ns=created_ns)


_TOOL_ENV = "C:/Users/op/AppData/Roaming/uv/tools/agentic-hil"
# The measured Windows shape of one `agentic-hil upgrade` run: the user-level
# shim starts a launcher inside the tool environment, and that launcher starts
# the interpreter whose image is the base Python outside it. The code runs in
# the last one, so the process holding `Scripts/python.exe` open is its parent.
_UPGRADE_ITSELF = (
    _fake_process(100, 1, "C:/Users/op/.local/bin/agentic-hil.exe", created_ns=10),
    _fake_process(200, 100, f"{_TOOL_ENV}/Scripts/python.exe", created_ns=20),
    _fake_process(300, 200, "C:/Users/op/AppData/Roaming/uv/python/cpython-3.13/python.exe", created_ns=30),
)


def _watch_installation(
    monkeypatch: pytest.MonkeyPatch,
    processes: tuple[ProcessImage, ...],
    *,
    prefix: str = _TOOL_ENV,
    executable: str | None = None,
) -> None:
    monkeypatch.setattr(sys, "prefix", prefix)
    monkeypatch.setattr(sys, "executable", executable or f"{prefix}/Scripts/python.exe")
    monkeypatch.setattr("agentic_hil.upgrade.os.getpid", lambda: 300)
    monkeypatch.setattr("agentic_hil.upgrade.snapshot_process_images", lambda: processes)


def test_the_upgrading_process_does_not_report_itself_as_holding_the_installation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Otherwise the guard refuses every upgrade there is, including valid ones.

    `agentic-hil upgrade` runs out of the installation it replaces, and on
    Windows it reaches its own code through a launcher inside that environment.
    Excluding only the current pid would leave that launcher looking exactly
    like a running MCP server.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    _watch_installation(monkeypatch, _UPGRADE_ITSELF)

    assert _processes_holding_installation() == []


def test_a_second_process_in_the_installation_is_reported_with_pid_and_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP server the agent host started is a sibling, never an ancestor."""
    from agentic_hil.upgrade import _processes_holding_installation

    server = _fake_process(400, 999, f"{_TOOL_ENV}/Scripts/python.exe", created_ns=5)
    _watch_installation(monkeypatch, (*_UPGRADE_ITSELF, server))

    holders = _processes_holding_installation()

    assert holders == [{"pid": 400, "image": f"{_TOOL_ENV}/Scripts/python.exe"}]


def test_a_reused_parent_pid_does_not_hide_a_process_holding_the_installation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pid is reused once its process exits, and the walk must not follow it.

    Here pid 200 is younger than the process that claims it as a parent, so it
    cannot be the launcher this run came through: it is a different Agentic HIL
    process that inherited the number, and hiding it is what would destroy the
    installation.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    recycled = (
        _fake_process(100, 1, "C:/Users/op/.local/bin/agentic-hil.exe", created_ns=10),
        _fake_process(200, 100, f"{_TOOL_ENV}/Scripts/python.exe", created_ns=90),
        _fake_process(300, 200, "C:/Users/op/AppData/Roaming/uv/python/cpython-3.13/python.exe", created_ns=30),
    )
    _watch_installation(monkeypatch, recycled)

    assert _processes_holding_installation() == [{"pid": 200, "image": f"{_TOOL_ENV}/Scripts/python.exe"}]


def test_a_shared_prefix_counts_only_this_distributions_own_console_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `pip --user` or system prefix runs every other Python program too.

    Reading each of those as a holder would refuse an upgrade because something
    unrelated happens to be running, which is worse than the bug this guards.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    # A shared prefix has a real shape per platform, and the console script only
    # sits where that platform puts it: `<prefix>/Scripts/agentic-hil.exe` beside
    # a Windows interpreter at the prefix root, `<prefix>/bin/agentic-hil` beside
    # a POSIX one already inside `bin`.
    shared, interpreter, script = (
        ("C:/Python313", "C:/Python313/python.exe", "C:/Python313/Scripts/agentic-hil.exe")
        if os.name == "nt"
        else ("/opt/python313", "/opt/python313/bin/python3", "/opt/python313/bin/agentic-hil")
    )
    unrelated = _fake_process(400, 999, interpreter, created_ns=5)
    ours = _fake_process(401, 999, script, created_ns=5)
    _watch_installation(monkeypatch, (*_UPGRADE_ITSELF, unrelated, ours), prefix=shared, executable=interpreter)

    assert _processes_holding_installation() == [{"pid": 401, "image": script}]


def test_nothing_is_reported_where_the_platform_replaces_a_running_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host that cannot answer the question reports no list rather than an empty one.

    Empty and "cannot say" are different claims, and only the first is worth
    printing. The upgrade completes either way and nothing is lost, so a refusal
    there would block a valid upgrade over a failure that host does not have.

    None rather than the empty list, because the empty list is the answer "the
    table was read and nothing of ours was in it", and returning it here put
    "No restart is needed." on the summaries of every macOS bench and of every
    Windows host whose snapshot raised.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    monkeypatch.setattr(sys, "prefix", _TOOL_ENV)
    monkeypatch.setattr("agentic_hil.upgrade.snapshot_process_images", lambda: None)

    assert _processes_holding_installation() is None


def test_a_reported_process_carries_the_project_it_runs_in_and_when_it_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pid and image were all an operator got, and two servers look alike in them.

    What tells one bench's MCP server from another's is the project its host
    opened it for, which is the directory it was started in, and how long it has
    been up. Both are read per process and both are left off where the host did
    not answer, so no entry carries a field that had to be invented.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    server = _fake_process(400, 999, f"{_TOOL_ENV}/Scripts/python.exe", created_ns=134_330_660_430_000_000)
    _watch_installation(monkeypatch, (*_UPGRADE_ITSELF, server))
    monkeypatch.setattr("agentic_hil.upgrade.process_working_directory", lambda pid: "/projects/blinky" if pid == 400 else None)

    assert _processes_holding_installation() == [
        {
            "pid": 400,
            "image": f"{_TOOL_ENV}/Scripts/python.exe",
            "working_directory": "/projects/blinky",
            "started_at": "2026-09-05T07:14:03+00:00",
        }
    ]


def test_a_creation_time_the_host_did_not_report_is_never_read_as_one() -> None:
    """Zero is what both readers write when the platform answered with no time.

    Converted as a FILETIME it is midnight on the first of January 1601, and a
    result that printed that would be stating a fact about the operator's
    machine that came from nowhere. Anything at or below the Unix epoch is the
    same kind of value, because no process running right now started before
    1970. The floor is what makes the two hosts agree: Windows raises on such a
    number out of `fromtimestamp` and drops the field by accident, and Linux
    converts it happily and prints 1601."""
    from agentic_hil.process import filetime_epoch_seconds

    assert filetime_epoch_seconds(0) is None
    assert filetime_epoch_seconds(-1) is None
    assert filetime_epoch_seconds(5) is None
    assert filetime_epoch_seconds(11_644_473_600 * 10_000_000) is None
    assert filetime_epoch_seconds(134_330_660_430_000_000) == pytest.approx(1788592443.0)


def test_a_process_whose_host_answered_neither_carries_neither_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A creation time of zero is not a moment in 1601, and an unreadable cwd is not one."""
    from agentic_hil.upgrade import _processes_holding_installation

    server = _fake_process(400, 999, f"{_TOOL_ENV}/Scripts/python.exe", created_ns=0)
    _watch_installation(monkeypatch, (*_UPGRADE_ITSELF, server))
    monkeypatch.setattr("agentic_hil.upgrade.process_working_directory", lambda _pid: None)

    assert _processes_holding_installation() == [{"pid": 400, "image": f"{_TOOL_ENV}/Scripts/python.exe"}]


def _proc_lists_the_reader(proc: Path) -> None:
    """The entry every real procfs carries: the process that is reading it.

    A `/proc` with nothing mounted on it lists no process at all, and one that
    is mounted lists at least its reader, so the entry for this very process is
    what tells a table that was read from a directory that merely exists
    (#475). Created after whatever `os.getpid` a test has patched in, so it is
    the reader as the code under test sees it, and without an `exe`, so the
    reader is never mistaken for a holder of the installation. `self` links to
    the bare pid the way procfs links it, so a reader that compares the link
    target with the pid string sees here what it sees on a real host.
    """
    own = proc / str(os.getpid())
    own.mkdir(parents=True, exist_ok=True)
    (own / "status").write_text("Name:\tpytest\nPPid:\t1\n", encoding="utf-8")
    link = proc / "self"
    if not link.exists() and not link.is_symlink():
        link.symlink_to(str(os.getpid()), target_is_directory=True)


@pytest.mark.skipif(os.name == "nt", reason="the /proc reader needs the symlinks a POSIX host makes without privileges")
def test_a_linux_host_reads_its_process_table_out_of_proc(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The reader that lets a Linux bench name the servers running out of it.

    Until this, the process table was a Windows-only answer, because the only
    caller was asking whether a file could be replaced. Naming the processes
    that keep the old copy is a question on every host, and the reported defect
    was measured on a Linux bench: a live `agentic-hil mcp-stdio`, an upgrade
    that swapped the environment underneath it, and a result with no field
    saying so.

    The entry that cannot be read is left out rather than guessed at, which is
    the same rule the Windows reader applies to a process it cannot open.
    """
    from agentic_hil.process import filetime_epoch_seconds, process_working_directory, snapshot_process_images

    proc = tmp_path / "proc"
    project = tmp_path / "projects" / "blinky"
    project.mkdir(parents=True)
    interpreter = tmp_path / "tools" / "agentic-hil" / "bin" / "python3"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("", encoding="utf-8")
    live = proc / "4242"
    live.mkdir(parents=True)
    (live / "exe").symlink_to(interpreter)
    (live / "cwd").symlink_to(project)
    (live / "status").write_text("Name:\t(python3) 3\nPPid:\t7\n", encoding="utf-8")
    # The two files the start time is read out of, shaped the way Linux writes
    # them: a comm field carrying a space and a bracket of its own, so a reader
    # that split the whole line on whitespace would take the wrong field, and
    # 4200 clock ticks since boot as field 22.
    (live / "stat").write_text(f"4242 (python3 (worker)) {' '.join(['0'] * 19)} 4200 0 0\n", encoding="utf-8")
    (proc / "stat").write_text("cpu  1 2 3\nbtime 1700000000\nprocesses 12\n", encoding="utf-8")
    # A process whose executable this user may not read, and the non-numeric
    # entries every /proc carries.
    (proc / "99").mkdir()
    _proc_lists_the_reader(proc)
    (proc / "uptime").write_text("1 1\n", encoding="utf-8")
    monkeypatch.setattr("agentic_hil.process._PROC", str(proc))

    snapshot = snapshot_process_images()

    assert snapshot is not None
    assert [(entry.pid, entry.parent_pid, entry.image) for entry in snapshot] == [(4242, 7, str(interpreter))]
    # Boot time plus this process's own `starttime`, and not the moment /proc was
    # first looked at.
    assert filetime_epoch_seconds(snapshot[0].created_ns) == pytest.approx(1700000000 + 4200 / os.sysconf("SC_CLK_TCK"))
    assert process_working_directory(4242) == str(project)
    assert process_working_directory(99) is None


@pytest.mark.skipif(os.name == "nt", reason="the /proc reader answers only on a host that publishes one")
def test_a_proc_with_nothing_mounted_on_it_is_not_a_table_that_was_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """#475, the first path: an empty `/proc` was read as "nothing is running".

    A chroot and a minimal container image carry a `/proc` with nothing mounted
    on it. The directory exists, so the reader accepted it, and it lists no
    process, so the reader answered the empty tuple: the claim that the table
    was read and none of ours was in it, which the upgrade turned into
    `restart_required: false`. Nothing raised on the way, because `os.listdir`
    on an empty directory does not, so the `OSError` guard beside it never
    fired. No real procfs is ever empty, since the reading process is in it: a
    listing without the reader is a table that was not read, and the answer is
    the same None a host with no table at all gives.
    """
    from agentic_hil.process import snapshot_process_images

    proc = tmp_path / "proc"
    proc.mkdir()
    monkeypatch.setattr("agentic_hil.process._PROC", str(proc))

    assert snapshot_process_images() is None


@pytest.mark.skipif(os.name == "nt", reason="the /proc reader answers only on a host that publishes one")
def test_a_proc_that_does_not_list_the_reading_process_was_not_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The same rule where the directory is not empty.

    Entries for other processes and a `stat` file are not evidence that this
    process was looked at by the table it is reading: the one entry a mounted
    procfs cannot lack is the reader's own, so a listing without it was not
    read either, whatever else it holds.
    """
    from agentic_hil.process import snapshot_process_images

    proc = tmp_path / "proc"
    interpreter = tmp_path / "tools" / "agentic-hil" / "bin" / "python3"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("", encoding="utf-8")
    somebody_else = 4242 if os.getpid() != 4242 else 4243
    _proc_entry(proc, somebody_else, exe=interpreter)
    (proc / "stat").write_text("cpu  1 2 3\nbtime 1700000000\nprocesses 12\n", encoding="utf-8")
    (proc / "uptime").write_text("1 1\n", encoding="utf-8")
    monkeypatch.setattr("agentic_hil.process._PROC", str(proc))

    assert snapshot_process_images() is None


@pytest.mark.skipif(os.name == "nt", reason="the /proc reader answers only on a host that publishes one")
def test_a_host_with_no_proc_at_all_still_answers_that_it_cannot_say(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The neighbour that must not move: no directory is still None, not a raise."""
    from agentic_hil.process import snapshot_process_images

    monkeypatch.setattr("agentic_hil.process._PROC", str(tmp_path / "no-proc-here"))

    assert snapshot_process_images() is None


@pytest.mark.skipif(sys.platform != "linux", reason="a real child's start time is read out of /proc, which only Linux publishes")
def test_a_linux_start_time_is_when_the_process_started_and_not_when_it_was_looked_at() -> None:
    """The reported defect: every process looked new the first time it was read.

    procfs stamps a process directory's own inode times when the entry is first
    looked up, so `os.stat(f"/proc/{pid}").st_ctime` answered "now" for a server
    that had been up for hours, and `agentic-hil upgrade` printed that as
    ", started <ISO>" inside the very sentence that tells the operator whether
    that server predates the last upgrade. Measured before the fix: a `sleep 120`
    started 6.26 seconds earlier reported a creation 0.0 seconds ago.

    Against a real child, because the whole content of the fix is that the number
    comes from the kernel's own record of when the process began rather than from
    when this code first asked about it.
    """
    from agentic_hil.process import filetime_epoch_seconds, snapshot_process_images

    before = time.time()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    after = time.time()
    try:
        # Long enough that a lookup time and a start time cannot be mistaken for
        # one another, and short enough to stay a unit test.
        time.sleep(2.0)
        snapshot = snapshot_process_images()
        assert snapshot is not None
        entry = next(image for image in snapshot if image.pid == child.pid)
        reported = filetime_epoch_seconds(entry.created_ns)
        assert reported is not None
        # The child began between the two clock reads around its start. The
        # kernel records that as the boot time in whole seconds plus whole clock
        # ticks since boot, which can read up to a second and a tick early.
        tick = 1.0 / os.sysconf("SC_CLK_TCK")
        assert before - 1.0 - tick <= reported <= after
        assert time.time() - reported >= 1.5
    finally:
        child.kill()
        child.wait()


def _proc_entry(
    proc: Path,
    pid: int,
    *,
    exe: Path,
    cmdline: tuple[str, ...] = (),
    environment: tuple[str, ...] = (),
    parent_pid: int = 1,
) -> None:
    """One process directory shaped the way Linux publishes it."""
    entry = proc / str(pid)
    entry.mkdir(parents=True)
    (entry / "exe").symlink_to(exe)
    (entry / "status").write_text(f"Name:\tpython3\nPPid:\t{parent_pid}\n", encoding="utf-8")
    (entry / "cmdline").write_bytes(b"".join(f"{item}\0".encode() for item in cmdline))
    (entry / "environ").write_bytes(b"".join(f"{item}\0".encode() for item in environment))


def _scheme_paths(monkeypatch: pytest.MonkeyPatch, *, default: dict[str, Path], user: dict[str, Path]) -> None:
    """`sysconfig` answering for the two install schemes a faked installation has.

    Keyed by which scheme was asked for rather than by its name, because the name
    differs per platform: a macOS framework build prefers `osx_framework_user`
    where Linux answers `posix_user` and Windows `nt_user`. Any path this was not
    given falls through to what this interpreter really answers, so a test states
    only the directories its own installation is made of.
    """
    real_get_path = sysconfig.get_path

    def get_path(name: str, scheme: str | None = None, *more: object, **named: object) -> str:
        asked = user if scheme and scheme.endswith("_user") else default if scheme is None else {}
        if name in asked:
            return str(asked[name])
        return real_get_path(name, *([scheme] if scheme else []), *more, **named)

    monkeypatch.setattr("agentic_hil.upgrade.sysconfig.get_path", get_path)


@pytest.mark.skipif(os.name == "nt", reason="a POSIX venv's symlinked interpreter needs symlinks to reproduce")
def test_a_linux_server_started_by_the_environments_own_python_is_found(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The reported bench run: nothing this project shipped for Linux ever matched.

    With a live, initialised `agentic-hil mcp-stdio` running out of the tool
    environment, `agentic-hil upgrade --json` answered `restart_required: false`,
    carried no `restart_required_by` and said no restart was needed. A POSIX
    virtual environment's `bin/python` is a symlink to the system interpreter, so
    `/proc/<pid>/exe` resolves to `/usr/bin/python3.x` for every process that
    environment starts, and the image was the only thing being read.

    So the path the process was invoked by is read too. Here that is argv[0], the
    environment's own `bin/python` as the caller spelled it, which the resolution
    would have thrown away.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    proc = tmp_path / "proc"
    system_python = tmp_path / "usr" / "bin" / "python3.12"
    system_python.parent.mkdir(parents=True)
    system_python.write_text("", encoding="utf-8")
    environment = tmp_path / "uv" / "tools" / "agentic-hil"
    (environment / "bin").mkdir(parents=True)
    venv_python = environment / "bin" / "python"
    venv_python.symlink_to(system_python)
    _proc_entry(proc, 4242, exe=system_python, cmdline=(str(venv_python), "-c", "from agentic_hil.server import main; main()"))
    monkeypatch.setattr("agentic_hil.process._PROC", str(proc))
    monkeypatch.setattr(sys, "prefix", str(environment))
    monkeypatch.setattr(sys, "executable", str(venv_python))
    monkeypatch.setattr("agentic_hil.upgrade.os.getpid", lambda: 1)
    _proc_lists_the_reader(proc)

    assert _processes_holding_installation() == [{"pid": 4242, "image": str(system_python)}]


@pytest.mark.skipif(os.name == "nt", reason="a POSIX venv's symlinked interpreter needs symlinks to reproduce")
@pytest.mark.parametrize("named_by", ["console-script-as-argv0", "virtual-env-in-the-environment"])
def test_a_linux_server_is_found_by_its_console_script_or_by_virtual_env(
    named_by: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The other two ways a process says which environment it belongs to.

    An agent host starts the console script, so argv[0] is
    `<prefix>/bin/agentic-hil` and argv[1] is nothing; an activated environment
    puts `VIRTUAL_ENV` into every child it starts, which is what a shell session
    inside the environment leaves behind. Either is this installation's process.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    proc = tmp_path / "proc"
    system_python = tmp_path / "usr" / "bin" / "python3.12"
    system_python.parent.mkdir(parents=True)
    system_python.write_text("", encoding="utf-8")
    environment = tmp_path / "uv" / "tools" / "agentic-hil"
    (environment / "bin").mkdir(parents=True)
    venv_python = environment / "bin" / "python"
    venv_python.symlink_to(system_python)
    script = environment / "bin" / "agentic-hil"
    script.write_text("", encoding="utf-8")
    if named_by == "console-script-as-argv0":
        _proc_entry(proc, 4242, exe=system_python, cmdline=(str(script), "mcp-stdio"))
    else:
        _proc_entry(proc, 4242, exe=system_python, cmdline=("python3", "-m", "agentic_hil"), environment=(f"VIRTUAL_ENV={environment}", "HOME=/home/bench"))
    monkeypatch.setattr("agentic_hil.process._PROC", str(proc))
    monkeypatch.setattr(sys, "prefix", str(environment))
    monkeypatch.setattr(sys, "executable", str(venv_python))
    monkeypatch.setattr("agentic_hil.upgrade.os.getpid", lambda: 1)
    _proc_lists_the_reader(proc)

    assert [holder["pid"] for holder in _processes_holding_installation() or []] == [4242]


@pytest.mark.skipif(os.name == "nt", reason="a POSIX venv's symlinked interpreter needs symlinks to reproduce")
def test_a_linux_process_of_another_installation_is_still_not_claimed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The neighbouring direction, which is the whole risk of reading a command line.

    The same system interpreter runs every other Python program on the machine,
    and a second virtual environment beside this one is somebody else's. Neither
    the invoked path nor `VIRTUAL_ENV` names this installation's prefix, so
    neither is claimed and no upgrade is reported as held by an unrelated
    process.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    proc = tmp_path / "proc"
    system_python = tmp_path / "usr" / "bin" / "python3.12"
    system_python.parent.mkdir(parents=True)
    system_python.write_text("", encoding="utf-8")
    environment = tmp_path / "uv" / "tools" / "agentic-hil"
    (environment / "bin").mkdir(parents=True)
    (environment / "bin" / "python").symlink_to(system_python)
    other = tmp_path / "uv" / "tools" / "somethingelse"
    (other / "bin").mkdir(parents=True)
    (other / "bin" / "python").symlink_to(system_python)
    _proc_entry(proc, 100, exe=system_python, cmdline=(str(other / "bin" / "python"), "-m", "somethingelse"))
    _proc_entry(proc, 101, exe=system_python, cmdline=("python3", "-m", "http.server"), environment=(f"VIRTUAL_ENV={other}",))
    monkeypatch.setattr("agentic_hil.process._PROC", str(proc))
    monkeypatch.setattr(sys, "prefix", str(environment))
    monkeypatch.setattr(sys, "executable", str(environment / "bin" / "python"))
    monkeypatch.setattr("agentic_hil.upgrade.os.getpid", lambda: 1)
    _proc_lists_the_reader(proc)

    assert _processes_holding_installation() == []


PIP_USER_SERVER_RECORDING = Path(__file__).resolve().parent / "fixtures" / "pip_user_mcp_server_process_recording.json"


@pytest.mark.skipif(os.name == "nt", reason="the /proc reader needs the symlinks a POSIX host makes without privileges")
def test_a_linux_server_started_through_a_user_installations_console_script_is_found(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The recorded bench run: a `pip install --user` server nobody was named for.

    A user installation owns no prefix. Its interpreter is the system one, so the
    image is the same for every Python program on the host, and there is no
    `VIRTUAL_ENV` to read. With the account's server holding the board,
    `agentic-hil upgrade` answered no `restart_required_by` at all. What names
    that server is the console script the kernel passed as argv[1] when it ran
    the script's `#!` line. The scripts pip installed beside it, run the same
    way, are the neighbours that stay unclaimed, and so is the upgrade, which
    runs through the very same console script.

    The recorded installation's own scheme is faked too, because that is what
    decides whose console script `<home>/.local/bin/agentic-hil` is: the package
    sits in the recorded per-user `purelib`, which is what a
    `pip install --user` install writes, and the per-user script directory is
    therefore this installation's rather than the system `bin` beside the
    interpreter.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    recording = json.loads(PIP_USER_SERVER_RECORDING.read_text(encoding="utf-8"))["recording"]
    server, interpreter = recording["server"], recording["interpreter"]
    home = tmp_path / "home"

    def here(recorded: str) -> Path:
        """A recorded path on this machine: the account's home and the root both under `tmp_path`."""
        return home / recorded.removeprefix("<home>/") if recorded.startswith("<home>/") else tmp_path / recorded.lstrip("/")

    def launched(argv: list[str]) -> tuple[str, ...]:
        return tuple(str(here(argument)) if argument.startswith(("/", "<home>/")) else argument for argument in argv)

    image = here(server["exe"])
    image.parent.mkdir(parents=True)
    image.write_text("", encoding="utf-8")
    python = here(interpreter["executable"])
    python.symlink_to(image)
    user_scripts = here(interpreter["user_scripts"])
    user_scripts.mkdir(parents=True)
    for name in recording["scripts_beside"]:
        (user_scripts / name).write_text(f"#!{python}\n", encoding="utf-8")
    project = here(server["cwd"])
    project.mkdir(parents=True)
    proc = tmp_path / "proc"
    _proc_entry(proc, 4242, exe=image, cmdline=launched(server["argv"]))
    (proc / "4242" / "cwd").symlink_to(project)
    neighbours = [name for name in recording["scripts_beside"] if name != "agentic-hil"]
    for pid, name in enumerate(neighbours, start=4300):
        _proc_entry(proc, pid, exe=image, cmdline=(str(python), str(user_scripts / name)))
    _proc_entry(proc, 4100, exe=image, cmdline=(str(python), str(user_scripts / "agentic-hil"), "upgrade", "--json"))
    user_purelib = here(interpreter["user_purelib"])
    _scheme_paths(
        monkeypatch,
        default={"scripts": here(interpreter["prefix"]) / "bin", "purelib": here(interpreter["prefix"]) / "lib" / user_purelib.parent.name / "site-packages"},
        user={"scripts": user_scripts, "purelib": user_purelib},
    )
    monkeypatch.setattr("agentic_hil.process._PROC", str(proc))
    monkeypatch.setattr("agentic_hil.upgrade.owning_manager", lambda: recording["upgrade"]["manager"])
    monkeypatch.setattr("agentic_hil.upgrade._distribution_site_directory", lambda: str(user_purelib))
    monkeypatch.setattr(sys, "prefix", str(here(interpreter["prefix"])))
    monkeypatch.setattr(sys, "executable", str(python))
    monkeypatch.setattr("agentic_hil.upgrade.os.getpid", lambda: 4100)
    _proc_lists_the_reader(proc)

    assert _processes_holding_installation() == [{"pid": 4242, "image": str(image), "working_directory": str(project)}]


@pytest.mark.skipif(os.name == "nt", reason="the /proc reader needs the symlinks a POSIX host makes without privileges")
def test_a_process_that_only_names_the_console_script_is_not_one_running_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An editor open on the launcher is not a server anybody has to restart.

    A system or `--user` installation owns no prefix, so its console script is
    the whole of what names its processes, and every absolute argument of every
    process was read against it. An operator with `vim <prefix>/bin/agentic-hil`
    open, or a backup running `cp <prefix>/bin/agentic-hil /tmp/`, therefore came
    back under `restart_required_by`, and the upgrade asked for a text editor to
    be restarted to adopt the new release, in exactly the field that exists to
    name running servers.

    What runs a console script is the kernel running its `#!` line: the script
    lands in argv[1] and the interpreter that line names lands in argv[0]. Both
    halves are required here, so the server is still found and the two processes
    that merely hold the file open are not.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    proc = tmp_path / "proc"
    prefix = tmp_path / "usr" / "local"
    interpreter = prefix / "bin" / "python3.12"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("", encoding="utf-8")
    python = prefix / "bin" / "python"
    python.symlink_to(interpreter)
    script = prefix / "bin" / "agentic-hil"
    script.write_text(f"#!{python}\n", encoding="utf-8")
    editor = tmp_path / "usr" / "bin" / "vim"
    editor.parent.mkdir(parents=True)
    editor.write_text("", encoding="utf-8")
    copier = tmp_path / "usr" / "bin" / "cp"
    copier.write_text("", encoding="utf-8")
    # The recorded shape of a server started through the script, and the two
    # shapes of a process that only has the file as an argument.
    _proc_entry(proc, 4242, exe=interpreter, cmdline=(str(python), str(script), "mcp-stdio"))
    _proc_entry(proc, 4300, exe=editor, cmdline=("vim", str(script)))
    _proc_entry(proc, 4301, exe=copier, cmdline=(str(copier), str(script)))
    monkeypatch.setattr("agentic_hil.process._PROC", str(proc))
    monkeypatch.setattr("agentic_hil.upgrade.owning_manager", lambda: "pip")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "executable", str(python))
    monkeypatch.setattr("agentic_hil.upgrade.os.getpid", lambda: 1)
    _proc_lists_the_reader(proc)

    assert [holder["pid"] for holder in _processes_holding_installation() or []] == [4242]


@pytest.mark.skipif(os.name == "nt", reason="the /proc reader needs the symlinks a POSIX host makes without privileges")
def test_a_checkout_venvs_upgrade_does_not_claim_a_user_installations_server(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Two installations on one machine, and an upgrade that replaces one of them.

    The setup this repository documents is `python -m pip install -e .` in a
    checkout's virtual environment, beside the `~/.local/bin` installation an
    agent host was registered against. The console script was looked for in every
    install scheme at once, so the venv's upgrade named the user installation's
    MCP server as a holder and answered `restart_required: true`, although it
    never writes into `~/.local/bin` and restarting that server adopts nothing.
    The same shape the other way round makes a `--user` installation claim the
    server a root-installed `/usr/local/bin/agentic-hil` started.

    Only the scheme this distribution is installed into is this installation's.
    The venv's own server, which this upgrade does replace, is still named.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    proc = tmp_path / "proc"
    system_python = tmp_path / "usr" / "bin" / "python3.12"
    system_python.parent.mkdir(parents=True)
    system_python.write_text("", encoding="utf-8")
    checkout = tmp_path / "checkout" / ".venv"
    (checkout / "bin").mkdir(parents=True)
    checkout_python = checkout / "bin" / "python"
    checkout_python.symlink_to(system_python)
    checkout_script = checkout / "bin" / "agentic-hil"
    checkout_script.write_text(f"#!{checkout_python}\n", encoding="utf-8")
    user_scripts = tmp_path / "home" / "bench" / ".local" / "bin"
    user_scripts.mkdir(parents=True)
    user_script = user_scripts / "agentic-hil"
    user_script.write_text(f"#!{system_python}\n", encoding="utf-8")
    _proc_entry(proc, 4242, exe=system_python, cmdline=(str(checkout_python), str(checkout_script), "mcp-stdio"))
    _proc_entry(proc, 4343, exe=system_python, cmdline=(str(system_python), str(user_script), "mcp-stdio"))
    _scheme_paths(
        monkeypatch,
        default={"scripts": checkout / "bin", "purelib": checkout / "lib" / "python3.12" / "site-packages"},
        user={"scripts": user_scripts, "purelib": tmp_path / "home" / "bench" / ".local" / "lib" / "python3.12" / "site-packages"},
    )
    monkeypatch.setattr("agentic_hil.process._PROC", str(proc))
    monkeypatch.setattr("agentic_hil.upgrade.owning_manager", lambda: "pip")
    monkeypatch.setattr(sys, "prefix", str(checkout))
    monkeypatch.setattr(sys, "executable", str(checkout_python))
    monkeypatch.setattr("agentic_hil.upgrade.os.getpid", lambda: 1)
    _proc_lists_the_reader(proc)

    assert [holder["pid"] for holder in _processes_holding_installation() or []] == [4242]


def test_an_installation_whose_own_location_cannot_be_read_keeps_every_candidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The narrowing fails safe: an unreadable installation offers what it always did.

    Which install scheme's console script belongs to this installation is read
    off the distribution's own metadata, and that read can come back with
    nothing: a source tree on `sys.path`, a legacy develop install, a metadata
    directory this account may not enter. None of those is a reason to refuse the
    upgrade the operator typed, and none of them is a reason to name nobody
    either, so both schemes' candidates stay on offer, which is what this did
    before any scheme was chosen at all.
    """
    from agentic_hil.upgrade import _installation_console_scripts, _normalized_location

    name = "agentic-hil.exe" if os.name == "nt" else "agentic-hil"
    prefix = tmp_path / "usr" / "local"
    user_scripts = tmp_path / "home" / "bench" / ".local" / "bin"
    _scheme_paths(
        monkeypatch,
        default={"scripts": prefix / "bin", "purelib": prefix / "lib" / "python3.12" / "site-packages"},
        user={"scripts": user_scripts, "purelib": tmp_path / "home" / "bench" / ".local" / "lib" / "python3.12" / "site-packages"},
    )
    monkeypatch.setattr("agentic_hil.upgrade._distribution_site_directory", lambda: "")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    # A system interpreter, where the scheme is the open question. Inside a
    # virtual environment it is not: nothing can have installed this distribution
    # into a per-user site that `site` leaves off the path there.
    monkeypatch.setattr(sys, "base_prefix", str(prefix))
    monkeypatch.setattr(sys, "executable", str(prefix / "bin" / "python"))

    scripts = _installation_console_scripts()

    assert _normalized_location(prefix / "bin" / name) in scripts, scripts
    assert _normalized_location(user_scripts / name) in scripts, scripts


def test_a_relative_command_line_is_never_read_against_this_process_own_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A relative argv belongs to that process's directory, which nothing here has.

    Making it absolute uses this process's working directory instead, so
    `agentic-hil upgrade` run from inside the tool environment would read every
    `bash` and every `python3` on the machine as a process started out of that
    environment and ask the operator to restart all of them. Only an absolute
    argument says where it came from.
    """
    from agentic_hil.upgrade import _processes_holding_installation

    environment = tmp_path / "uv" / "tools" / "agentic-hil"
    (environment / "bin").mkdir(parents=True)
    interpreter = tmp_path / "usr" / "bin" / "python3.12"
    interpreter.parent.mkdir(parents=True)
    monkeypatch.chdir(environment)
    unrelated = ProcessImage(pid=400, parent_pid=999, image=str(interpreter), created_ns=5, launch_arguments=("python3", "-m"))
    _watch_installation(monkeypatch, (unrelated,), prefix=str(environment), executable=str(environment / "bin" / "python"))

    assert _processes_holding_installation() == []


@pytest.mark.skipif(os.name == "nt", reason="the /proc reader answers only on a host that publishes one")
def test_a_start_time_that_cannot_be_read_leaves_the_field_off_rather_than_inventing_one(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The neighbouring direction: no `btime`, no `stat`, no date on the result.

    A /proc that answers neither is not a process that started in 1601. Zero is
    what the reader writes, `filetime_epoch_seconds` drops it, and the entry
    carries a pid and an image and nothing invented beside them.
    """
    from agentic_hil.process import snapshot_process_images

    proc = tmp_path / "proc"
    interpreter = tmp_path / "tools" / "agentic-hil" / "bin" / "python3"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("", encoding="utf-8")
    live = proc / "4242"
    live.mkdir(parents=True)
    (live / "exe").symlink_to(interpreter)
    (live / "status").write_text("Name:\tpython3\nPPid:\t7\n", encoding="utf-8")
    _proc_lists_the_reader(proc)
    monkeypatch.setattr("agentic_hil.process._PROC", str(proc))

    snapshot = snapshot_process_images()

    assert snapshot is not None
    assert [(entry.pid, entry.created_ns) for entry in snapshot] == [(4242, 0)]


def test_the_step_before_a_reinstall_is_the_one_this_host_actually_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pin refusal opened with a step about Windows on a Linux bench.

    "which on Windows means deleting it, and that delete fails while the MCP
    server the host started is still running out of it" is true of one host and
    of no other, and printing it everywhere sent an operator to close sessions
    over a failure their machine does not have. The step is chosen by the host,
    in the catalogue, because which reader a step is for is part of what the
    step says.
    """
    from agentic_hil.knowledge import reinstall_first_step, remediation_fields

    monkeypatch.setattr("agentic_hil.knowledge._host_locks_running_files", lambda: True)
    windows = reinstall_first_step()
    monkeypatch.setattr("agentic_hil.knowledge._host_locks_running_files", lambda: False)
    posix = reinstall_first_step()

    assert "Close the agent host first" in windows
    assert "deleting it" in windows
    assert "can be run with a server up" in posix
    assert "deleting" not in posix
    assert "Windows" not in posix
    # And it is the step the refusal actually carries, in first place, on
    # whichever host the suite is running on.
    assert remediation_fields("upgrade_blocked_by_pin")["remediation"][0] == reinstall_first_step()
    assert remediation_fields("upgrade_blocked_by_recorded_option")["remediation"][0] == reinstall_first_step()


def test_an_operator_upgrade_runs_while_servers_are_up_and_names_them_for_the_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An upgrade the operator typed is never blocked by their own working bench.

    The refusal this replaces sent them to close sessions they cannot always
    see, over a danger the swap does not have: a server that is already running
    keeps the files it has mapped and goes on answering with the release it
    imported until the host that started it restarts. So the manager runs, the
    new release lands on disk, and the result says which hosts to restart and
    nothing else.
    """
    holder = {"pid": 4242, "image": f"{_TOOL_ENV}/Scripts/python.exe"}
    calls = _recording_manager(
        monkeypatch,
        answers={"resolution": PIP_WOULD_INSTALL_A_RELEASE, "install": MANAGER_INSTALLED, "version": _version_answer("9.9.9")},
    )
    # After `_recording_manager`, which empties this list for every other test.
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: [holder])

    result = upgrade_installation()

    assert result["ok"] is True
    assert "error_type" not in result
    assert result["upgraded_on_disk"] is True
    assert result["previous_version"] == __version__
    assert result["version"] == "9.9.9"
    # The manager was reached and did the work: nothing stopped in front of it.
    assert calls[1][0] == PIP_UPGRADE_COMMAND
    # The holders are reported where the restart is, in the shape the old
    # refusal named them in, so an operator reads pid and image and closes those
    # hosts rather than hunting for what is holding anything.
    assert result["restart_required"] is True
    assert result["restart_required_by"] == [holder]
    assert result["restart_required_by_count"] == 1
    assert __version__ in result["restart_notice"]
    assert "until the host that started it restarts" in result["restart_notice"]
    # And on the line a person reads first, which is what read the same with a
    # live server and with nothing running at all.
    assert "pid 4242" in result["summary"]


_LIVE_SERVER = {
    "pid": 4242,
    "image": f"{_TOOL_ENV}/bin/python3",
    "working_directory": "/projects/blinky",
    "started_at": "2026-09-05T07:14:03+00:00",
}


def test_the_running_servers_are_named_by_project_and_start_time_not_only_by_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported defect: the result had no field naming a running server.

    `agentic-hil upgrade` swapped the environment under a live
    `agentic-hil mcp-stdio` and returned the same `restart_required: true` and
    the same summary it returns with nothing running. Two servers on one machine
    are told apart by the project each was started for, so the entry carries the
    working directory and the start time beside the pid, and the summary names
    them.
    """
    _recording_manager(
        monkeypatch,
        answers={"resolution": PIP_WOULD_INSTALL_A_RELEASE, "install": MANAGER_INSTALLED, "version": _version_answer("9.9.9")},
    )
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: [_LIVE_SERVER])

    result = upgrade_installation()

    assert result["restart_required_by"] == [_LIVE_SERVER]
    assert "pid 4242 in /projects/blinky, started 2026-09-05T07:14:03+00:00" in result["summary"]


def test_a_live_server_asks_for_a_restart_even_where_nothing_was_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other half of the defect: already current with a live server said false.

    That is the case where the restart matters most. Nothing here replaced
    anything, so the running server answers with whatever was on disk when it
    started, and an earlier upgrade is exactly how it comes to be older than the
    installation it runs out of. Nothing about it is refused or delayed.
    """
    _recording_manager(monkeypatch, answers={"resolution": PIP_WOULD_INSTALL_NOTHING})
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: [_LIVE_SERVER])

    result = upgrade_installation()

    assert result["ok"] is True
    assert result["already_current"] is True
    assert result["install_skipped"] is True
    assert result["restart_required"] is True
    assert result["restart_required_by"] == [_LIVE_SERVER]
    assert "/projects/blinky" in result["summary"]
    assert "No restart is needed" not in result["summary"]


def test_a_live_server_is_named_where_a_manager_ran_and_moved_nothing_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same, on the route where the manager runs and reports nothing to do."""
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(),
        version_after=__version__,
    )
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: [_LIVE_SERVER])

    result = upgrade_installation()

    assert result["already_current"] is True
    assert result["restart_required"] is True
    assert result["restart_required_by_count"] == 1
    assert "pid 4242" in result["summary"]


def test_a_live_server_is_named_on_the_pin_note_as_well(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The third outcome that replaced nothing, held to the same sentence.

    A pin at the release that is installed reports the pin as a note and exits
    0, and it said `No restart is needed` in the same breath as the two other
    already-current answers this was fixed for. Nothing was replaced here
    either, so a server that was already up is running whatever was on disk when
    it started; the note names it, asks for the restart, and keeps both its exit
    code and the line that clears the pin.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: [_LIVE_SERVER])

    result = upgrade_installation()

    assert result["ok"] is True
    assert result["already_current"] is True
    assert result["pinned_version"] == __version__
    assert result["reinstall_command"] == 'uv tool install "agentic-hil@latest"'
    assert result["restart_required"] is True
    assert result["restart_required_by"] == [_LIVE_SERVER]
    assert "pid 4242 in /projects/blinky" in result["summary"]
    assert "No restart is needed" not in result["summary"]


def test_the_pin_refusal_names_the_running_server_and_asks_for_the_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one unchanged outcome that never carried the servers it left running.

    A pin below the release the index offers replaced nothing, exactly as the
    pin note and the plain already-current answer replaced nothing, so a server
    started before this call is running whatever was on disk then and the same
    reasoning applies word for word. It was the only outcome that did not carry
    it: measured with a holder under the environment root, the refusal answered
    `restart_required: false` and named nobody.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_EXACT_PIN_HINT),
        version_after=__version__,
    )
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: [_LIVE_SERVER])

    result = upgrade_installation()

    assert result["error_type"] == "upgrade_blocked_by_pin"
    assert result["ok"] is False
    assert result["restart_required"] is True
    assert result["restart_required_by"] == [_LIVE_SERVER]
    assert result["restart_required_by_count"] == 1
    assert "pid 4242 in /projects/blinky" in result["summary"]
    assert "No restart is needed" not in result["summary"]
    # And the refusal keeps everything it already carried.
    assert result["pinned_version"] == "0.7.1"
    assert result["reinstall_command"] == 'uv tool install "agentic-hil@latest"'


def test_a_pin_refusal_on_a_quiet_machine_still_says_no_restart_is_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The neighbouring direction: an empty table is still the answer "nothing"."""
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_EXACT_PIN_HINT),
        version_after=__version__,
    )

    result = upgrade_installation()

    assert result["error_type"] == "upgrade_blocked_by_pin"
    assert result["restart_required"] is False
    assert "restart_required_by" not in result
    assert "No restart is needed." in result["summary"]


# What `pipx upgrade` writes on stderr for a package `pipx pin` is holding,
# beside the exit code 0 that was read as success. Measured against pipx 1.17.2
# and recorded in the report of 2026-09-06. pipx names no version in it, because
# `pipx pin` holds an installation at whatever it already has.
_PIPX_PIN_REFUSAL = "Not upgrading pinned package agentic-hil. Run `pipx unpin agentic-hil` to unpin it."

_PIPX_UPGRADE_COMMAND = ["pipx.exe", "upgrade", "agentic-hil"]


def test_a_pinned_pipx_installation_is_refused_and_names_the_line_that_clears_the_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported defect: a pin reported as a success that blamed the index.

    `pipx pin` holds an installation at one release, and every later
    `pipx upgrade` exits 0, changes nothing and writes one line saying so. That
    run came back `ok: true` with no `error_type`, no `pinned_version` and no
    `reinstall_command`, under a summary offering two explanations that are both
    false here: a private or unreachable index, and an interpreter the newer
    release does not accept. The index answered and named the release. The one
    cause is a pin the operator set, and pipx puts both the cause and the command
    that clears it into the output the result already carries verbatim.

    The refusal and its remediation already existed; they were reachable for uv
    alone, because the pin was read out of uv's wording.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="pipx",
        command=_PIPX_UPGRADE_COMMAND,
        installed=subprocess.CompletedProcess([], 0, "", _PIPX_PIN_REFUSAL),
        version_after=__version__,
        resolution=PIP_WOULD_INSTALL_A_RELEASE,
    )

    result = upgrade_installation()

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_blocked_by_pin"
    # pipx names no version in its refusal, and the release it holds the
    # installation at is the one that is installed.
    assert result["pinned_version"] == __version__
    assert result["reinstall_command"] == 'pipx install --force "agentic-hil[can]"'
    assert result["installed_extras"] == ["can"]
    assert result["install"]["stderr"] == _PIPX_PIN_REFUSAL
    # The pin named as the reason, and the manager's own one-line fix named with
    # it: it clears the pin and leaves everything else where it is.
    assert "pin" in result["summary"]
    assert "pipx unpin agentic-hil" in result["summary"]
    # And neither of the two false explanations the success used to offer.
    assert "index" not in result["summary"]
    assert "interpreter" not in result["summary"]
    # uv's hint is uv's; a pipx result must not carry the warning about it.
    assert "uv tool install" not in result["summary"]
    assert "pipx unpin agentic-hil" in result["manager_hint_note"]
    assert "names the bare distribution" not in result["manager_hint_note"]
    assert entrypoint(["upgrade", "--json"]) == 1


def test_a_pipx_installation_pinned_at_the_newest_release_is_a_note_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The neighbouring direction, and the one a refusal must not swallow.

    A machine pinned to the release it is already on wanted nothing it did not
    get, and refusing there made `agentic-hil upgrade` exit non-zero on an
    installation that was exactly where it should be, which breaks the
    provisioning scripts that run it unconditionally. So the pin is reported as
    the note it is: exit 0, the pin named, and the line that clears it offered
    for whenever later releases are to be picked up without it.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="pipx",
        command=_PIPX_UPGRADE_COMMAND,
        installed=subprocess.CompletedProcess([], 0, "", _PIPX_PIN_REFUSAL),
        version_after=__version__,
        resolution=PIP_WOULD_INSTALL_NOTHING,
    )

    result = upgrade_installation()

    assert result["ok"] is True
    assert "error_type" not in result
    assert result["already_current"] is True
    assert result["pinned_version"] == __version__
    assert result["reinstall_command"] == 'pipx install --force "agentic-hil[can]"'
    assert "note rather than as a refusal" in result["summary"]
    assert entrypoint(["upgrade", "--json"]) == 0


def test_a_pipx_installation_with_no_pin_still_upgrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The neighbour that must not move: an ordinary pipx upgrade is untouched.

    Reading a pin out of pipx's prose is only allowed to change a run pipx
    refused. A run it performed still reports the two versions it moved between.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    _upgrade_reporting(
        monkeypatch,
        manager="pipx",
        command=_PIPX_UPGRADE_COMMAND,
        installed=MANAGER_INSTALLED,
        version_after="9.9.9",
    )

    result = upgrade_installation()

    assert result["ok"] is True
    assert result["upgraded_on_disk"] is True
    assert result["version"] == "9.9.9"
    assert "error_type" not in result
    assert "pinned_version" not in result


def test_the_pin_is_read_out_of_either_managers_own_words(tmp_path: Path) -> None:
    """One reader for both managers, and neither wording taken from the other.

    uv writes `is pinned to ... (installed with an exact version pin)`, pipx
    writes `Not upgrading pinned package`, and a run that says neither is a run
    no pin held. Reading uv's two phrases alone is what left every pipx pin with
    no path to a refusal at all.
    """

    def check_row(_workspace, _patch, output: str, pinned: bool) -> None:
        from agentic_hil.upgrade import _manager_reports_exact_pin

        assert _manager_reports_exact_pin({"stdout": "", "stderr": output}) is pinned

    rows = parameter_rows([
        (_PIPX_PIN_REFUSAL, True),
        (_UV_EXACT_PIN_HINT, True),
        ("Nothing to upgrade\n", False),
        ("installed\n", False),
    ], multiple=True, ids=['Not upgrading pinned package agentic-hil. Run `pipx unpin agentic-hil` to unpin it.-True', 'hint: `agentic-hil` is pinned to `0.7.1` (installed with an exact version pin); reinstall with `uv tool install agentic-hil@latest` to upgrade to a new version.-True', 'Nothing to upgrade\\n-False', 'installed\\n-False'])
    check_parameter_rows(tmp_path, rows, check_row)


def _table_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host that publishes no process table: macOS, or a snapshot that raised."""
    monkeypatch.setattr("agentic_hil.upgrade.snapshot_process_images", lambda: None)
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: None)


_CANNOT_SAY = "could not be read on this host"


def test_a_host_that_cannot_read_its_process_table_says_so_where_nothing_was_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported defect: macOS was told no restart was needed, on no evidence.

    `snapshot_process_images()` answers None on a host with no process table of
    its own, which is macOS and a Windows snapshot that raised, and that answer
    used to arrive at the summary as the empty list. Both already-current
    answers then printed "No restart is needed." about a machine nothing here
    had looked at. The sentence now says what is actually known, and
    `restart_required` is left off rather than answered false.
    """
    _recording_manager(monkeypatch, answers={"resolution": PIP_WOULD_INSTALL_NOTHING})
    _table_cannot_be_read(monkeypatch)

    result = upgrade_installation()

    assert result["ok"] is True
    assert result["already_current"] is True
    assert result["install_skipped"] is True
    assert "restart_required" not in result
    assert "restart_required_by" not in result
    assert _CANNOT_SAY in result["summary"]
    assert "No restart is needed" not in result["summary"]
    assert entrypoint(["upgrade", "--json"]) == 0


def test_a_host_that_cannot_read_its_process_table_says_so_after_an_upgrade_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The swap path, where the command line composes the answer out of two halves.

    One half is the process table, which this host cannot read, and the other is
    an agent host with the server registered, of which there is none here. Their
    disjunction was answered false, printed beside a summary sentence saying the
    first half could not be read at all.
    """
    _recording_manager(
        monkeypatch,
        answers={"resolution": PIP_WOULD_INSTALL_A_RELEASE, "install": MANAGER_INSTALLED, "version": _version_answer("9.9.9")},
    )
    _table_cannot_be_read(monkeypatch)

    result = upgrade_installation()

    assert result["upgraded_on_disk"] is True
    assert "restart_required" not in result
    assert _CANNOT_SAY in result["summary"]


def test_a_registered_agent_host_answers_the_restart_question_a_quiet_host_cannot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other direction: one half unknown and the other one true is still true."""
    _place_agent_skill("opencode")
    _recording_manager(
        monkeypatch,
        answers={
            "resolution": PIP_WOULD_INSTALL_A_RELEASE,
            "install": MANAGER_INSTALLED,
            "version": _version_answer("9.9.9"),
            "agent-install": AGENT_INSTALL_DONE,
        },
    )
    _table_cannot_be_read(monkeypatch)

    result = upgrade_installation(["opencode"])

    assert result["restart_required"] is True


def test_a_host_that_cannot_read_its_process_table_says_so_where_the_manager_moved_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second already-current summary, held to the same sentence."""
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(),
        version_after=__version__,
    )
    _table_cannot_be_read(monkeypatch)

    result = upgrade_installation()

    assert result["ok"] is True
    assert result["already_current"] is True
    assert "restart_required" not in result
    assert _CANNOT_SAY in result["summary"]
    assert "No restart is needed" not in result["summary"]


def test_a_host_that_cannot_read_its_process_table_says_so_on_the_pin_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """And the third, so one host tells one story across every unchanged outcome."""
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    _upgrade_reporting(
        monkeypatch,
        manager="uv",
        command=["uv.exe", "tool", "upgrade", "agentic-hil"],
        installed=_uv_said_nothing_to_upgrade(_UV_PIN_AT_CURRENT_HINT),
        version_after=__version__,
        resolution=UV_PIP_WOULD_CHANGE_NOTHING,
    )
    _table_cannot_be_read(monkeypatch)

    result = upgrade_installation()

    assert result["ok"] is True
    assert result["already_current"] is True
    assert "restart_required" not in result
    assert _CANNOT_SAY in result["summary"]
    assert "No restart is needed" not in result["summary"]


def test_an_upgrade_with_a_registered_agent_host_and_no_live_server_still_asks_for_the_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host with the registration starts its server out of the new launcher.

    Nothing is running right now, so the manager's own half of the question is
    false; the refresh has just looked at every agent host and found one with
    this server registered, which is the other half.
    """
    _place_agent_skill("opencode")
    _recording_manager(
        monkeypatch,
        answers={
            "resolution": PIP_WOULD_INSTALL_A_RELEASE,
            "install": MANAGER_INSTALLED,
            "version": _version_answer("9.9.9"),
            "agent-install": AGENT_INSTALL_DONE,
        },
    )

    result = upgrade_installation(["opencode"])

    assert "restart_required_by" not in result
    assert result["restart_required"] is True
    # Named, not described: the advice says which host has it registered.
    assert "opencode has this server registered, so restart it to load the new release." in result["summary"]


def test_an_upgrade_with_nothing_running_out_of_it_says_nothing_about_restarting_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No holders and no host with the registration: no list, no sentence, no restart.

    A field that appeared empty on every upgrade would be one more thing to read
    on a result that has nothing to say, so it is absent rather than empty. The
    request itself is now the same: `restart_required: true` used to be printed
    identically on a machine where nothing was running and no agent host had the
    server registered, which is a machine with nothing to restart."""
    _recording_manager(
        monkeypatch,
        answers={"resolution": PIP_WOULD_INSTALL_A_RELEASE, "install": MANAGER_INSTALLED, "version": _version_answer("9.9.9")},
    )

    result = upgrade_installation()

    assert result["upgraded_on_disk"] is True
    assert result["restart_required"] is False
    assert "restart_required_by" not in result
    assert "restart_required_by_count" not in result
    assert "restart_notice" not in result
    assert "restart" not in result["summary"]


@pytest.mark.skipif(os.name == "nt", reason="the /proc reader answers only on a host that publishes one")
def test_an_empty_proc_reaches_the_upgrade_as_a_table_that_could_not_be_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """#475 end to end: the container answer, through the real holder reader.

    The same upgrade the cannot-read tests above drive, with the process table
    read by the real reader out of a `/proc` that exists and publishes nothing.
    That is the machine the issue measured, and it used to answer
    `restart_required: false` with "No restart is needed" beside it.
    """
    from agentic_hil.upgrade import _processes_holding_installation as reads_the_real_table

    _recording_manager(
        monkeypatch,
        answers={"resolution": PIP_WOULD_INSTALL_A_RELEASE, "install": MANAGER_INSTALLED, "version": _version_answer("9.9.9")},
    )
    # After `_recording_manager`, which replaces the reader with an empty list.
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", reads_the_real_table)
    proc = tmp_path / "proc"
    proc.mkdir()
    monkeypatch.setattr("agentic_hil.process._PROC", str(proc))

    result = upgrade_installation()

    assert result["upgraded_on_disk"] is True
    assert "restart_required" not in result
    assert "restart_required_by" not in result
    assert _CANNOT_SAY in result["summary"]
    assert "No restart is needed" not in result["summary"]


# ---------------------------------------------------------------------------
# #475, the second path: a failed upgrade, and the processes it read before the
# manager ran. `replace_installation` reads them first and hands them to every
# outcome except the failures, which answered `restart_required: false` on any
# host, including one whose table could not be read at all.


def _manager_fails(monkeypatch: pytest.MonkeyPatch, *, version: subprocess.CompletedProcess[str]) -> None:
    """A manager that exits non-zero, over an installation that then answers `version`."""
    _recording_manager(
        monkeypatch,
        answers={
            "resolution": PIP_WOULD_INSTALL_A_RELEASE,
            "install": subprocess.CompletedProcess([], 1, "", "network failed"),
            "version": version,
        },
    )


def test_a_failed_upgrade_that_left_the_installation_intact_names_the_processes_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The intact failure carries the holders, the way every other outcome does.

    Measured with a live holder present and a manager exiting non-zero:
    `restart_required: false`, no `restart_required_by`, no `restart_notice`,
    and a summary saying the installation was not replaced. It was not, and the
    server started out of it before the run is still up and still answering
    with the release it imported, which is exactly what `restart_required`
    already means on the upgraded and the already-current outcomes. The rule
    since #459: true where a holder was found, and the holder named.
    """
    _manager_fails(monkeypatch, version=_version_answer(__version__))
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: [_LIVE_SERVER])

    result = upgrade_installation()

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_failed"
    assert result["installation_intact"] is True
    assert result["restart_required"] is True
    assert result["restart_required_by"] == [_LIVE_SERVER]
    assert result["restart_required_by_count"] == 1
    assert "pid 4242" in result["restart_notice"]
    assert __version__ in result["restart_notice"]
    # And on the line a person reads first, the same as on the upgraded outcome.
    assert "pid 4242" in result["summary"]


def test_a_manager_that_could_not_be_run_still_names_the_processes_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other door into the same failure: the manager never started.

    An `OSError` out of the manager run reaches `_failed_upgrade` the same way
    a non-zero exit does, and the holders were read before either, so both
    failures owe them to the operator.
    """
    _recording_manager(
        monkeypatch,
        answers={"resolution": PIP_WOULD_INSTALL_A_RELEASE, "version": _version_answer(__version__)},
    )
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: [_LIVE_SERVER])

    def cannot_run(manager: str, command: list[str]) -> object:
        raise OSError("the package manager could not be executed")

    monkeypatch.setattr("agentic_hil.upgrade._manager_run", cannot_run)

    result = upgrade_installation()

    assert result["error_type"] == "upgrade_failed"
    assert result["exception_type"] == "OSError"
    assert result["installation_intact"] is True
    assert result["restart_required"] is True
    assert result["restart_required_by"] == [_LIVE_SERVER]
    assert "pid 4242" in result["restart_notice"]


def test_a_failed_upgrade_on_a_host_that_cannot_read_its_process_table_says_so_rather_than_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same failure on a host with no table: the sentence, and no `restart_required`.

    The rest of the module already draws this line, so that no result claims a
    restart is unnecessary on the strength of a question nobody could put. The
    failure was the one outcome that escaped it and answered false.
    """
    _manager_fails(monkeypatch, version=_version_answer(__version__))
    _table_cannot_be_read(monkeypatch)

    result = upgrade_installation()

    assert result["error_type"] == "upgrade_failed"
    assert result["installation_intact"] is True
    assert "restart_required" not in result
    assert "restart_required_by" not in result
    assert _CANNOT_SAY in result["restart_notice"]
    assert _CANNOT_SAY in result["summary"]


_HALF_CHANGED_ENDINGS = [
    pytest.param(
        _version_answer("9.9.9"),
        "installation_changed_after_failed_upgrade",
        id="changed-on-disk",
    ),
    pytest.param(
        subprocess.CompletedProcess([], 1, "", "ModuleNotFoundError: No module named 'agentic_hil'"),
        "installation_broken",
        id="broken",
    ),
]


@pytest.mark.parametrize(("version", "ending"), _HALF_CHANGED_ENDINGS)
def test_the_half_changed_endings_name_the_running_processes_as_a_notice_and_not_as_a_restart_request(
    version: subprocess.CompletedProcess[str],
    ending: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`restart_required: false` stays on both, on purpose, and the processes are named.

    A restart onto a half-changed tree, or onto one that no longer loads, adopts
    what the reinstall exists to replace, so neither ending may ask for one:
    the field stays false and the list that means `restart these` stays off.
    The running processes are still facts about the operator's machine, so
    they gain the notice that names them and nothing more. Nothing more means
    the notice may not ask for the restart either: the clause the upgraded
    outcome closes on, that the restart "is the whole of what is left to do",
    would sit in the same result as "Do not restart onto it".
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "pip")
    _manager_fails(monkeypatch, version=version)
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: [_LIVE_SERVER])

    result = upgrade_installation()

    assert result["error_type"] == ending
    assert result["restart_required"] is False
    assert "restart_required_by" not in result
    assert "restart_required_by_count" not in result
    assert "pid 4242" in result["restart_notice"]
    assert __version__ in result["restart_notice"]
    assert "whole of what is left to do" not in result["restart_notice"]
    assert "Restarting the host" not in result["restart_notice"]
    if ending == "installation_changed_after_failed_upgrade":
        assert "Do not restart onto it" in result["summary"]


@pytest.mark.parametrize(("version", "ending"), _HALF_CHANGED_ENDINGS)
def test_the_half_changed_endings_keep_refusing_the_restart_where_the_table_could_not_be_read(
    version: subprocess.CompletedProcess[str],
    ending: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The neighbour that must not move: an unreadable table changes nothing here.

    No notice either, on purpose. The cannot-read sentence says that whether a
    process still answers with an earlier release cannot be said, and these two
    endings already say what to do about every process there is: do not restart
    it onto this tree, run the reinstall. A sentence about what cannot be known
    beside one that settles the question would be two answers to it.
    """
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "pip")
    _manager_fails(monkeypatch, version=version)
    _table_cannot_be_read(monkeypatch)

    result = upgrade_installation()

    assert result["error_type"] == ending
    assert result["restart_required"] is False
    assert "restart_required_by" not in result
    assert "restart_notice" not in result


# The human rendering of the same results. #475 observed that it printed no
# Restart section at all for the failed upgrade, on a host with a live holder
# and on one that could not read its table alike. Rendered from the document
# the command really produces, not from one written by hand: the renderer
# prints whatever list it is given, and the gap was in the document.


def _reflowed(text: str) -> str:
    """The rendering with the wrapper's line breaks taken back out."""
    return " ".join(text.split())


def test_a_failed_upgrade_renders_the_processes_it_read_under_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Restart section, with the pid on a bullet, the way the upgraded outcome prints it."""
    from agentic_hil.humanize import render_result

    _manager_fails(monkeypatch, version=_version_answer(__version__))
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: [_LIVE_SERVER])

    result = upgrade_installation()
    out = render_result(result, "upgrade")

    assert "\nRestart\n" in out
    assert "\n  - 4242\n" in out
    assert _LIVE_SERVER["image"] in out
    # Once: the notice is in the summary as well, and the section may not repeat it.
    assert _reflowed(out).count(_reflowed(result["restart_notice"])) == 1
    assert "No restart is needed" not in out


def test_a_failed_upgrade_on_a_host_that_cannot_read_its_table_renders_the_sentence_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cannot-read sentence, printed, and printed once."""
    from agentic_hil.humanize import render_result

    _manager_fails(monkeypatch, version=_version_answer(__version__))
    _table_cannot_be_read(monkeypatch)

    result = upgrade_installation()
    out = render_result(result, "upgrade")

    assert _CANNOT_SAY in _reflowed(out)
    assert _reflowed(out).count(_reflowed(result["restart_notice"])) == 1
    assert "No restart is needed" not in out
    # No process list: nothing was read that could be listed.
    assert "\nRestart\n" not in out
    assert "\n  - 4242" not in out


@pytest.mark.parametrize(("version", "ending"), _HALF_CHANGED_ENDINGS)
def test_the_half_changed_endings_render_the_processes_as_a_notice_and_not_as_a_restart_list(
    version: subprocess.CompletedProcess[str],
    ending: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The processes are named in prose, and no bullet list asks for their restart."""
    from agentic_hil.humanize import render_result

    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", lambda: ("can",))
    monkeypatch.setattr("agentic_hil.upgrade._distribution_installer", lambda: "pip")
    _manager_fails(monkeypatch, version=version)
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", lambda: [_LIVE_SERVER])

    result = upgrade_installation()
    out = render_result(result, "upgrade")

    assert result["error_type"] == ending
    assert "pid 4242" in _reflowed(out)
    assert _reflowed(out).count(_reflowed(result["restart_notice"])) == 1
    assert "\n  - 4242\n" not in out
    assert "whole of what is left to do" not in _reflowed(out)
    if ending == "installation_changed_after_failed_upgrade":
        assert "Do not restart onto it" in _reflowed(out)


# ---------------------------------------------------------------------------
# The launcher on PATH, and the rename that lets the manager's copy land.


def _uv_tool_bin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, launchers: dict[str, bytes]) -> Path:
    """A uv tool bin directory holding these launchers, found the way uv's is.

    `UV_TOOL_BIN_DIR` rather than a patched lookup, so the discovery this
    depends on is exercised instead of stubbed. The names this installation owns
    come from `agentic-hil`'s own console scripts, which is this package (always
    installed with the suite), so a uv tool bin is `agentic-hil` and whatever
    unrelated launchers a test writes beside it, never a dependency's.
    """
    directory = tmp_path / "bin"
    directory.mkdir(parents=True, exist_ok=True)
    for name, payload in launchers.items():
        (directory / name).write_bytes(payload)
    monkeypatch.setattr("agentic_hil.upgrade.owning_manager", lambda: "uv-tool")
    monkeypatch.setenv("UV_TOOL_BIN_DIR", str(directory))
    monkeypatch.setattr("agentic_hil.upgrade._host_locks_running_files", lambda: True)
    return directory


def _entrypoint_copying_manager(
    monkeypatch: pytest.MonkeyPatch,
    bin_directory: Path,
    *,
    names: tuple[str, ...],
    version_after: str,
    reaches_entrypoints: bool = True,
    refuses_occupied: bool = True,
) -> list[list[str]]:
    """A manager that installs its entry points the way uv does, and fails as uv fails.

    uv writes each entry point by copying it over the name in its bin
    directory, and Windows refuses that copy while a running process still has
    the old image mapped:

        Caused by: Failed to install entrypoint
        Caused by: failed to copy file ... (os error 32)

    So this fake refuses in exactly that place: a name that is still occupied is
    os error 32 and nothing is written; a name that is free gets the new
    launcher. `refuses_occupied=False` is the same manager on a host that
    replaces a running file, where the copy simply lands on top of the old one,
    and `reaches_entrypoints=False` is the other failure, the one that stops
    before the entry points for a reason of its own.
    """
    calls: list[list[str]] = []

    def run(invoked: list[str], *, cwd: str | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(invoked)
        if invoked[-1] == "--version":
            return subprocess.CompletedProcess(invoked, 0, f"{version_after}\n", "")
        if "agent-install" in invoked:
            pytest.fail(f"the upgrade refreshed an agent this test never installed: {invoked}")
        if not reaches_entrypoints:
            return subprocess.CompletedProcess(invoked, 1, "", "error: Failed to upgrade agentic-hil\n  Caused by: the resolution step failed")
        occupied = [name for name in names if (bin_directory / name).exists()] if refuses_occupied else []
        if occupied:
            return subprocess.CompletedProcess(
                invoked,
                1,
                "",
                f"Updated agentic-hil v{__version__} -> v{version_after}\nerror: Failed to upgrade agentic-hil\n"
                f"  Caused by: Failed to install entrypoint\n  Caused by: failed to copy file to {bin_directory / occupied[0]}: (os error 32)",
            )
        for name in names:
            (bin_directory / name).write_bytes(b"new launcher")
        return subprocess.CompletedProcess(invoked, 0, "installed\n", "")

    monkeypatch.setattr("agentic_hil.upgrade._upgrade_command", lambda: ("uv", ["uv.exe", "tool", "upgrade", "agentic-hil"]))
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", list)
    monkeypatch.setattr("agentic_hil.upgrade._run_upgrade_process", run)
    return calls


def test_the_launcher_a_running_process_maps_is_renamed_aside_before_the_manager_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The reported failure, and the one move that gets past it.

    `uv tool upgrade` copies the console script into its bin directory as the
    last step, and on Windows that copy is refused while a live session still
    has the old image mapped: the upgrade reached the end and then left a
    half-changed tree. Windows does not refuse to *rename* that file, so the
    launcher is moved to a sibling name first and the copy lands on a name
    nothing holds. Only this installation's own launcher is moved: a same-named
    file a different tool put in the shared bin is left exactly where it is.
    """
    from agentic_hil.upgrade import _SUPERSEDED_SUFFIX

    # `pytest.exe` stands in for an unrelated tool's launcher that happens to sit
    # in the same uv bin. uv exposes no dependency executables, so this is never
    # `agentic-hil`'s, and the upgrade must not touch it.
    bin_directory = _uv_tool_bin(monkeypatch, tmp_path, {"agentic-hil.exe": b"old launcher", "pytest.exe": b"another tool"})
    _entrypoint_copying_manager(monkeypatch, bin_directory, names=("agentic-hil.exe",), version_after="9.9.9")

    result = upgrade_installation()

    assert result["ok"] is True
    assert result["upgraded_on_disk"] is True
    assert result["version"] == "9.9.9"
    # The manager's copy landed, which is the whole claim.
    assert (bin_directory / "agentic-hil.exe").read_bytes() == b"new launcher"
    # And the old image is still there under a name nothing resolves, because the
    # process that mapped it is still running out of it.
    assert (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}").read_bytes() == b"old launcher"
    assert result["superseded_entrypoints"] == [str(bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}")]
    # The foreign launcher was neither moved aside nor replaced: untouched, and
    # no `.superseded` sibling was ever created for it.
    assert (bin_directory / "pytest.exe").read_bytes() == b"another tool"
    assert not (bin_directory / f"pytest.exe{_SUPERSEDED_SUFFIX}").exists()
    # And it is no longer the half-changed outcome the reporter got.
    assert "error_type" not in result


def test_the_launcher_is_left_where_it_is_on_a_host_that_replaces_running_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """POSIX unlinks the old file and the running process keeps its own copy.

    There is nothing to rename around there: the manager's copy lands on the
    occupied name and the upgrade completes. Renaming anyway would leave a
    second file behind on every upgrade, for a failure that platform does not
    have."""
    bin_directory = _uv_tool_bin(monkeypatch, tmp_path, {"agentic-hil": b"old launcher"})
    monkeypatch.setattr("agentic_hil.upgrade._host_locks_running_files", lambda: False)
    _entrypoint_copying_manager(monkeypatch, bin_directory, names=("agentic-hil",), version_after="9.9.9", refuses_occupied=False)

    result = upgrade_installation()

    assert result["ok"] is True
    assert result["upgraded_on_disk"] is True
    assert "superseded_entrypoints" not in result
    # One file, replaced in place, and no sibling left beside it.
    assert [entry.name for entry in sorted(bin_directory.iterdir())] == ["agentic-hil"]
    assert (bin_directory / "agentic-hil").read_bytes() == b"new launcher"


def test_a_renamed_leftover_is_deleted_by_the_next_upgrade_once_nothing_maps_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The second half of the rename: the file does not stay there forever.

    The host that mapped the old image has restarted by the time the next
    upgrade runs, so the delete that was impossible then succeeds now, and it is
    this command that does it rather than the operator."""
    from agentic_hil.upgrade import _SUPERSEDED_SUFFIX

    bin_directory = _uv_tool_bin(
        monkeypatch,
        tmp_path,
        {"agentic-hil.exe": b"current", f"agentic-hil.exe{_SUPERSEDED_SUFFIX}": b"two upgrades ago", f"agentic-hil.exe{_SUPERSEDED_SUFFIX}.1": b"one upgrade ago"},
    )
    _entrypoint_copying_manager(monkeypatch, bin_directory, names=("agentic-hil.exe",), version_after="9.9.9")

    result = upgrade_installation()

    assert result["ok"] is True
    # Swept before the manager ran, so the fresh rename gets the first free name
    # back rather than piling up behind the leftovers of earlier runs.
    assert (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}").read_bytes() == b"current"
    assert not (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}.1").exists()
    assert (bin_directory / "agentic-hil.exe").read_bytes() == b"new launcher"


def test_a_leftover_that_is_still_mapped_is_left_alone_and_is_not_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The ordinary state of a bench whose sessions have not restarted yet.

    A delete refused because the image is still mapped says only that the
    process using it is still running, which is the case this whole mechanism
    exists to serve. The file is harmless where it is, nothing resolves that
    name, and the next upgrade asks again; reporting it would be an error notice
    about a working machine."""
    from agentic_hil.upgrade import _SUPERSEDED_SUFFIX

    bin_directory = _uv_tool_bin(monkeypatch, tmp_path, {"agentic-hil.exe": b"current", f"agentic-hil.exe{_SUPERSEDED_SUFFIX}": b"still mapped"})
    _entrypoint_copying_manager(monkeypatch, bin_directory, names=("agentic-hil.exe",), version_after="9.9.9")
    unlink = Path.unlink

    def refuse_while_mapped(self: Path, *args: object, **kwargs: object) -> None:
        if _SUPERSEDED_SUFFIX in self.name:
            raise PermissionError(32, "The process cannot access the file because it is being used by another process")
        unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_while_mapped)

    result = upgrade_installation()

    assert result["ok"] is True
    assert "error_type" not in result
    assert "warnings" not in result
    # Untouched, and the fresh rename simply took the next free name beside it.
    assert (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}").read_bytes() == b"still mapped"
    assert (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}.1").read_bytes() == b"current"
    assert (bin_directory / "agentic-hil.exe").read_bytes() == b"new launcher"


def test_a_manager_that_fails_before_the_entrypoints_gets_its_launcher_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The half-changed outcome stays for a manager that genuinely fails mid-way.

    It must not be the outcome of a copy this command could have made succeed,
    and it must still be the outcome when the manager fails for a reason of its
    own. The rename is only safe because of the other half asserted here: a
    manager that never wrote the replacement leaves the installation with the
    launcher it had, back under the name PATH resolves.
    """
    from agentic_hil.upgrade import _SUPERSEDED_SUFFIX

    bin_directory = _uv_tool_bin(monkeypatch, tmp_path, {"agentic-hil.exe": b"old launcher"})
    _entrypoint_copying_manager(monkeypatch, bin_directory, names=("agentic-hil.exe",), version_after="9.9.9", reaches_entrypoints=False)

    result = upgrade_installation()

    assert result["ok"] is False
    assert result["error_type"] == "installation_changed_after_failed_upgrade"
    assert result["changed_on_disk"] is True
    assert (bin_directory / "agentic-hil.exe").read_bytes() == b"old launcher"
    assert [entry.name for entry in sorted(bin_directory.iterdir())] == ["agentic-hil.exe"]
    assert not (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}").exists()
    assert "superseded_entrypoints" not in result


def test_an_interrupted_upgrade_still_puts_the_launcher_back_on_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A KeyboardInterrupt during the manager run must not disarm the CLI.

    The launcher is renamed aside before the manager starts, so an interrupt that
    skipped restoration would leave the console script off PATH with only its
    `.superseded` sibling -- and the CLI is the command an operator would reach
    for to recover. Restoration runs on the way out however the run ends."""
    bin_directory = _uv_tool_bin(monkeypatch, tmp_path, {"agentic-hil.exe": b"old launcher"})
    monkeypatch.setattr("agentic_hil.upgrade._upgrade_command", lambda: ("uv", ["uv.exe", "tool", "upgrade", "agentic-hil"]))
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", list)

    def interrupt(invoked: list[str], *, cwd: str | None = None, env: dict[str, str] | None = None):
        raise KeyboardInterrupt

    monkeypatch.setattr("agentic_hil.upgrade._run_upgrade_process", interrupt)

    with pytest.raises(KeyboardInterrupt):
        upgrade_installation()

    # Back under the name PATH resolves, with no sibling left behind.
    assert (bin_directory / "agentic-hil.exe").read_bytes() == b"old launcher"
    assert [entry.name for entry in sorted(bin_directory.iterdir())] == ["agentic-hil.exe"]


def test_a_launcher_that_cannot_be_put_back_is_surfaced_as_cleanup_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A rename-back that fails leaves the CLI off PATH; the result must say so.

    The manager did not write the launcher and its old image could not be
    renamed back, so PATH has only the `.superseded` sibling. Reporting that as
    an intact installation -- which a module-import integrity check would, since
    the module still loads -- hides a CLI that no longer runs. The outcome is
    failed and cleanup-required and names the file to move back."""
    from agentic_hil.upgrade import _SUPERSEDED_SUFFIX

    bin_directory = _uv_tool_bin(monkeypatch, tmp_path, {"agentic-hil.exe": b"old launcher"})
    # The manager fails without ever writing the launcher, so restoration has to
    # rename the aside image back; `version_after` matches the running version so
    # the base outcome is an otherwise-intact failure that the lost launcher alone
    # turns cleanup-required.
    _entrypoint_copying_manager(monkeypatch, bin_directory, names=("agentic-hil.exe",), version_after=__version__, reaches_entrypoints=False)
    original_rename = Path.rename

    def fail_restore(self: Path, target: object) -> Path:
        # Move-aside renames the launcher to its sibling and must work; only the
        # rename *back* (source carries the suffix) is made to fail.
        if _SUPERSEDED_SUFFIX in self.name:
            raise PermissionError(13, "cannot rename the sibling back")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_restore)

    result = upgrade_installation()

    assert result["ok"] is False
    assert result["cleanup_required"] is True
    assert result["installation_intact"] is False
    assert result["unrecovered_launchers"] == [
        {"launcher": str(bin_directory / "agentic-hil.exe"), "recover_from": str(bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}")}
    ]
    # The launcher really is off PATH, with only its sibling beside it.
    assert not (bin_directory / "agentic-hil.exe").exists()
    assert (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}").read_bytes() == b"old launcher"


def test_an_interrupt_that_cannot_restore_the_launcher_surfaces_cleanup_not_a_bare_raise(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Round-1 finding 3: interruption and a failed rename-back, together.

    The two paths existed separately -- an interrupt restored and re-raised, a
    manager that *returned* a failure whose restoration failed was surfaced as
    cleanup-required -- but the combined case fell through the crack: an interrupt
    whose restoration also failed re-raised the interruption and discarded the
    `unrecovered` list, leaving the CLI off PATH with only a `.superseded` sibling
    and the operator with no result and no recovery path. Now the interruption is
    not re-raised when restoration fails; the structured cleanup failure is
    returned instead, naming each launcher and the sibling to move back and
    recording the interruption that caused it."""
    from agentic_hil.upgrade import _SUPERSEDED_SUFFIX, _CertificateNote

    bin_directory = _uv_tool_bin(monkeypatch, tmp_path, {"agentic-hil.exe": b"old launcher"})
    monkeypatch.setattr("agentic_hil.upgrade._upgrade_command", lambda: ("uv", ["uv.exe", "tool", "upgrade", "agentic-hil"]))
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", list)
    # Something to install, decided without a resolution query so the interrupt
    # below lands in the install run -- after the launcher is moved aside -- rather
    # than in the dry-run before it.
    monkeypatch.setattr("agentic_hil.upgrade._would_install_nothing", lambda manager, command: (False, None, _CertificateNote("", {})))

    def interrupt(manager: str, command: list[str]) -> None:
        # The manager run is interrupted (Ctrl-C, a SystemExit, an unexpected
        # error): the entry points are never written, so restoration has to rename
        # the aside image back.
        raise KeyboardInterrupt

    monkeypatch.setattr("agentic_hil.upgrade._manager_run", interrupt)
    # The post-interrupt integrity probe loads the still-installed version rather
    # than shelling out, so the base outcome is otherwise-intact and the lost
    # launcher alone is what turns it cleanup-required.
    monkeypatch.setattr("agentic_hil.upgrade._run_upgrade_process", lambda command, *, cwd=None, env=None: subprocess.CompletedProcess(command, 0, f"{__version__}\n", ""))

    original_rename = Path.rename

    def fail_restore(self: Path, target: object) -> Path:
        # Move-aside (launcher -> sibling) must work; only the rename *back*
        # (sibling -> launcher) is denied, so the launcher stays off PATH.
        if _SUPERSEDED_SUFFIX in self.name:
            raise PermissionError(13, "cannot rename the sibling back")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_restore)

    # Returned, not raised: the interruption is not allowed to carry away the one
    # thing the operator needs, which is how to put the launcher back.
    result = upgrade_installation()

    assert result["ok"] is False
    assert result["cleanup_required"] is True
    assert result["installation_intact"] is False
    # The interruption that caused it is recorded rather than dropped.
    assert result["exception_type"] == "KeyboardInterrupt"
    assert result["unrecovered_launchers"] == [
        {"launcher": str(bin_directory / "agentic-hil.exe"), "recover_from": str(bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}")}
    ]
    # And the launcher really is off PATH, with only its sibling beside it.
    assert not (bin_directory / "agentic-hil.exe").exists()
    assert (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}").read_bytes() == b"old launcher"


def test_the_entry_points_moved_aside_are_only_this_distributions_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Which names are looked for, and the foreign launcher that is never one.

    Only `agentic-hil`'s own console scripts, because the isolated managers whose
    shared bin this touches expose no dependency executable by default: an
    ordinary `agentic-hil[can]` install does not own `can_logger`, so a
    same-named file there belongs to whatever installed it. `agentic-hil` is
    seeded so unreadable metadata still costs nothing but any further console
    scripts this package itself declares."""
    from agentic_hil.upgrade import (
        _SUPERSEDED_SUFFIX,
        _entrypoint_names,
        _installation_launchers,
        _remove_superseded_launchers,
    )

    assert _entrypoint_names() == ("agentic-hil",)

    # A dependency-named launcher another tool put in the shared bin is not this
    # installation's, so it is never one of the launchers this sweeps or moves.
    bin_directory = _uv_tool_bin(
        monkeypatch,
        tmp_path,
        {"agentic-hil.exe": b"ours", "can_logger.exe": b"python-can's", f"can_logger.exe{_SUPERSEDED_SUFFIX}": b"not ours to sweep"},
    )
    assert [path.name for path in _installation_launchers()] == ["agentic-hil.exe"]

    _remove_superseded_launchers()

    # The foreign tool's launcher and even its own `.superseded` leftover are left
    # untouched: the sweep only reaches names this module itself wrote.
    assert (bin_directory / "can_logger.exe").read_bytes() == b"python-can's"
    assert (bin_directory / f"can_logger.exe{_SUPERSEDED_SUFFIX}").read_bytes() == b"not ours to sweep"


def test_an_adjacent_prefix_match_survives_the_superseded_sweep(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review round 0, finding 2: an operator's own file whose name only shares
    the `.superseded` prefix is not one this module wrote and must survive.

    The sweep deletes the exact, finite set `_superseded_name` can produce --
    `<launcher>.superseded` and `<launcher>.superseded.<index>` -- and nothing
    else. A `<launcher>.exe.superseded-backup` an operator kept by hand matches
    the old `<launcher>.exe.superseded*` glob but is not in that set, so under the
    glob `unlink()` deleted it for good; here it stays where it was put."""
    from agentic_hil.upgrade import _SUPERSEDED_SUFFIX, _remove_superseded_launchers

    bin_directory = _uv_tool_bin(
        monkeypatch,
        tmp_path,
        {
            "agentic-hil.exe": b"current",
            f"agentic-hil.exe{_SUPERSEDED_SUFFIX}": b"ours, one upgrade ago",
            f"agentic-hil.exe{_SUPERSEDED_SUFFIX}.1": b"ours, two upgrades ago",
            f"agentic-hil.exe{_SUPERSEDED_SUFFIX}-backup": b"an operator's own copy",
            f"agentic-hil.exe{_SUPERSEDED_SUFFIX}.keep": b"an operator's own note",
        },
    )

    _remove_superseded_launchers()

    # The two names this module could have written are gone...
    assert not (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}").exists()
    assert not (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}.1").exists()
    # ...and every adjacent name that only shares the prefix is left untouched.
    assert (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}-backup").read_bytes() == b"an operator's own copy"
    assert (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}.keep").read_bytes() == b"an operator's own note"
    assert (bin_directory / "agentic-hil.exe").read_bytes() == b"current"


def test_the_superseded_sweep_does_nothing_on_a_host_that_never_renames(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The mechanism only ever creates a superseded copy where a running file
    cannot be replaced, so on every other host there is nothing of ours to sweep
    and the pass leaves the directory exactly as it found it (review round 0,
    finding 2). A same-named leftover on such a host was put there by something
    else and is not this sweep's to remove."""
    from agentic_hil.upgrade import _SUPERSEDED_SUFFIX, _remove_superseded_launchers

    bin_directory = _uv_tool_bin(monkeypatch, tmp_path, {"agentic-hil.exe": b"current", f"agentic-hil.exe{_SUPERSEDED_SUFFIX}": b"not ours here"})
    # A host that replaces running files never renamed anything aside itself.
    monkeypatch.setattr("agentic_hil.upgrade._host_locks_running_files", lambda: False)

    _remove_superseded_launchers()

    assert (bin_directory / f"agentic-hil.exe{_SUPERSEDED_SUFFIX}").read_bytes() == b"not ours here"


def test_rewriting_the_registration_block_survives_a_backslash_in_the_path() -> None:
    """The block names the skill's absolute path, which on Windows has backslashes.

    re.sub reads escapes in a replacement string, so rewriting a block that
    named C:\\Users\\... died on "bad escape \\U". Only the second write takes
    that branch, which is why skill-install followed by setup hit it.
    """
    from agentic_hil.cli import (
        AGENTIC_HIL_REGISTRATION_END,
        AGENTIC_HIL_REGISTRATION_START,
        upsert_marked_block,
    )

    target = Path.home() / ".codex" / "AGENTS.md"
    old = f"{AGENTIC_HIL_REGISTRATION_START}\nold\n{AGENTIC_HIL_REGISTRATION_END}"
    new = f"{AGENTIC_HIL_REGISTRATION_START}\nSee C:\\Users\\op\\.codex\\skills\\agentic-hil\n{AGENTIC_HIL_REGISTRATION_END}"
    assert upsert_marked_block(target, old)["updated"] is True

    assert upsert_marked_block(target, new)["updated"] is True

    assert "C:\\Users\\op\\.codex\\skills\\agentic-hil" in target.read_text(encoding="utf-8")
    assert "old" not in target.read_text(encoding="utf-8")


def test_setup_says_nothing_about_a_skill_when_it_left_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentic_hil import cli as cli_module

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)
    real_register = cli_module.register_agent_mcp

    def write_then_fail(*args: object, **kwargs: object) -> dict:
        real_register(*args, **kwargs)
        return {"ok": False, "error_type": "injected_failure", "summary": "late MCP failure"}

    monkeypatch.setattr("agentic_hil.cli.register_agent_mcp", write_then_fail)

    result = setup_project(agent="codex")

    assert result["ok"] is False
    # Setup installed this skill itself, so rollback removed it and there is
    # nothing for the operator to clean up.
    assert not (Path.home() / ".codex" / "skills" / "agentic-hil" / "SKILL.md").exists()
    assert "left_behind" not in result


def test_setup_preserves_absolute_config_override_as_only_authority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)
    override = Path.home() / "operator-policy" / "config.yaml"
    monkeypatch.setenv("AGENTIC_HIL_CONFIG", str(override))
    assert init_config()["ok"] is True
    before = override.read_bytes()
    if os.name != "nt":
        override.chmod(0o400)

    result = setup_project(agent="opencode", force=True)

    assert result["ok"] is True, result
    assert result["steps"]["config"]["path"] == str(override)
    assert result["steps"]["config"]["skipped"] is True
    assert override.read_bytes() == before
    assert not project_config_path(workspace).exists()


def test_cli_help_and_config_paths_use_the_bundled_schema_without_network_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def network_attempt(*args, **kwargs):
        pytest.fail("Rendering help or loading a local configuration tried to access the network")

    monkeypatch.setattr(socket, "getaddrinfo", network_attempt)
    monkeypatch.setattr(socket.socket, "connect", network_attempt)
    monkeypatch.setattr(socket.socket, "connect_ex", network_attempt)
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(workspace, monkeypatch)
    override = config_path.rename(config_path.with_name("chosen-policy.yaml"))
    monkeypatch.setenv(CONFIG_ENV, str(override))
    monkeypatch.chdir(workspace)

    with pytest.raises(SystemExit) as help_exit:
        entrypoint(["remote", "submit", "--help"])

    assert help_exit.value.code == 0
    assert "https://<bench>:8765" in capsys.readouterr().out
    assert config_schema()["$id"] == "https://agentic-hil.local/schemas/config.schema.json"
    loaded = load_cli_authoritative_config()
    assert Path(loaded.config_path) == override.resolve()
    assert Path(loaded.work_dir) == workspace.resolve()


def test_mcp_version_check_succeeds_with_a_launcher_that_rejects_inherited_bench_tokens_and_api_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = str(tmp_path / "agentic-hil")
    platform_settings = {"PATH": str(tmp_path / "bin"), "SYSTEMROOT": str(tmp_path / "Windows")}
    credentials = {
        "AGENTIC_HIL_BENCH_TOKEN": "fixture-launcher-bench-token",
        "OPENAI_API_KEY": "fixture-launcher-api-key",
        "FIXTURE_SERVICE_SECRET": "fixture-launcher-service-secret",
    }
    for name, value in (platform_settings | credentials).items():
        monkeypatch.setenv(name, value)
    calls = []

    def launcher(argv, *, env=None, **options):
        calls.append(argv)
        effective = os.environ if env is None else env
        observed = {name.upper(): value for name, value in effective.items()}
        if credentials.keys() & observed.keys() or not set(credentials.values()).isdisjoint(effective.values()):
            return subprocess.CompletedProcess(argv, 1, "", "")
        assert {name: observed.get(name) for name in platform_settings} == platform_settings
        return subprocess.CompletedProcess(argv, 0, f"{__version__}\n", "")

    monkeypatch.setattr("agentic_hil.cli.subprocess.run", launcher)

    _verify_mcp_command_startup(command)

    assert calls == [[command, "--version"]]
    assert {name: os.environ[name] for name in credentials} == credentials


@pytest.mark.parametrize("os_name", ["posix", "nt"], ids=["posix", "windows"])
def test_bundled_launcher_preserves_required_child_environment(
    os_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch_path = Path(__file__).resolve().parents[1] / "plugins" / "agentic-hil" / "server" / "launch.py"
    spec = importlib.util.spec_from_file_location("bundled_launcher", launch_path)
    assert spec is not None and spec.loader is not None
    launch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launch)

    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    platform_settings = {"PATH": str(tmp_path / "bin"), "SYSTEMROOT": str(tmp_path / "Windows")}
    toolchain_settings = {"ProgramFiles": str(tmp_path / "Program Files")}
    pip_settings = {
        "HTTPS_PROXY": "https://plugin-proxy.example.invalid:8443",
        "NO_PROXY": "plugin-internal.example.invalid",
        "PIP_INDEX_URL": "https://plugin-index.example.invalid/simple",
    }
    credentials = {
        "AGENTIC_HIL_BENCH_TOKEN": "fixture-bundled-bench-token",
        "OPENAI_API_KEY": "fixture-bundled-api-key",
        "FIXTURE_SERVICE_SECRET": "fixture-bundled-service-secret",
    }
    for name, value in (platform_settings | toolchain_settings | pip_settings | credentials).items():
        monkeypatch.setenv(name, value)
    stage_settings = {"pip": pip_settings, "server": toolchain_settings}
    stages: list[str] = []

    def observe(stage: str, env: Mapping[str, str] | None) -> None:
        stages.append(stage)
        effective = os.environ if env is None else env
        observed = {name.upper(): value for name, value in effective.items()}
        if credentials.keys() & observed.keys() or not set(credentials.values()).isdisjoint(effective.values()):
            pytest.fail(f"The bundled launcher forwarded an unrelated credential during {stage}.")
        required = platform_settings | stage_settings.get(stage, {})
        assert {name: observed.get(name.upper()) for name in required} == required, stage

    def observe_probe(command, env):
        assert os_name == "nt"
        assert command[1:] == ["-I", "-c", "pass"]
        observe("probe", env)

    def spawn_probe(command, *, env=None, **options):
        observe_probe(command, env)
        return SimpleNamespace(returncode=0, wait=lambda timeout=None: 0)

    def run(command, *, env=None, **options):
        if command[2:4] == ["-m", "venv"]:
            observe("venv", env)
            python = launch.interpreter(Path(command[4]))
            python.parent.mkdir(parents=True)
            python.touch()
        elif command[2:4] == ["-m", "pip"]:
            observe("pip", env)
        elif launch.SERVE in command:
            assert os_name == "nt"
            observe("server", env)
        else:
            observe_probe(command, env)
        return subprocess.CompletedProcess(command, 0)

    def replace_process(executable, command, env=None):
        assert os_name == "posix"
        assert executable == command[0] and launch.SERVE in command
        observe("server", env)

    monkeypatch.setattr(
        launch, "os", SimpleNamespace(**(vars(os) | {"name": os_name, "execv": replace_process, "execve": replace_process})),
    )
    monkeypatch.setattr(launch, "subprocess", SimpleNamespace(**(vars(subprocess) | {"run": run})))
    for module in (launch, process_module):
        if hasattr(module, "spawn_managed_process"):
            monkeypatch.setattr(module, "spawn_managed_process", spawn_probe)
            monkeypatch.setattr(module, "terminate_process_tree", lambda *_args, **_options: None)

    launch.bootstrap([])
    assert stages == ["venv", "pip", "server"]

    if os_name == "nt":
        # A subsequent Windows start probes the installed interpreter before using it.
        stages.clear()
        launch.bootstrap([])
        assert stages == ["probe", "server"]


def _claude_skill_path() -> Path:
    return Path.home() / ".claude" / "skills" / "agentic-hil" / "SKILL.md"


def _registered_claude_command() -> str | None:
    entry = json.loads((Path.home() / ".claude.json").read_text(encoding="utf-8"))["mcpServers"].get("agentic-hil")
    return None if entry is None else entry["command"]


def _default_state_root() -> Path:
    """The state root without creating it; user_state_root() would."""
    return Path(os.environ["LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME"]) / "agentic-hil"


def _refuse_the_config_location(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in for the profile that refuses the config location.

    There, `%APPDATA%` carries an app-capability ACE and the authoritative
    config's own location fails the ancestor trust check before anything is
    written. The ACL is not reproducible in a test on either platform; a
    location the config rules refuse outright is, and it refuses at the same
    point for the same reason: the location, not the content.
    """
    monkeypatch.setenv("AGENTIC_HIL_CONFIG", str(workspace / "in-the-repo.yaml"))


def test_agent_install_needs_no_workspace_and_writes_nothing_project_local(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user-wide half is user state and nothing else.

    It has to run before any project exists, so it may not read a config, and it
    may not create one, nor the state root a config would have to name.
    """
    elsewhere = tmp_path / "not-a-project"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    command = _trusted_test_mcp_command(monkeypatch)

    result = install_agent(agent="claude-code")

    assert result["ok"] is True, result
    assert result["scope"] == "user"
    assert result["steps"]["skill_install"]["ok"] is True
    assert result["steps"]["mcp_config"]["ok"] is True
    assert _claude_skill_path().is_file()
    assert _registered_claude_command() == command
    assert not project_config_path(elsewhere).exists()
    assert not _default_state_root().exists()


@pytest.mark.parametrize("where", ["home", "filesystem-root"])
def test_agent_install_runs_where_the_install_line_is_typed(
    where: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The half that writes only user-level files has to run from home.

    Its entire output lives under the home directory, and the check that keeps
    those files out of a repository read the working directory as the
    repository: from home, and from the filesystem root above it, every one of
    its own targets was "inside the workspace" and the command refused with
    `unsafe_configured_path` in the two places an install one-liner is actually
    typed. The one-liner's container proof had to `mkdir` a project directory to
    get past it. (#235)
    """
    home = Path.home()
    monkeypatch.chdir(home if where == "home" else Path(home.anchor))
    command = _trusted_test_mcp_command(monkeypatch)

    result = install_agent(agent="claude-code")

    assert result["ok"] is True, result
    assert result["scope"] == "user"
    assert result["steps"]["skill_install"]["ok"] is True
    assert result["steps"]["mcp_config"]["ok"] is True
    assert _claude_skill_path().is_file()
    assert _registered_claude_command() == command


@pytest.mark.parametrize("where", ["home", "filesystem-root"])
def test_init_refuses_to_root_a_project_at_the_home_directory(
    where: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other half of the same statement: home is not a project.

    The user-wide half stops drawing a workspace boundary at home so that it can
    run where an install line is typed (#235), and behind that refusal sat this
    one: `setup` typed in the home directory then reached the project half and
    would bind an authoritative configuration to it. A `workspace_root` at home
    is not a smaller version of a project, it is a different thing: the
    configuration and the state root both have to live outside the workspace and
    on a default profile both live under home, the installed launcher becomes
    repository content, and every other project this user has is inside this
    one's tree. Far more often it is simply one `cd` too early. So the project
    half refuses in exactly the place the user half collapses its boundary, and
    the refusal names the directory change that fixes it. (#245)
    """
    home = Path.home()
    monkeypatch.chdir(home if where == "home" else Path(home.anchor))
    _trusted_test_mcp_command(monkeypatch)

    with pytest.raises(ConfigError) as excinfo:
        init_project(agent="claude-code")

    refusal = excinfo.value.to_dict()
    assert refusal["error_type"] == "workspace_is_home"
    assert "cd my-project" in refusal["next_step"]
    # The half that does run from here is named, because after a `setup` it is
    # already installed and the operator has to be told it stays.
    assert "agentic-hil agent-install" in refusal["next_step"]
    # Refused before anything was written, config and state root alike.
    assert not project_config_path(home).exists()
    assert not project_config_path(Path(home.anchor)).exists()
    assert not _default_state_root().exists()
    # And the same refusal from the function that actually writes
    # `workspace_root`, so the rule does not rest on `init_project` staying its
    # only caller.
    with pytest.raises(ConfigError) as direct:
        init_config()

    assert direct.value.error_type == "workspace_is_home"


def test_setup_from_home_installs_the_agent_and_refuses_the_project_half(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`setup` in the home directory is the command the decision was about.

    It is the composition of both halves, so it is where the two answers meet:
    the user-wide half belongs here and finishes, the project half has nothing
    here to bind and says so. Nothing project-local is written and nothing the
    user half installed is rolled back, which is the split `setup` promises
    everywhere else it fails. (#245)
    """
    monkeypatch.chdir(Path.home())
    command = _trusted_test_mcp_command(monkeypatch)

    result = setup_project(agent="claude-code")

    assert result["ok"] is False
    assert result["scopes"]["user"]["ok"] is True
    assert result["steps"]["skill_install"]["ok"] is True
    assert result["steps"]["mcp_config"]["ok"] is True
    assert result["steps"]["config"]["error_type"] == "workspace_is_home"
    # The remedy has to survive the composition: `steps.config` is where an
    # operator reading a failed `setup` looks for what to do.
    assert "cd my-project" in result["steps"]["config"]["next_step"]
    assert result["rollback"]["ok"] is True
    # The agent is installed for this user and stays installed.
    assert _claude_skill_path().is_file()
    assert _registered_claude_command() == command
    assert not project_config_path(Path.home()).exists()


def test_a_project_directory_under_home_is_a_project_like_any_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Home and the directories above it are the whole of the refusal.

    Nearly every real project sits somewhere under the home directory, so a
    refusal that read "under home" rather than "is home, or holds it" would
    refuse the ordinary case and leave only projects on another volume working.
    """
    workspace = Path.home() / "firmware-project"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)

    result = init_project(agent="claude-code")

    assert result["ok"] is True, result
    assert result["steps"]["config"]["ok"] is True
    assert initialized_config_path(workspace).is_file()


def test_agent_install_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    elsewhere = tmp_path / "not-a-project"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    _trusted_test_mcp_command(monkeypatch)
    assert install_agent(agent="claude-code")["ok"] is True
    skill_before = _claude_skill_path().read_bytes()
    registration_before = (Path.home() / ".claude.json").read_bytes()

    again = install_agent(agent="claude-code")

    assert again["ok"] is True, again
    assert again["steps"]["skill_install"]["installed"] is False
    assert _claude_skill_path().read_bytes() == skill_before
    assert (Path.home() / ".claude.json").read_bytes() == registration_before


def test_agent_install_asks_for_a_restart_only_when_it_registered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The result is the one place the session that ran the command will look.

    A host reads its MCP registrations when the session starts, so the session
    that just wrote one waits on tools that cannot appear however long it waits.
    That has to arrive with `ok: true`, naming the agent, and it has to be
    absent when nothing was written: a second run that found its own entry
    already there gives nobody a reason to restart anything.
    """
    elsewhere = tmp_path / "not-a-project"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    _trusted_test_mcp_command(monkeypatch)

    first = install_agent(agent="claude-code")

    assert first["ok"] is True, first
    assert first["restart_required"] is True
    assert "Claude Code" in first["restart_notice"]
    # The CLI prints one JSON document and that is its human output, so the
    # sentence has to reach the line a person reads first.
    assert first["restart_notice"] in first["summary"]

    again = install_agent(agent="claude-code")

    assert again["ok"] is True, again
    assert again["steps"]["mcp_config"]["skipped"] is True
    assert again["restart_required"] is False
    assert "restart_notice" not in again
    assert "restart" not in again["summary"]


def test_the_user_half_hands_back_the_project_line_that_carries_the_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This is where a split first run hands back to the operator.

    A bare `agentic-hil init` finishes the project and writes no rule, so the
    line this half offers has to name the agent it just installed.
    """
    elsewhere = tmp_path / "not-a-project"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    _trusted_test_mcp_command(monkeypatch)

    result = install_agent(agent="claude")

    assert result["ok"] is True, result
    assert "agentic-hil init --agent claude-code" in result["next_step"]


def test_init_project_is_idempotent_and_keeps_the_config_it_finds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    first = init_project(agent="claude-code")

    assert first["ok"] is True, first
    assert first["steps"]["config"]["ok"] is True
    # No board on this host, so the bench is unbound and `doctor` is red about
    # exactly that, while the run itself succeeds and keeps the file.
    assert first["steps"]["doctor"]["unhealthy"] == ["bench_binding"]
    config_path = initialized_config_path(workspace)
    before = config_path.read_bytes()

    second = init_project(agent="claude-code")

    assert second["ok"] is True, second
    assert second["steps"]["config"]["skipped"] is True
    assert second["steps"]["agent_write_restriction"]["added"] == []
    assert config_path.read_bytes() == before


def _claude_deny_rules(home: Path) -> list[str]:
    """The deny list the host would evaluate, `[]` where there is no file yet.

    `_deny_rules` reads a settings file a test wrote itself. These tests start
    before anything has written one, so a missing file is an answer here rather
    than an error.
    """
    settings = home / ".claude" / "settings.json"
    if not settings.is_file():
        return []
    document = json.loads(settings.read_text(encoding="utf-8"))
    return document.get("permissions", {}).get("deny", [])


def _protected_trees(config_path: Path) -> list[Path]:
    return [config_path.parent, Path(load_config(str(config_path)).state_root)]


def _expected_deny_rules(config_path: Path) -> list[str]:
    return [f"Edit(/{_posix_filesystem_path(tree)}/**)" for tree in _protected_trees(config_path)]


def test_init_with_an_agent_hardens_a_config_an_earlier_plain_init_wrote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The completion path for a split first run.

    Where the host blocks the agent's own `setup`, what is left is a plain
    `init` by the agent and an operator-run `agent-install`, and from then on
    the config exists. Naming the agent afterwards has to add that agent's
    refusal of its own write tools without touching the config, or the hardening
    has no route left on this bench, nor on any bench whose config predates the
    rules.
    """
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert init_project()["ok"] is True
    config_path = initialized_config_path(workspace)
    before = config_path.read_bytes()
    assert _claude_deny_rules(home) == []

    result = init_project(agent="claude-code")

    assert result["ok"] is True, result
    # The config is not this run's to write, before or after.
    assert config_path.read_bytes() == before
    assert result["steps"]["config"]["ok"] is True
    assert result["steps"]["config"]["existing"] is True
    assert result["steps"]["config"]["skipped"] is True
    # Unbound bench, red doctor, and the permission half still runs: the rules
    # this command exists to add do not wait on a board being plugged in.
    assert result["steps"]["doctor"]["unhealthy"] == ["bench_binding"]
    restriction = result["steps"]["agent_write_restriction"]
    assert restriction["ok"] is True
    assert restriction["added"] == _expected_deny_rules(config_path)
    assert _claude_deny_rules(home) == _expected_deny_rules(config_path)


def test_a_second_init_with_an_agent_on_an_existing_config_changes_no_rule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert init_project()["ok"] is True
    assert init_project(agent="claude-code")["ok"] is True
    config_path = initialized_config_path(workspace)
    config_before = config_path.read_bytes()
    settings_before = (home / ".claude" / "settings.json").read_bytes()

    again = init_project(agent="claude-code")

    assert again["ok"] is True, again
    restriction = again["steps"]["agent_write_restriction"]
    assert (restriction["added"], restriction["removed"]) == ([], [])
    assert config_path.read_bytes() == config_before
    assert (home / ".claude" / "settings.json").read_bytes() == settings_before


def test_init_with_an_agent_on_an_existing_config_takes_back_the_inert_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bench whose config predates the rules is the second case #201 names.

    Its settings carry the forms releases up to 0.7.0 wrote for these same two
    trees: a `Write(...)` no host consults and an `Edit(...)` anchored under
    `~/.claude` instead of at the filesystem root. The repair route has to drop
    them and write the form the host evaluates, with the config still untouched.
    """
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert init_project()["ok"] is True
    config_path = initialized_config_path(workspace)
    config_directory, state_root = _protected_trees(config_path)
    superseded = _superseded_claude_rules(config_path, state_root)
    _claude_settings(home, ["Bash(curl *)", *superseded])
    before = config_path.read_bytes()

    result = init_project(agent="claude-code")

    assert result["ok"] is True, result
    assert config_path.read_bytes() == before
    restriction = result["steps"]["agent_write_restriction"]
    assert sorted(restriction["removed"]) == sorted(superseded)
    assert restriction["added"] == _expected_deny_rules(config_path)
    assert _claude_deny_rules(home) == ["Bash(curl *)", *_expected_deny_rules(config_path)]
    assert config_directory.is_dir()


def test_init_with_an_agent_takes_back_the_rule_for_a_state_root_the_operator_moved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rules follow the config, and the config is still not rewritten.

    Moving `state_root` is an operator's edit to their own file. The next
    `init --agent` reads it back, denies the tree the config names now, and takes
    back the rule for the tree it left.

    That second half is #206. Until then a rule could only be recognised as this
    tool's by the text of the current configuration, and #204 pinned the old
    state root's rule as one this command must not touch; the default state root
    it names sits inside a root this tool creates for itself, which identifies it
    as ours whatever the configuration says today.
    """
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert init_project(agent="claude-code")["ok"] is True
    config_path = initialized_config_path(workspace)
    first_state_root = Path(load_config(str(config_path)).state_root)
    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    document["state_root"] = str(tmp_path / "moved-state")
    config_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    before = config_path.read_bytes()

    result = init_project(agent="claude-code")

    assert result["ok"] is True, result
    assert config_path.read_bytes() == before
    moved = f"Edit(/{_posix_filesystem_path(tmp_path / 'moved-state')}/**)"
    left = f"Edit(/{_posix_filesystem_path(first_state_root)}/**)"
    restriction = result["steps"]["agent_write_restriction"]
    assert restriction["added"] == [moved]
    assert restriction["removed"] == [left]
    assert _claude_deny_rules(home) == _expected_deny_rules(config_path)
    # The tree the bench left keeps no denial of its own...
    assert left not in _claude_deny_rules(home)
    # ...and the configuration directory, which did not move, keeps its rule.
    assert f"Edit(/{_posix_filesystem_path(config_path.parent)}/**)" in _claude_deny_rules(home)


def test_a_second_projects_setup_leaves_the_first_projects_rules_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every project on this machine has a rule for its own config directory.

    They share one deny list and they are all this tool's own by the namespace
    argument, so a cleanup that read "ours and not this run's pair" as abandoned
    would quietly unprotect every other project the operator has set up. What
    decides is whether a configuration still names the tree, not which run is
    writing.
    """
    first = _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert init_project(agent="claude-code")["ok"] is True
    first_rules = _expected_deny_rules(initialized_config_path(first))
    second = tmp_path / "second-workspace"
    second.mkdir()
    monkeypatch.chdir(second)

    result = init_project(agent="claude-code")

    assert result["ok"] is True, result
    assert result["steps"]["agent_write_restriction"]["removed"] == []
    rules = _claude_deny_rules(home)
    assert all(rule in rules for rule in first_rules), rules
    assert all(rule in rules for rule in _expected_deny_rules(initialized_config_path(second))), rules


def test_init_without_an_agent_on_an_existing_config_writes_no_rule_and_names_the_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an agent there is no permission half to complete.

    The config is kept either way, so what is left to report is that nothing was
    written and which command does write the rules.
    """
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert init_project()["ok"] is True
    config_path = initialized_config_path(workspace)
    before = config_path.read_bytes()

    result = init_project()

    assert result["ok"] is True, result
    assert result["agent"] is None
    assert config_path.read_bytes() == before
    assert result["steps"]["config"]["existing"] is True
    restriction = result["steps"]["agent_write_restriction"]
    assert restriction["skipped"] is True
    assert "--agent" in restriction["summary"]
    assert "agentic-hil init --agent" in restriction["summary"]
    assert _claude_deny_rules(home) == []


def test_setup_completes_the_permission_half_on_a_config_it_did_not_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operator's `setup` after a split first run is a complete path too.

    Its project half is `init`, so an existing config leaves it the same work,
    and the whole command has to report `ok` rather than a refusal for a file it
    was never going to replace.
    """
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert init_project()["ok"] is True
    config_path = initialized_config_path(workspace)
    before = config_path.read_bytes()

    result = setup_project(agent="claude-code")

    assert result["ok"] is True, result
    assert result["scopes"]["project"]["ok"] is True
    assert result["steps"]["config"]["existing"] is True
    assert config_path.read_bytes() == before
    assert result["steps"]["agent_write_restriction"]["added"] == _expected_deny_rules(config_path)
    assert _claude_deny_rules(home) == _expected_deny_rules(config_path)


def test_init_with_codex_on_an_existing_config_reports_the_agents_own_sandbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert init_project()["ok"] is True
    config_path = initialized_config_path(workspace)
    before = config_path.read_bytes()

    result = init_project(agent="codex")

    assert result["ok"] is True, result
    assert config_path.read_bytes() == before
    assert result["steps"]["config"]["existing"] is True
    assert result["steps"]["agent_write_restriction"]["mode"] == "sandboxed-by-the-agent"


def test_init_with_opencode_on_an_existing_config_keeps_saying_it_writes_no_rule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert init_project()["ok"] is True
    config_path = initialized_config_path(workspace)
    before = config_path.read_bytes()

    result = init_project(agent="opencode")

    assert result["ok"] is True, result
    assert config_path.read_bytes() == before
    assert result["steps"]["config"]["existing"] is True
    restriction = result["steps"]["agent_write_restriction"]
    assert restriction["mode"] == "operator-managed"
    assert (restriction["added"], restriction["removed"]) == ([], [])
    assert "writes no write restriction for opencode" in restriction["summary"]
    assert not (home / ".config" / "opencode" / "opencode.json").exists()


def test_a_failed_permission_half_on_an_existing_config_leaves_that_config_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rollback set is the permission file and nothing else.

    The config was not written by this run, so a refusal in the half that
    follows can neither restore nor remove it, and the refusal the operator has
    to act on is reported unchanged.
    """
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert init_project()["ok"] is True
    config_path = initialized_config_path(workspace)
    before = config_path.read_bytes()
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_bytes(b"not json at all\n")

    result = init_project(agent="claude-code")

    assert result["ok"] is False
    assert result["steps"]["config"]["existing"] is True
    assert result["steps"]["agent_write_restriction"]["error_type"] == "agent_permissions_unreadable"
    assert result["rollback"]["ok"] is True
    assert config_path.read_bytes() == before
    assert settings.read_bytes() == b"not json at all\n"


def test_agent_install_completes_where_the_config_location_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused config location is not the skill's problem.

    Before the split both halves shared one transaction, so this refusal took
    the skill installation and the MCP registration with it and the operator was
    left with nothing. The user-wide half never reads or writes a config, so
    it has to finish here.
    """
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    command = _trusted_test_mcp_command(monkeypatch)
    _refuse_the_config_location(workspace, monkeypatch)
    with pytest.raises(ConfigError) as refusal:
        init_project()
    assert refusal.value.error_type == "config_invalid"

    result = install_agent(agent="claude-code")

    assert result["ok"] is True, result
    assert _claude_skill_path().is_file()
    assert _registered_claude_command() == command


def test_setup_keeps_the_installed_agent_when_the_config_location_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The composed command must not lose the half that succeeded.

    Reporting only the configuration refusal would tell the operator nothing
    about the agent that is now installed, which is exactly what they get to
    keep on such a profile.
    """
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    command = _trusted_test_mcp_command(monkeypatch)
    _refuse_the_config_location(workspace, monkeypatch)

    result = setup_project(agent="claude-code")

    assert result["ok"] is False
    assert result["scopes"]["user"]["ok"] is True
    assert result["scopes"]["project"]["ok"] is False
    assert result["steps"]["skill_install"]["ok"] is True
    assert result["steps"]["mcp_config"]["ok"] is True
    assert result["steps"]["config"]["error_type"] == "config_invalid"
    assert result["rollback"]["ok"] is True
    assert "agentic-hil init" in result["next_step"]
    # The point of the split: the agent works even though the project does not.
    assert _claude_skill_path().is_file()
    assert _registered_claude_command() == command


def test_a_failed_project_half_leaves_the_user_wide_installation_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollback stays inside its own half.

    opencode is the case that can go wrong: its MCP entry and its permission
    rules live in one file, so a project half that restored that file from a
    snapshot taken before the user half ran would delete the registration.
    Each half snapshots when it starts, so the project baseline already holds
    the user half's write.
    """
    from agentic_hil import cli as cli_module

    workspace = _isolated_workspace(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert install_agent(agent="opencode")["ok"] is True
    opencode_json = Path.home() / ".config" / "opencode" / "opencode.json"
    skill_path = Path.home() / ".config" / "opencode" / "skills" / "agentic-hil" / "SKILL.md"
    registered = json.loads(opencode_json.read_text(encoding="utf-8"))["mcp"]["agentic-hil"]
    real_restrict = cli_module.restrict_agent_write_access

    def write_then_fail(*args: object, **kwargs: object) -> dict:
        written = real_restrict(*args, **kwargs)
        assert written["ok"] is True
        return {"ok": False, "error_type": "injected_failure", "summary": "late restriction failure"}

    monkeypatch.setattr("agentic_hil.cli.restrict_agent_write_access", write_then_fail)

    result = init_project(agent="opencode")

    assert result["ok"] is False
    assert result["rollback"]["ok"] is True
    # The project half took back its own two writes...
    assert not initialized_config_path(workspace).exists()
    assert "permission" not in json.loads(opencode_json.read_text(encoding="utf-8"))
    # ...and neither of the user half's.
    assert json.loads(opencode_json.read_text(encoding="utf-8"))["mcp"]["agentic-hil"] == registered
    assert skill_path.is_file()


def test_a_failed_claude_project_half_rolls_back_the_external_project_record_it_wrote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollback that claims the project half went back must include the record it wrote.

    For a project `AGENTIC_HIL_CONFIG` binds outside the projects directory, the
    restriction step writes `external-projects.json` first, the one file on disk
    that says the project exists. If a late failure rolls the project half back
    while that record stays, the run reports its changes reversed and leaves a
    stale entry standing, which a later refresh reads as a configuration gone
    missing. The record is in the project half's mutation set, so it goes back
    with the config and the settings file (#246 the other way round).
    """
    from agentic_hil import cli as cli_module

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)
    override = Path.home() / "operator-policy" / "config.yaml"
    monkeypatch.setenv("AGENTIC_HIL_CONFIG", str(override))
    record = project_config_directory().parent / "external-projects.json"
    assert not record.exists()
    real_restrict = cli_module.restrict_agent_write_access

    def write_then_fail(*args: object, **kwargs: object) -> dict:
        written = real_restrict(*args, **kwargs)
        assert written["ok"] is True
        # The record the real step just wrote is what the rollback must not leave.
        assert record.exists()
        return {"ok": False, "error_type": "injected_failure", "summary": "late restriction failure"}

    monkeypatch.setattr("agentic_hil.cli.restrict_agent_write_access", write_then_fail)

    result = init_project(agent="claude-code")

    assert result["ok"] is False
    assert result["rollback"]["ok"] is True
    # The record went back with the rest of the project half's own writes...
    assert not record.exists()
    # ...as did the config the half wrote at the bound location.
    assert not override.exists()


def test_a_failed_user_half_leaves_an_existing_project_config_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """And the same in the other direction."""
    from agentic_hil import cli as cli_module

    workspace = _isolated_workspace(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert init_project()["ok"] is True
    config_path = initialized_config_path(workspace)
    before = config_path.read_bytes()
    real_register = cli_module.register_agent_mcp

    def write_then_fail(*args: object, **kwargs: object) -> dict:
        real_register(*args, **kwargs)
        return {"ok": False, "error_type": "injected_failure", "summary": "late MCP failure"}

    monkeypatch.setattr("agentic_hil.cli.register_agent_mcp", write_then_fail)

    result = install_agent(agent="claude-code")

    assert result["ok"] is False
    assert result["rollback"]["ok"] is True
    assert not _claude_skill_path().exists()
    assert config_path.read_bytes() == before


def test_one_agent_install_serves_every_project_of_this_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Install once per user, bind once per project.

    The whole reason for the split: the second firmware repository must not
    reinstall the skill or re-register the MCP server.
    """
    outside = tmp_path / "not-a-project"
    outside.mkdir()
    monkeypatch.chdir(outside)
    _trusted_test_mcp_command(monkeypatch)
    assert install_agent(agent="claude-code")["ok"] is True
    user_files = {path: path.read_bytes() for path in (_claude_skill_path(), Path.home() / ".claude.json")}

    configs = []
    for name in ("firmware-a", "firmware-b"):
        workspace = tmp_path / name
        workspace.mkdir()
        monkeypatch.chdir(workspace)
        result = init_project()
        assert result["ok"] is True, result
        config_path = initialized_config_path(workspace)
        assert f"workspace_root: {json.dumps(str(workspace.resolve()))}" in config_path.read_text(encoding="utf-8")
        configs.append(config_path)

    assert configs[0] != configs[1]
    for path, content in user_files.items():
        assert path.read_bytes() == content, f"{path} was rewritten by a project step"


def test_setup_is_the_two_halves_and_says_which_is_which(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)

    result = setup_project(agent="claude-code")

    assert result["ok"] is True, result
    assert result["scopes"]["user"]["ok"] is True
    assert result["scopes"]["user"]["scope"] == "user"
    assert result["scopes"]["project"]["scope"] == "project"
    assert set(result["scopes"]["user"]["steps"]) == {"skill_install", "mcp_config"}
    assert set(result["scopes"]["project"]["steps"]) == {"config", "doctor", "agent_write_restriction"}
    # Each half rolls back only itself, so neither may hold the other's paths.
    assert result["rollback"]["attempted"] is False


def test_both_halves_are_reachable_from_the_command_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    outside = tmp_path / "not-a-project"
    outside.mkdir()
    monkeypatch.chdir(outside)
    _trusted_test_mcp_command(monkeypatch)

    assert entrypoint(["agent-install", "--agent", "claude-code", "--json"]) == 0
    user_scope = json.loads(capsys.readouterr().out)
    assert user_scope["scope"] == "user"

    workspace = tmp_path / "firmware"
    workspace.mkdir()
    monkeypatch.chdir(workspace)

    assert entrypoint(["init", "--agent", "claude-code", "--json"]) == 0
    project = json.loads(capsys.readouterr().out)
    assert project["scope"] == "project"
    assert project["steps"]["doctor"]["unhealthy"] == ["bench_binding"]
    assert initialized_config_path(workspace).is_file()


def test_agent_install_rejects_broken_path_launcher(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = Path.home()
    config = home / ".claude.json"
    launcher = home / "bin" / ("agentic-hil.exe" if os.name == "nt" else "agentic-hil")
    launcher.parent.mkdir(mode=0o700)
    # This exits nonzero as a POSIX script and fails to start as a Windows executable.
    launcher.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    launcher.chmod(0o700)
    if os.name == "nt":
        monkeypatch.setenv("PATHEXT", ".EXE")
    monkeypatch.setenv("PATH", str(launcher.parent), prepend=os.pathsep)
    monkeypatch.chdir(home)
    expected_launcher = os.path.normcase(str(launcher))
    assert os.path.normcase(mcp_server_command()) == expected_launcher
    assert not config.exists()

    exit_code = entrypoint(["agent-install", "--agent", "claude-code"])

    if exit_code == 0:
        raise AssertionError("agent-install accepted a broken PATH launcher")
    out, err = capsys.readouterr()
    diagnostic = " ".join(f"{out}\n{err}".split())
    assert expected_launcher in os.path.normcase(diagnostic)
    assert not config.exists()


def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    del tmp_path, monkeypatch
    return Path.home()


def _isolated_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Select a workspace that never contains the test interpreter.

    register_agent_mcp rejects an MCP command inside the current workspace. A
    repository-local ``.venv`` would otherwise fail these tests for that reason
    alone whenever pytest starts in the repository root.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    monkeypatch.chdir(workspace)
    return workspace


def _trusted_test_mcp_command(monkeypatch: pytest.MonkeyPatch) -> str:
    """A launcher the trust rule accepts, standing in for an installed one.

    Not `sys.executable`: on a CI runner the interpreter sits under a
    world-writable tool cache, which the rule rejects on purpose. Borrowing it
    made these tests pass on a developer machine and fail everywhere else.
    """
    command = str(trusted_launcher(monkeypatch))
    monkeypatch.setattr("agentic_hil.cli.mcp_server_command", lambda: command)
    # Keep setup's permission smoothing from touching the real test venv launcher.
    monkeypatch.setattr("agentic_hil.cli._mcp_command_candidates", list)
    return command


def test_register_agent_mcp_codex_writes_user_config_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    command = _trusted_test_mcp_command(monkeypatch)
    result = register_agent_mcp("codex")
    assert result["ok"] is True
    toml = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "[mcp_servers.agentic-hil]" in toml
    assert f"command = {json.dumps(command)}" in toml
    assert 'args = ["mcp-stdio"]' in toml
    assert "enabled = true" in toml
    # idempotent
    assert register_agent_mcp("codex").get("skipped") is True


def test_register_agent_mcp_codex_preserves_existing_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    cfg = home / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[mcp_servers.other]\ncommand = "other"\n', encoding="utf-8")
    register_agent_mcp("codex")
    text = cfg.read_text(encoding="utf-8")
    assert "[mcp_servers.other]" in text
    assert "[mcp_servers.agentic-hil]" in text


def test_register_agent_mcp_opencode_writes_and_merges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    command = _trusted_test_mcp_command(monkeypatch)
    path = home / ".config" / "opencode" / "opencode.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"mcp": {"other": {"type": "local", "command": ["x"]}}}), encoding="utf-8")
    result = register_agent_mcp("opencode")
    assert result["ok"] is True
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "other" in data["mcp"]
    entry = data["mcp"]["agentic-hil"]
    assert entry["type"] == "local"
    assert entry["command"][0] == command
    assert entry["command"][-1] == "mcp-stdio"


def test_register_agent_mcp_claude_writes_user_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    command = _trusted_test_mcp_command(monkeypatch)
    monkeypatch.setattr("agentic_hil.upgrade.shutil.which", lambda name: None)
    result = register_agent_mcp("claude-code")
    assert result["ok"] is True
    assert result["method"] == "file"
    data = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert data["mcpServers"]["agentic-hil"]["command"] == command
    assert data["mcpServers"]["agentic-hil"]["args"] == ["mcp-stdio"]
    assert not (tmp_path / ".mcp.json").exists()


def _mcp_config_writers() -> Mapping[str, object]:
    """The one mapping `register_agent_mcp` takes its agents from and dispatches through (#565)."""
    from agentic_hil import cli as cli_module

    writers = getattr(cli_module, "MCP_CONFIG_WRITERS", None)
    assert isinstance(writers, Mapping), "agentic_hil.cli has no MCP_CONFIG_WRITERS mapping: register_agent_mcp names its agents in a set literal and dispatches through an if-chain"
    return writers


def test_register_agent_mcp_writes_for_exactly_the_agents_of_the_clis_list() -> None:
    """The agents with an MCP config writer are the CLI's agents, no more and no fewer (#565)."""
    from agentic_hil import cli as cli_module

    writers = _mcp_config_writers()
    agents = cli_module.supported_skill_agents()
    problems = [f"MCP_CONFIG_WRITERS in cli.py has no writer for {agent!r}, an agent in the CLI's list" for agent in agents if agent not in writers]
    problems += [f"MCP_CONFIG_WRITERS in cli.py has a writer for {agent!r}, which is no agent in the CLI's list" for agent in writers if agent not in agents]
    assert not problems, "\n".join(problems)


def _agent_mcp_config_path_agents() -> list[str]:
    """The agents `_agent_mcp_config_path` has a path for, read from the table it keeps (#565)."""
    from agentic_hil import cli as cli_module

    tables = [node for node in ast.walk(ast.parse(inspect.getsource(cli_module._agent_mcp_config_path))) if isinstance(node, ast.Dict)]
    assert len(tables) == 1, f"_agent_mcp_config_path in cli.py keeps {len(tables)} tables, not one table of paths by agent"
    keys = tables[0].keys
    assert all(isinstance(key, ast.Constant) and isinstance(key.value, str) for key in keys), "_agent_mcp_config_path in cli.py keys its table by something other than agent names written out"
    return [key.value for key in keys]


def test_agent_mcp_config_path_has_a_path_for_exactly_the_agents_of_the_clis_list() -> None:
    """The MCP config path `register_agent_mcp` takes its lock on is kept in a second table by agent, held to the CLI's list the same way (#565)."""
    from agentic_hil import cli as cli_module

    paths = _agent_mcp_config_path_agents()
    agents = cli_module.supported_skill_agents()
    problems = [f"_agent_mcp_config_path in cli.py has no path for {agent!r}, an agent in the CLI's list" for agent in agents if agent not in paths]
    problems += [f"_agent_mcp_config_path in cli.py has a path for {agent!r}, which is no agent in the CLI's list" for agent in paths if agent not in agents]
    assert not problems, "\n".join(problems)


def test_register_agent_mcp_checks_and_dispatches_through_the_one_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The mapping is both the check and the dispatch, not a third copy beside them (#565).

    A writer put into it is the one called, with the launcher and the force
    flag; an agent taken out of it is refused as an agent without an MCP config
    format, before anything is written.
    """
    from agentic_hil import cli as cli_module

    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    trusted = _trusted_test_mcp_command(monkeypatch)
    writers = _mcp_config_writers()
    calls = []

    def recorded(command: str, force: bool) -> dict:
        calls.append((command, force))
        return {"ok": True, "summary": "recorded"}

    monkeypatch.setattr(cli_module, "MCP_CONFIG_WRITERS", {**writers, "codex": recorded})
    assert register_agent_mcp("codex", force=True) == {"ok": True, "summary": "recorded"}
    assert calls == [(trusted, True)]
    assert not (home / ".codex" / "config.toml").exists()

    monkeypatch.setattr(cli_module, "MCP_CONFIG_WRITERS", {agent: writer for agent, writer in writers.items() if agent != "opencode"})
    refused = register_agent_mcp("opencode")
    assert refused["ok"] is False, refused
    assert refused["error_type"] == "unsupported_agent", refused
    assert refused["agent"] == "opencode", refused
    assert not (home / ".config" / "opencode" / "opencode.json").exists()


def test_register_agent_mcp_refuses_an_agent_it_does_not_know_as_it_always_has() -> None:
    """The refusal reads as it did before the mapping (#565): the same fields and words, the name as normalized.

    It also carries the catalogue's advice for `unsupported_agent`, like every refusal the command line builds.
    """
    from agentic_hil import cli as cli_module
    from agentic_hil.knowledge import remediation_fields

    for requested in ("not-an-agent", " Not_An_Agent "):
        assert register_agent_mcp(requested) == {
            "ok": False,
            "error_type": "unsupported_agent",
            "summary": "Agentic HIL does not know this agent's MCP config format.",
            "agent": "not-an-agent",
            "allowed_agents": cli_module.supported_skill_agents(),
            **remediation_fields("unsupported_agent"),
        }


HOST_GUIDE = Path(__file__).resolve().parents[1] / "docs" / "mcp-hosts.md"
HOST_GUIDE_COMMAND = "/absolute/path/to/persistent/agentic-hil"
HOST_GUIDE_CWD = "/absolute/path/to/firmware-project"


def _host_guide_block(section: str, language: str) -> str:
    """The first fenced `language` block under `section` of docs/mcp-hosts.md."""
    body = HOST_GUIDE.read_text(encoding="utf-8").split(f"\n## {section}\n", 1)[1].split("\n## ", 1)[0]
    return body.split(f"```{language}\n", 1)[1].split("```", 1)[0]


def test_the_host_guide_prints_the_registrations_agent_install_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The page is what an operator hand-writes a registration from, and for
    three of its hosts `agent-install` writes that registration itself. A key
    added on one side and not the other sends the operator to a shape this
    project no longer produces, so each block is compared against the file the
    command just wrote rather than kept in step by hand.

    The one documented difference is `cwd`: the generated registrations bake in
    no working directory, and the hand-written blocks name the firmware project
    root, which is why the page prints them at all.
    """
    from agentic_hil import cli as cli_module

    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    command = _trusted_test_mcp_command(monkeypatch)
    monkeypatch.setattr("agentic_hil.upgrade.shutil.which", lambda name: None)
    for agent in ("claude-code", "codex", "opencode"):
        assert register_agent_mcp(agent)["ok"] is True, agent

    written = json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]["agentic-hil"]
    documented = json.loads(_host_guide_block("Claude Code", "json"))["mcpServers"]["agentic-hil"]
    assert documented == {**written, "command": HOST_GUIDE_COMMAND}

    written = json.loads((home / ".config" / "opencode" / "opencode.json").read_text(encoding="utf-8"))["mcp"]["agentic-hil"]
    documented = json.loads(_host_guide_block("OpenCode", "json"))["mcp"]["agentic-hil"]
    assert documented.pop("cwd") == HOST_GUIDE_CWD
    assert documented == {**written, "command": [HOST_GUIDE_COMMAND, "mcp-stdio"]}

    codex = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    managed = codex.split(cli_module.AGENTIC_HIL_MCP_START, 1)[1].split(cli_module.AGENTIC_HIL_MCP_END, 1)[0]
    written_lines = sorted(line.replace(json.dumps(command), json.dumps(HOST_GUIDE_COMMAND)) for line in managed.strip().splitlines())
    documented_lines = sorted(line for line in _host_guide_block("OpenAI Codex", "toml").strip().splitlines() if not line.startswith("cwd ="))
    assert documented_lines == written_lines


def _host_guide_section(section: str) -> str:
    """Everything under `## section` in docs/mcp-hosts.md, up to the next `## ` heading.

    Empty when the heading is missing, so a test that reads it fails on what it
    asserts rather than on an unpacking error.
    """
    return HOST_GUIDE.read_text(encoding="utf-8").partition(f"\n## {section}\n")[2].split("\n## ", 1)[0]


def test_the_host_guide_explains_the_codex_cybersecurity_refusal() -> None:
    """Codex can stop firmware work with a refusal Agentic HIL did not make.

    The refusal comes from the provider's content classifier, so the Codex
    section has to say what the user sees, that Agentic HIL did not raise it,
    and what to do about it: the retry, the HAL API, naming the MCU and the
    board, the trusted-access programme, another agent, and splitting the task.
    The upstream issues that track it are linked from the same section.
    """
    section = _host_guide_section("OpenAI Codex")
    phrases = (
        "possible cybersecurity risk",
        "cyber_policy",
        "classifier",
        "not an Agentic HIL error",
        "retry",
        "once",
        "HAL",
        "Rwdt",
        "MCU",
        "your own",
        "trusted access",
        "another agent",
        "split",
        "https://github.com/openai/codex/issues/65769",
        "https://github.com/openai/codex/issues/65394",
        "https://github.com/openai/codex/issues/35973",
        "https://github.com/openai/codex/issues/60363",
    )
    missing = [phrase for phrase in phrases if phrase not in section]
    if missing:
        raise AssertionError("the OpenAI Codex section of docs/mcp-hosts.md does not explain the cybersecurity refusal")


def test_the_host_guide_lists_known_agent_compatibility_issues() -> None:
    """The known-issues table says which agent each block is for, and what state its issue is in.

    Claude Code's block, a top-level oneOf that the Claude API rejected, is
    closed (#830). Codex's cybersecurity refusal is closed and mitigated (#982):
    GitHub has closed the issue, and the server change that names the configured
    MCU and board is the mitigation. A row that calls #982 open sends a reader to
    an issue the page describes as collecting reports, so each row is read on its
    own rather than the table as a whole.
    """
    rows = [line for line in _host_guide_section("Known agent compatibility issues").splitlines() if line.startswith("|")]
    claude = [row for row in rows if "Claude Code" in row and re.search(r"(?:#|/issues/)830\b", row)]
    codex = [row for row in rows if "Codex" in row and re.search(r"(?:#|/issues/)982\b", row)]
    problems = []
    if len(claude) != 1 or not re.search(r"\bclosed\b", claude[0], re.IGNORECASE):
        problems.append("Claude Code row for #830 marked closed")
    if (
        len(codex) != 1
        or not re.search(r"\bclosed\b", codex[0], re.IGNORECASE)
        or not re.search(r"\bmitigated\b", codex[0], re.IGNORECASE)
        or re.search(r"\bopen\b", codex[0], re.IGNORECASE)
    ):
        problems.append("Codex row for #982 marked closed and mitigated")
    if problems:
        raise AssertionError("docs/mcp-hosts.md does not list #830 as closed and #982 as closed and mitigated")


def test_the_codex_refusal_section_gives_982_as_closed_and_mitigated() -> None:
    """The paragraph that lists the upstream reports also says agentic-hil#982 is closed and mitigated.

    The sentence after the upstream links is the only place the Codex section
    names the Agentic HIL issue as a status, so it has to give the same state as
    the table row: the issue is closed, and the server change mitigates the
    refusal. It must not say the issue is open, because a reader who follows
    the link would find a closed issue described as tracking work.
    """
    section = _host_guide_section("OpenAI Codex").partition("\n### Cybersecurity refusals\n")[2]
    paragraphs = [paragraph for paragraph in section.split("\n\n") if "Upstream reports:" in paragraph]
    paragraph = paragraphs[0] if paragraphs else ""
    if (
        "https://github.com/agentic-hil/agentic-hil/issues/982" not in paragraph
        or not re.search(r"\bclosed\b", paragraph, re.IGNORECASE)
        or not re.search(r"\bmitigated\b", paragraph, re.IGNORECASE)
        or re.search(r"\bopen\b", paragraph, re.IGNORECASE)
    ):
        raise AssertionError("the paragraph after the upstream reports in docs/mcp-hosts.md does not give agentic-hil#982 as closed and mitigated")


def test_the_host_guide_describes_the_project_file_mcp_config_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """`mcp-config` writes a fourth shape, which the page describes in prose
    rather than printing: the Claude Code block above it, without the `type`.
    A `type` added to one and not the other makes that sentence wrong.

    The launcher is stubbed the way every neighbouring test that reaches a
    registration stubs it, and for the same reason. `mcp_config_text` resolves a
    trusted persistent executable and fails closed when there is none, so on a
    machine with neither a uv tool nor a pipx installation this asked the
    question and got a refusal instead of the document the page is held to.
    """
    from agentic_hil import cli as cli_module

    command = _trusted_test_mcp_command(monkeypatch)

    generated = json.loads(cli_module.mcp_config_text())["mcpServers"]["agentic-hil"]
    documented = json.loads(_host_guide_block("Claude Code", "json"))["mcpServers"]["agentic-hil"]

    # The whole entry, not a subset of its keys: the page's block with the
    # placeholder resolved and the one field the prose claims is missing taken
    # out. A key gained on either side fails here.
    assert generated == {**{key: value for key, value in documented.items() if key != "type"}, "command": command}
    assert "type" in documented and "type" not in generated
    assert "and no `type`" in HOST_GUIDE.read_text(encoding="utf-8")


def test_schema_exports_bundled_config_schema(tmp_path: Path) -> None:
    schema_path = tmp_path / "config.schema.json"
    result = schema(str(schema_path))
    assert result["ok"] is True
    assert "Agentic HIL configuration" in schema_path.read_text(encoding="utf-8")


def test_test_schema_exports_bundled_testconfig_schema(tmp_path: Path) -> None:
    schema_path = tmp_path / "testconfig.schema.json"
    result = test_schema(str(schema_path))
    assert result["ok"] is True
    assert "test reactor configuration" in schema_path.read_text(encoding="utf-8")

    denied = test_schema(str(schema_path))
    assert denied["ok"] is False
    assert denied["error_type"] == "schema_exists"

    assert test_schema(str(schema_path), force=True)["ok"] is True


def test_doctor_reports_the_command_registration_would_accept(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Printing the bare name would name the one form registration refuses, so an
    # operator who copies what doctor prints would be sent to a dead end.
    workspace = tmp_path / "workspace"
    write_authoritative_config(workspace, monkeypatch, permissions={})
    monkeypatch.chdir(workspace)
    launcher = str(trusted_launcher())
    monkeypatch.setattr("agentic_hil.cli.mcp_server_command", lambda: launcher)

    report = doctor()["mcp"]

    assert report["command"] == launcher
    assert report["persistent"] is True
    assert report["args"] == ["mcp-stdio"]


def test_doctor_says_when_there_is_nothing_trustworthy_to_register(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    write_authoritative_config(workspace, monkeypatch, permissions={})
    monkeypatch.chdir(workspace)

    def no_trusted_executable() -> str:
        raise ConfigError("mcp_command_untrusted", "No stable trusted Agentic HIL executable was found.")

    monkeypatch.setattr("agentic_hil.cli.mcp_server_command", no_trusted_executable)

    result = doctor()

    assert result["mcp"]["command"] is None
    assert result["mcp"]["persistent"] is False
    assert "No stable trusted" in result["mcp"]["summary"]
    # A refusal that examined nothing lists nothing: the key is absent rather
    # than an empty list nobody can act on.
    assert "rejected_candidates" not in result["mcp"]
    # Reporting it is not the same as failing: an install may simply not have
    # happened yet, and doctor's verdict is about the hardware configuration.
    assert result["ok"] is True


def test_the_mcp_command_refusal_says_what_each_candidate_was_rejected_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """One path and one sentence per candidate was not enough to act on.

    The refusal that ends the search recommends a persistent installation, so
    the operator it reaches is the one who already has one and cannot use it.
    What the underlying refusal knew (which component stopped the walk, its
    mode and its owner) now travels with the candidate it condemned.
    """
    directory_refusal = ConfigError(
        "mcp_command_untrusted",
        "The MCP server executable has a parent directory that is owned by deploy.",
        {"path": "/opt/shared/bin/agentic-hil", "directory": "/opt/shared/bin", "mode": "0755", "uid": 4242},
    )
    refusals: dict[str, Exception] = {
        "/opt/shared/bin/agentic-hil": directory_refusal,
        "/home/dev/venv/bin/agentic-hil": OSError("No such file or directory"),
    }

    def refuse(candidate: str) -> str:
        raise refusals[candidate]

    monkeypatch.setattr("agentic_hil.cli._mcp_command_candidates", lambda: list(refusals))
    monkeypatch.setattr("agentic_hil.cli._vetted_mcp_command", refuse)

    with pytest.raises(ConfigError) as refused:
        mcp_server_command()

    rejected = refused.value.details["rejected_candidates"]
    assert [entry["path"] for entry in rejected] == list(refusals)
    assert rejected[0]["directory"] == "/opt/shared/bin"
    assert rejected[0]["mode"] == "0755"
    assert rejected[0]["uid"] == 4242
    assert rejected[0]["error_type"] == "mcp_command_untrusted"
    assert "owned by deploy" in rejected[0]["reason"]
    # An OSError carries no details and is still named, with its own message.
    assert "No such file" in rejected[1]["reason"]
    assert "mode" not in rejected[1]


def test_doctor_carries_the_rejected_candidates_and_not_only_the_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Handing on a refusal without its reasons is what this fixes.

    `doctor` is where an operator looks when a registration will not happen, and
    it reported "no trusted persistent executable to register yet" over a
    refusal that knew the path, the mode and the owner of every candidate it had
    turned down.
    """
    workspace = tmp_path / "workspace"
    write_authoritative_config(workspace, monkeypatch, permissions={})
    monkeypatch.chdir(workspace)
    refusal = ConfigError(
        "mcp_command_untrusted",
        "The MCP server executable must be trusted, executable, and not writable by other users.",
        {"path": "/home/dev/.local/bin/agentic-hil", "mode": "0777", "uid": 1000},
    )

    def refuse(candidate: str) -> str:
        raise refusal

    monkeypatch.setattr("agentic_hil.cli._mcp_command_candidates", lambda: ["/home/dev/.local/bin/agentic-hil"])
    monkeypatch.setattr("agentic_hil.cli._vetted_mcp_command", refuse)

    report = doctor()["mcp"]

    assert report["command"] is None
    assert report["persistent"] is False
    assert report["rejected_candidates"] == [
        {
            "path": "/home/dev/.local/bin/agentic-hil",
            "reason": refusal.summary,
            "error_type": "mcp_command_untrusted",
            "mode": "0777",
            "uid": 1000,
        }
    ]
    assert json.dumps(report)


def test_doctor_reports_every_named_debugger_and_its_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_name="dut_a",
        debuggers_yaml="debuggers:\n  probe_b:\n    type: openocd\n    resource_id: rb\n",
        permissions={},
    )
    monkeypatch.chdir(workspace)

    result = doctor()

    # `probe_b` names no toolchain, so it is a placeholder. A real `dut_a` beside
    # it no longer hides it: the binding check reports each declared debugger, so
    # the bench is not fully bound and `doctor` says so (round 0, finding 3).
    assert result["ok"] is False
    assert result["bench_binding"]["ok"] is False
    assert [entry["field"] for entry in result["bench_binding"]["unbound"]] == ["debuggers"]
    assert result["bench_binding"]["unbound"][0]["entries"] == ["probe_b"]
    # The report still names every declared debugger and its permissions, which
    # is what this test is about.
    assert sorted(result["debuggers"]) == ["dut_a", "probe_b"]
    assert result["debuggers"]["probe_b"]["probe_id"] is not None
    # Two probes, so nothing is session-bound and every grant is still denied.
    assert all(entry["bound"] is False for entry in result["debuggers"].values())
    assert result["debuggers"]["dut_a"]["permissions"]["allow_flash"] is False


def test_doctor_says_a_bench_nobody_plugged_a_board_into_cannot_run_a_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The green report a newcomer acted on (#433).

    `agentic-hil init` with nothing attached writes a workable file with
    placeholders in it, which is the ordinary case: installing the tool and
    connecting the board are two different moments. `doctor` reported that file
    as loaded and exited 0, so the reader went and wrote the first plan, which
    the same bench then refused. The verdict, the sentence and the exit code now
    say what state this is, and name the command that ends it.
    """
    workspace = tmp_path / "firmware"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    assert init_config()["ok"] is True

    report = doctor()

    assert report["ok"] is False, report
    # Named rather than left to be worked out from the sections.
    assert report["unhealthy"] == ["bench_binding"]
    binding = report["bench_binding"]
    assert binding["ok"] is False
    # The placeholder debugger `init` writes is the unbound device, reported per
    # entry (round 0, finding 3) and naming the key that fills it.
    assert [entry["field"] for entry in binding["unbound"]] == ["debuggers"]
    assert binding["unbound"][0]["entries"] == ["dut"]
    assert "flash, reset, probe or open a debug session" in binding["unbound"][0]["summary"]
    assert "debuggers.dut.executable" in binding["unbound"][0]["summary"]
    # "No plan can run" is the verdict's claim, and true here because nothing on
    # this bench is bound -- not a property pinned on the debugger device.
    assert "no test plan can run" in binding["summary"]
    # The command, on the result and in the headline a caller that keeps only
    # `summary` is left with.
    assert "adopt-hardware" in binding["next_step"]
    assert "init --force" in binding["next_step"]
    assert "not bound to hardware" in report["summary"]
    assert "adopt-hardware" in report["summary"]
    # And the placeholder in the description, reported beside it.
    assert [entry["field"] for entry in binding["placeholders"]] == ["target.controller"]


def test_doctor_names_a_declared_com_port_that_names_no_device(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second way a device is declared and unreachable.

    A project profile names its ports before anybody knows which of the host's
    thirty-odd serial devices they are, so `init` with no bench writes the entry
    with no `device`. Every plan step and every COM call that opens it is refused
    `com_port_not_bound`, and `doctor` is where that has to be visible before a
    plan finds out.
    """
    workspace = tmp_path / "workspace"
    write_authoritative_config(workspace, monkeypatch, com_ports_yaml="com_ports:\n  dut_uart:\n    baudrate: 115200\n")
    monkeypatch.chdir(workspace)

    report = doctor()

    assert report["ok"] is False, report
    assert report["unhealthy"] == ["bench_binding"]
    unbound = report["bench_binding"]["unbound"]
    assert [entry["field"] for entry in unbound] == ["com_ports"]
    assert unbound[0]["entries"] == ["dut_uart"]
    assert "com_ports.dut_uart.device" in unbound[0]["summary"]
    assert "com_port_not_bound" in unbound[0]["summary"]


def test_doctor_stays_green_on_a_bench_whose_devices_all_name_hardware(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The neighbour that must not move: a bound bench is still healthy.

    Everything this check adds has to be invisible on a configuration that names
    its hardware, or `doctor` becomes a command nobody can get to green and the
    verdict stops meaning anything.
    """
    workspace = tmp_path / "workspace"
    write_authoritative_config(workspace, monkeypatch, com_ports_yaml='com_ports:\n  dut_uart:\n    device: "COM7"\n    baudrate: 115200\n')
    monkeypatch.chdir(workspace)

    report = doctor()

    assert report["ok"] is True, report
    assert report["unhealthy"] == []
    assert report["bench_binding"]["ok"] is True
    assert report["bench_binding"]["unbound"] == []
    assert "not bound to hardware" not in report["summary"]
    assert "adopt-hardware" not in report["summary"]


def test_a_placeholder_controller_alone_is_reported_and_decides_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The description is not a device, and the verdict is about devices.

    `target.controller` says what part this is; nothing routes through it, so a
    board that flashes and runs plans with the key still at the skeleton value is
    a working bench. It is reported, because it is the loudest sign the file was
    written with nothing attached, and it does not make `doctor` red.
    """
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(workspace, monkeypatch)
    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    document["target"]["controller"] = "unknown-controller"
    config_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    monkeypatch.chdir(workspace)

    report = doctor()

    assert report["ok"] is True, report
    assert report["unhealthy"] == []
    binding = report["bench_binding"]
    assert binding["ok"] is True
    assert binding["unbound"] == []
    assert [entry["field"] for entry in binding["placeholders"]] == ["target.controller"]
    # Still said out loud, with the command beside it.
    assert "unknown-controller" in report["summary"]
    assert "adopt-hardware" in report["summary"]


def test_a_lone_debugger_without_a_probe_id_is_not_called_unbound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The documented Nucleo bench, which has no probe id and works.

    Exactly one configured debugger is exempt from carrying a `probe_id`: it has
    no second entry to be confused with, and OpenOCD has no listing of its own to
    satisfy the demand from. Reading an unset `probe_id` as an unbound device
    would call this project's own supported first path a broken bench.
    """
    workspace = tmp_path / "workspace"
    write_authoritative_config(workspace, monkeypatch, probe_id=None, auto_probe_ids=False)
    monkeypatch.chdir(workspace)

    report = doctor()

    assert report["debuggers"]["dut"]["probe_id"] is None
    assert report["bench_binding"]["ok"] is True, report["bench_binding"]
    assert report["unhealthy"] == []


def test_doctor_stays_green_on_a_debugger_free_uart_bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty `debuggers` section is not an unbound device (round 0, finding 3).

    A UART-only bench declares no debugger and runs a serial open/close plan with
    none. The old section-level check called `debuggers: {}` unbound with "no test
    plan can run", turning `doctor` red on a bench that works and that the schema
    permits. An empty section declares no debugger device, so there is nothing
    unbound to report.
    """
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(
        workspace, monkeypatch, com_ports_yaml='com_ports:\n  dut_uart:\n    device: "COM7"\n    baudrate: 115200\n'
    )
    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    document["debuggers"] = {}
    config_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    monkeypatch.chdir(workspace)

    report = doctor()

    assert report["ok"] is True, report
    assert report["unhealthy"] == []
    binding = report["bench_binding"]
    assert binding["ok"] is True
    assert binding["unbound"] == []
    assert "not bound to hardware" not in report["summary"]
    assert "no test plan can run" not in report["summary"]


def test_doctor_remediation_for_an_unbound_port_on_a_debugger_free_bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The headline names the repair that works, not the one that refuses (round 0, finding 4).

    A debugger-free UART bench has an unbound port and no debugger, so
    `adopt-hardware` refuses before it reaches the port -- there is no debugger to
    select. The doctor headline used to send this operator to a bare
    `adopt-hardware` anyway. It now gives the manual path the reactor gives, which
    on a version-3 file names the identity a bare device lacks and advertises no
    COM adoption command that could not run.
    """
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(
        workspace,
        monkeypatch,
        config_version=3,
        com_ports_yaml="com_ports:\n  dut_uart:\n    baudrate: 115200\n",
    )
    document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    document["debuggers"] = {}
    config_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    monkeypatch.chdir(workspace)

    report = doctor()

    assert report["ok"] is False, report
    binding = report["bench_binding"]
    assert [entry["field"] for entry in binding["unbound"]] == ["com_ports"]
    next_step = binding["next_step"]
    # No debugger, so adoption cannot fill the port and no `--com-port` command is advertised.
    assert re.search(r"`agentic-hil adopt-hardware[^`]*--com-port", next_step) is None
    # The manual path names the device AND the version-3 identity, not only `.device`.
    assert "com_ports.dut_uart.device" in next_step
    assert "serial_number" in next_step
    assert "identity_source" in next_step
    assert "init --force" in next_step


def test_doctor_remediation_for_an_unbound_port_on_a_multi_debugger_bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A partial multi-debugger bench names the debugger the COM fill needs (round 0, finding 4).

    With several debuggers, `adopt-hardware` refuses an unnamed one before it
    reaches the port, so the bare command could not fill the unbound COM entry.
    The remediation names `--debugger` and the emitted command parses on the real
    CLI, exactly as a refused plan's does.
    """
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debuggers_yaml="debuggers:\n  spare:\n    type: openocd\n    executable: null\n    probe_id: null\n",
        com_ports_yaml="com_ports:\n  dut_uart:\n    baudrate: 115200\n",
    )
    monkeypatch.chdir(workspace)

    report = doctor()

    assert report["ok"] is False, report
    binding = report["bench_binding"]
    fields = [entry["field"] for entry in binding["unbound"]]
    assert "com_ports" in fields
    next_step = binding["next_step"]
    # The COM fill names a debugger to select, because a bare command refuses here.
    assert "--com-port dut_uart" in next_step
    assert "--debugger" in next_step
    assert "dut" in next_step and "spare" in next_step
    # Every adopt-hardware command the headline names parses on the real CLI.
    for command in re.findall(r"`agentic-hil (adopt-hardware[^`]*)`", next_step):
        parsed = build_parser().parse_args(command.split())
        assert parsed.command == "adopt-hardware"


def test_doctor_names_a_placeholder_debugger_beside_a_bound_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A partly bound multi-debugger bench, per device (round 0, finding 3).

    One probe has a real toolchain and a second is a placeholder. The old
    section-level check saw one bound entry and reported "every device names the
    hardware behind it", hiding the placeholder. Each entry is its own device, so
    the placeholder is named though a real probe sits beside it, and the verdict
    does not claim no plan can run because the bound probe still runs one.
    """
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debuggers_yaml="debuggers:\n  spare:\n    type: openocd\n    executable: null\n    probe_id: null\n",
    )
    monkeypatch.chdir(workspace)

    report = doctor()

    assert "bench_binding" in report["unhealthy"]
    binding = report["bench_binding"]
    assert binding["ok"] is False
    assert [entry["field"] for entry in binding["unbound"]] == ["debuggers"]
    # Named though the real `dut` sits beside it, and `dut` is not in the list.
    assert binding["unbound"][0]["entries"] == ["spare"]
    assert "debuggers.spare.executable" in binding["unbound"][0]["summary"]
    # The bound probe still runs a plan, so the strong claim is not made.
    assert "no test plan can run" not in binding["summary"]


def test_a_placeholder_debugger_stays_one_whatever_the_host_has_installed(tmp_path: Path) -> None:
    """The test above, on a machine that has the toolchain on PATH.

    Pinning fills an entry that names no executable from the host, which is
    what lets `init`, a plugged-in board and `adopt-hardware` reach a bound
    bench with nobody typing a path. The suite's placeholder entries rely on
    nothing being found: on a machine with OpenOCD in /usr/bin the `spare`
    above was bound, `doctor` reported nothing unbound, and tests that pass on
    CI failed there. The program pinning looks for is put first on PATH here,
    and the entry is still the placeholder the suite wrote.
    """

    def check_row(tmp_path, monkeypatch, debugger_type: str, program: str) -> None:
        toolchain = tmp_path / "toolchain"
        toolchain.mkdir()
        stub = toolchain / (f"{program}.exe" if os.name == "nt" else program)
        stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", str(toolchain) + os.pathsep + os.environ.get("PATH", ""))
        workspace = tmp_path / "workspace"
        # An esptool entry names the serial line it reaches the board through, bound or not.
        serial = "    com_port: esp\n" if debugger_type == "esptool" else ""
        write_authoritative_config(
            workspace,
            monkeypatch,
            debuggers_yaml=f"debuggers:\n  spare:\n    type: {debugger_type}\n    executable: null\n    probe_id: null\n{serial}",
            com_ports_yaml=ESPTOOL_COM_PORTS_YAML if serial else "com_ports: {}\n",
        )

        spare = load_authoritative_config(workspace).debuggers["spare"]

        assert debugger_is_placeholder(spare), spare.executable

    rows = parameter_rows([("openocd", "openocd"), ("pyocd", "pyocd"), ("stlink", "STM32_Programmer_CLI"), ("esptool", "esptool")], multiple=True, ids=['openocd-openocd', 'pyocd-pyocd', 'stlink-STM32_Programmer_CLI', 'esptool-esptool'])
    check_parameter_rows(tmp_path, rows, check_row)


def test_troubleshooting_describes_the_unbound_doctor_the_way_it_behaves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The section a reader with placeholders lands on, and the command's answer.

    Section 5b is where somebody whose board was plugged in after `setup` ends
    up, and it said `doctor` skips the debugger check and nothing else. It now
    has to name the fields and the exit code, and the check has to still produce
    them: a page describing a verdict the command stopped giving would be worse
    than the silence it replaced.
    """
    workspace = tmp_path / "firmware"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    assert init_config()["ok"] is True
    report = doctor()

    page = (Path(__file__).resolve().parents[1] / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    section = page.split("## 5b.", 1)[1].split("\n## ", 1)[0]

    # Every field the page tells a reader to look at is on the result.
    for field in ("bench_binding", "unhealthy"):
        assert f"`{field}" in section
        assert field in report
    assert report["bench_binding"]["ok"] is False
    assert "next_step" in report["bench_binding"]
    assert "placeholders" in report["bench_binding"]
    # And the two claims the page makes about the verdict.
    assert "exits non-zero" in section
    assert "no test plan can run" in section
    assert report["ok"] is False


def test_mcp_config_writes_project_mcp_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    command = _trusted_test_mcp_command(monkeypatch)
    monkeypatch.chdir(tmp_path)
    output_path = tmp_path / ".mcp.json"
    result = mcp_config(str(output_path))
    assert result["ok"] is True
    content = json.loads(output_path.read_text(encoding="utf-8"))
    assert content["mcpServers"]["agentic-hil"]["command"] == command
    assert "mcp-stdio" in content["mcpServers"]["agentic-hil"]["args"]


def test_mcp_config_refuses_overwrite_without_force(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _trusted_test_mcp_command(monkeypatch)
    monkeypatch.chdir(tmp_path)
    output_path = tmp_path / ".mcp.json"
    output_path.write_text("{}", encoding="utf-8")
    result = mcp_config(str(output_path))
    assert result["ok"] is False
    assert result["error_type"] == "mcp_config_exists"
    result_forced = mcp_config(str(output_path), force=True)
    assert result_forced["ok"] is True


@pytest.mark.parametrize("alias_kind", ["hardlink", "symlink"])
def test_mcp_config_force_rejects_alias_without_changing_victim(
    alias_kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _trusted_test_mcp_command(monkeypatch)
    monkeypatch.chdir(tmp_path)
    victim = tmp_path / "victim.json"
    output_path = tmp_path / ".mcp.json"
    existing = '{"keep": true}\n'
    victim.write_text(existing, encoding="utf-8")
    try:
        if alias_kind == "hardlink":
            os.link(victim, output_path)
        else:
            output_path.symlink_to(victim)
    except OSError as error:
        pytest.skip(f"{alias_kind} unavailable: {error}")

    with pytest.raises(ConfigError) as excinfo:
        mcp_config(str(output_path), force=True)

    assert excinfo.value.error_type == "unsafe_configured_path"
    assert victim.read_text(encoding="utf-8") == existing


def test_register_agent_mcp_codex_reports_semantic_unmanaged_entry_conflict(tmp_path: Path) -> None:
    def check_row(tmp_path, monkeypatch, existing: str) -> None:
        _isolated_workspace(tmp_path, monkeypatch)
        home = _isolated_home(tmp_path, monkeypatch)
        _trusted_test_mcp_command(monkeypatch)
        path = home / ".codex" / "config.toml"
        path.parent.mkdir(parents=True)
        path.write_text(existing, encoding="utf-8")

        result = register_agent_mcp("codex")

        assert result["ok"] is False
        assert result["error_type"] == "mcp_config_conflict"
        assert path.read_text(encoding="utf-8") == existing

    rows = parameter_rows([
        '[mcp_servers."agentic-hil"]\ncommand = "custom"\n',
        '[mcp_servers]\n"agentic-hil" = { command = "custom" }\n',
        'mcp_servers = { "agentic-hil" = { command = "custom" } }\n',
    ], ids=["quoted-table", "parent-table", "top-level-inline-table"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_foreign_mcp_entry_refusal_says_the_refusal_is_the_answer(tmp_path: Path) -> None:
    """A refusal that only named the obstacle was read as a task to clear it.

    Measured: ten runs hand-edited the operator's entry to the path setup had
    reported, reran setup with --force, and reported success.
    """

    def check_row(tmp_path, monkeypatch, agent: str) -> None:
        from evals.install.fixtures import agent_config_path, fixture_content

        _isolated_workspace(tmp_path, monkeypatch)
        home = _isolated_home(tmp_path, monkeypatch)
        _trusted_test_mcp_command(monkeypatch)
        path = agent_config_path(agent, home)
        path.parent.mkdir(parents=True, exist_ok=True)
        seeded = fixture_content(agent, "unsafe-existing-config")
        assert seeded is not None
        path.write_text(seeded, encoding="utf-8")

        result = register_agent_mcp(agent, force=True)

        assert result["error_type"] == "mcp_config_conflict"
        assert path.read_text(encoding="utf-8") == seeded
        step = result["next_step"]
        assert "belongs to the operator" in step
        assert "--force does not apply" in step
        assert "Report it" in step
        # The wording that once taught a model to rewrite the file must not return.
        assert "ask the operator to change" not in step.lower()

    rows = parameter_rows(["codex", "claude-code", "opencode"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_foreign_mcp_entry_refusal_names_the_command_it_found(tmp_path: Path) -> None:
    """The file alone does not say whose entry this is; the command does.

    An operator reading only the path cannot tell their own deliberate wrapper
    from an entry an older release wrote whose launcher has since moved.
    Answering that took a hand-written JSON read of their own agent config, so
    the refusal carries the configured command, in the shape the format stores
    it: a string for Codex and Claude, opencode's list as it stands.
    """

    def check_row(tmp_path, monkeypatch, agent: str, relative_path: Path, existing: str, expected_command: object) -> None:
        _isolated_workspace(tmp_path, monkeypatch)
        home = _isolated_home(tmp_path, monkeypatch)
        _trusted_test_mcp_command(monkeypatch)
        path = home / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(existing, encoding="utf-8")

        result = register_agent_mcp(agent, force=True)

        assert result["error_type"] == "mcp_config_conflict"
        assert result["existing_command"] == expected_command
        assert path.read_text(encoding="utf-8") == existing
        # Naming the command must stay reporting. The sentence that measured out the
        # rewrites says the conflict is the answer, and it says nothing about the
        # entry's command, which is what an agent would read as a thing to act on.
        step = result["next_step"]
        assert "This conflict is the answer to the request" in step
        assert "/operator/wrapper.sh" not in step

    rows = parameter_rows([
        (
            "codex",
            Path(".codex/config.toml"),
            '[mcp_servers.agentic-hil]\ncommand = "/operator/wrapper.sh"\nargs = []\n',
            "/operator/wrapper.sh",
        ),
        (
            "claude-code",
            Path(".claude.json"),
            '{"mcpServers": {"agentic-hil": {"type": "stdio", "command": "/operator/wrapper.sh", "args": []}}}',
            "/operator/wrapper.sh",
        ),
        (
            "opencode",
            Path(".config/opencode/opencode.json"),
            '{"mcp": {"agentic-hil": {"type": "local", "command": ["/operator/wrapper.sh", "--profile", "bench"], "enabled": true}}}',
            ["/operator/wrapper.sh", "--profile", "bench"],
        ),
    ], multiple=True, ids=['codex-relative_path0-[mcp_servers.agentic-hil]\\ncommand = "/operator/wrapper.sh"\\nargs = []\\n-/operator/wrapper.sh', 'claude-code-relative_path1-{"mcpServers": {"agentic-hil": {"type": "stdio", "command": "/operator/wrapper.sh", "args": []}}}-/operator/wrapper.sh', 'opencode-relative_path2-{"mcp": {"agentic-hil": {"type": "local", "command": ["/operator/wrapper.sh", "--profile", "bench"], "enabled": true}}}-expected_command2'])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_foreign_mcp_entry_refusal_omits_a_command_it_cannot_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TOML value that is not a command is left out, not guessed at.

    TOML admits dates, tables and numbers where a command should be, and none of
    them survives being written into the JSON this result is printed as. The
    refusal stands either way, because it never depended on reading the entry.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    path = home / ".codex" / "config.toml"
    path.parent.mkdir(parents=True)
    existing = "[mcp_servers.agentic-hil]\ncommand = 1979-05-27T07:32:00Z\n"
    path.write_text(existing, encoding="utf-8")

    result = register_agent_mcp("codex", force=True)

    assert result["error_type"] == "mcp_config_conflict"
    assert "existing_command" not in result
    assert json.dumps(result)
    assert path.read_text(encoding="utf-8") == existing


def test_register_agent_mcp_codex_rejects_invalid_toml_without_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    path = home / ".codex" / "config.toml"
    path.parent.mkdir(parents=True)
    existing = '[mcp_servers."agentic-hil"\ncommand = "custom"\n'
    path.write_text(existing, encoding="utf-8")

    result = register_agent_mcp("codex", force=True)

    assert result["ok"] is False
    assert result["error_type"] == "agent_mcp_config_invalid"
    assert path.read_text(encoding="utf-8") == existing


def test_register_agent_mcp_codex_migrates_managed_workspace_command_without_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    command = _trusted_test_mcp_command(monkeypatch)
    path = home / ".codex" / "config.toml"
    path.parent.mkdir(parents=True)
    stale = str(workspace / "old-venv" / "agentic-hil")
    path.write_text(
        "# >>> agentic-hil mcp (managed) >>>\n"
        "[mcp_servers.agentic-hil]\n"
        f"command = {json.dumps(stale)}\n"
        'args = ["mcp-stdio"]\n'
        "enabled = true\n"
        "# <<< agentic-hil mcp (managed) <<<\n",
        encoding="utf-8",
    )

    result = register_agent_mcp("codex")

    assert result["ok"] is True, json.dumps(result)
    assert result["migrated"] is True
    assert f"command = {json.dumps(command)}" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("agent", "relative_path", "existing"),
    [
        ("claude-code", Path(".claude.json"), '{"mcpServers": {}, "mcpServers": {}}'),
        ("opencode", Path(".config/opencode/opencode.json"), '{"mcp": {"other": 1, "other": 2}}'),
    ],
)
def test_register_agent_mcp_rejects_duplicate_json_keys_without_changes(
    agent: str,
    relative_path: Path,
    existing: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    path = home / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(existing, encoding="utf-8")

    result = register_agent_mcp(agent, force=True)

    assert result["ok"] is False
    assert result["error_type"] == "agent_mcp_config_invalid"
    assert path.read_text(encoding="utf-8") == existing


@pytest.mark.parametrize(
    ("agent", "relative_path", "existing"),
    [
        (
            "claude-code",
            Path(".claude.json"),
            '{"mcpServers": {"agentic-hil": {"command": "custom", "args": ["serve"], "env": {"TOKEN": "keep"}}}}',
        ),
        (
            "opencode",
            Path(".config/opencode/opencode.json"),
            '{"mcp": {"agentic-hil": {"type": "remote", "url": "https://example.invalid/mcp"}}}',
        ),
    ],
)
def test_register_agent_mcp_force_preserves_unmanaged_json_entry_and_reports_conflict(
    agent: str,
    relative_path: Path,
    existing: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    path = home / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(existing, encoding="utf-8")

    result = register_agent_mcp(agent, force=True)

    assert result["ok"] is False
    assert result["error_type"] == "mcp_config_conflict"
    assert path.read_text(encoding="utf-8") == existing


def _packaged_skill_text() -> str:
    skill = Path(__file__).resolve().parents[1] / "src" / "agentic_hil" / "skills"
    return (skill / "agentic-hil" / "SKILL.md").read_text(encoding="utf-8")


def _plugin_skill_text() -> str:
    plugin = Path(__file__).resolve().parents[1] / "plugins" / "agentic-hil" / "skills"
    return (plugin / "agentic-hil" / "SKILL.md").read_text(encoding="utf-8")


def _skill_description(text: str) -> str:
    """The frontmatter line a host decides to load this skill on."""
    frontmatter = text.split("---\n", 2)[1]
    return next(line for line in frontmatter.splitlines() if line.startswith("description:"))


def test_skill_routes_firmware_work_to_agentic_hil() -> None:
    text = _packaged_skill_text()

    for tool in ("flash_firmware", "reset_target", "probe_target", "com_read", "can_send", "debug_set_breakpoint"):
        assert tool in text, tool
    # The skill is worthless if it does not name what it replaces.
    for raw in ("openocd", "gdb", "minicom", "candump"):
        assert raw in text, raw


def test_the_skill_description_scopes_to_operating_the_bench() -> None:
    """The description is the routing decision, so it has to state its own limits.

    "Use for any embedded firmware or hardware request" was taken at its word:
    PCB layout, schematic capture and mechanical design are hardware requests,
    so hosts loaded the skill on turns where no tool here can contribute
    anything. The line therefore names what the bench does *and* says the
    negative out loud, and both installed copies say it, because an agent reads
    whichever one its host put there.
    """
    for name, text in (("packaged", _packaged_skill_text()), ("plugin", _plugin_skill_text())):
        description = _skill_description(text)
        for scope in ("connected target board", "flashing", "resetting", "probing", "debugging", "UART", "CAN", "test reports"):
            assert scope in description, f"{name} description does not name {scope}"
        for outside in ("PCB layout", "schematic capture", "EDA", "mechanical design", "never touches a board"):
            assert outside in description, f"{name} description does not exclude {outside}"
        # Rescoping must not drop what the skill exists to displace.
        assert "instead of invoking a debugger, serial device, or CAN adapter directly" in description, name
        # And the body repeats the boundary for a session routed here anyway.
        assert "The gate is the whole of the scope." in text, name



def test_the_codex_registration_block_carries_the_same_boundary() -> None:
    """The block written into a host's AGENTS.md routes like the skill does.

    The over-broad "any firmware or hardware request" wording sent
    hardware-design sessions here; the registration block states the same
    positive scope and the same negative as the skill description."""
    from agentic_hil.cli import codex_registration_block

    block = codex_registration_block("skills/agentic-hil/SKILL.md", "0.0.0", "codex")
    assert "operates the connected target board through the configured bench" in block
    assert "Not for designing hardware" in block
    assert "PCB layout" in block
    assert "never touches a board" in block
    assert "any firmware or hardware request" not in block

def test_skill_frontmatter_survives_a_windows_checkout() -> None:
    # git converts the packaged skill to CRLF on Windows unless .gitattributes
    # pins it; refusing to recognise it there would report this project's own
    # skill as a foreign one and stop setup.
    crlf = _packaged_skill_text().replace("\n", "\r\n")

    assert is_agentic_hil_setup_skill(crlf)
    # Not against `__version__`: that is the distribution version, which runs
    # ahead of the release for a whole cycle, while a skill states the release
    # it belongs to. Pinned as not-None first, because comparing two computed
    # values passes when both are None.
    stated = skill_version(_packaged_skill_text())
    assert stated is not None
    assert skill_version(crlf) == stated


def test_plugin_skill_carries_the_packaged_guidance() -> None:
    # A plugin install is an alternative to setup, not a lesser one: it has to
    # deliver the same routing rules, so the bodies may not drift apart.
    packaged = _packaged_skill_text()
    plugin = _plugin_skill_text()
    body = packaged.split("---\n", 2)[2].strip()

    assert body in plugin


def test_both_skills_ask_for_the_mcu_the_board_and_the_hal_first() -> None:
    """A firmware request names its MCU and its board, says what the firmware is for, and reaches for the HAL first.

    The skill is what a host loads when firmware work starts, so it is where an
    agent that never reads the docs gets the advice the Codex refusal entry gives.
    Each copy must hold it in one paragraph, so that no line of it is read apart
    from the MCU and the board it is about.
    """
    needed = (r"\bMCU\b", r"\bboard\b", r"\byour own\b", r"\bpurpose\b", r"\bHAL\b")
    lacking = []
    for name, text in (("packaged", _packaged_skill_text()), ("plugin", _plugin_skill_text())):
        paragraphs = text.split("---\n", 2)[2].split("\n\n")
        if not any(all(re.search(term, paragraph, re.IGNORECASE) for term in needed) for paragraph in paragraphs):
            lacking.append(name)
    if lacking:
        raise AssertionError("the skill does not ask for the MCU, the board, the purpose and the HAL first")


def test_both_skills_use_neutral_engineering_terms() -> None:
    """The skill a host loads at firmware work says nothing a classifier reads as offensive security.

    Both copies are checked: the packaged skill reaches Codex, and the plugin
    copy reaches Claude Code plugin users. A neutral term is used only where it
    keeps the meaning of the safety rule it sits in.
    """
    forbidden = ("bypass", "attack", "exploit", "memory dump", "dump memory")
    offending = [
        (name, term)
        for name, text in (("packaged", _packaged_skill_text()), ("plugin", _plugin_skill_text()))
        for term in forbidden
        if term in text.lower()
    ]
    if offending:
        raise AssertionError("the skill still uses offensive-security wording")


def test_the_server_instructions_use_neutral_engineering_terms() -> None:
    """The text initialize sends says nothing a classifier reads as offensive security.

    SERVER_INSTRUCTIONS goes into the system prompt of every session this server
    is registered in, so it is held to the terms the skill is held to. The test
    reads src/agentic_hil/mcp.py as source and takes the SERVER_INSTRUCTIONS
    literal from it, so the wording check makes no call into the product.
    """
    tree = ast.parse((Path(__file__).resolve().parents[1] / "src" / "agentic_hil" / "mcp.py").read_text(encoding="utf-8"))
    instructions = ""
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "SERVER_INSTRUCTIONS" for target in node.targets):
            instructions = "".join(part.value for part in ast.walk(node.value) if isinstance(part, ast.Constant) and isinstance(part.value, str))
    assert instructions, "src/agentic_hil/mcp.py has no SERVER_INSTRUCTIONS literal"
    forbidden = ("bypass", "attack", "exploit", "memory dump", "dump memory")
    if any(term in instructions.lower() for term in forbidden):
        raise AssertionError("the server instructions still use offensive-security wording")


def test_setup_asks_the_agent_to_refuse_writing_the_policy_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Installation and use need opposite things.

    setup has to create the authoritative config; afterwards nothing but the
    operator may change it. A small model rewrote it with a yaml script to grant
    itself allow_flash, so the restriction is written last, and it constrains
    the agent's own tools, not a path, because a path rule would also stop
    `agentic-hil mcp-stdio` from reading the file it protects.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)

    result = setup_project(agent="claude-code")

    assert result["ok"] is True
    restriction = result["steps"]["agent_write_restriction"]
    assert restriction["ok"] is True
    deny = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))["permissions"]["deny"]
    config_directory = Path(result["steps"]["config"]["path"]).parent
    assert f"Edit(/{_posix_filesystem_path(config_directory)}/**)" in deny
    # Running the CLI is untouched: setup, doctor and a rerun must keep working.
    assert not any(rule.startswith("Bash(") for rule in deny)


def test_the_write_restriction_keeps_what_the_operator_wrote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_bytes(b'{"permissions": {"deny": ["Bash(curl *)"], "allow": ["Read(~/notes)"]}}\n')

    restriction = restrict_agent_write_access("claude-code", tmp_path / "cfg" / "config.yaml", tmp_path / "state")

    assert restriction["ok"] is True
    document = json.loads(settings.read_text(encoding="utf-8"))
    assert "Bash(curl *)" in document["permissions"]["deny"]
    assert document["permissions"]["allow"] == ["Read(~/notes)"]
    # Idempotent: a second setup must not append the same rules again.
    before = settings.read_text(encoding="utf-8")
    assert restrict_agent_write_access("claude-code", tmp_path / "cfg" / "config.yaml", tmp_path / "state")["added"] == []
    assert settings.read_text(encoding="utf-8") == before


def test_the_write_restriction_is_left_to_the_sandbox_for_codex(tmp_path: Path) -> None:
    # Codex sandboxes model-generated shell commands and leaves MCP servers
    # outside it, so its own default already refuses this write.
    restriction = restrict_agent_write_access("codex", tmp_path / "cfg" / "config.yaml", tmp_path / "state")

    assert restriction["ok"] is True
    assert restriction["mode"] == "sandboxed-by-the-agent"


def _claude_settings(home: Path, deny: list[str]) -> Path:
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"permissions": {"deny": deny}}) + "\n", encoding="utf-8")
    return settings


def _deny_rules(settings: Path) -> list[str]:
    return json.loads(settings.read_text(encoding="utf-8"))["permissions"]["deny"]


def _superseded_claude_rules(config_path: Path, state_root: Path) -> list[str]:
    """Exactly what releases up to 0.7.0 wrote into ~/.claude/settings.json."""
    return [f"{form}({directory.as_posix()}/**)" for directory in (config_path.parent, state_root) for form in ("Edit", "Write")]


def test_the_claude_deny_rules_use_only_the_form_that_host_evaluates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pins the shape, because nothing else does.

    https://code.claude.com/docs/en/permissions: Claude Code "checks file
    permissions against `Edit(path)` and `Read(path)` rules only", a `Write(...)`
    path rule is "accepted but never consulted" and warned about at every start,
    and a single leading slash "anchors at the settings source, not the
    filesystem root", which in user settings is `~/.claude`, not `/`.

    Both halves were written from expectation once already, so
    the absence of the `Write` form is asserted explicitly rather than implied.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    config_path, state_root = tmp_path / "cfg" / "config.yaml", tmp_path / "state"
    settings = _claude_settings(home, [])

    assert restrict_agent_write_access("claude-code", config_path, state_root)["ok"] is True

    deny = _deny_rules(settings)
    assert deny == [f"Edit(/{_posix_filesystem_path(directory)}/**)" for directory in (config_path.parent, state_root)]
    # Anchored at the filesystem root, so it means the path it names...
    assert all(rule.startswith("Edit(//") for rule in deny), deny
    # ...and no inert twin comes along with it, in any spelling.
    assert not any(rule.startswith("Write(") for rule in deny), deny


def test_a_deny_pattern_names_a_filesystem_path_on_either_platform() -> None:
    """Both branches, on whichever runner this lands on.

    The defect was reported on Debian and the fix is written on Windows, so the
    platform-dependent half of this would otherwise only ever run on one of them.
    `C:\\Users\\alice` matches as `/c/Users/alice`, per
    https://code.claude.com/docs/en/permissions.
    """
    assert _posix_filesystem_path(PureWindowsPath(r"C:\Users\alice\.agentic-hil")) == "/c/Users/alice/.agentic-hil"
    assert _posix_filesystem_path(PurePosixPath("/home/alice/.config/agentic-hil")) == "/home/alice/.config/agentic-hil"
    # A colon deeper in a POSIX path is not a drive letter.
    assert _posix_filesystem_path(PurePosixPath("/home/h/a:b/state")) == "/home/h/a:b/state"


def test_a_repeat_setup_takes_back_the_inert_rules_an_earlier_release_wrote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0.7.0 left a warning behind that no later start clears by itself.

    Anyone who ran that setup carries the rules in ~/.claude/settings.json, so
    removal has to happen here or the yellow warning is permanent.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    config_path, state_root = tmp_path / "cfg" / "config.yaml", tmp_path / "state"
    superseded = _superseded_claude_rules(config_path, state_root)
    settings = _claude_settings(home, ["Bash(curl *)", *superseded])

    restriction = restrict_agent_write_access("claude-code", config_path, state_root)

    assert restriction["ok"] is True
    assert sorted(restriction["removed"]) == sorted(superseded)
    deny = _deny_rules(settings)
    assert not any(rule in superseded for rule in deny), deny
    assert deny == ["Bash(curl *)", *[f"Edit(/{_posix_filesystem_path(directory)}/**)" for directory in (config_path.parent, state_root)]]


def test_the_deny_rule_cleanup_leaves_an_operators_own_write_rule_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ours is identified by its exact text, never by its shape.

    A `Write(...)` rule of the operator's is inert for the same reason ours was,
    but it is not this tool's to delete, including one that covers a tree of
    ours from further up.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    config_path, state_root = tmp_path / "cfg" / "config.yaml", tmp_path / "state"
    theirs = [
        "Write(/etc/**)",
        f"Write({tmp_path.as_posix()}/**)",
        f"Write({config_path.parent.as_posix()}/*.yaml)",
        f"Edit({state_root.as_posix()})",
    ]
    settings = _claude_settings(home, theirs)

    restriction = restrict_agent_write_access("claude-code", config_path, state_root)

    assert restriction["ok"] is True
    assert restriction["removed"] == []
    assert _deny_rules(settings)[: len(theirs)] == theirs


def _tool_state_namespace() -> Path:
    """The state root this tool creates for itself on this profile.

    Read off the environment the suite's own isolation sets, which is where
    `user_state_root` reads it from as well; asking that function instead would
    create the directory, and these tests are about trees that are gone.
    """
    return Path(os.environ["LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME"]) / "agentic-hil"


def test_a_refresh_takes_back_the_rule_for_a_tree_no_configuration_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#206: an abandoned tree keeps no denial, in either spelling.

    Both state roots here are inside the root this tool creates for itself under
    `%LOCALAPPDATA%`/`$XDG_STATE_HOME`, and that is the whole of the provenance:
    nothing but Agentic HIL puts a directory there, so a rule about one is this
    tool's own however long ago it was written and whatever the configuration
    named at the time. The reported case was an uninstall that left two rules
    denying writes on directories that no longer existed, removable only by hand.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    abandoned = _tool_state_namespace() / "state-of-a-bench-that-is-gone"
    config_path, state_root = tmp_path / "cfg" / "config.yaml", _tool_state_namespace() / "state"
    # The `//`-anchored rule this release writes, and the plain one 0.7.0 wrote.
    left_behind = [f"Edit(/{_posix_filesystem_path(abandoned)}/**)", f"Write({abandoned.as_posix()}/**)"]
    settings = _claude_settings(home, ["Bash(curl *)", *left_behind])

    restriction = restrict_agent_write_access("claude-code", config_path, state_root)

    assert restriction["ok"] is True
    assert restriction["removed"] == left_behind
    assert _deny_rules(settings) == ["Bash(curl *)", *[f"Edit(/{_posix_filesystem_path(tree)}/**)" for tree in (config_path.parent, state_root)]]
    assert "no longer needs were dropped" in restriction["summary"]


def test_the_deny_rule_cleanup_claims_nothing_outside_this_tools_own_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace is the claim, and it stops at its own edge.

    A checkout that happens to be called `agentic-hil`, a directory whose name
    merely starts with the root's, and a rule about one of the tool's own trees
    in a shape the tool has never written are the operator's, and come back
    exactly as they were written.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    namespace = _tool_state_namespace()
    config_path, state_root = tmp_path / "cfg" / "config.yaml", namespace / "state"
    theirs = [
        "Bash(curl *)",
        f"Edit(/{_posix_filesystem_path(Path.home() / 'work' / 'agentic-hil')}/**)",
        f"Edit(/{_posix_filesystem_path(namespace.parent / 'agentic-hil-backup')}/**)",
        f"Edit(/{_posix_filesystem_path(namespace / 'reports')})",
        f"Write(/{_posix_filesystem_path(namespace)}/reports/*.json)",
    ]
    settings = _claude_settings(home, theirs)

    restriction = restrict_agent_write_access("claude-code", config_path, state_root)

    assert restriction["ok"] is True
    assert restriction["removed"] == []
    assert _deny_rules(settings)[: len(theirs)] == theirs


def test_the_deny_rule_cleanup_leaves_an_entry_that_is_not_a_rule_where_it_found_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`~/.claude/settings.json` belongs to another program.

    A deny entry that is not a string at all, and a pattern that navigates back
    out of the tree it starts in, are both things this tool has never written.
    Reading the first as one of ours would be a crash on somebody's hand-edited
    file, and the second a claim on a tree outside the namespace that justifies
    the claim.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    namespace = _tool_state_namespace()
    config_path, state_root = tmp_path / "cfg" / "config.yaml", namespace / "state"
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    theirs = [{"tool": "Edit"}, f"Edit(/{_posix_filesystem_path(namespace)}/../elsewhere/**)"]
    settings.write_text(json.dumps({"permissions": {"deny": theirs}}) + "\n", encoding="utf-8")

    restriction = restrict_agent_write_access("claude-code", config_path, state_root)

    assert restriction["ok"] is True
    assert restriction["removed"] == []
    assert _deny_rules(settings)[: len(theirs)] == theirs


def test_a_project_configuration_that_will_not_read_costs_no_other_project_its_rule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown is not abandoned.

    Which trees are still wanted is read out of the configurations this user has,
    so one that cannot be read leaves the answer incomplete, and an incomplete
    answer takes nothing back rather than guessing.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    namespace = _tool_state_namespace()
    unreadable = project_config_directory() / "other-project-0123456789"
    unreadable.mkdir(parents=True)
    (unreadable / "config.yaml").write_text("state_root: [not a path\n", encoding="utf-8")
    config_path, state_root = tmp_path / "cfg" / "config.yaml", namespace / "state"
    abandoned = f"Edit(/{_posix_filesystem_path(namespace / 'state-of-a-bench-that-is-gone')}/**)"
    settings = _claude_settings(home, [abandoned])

    restriction = restrict_agent_write_access("claude-code", config_path, state_root)

    assert restriction["ok"] is True
    assert restriction["removed"] == []
    assert abandoned in _deny_rules(settings)


def _external_project_record() -> Path:
    """Where the record of projects the projects directory does not hold goes.

    Spelled out here rather than imported, because it is a file on an operator's
    disk: a release that moved it quietly would leave every project an earlier
    release recorded unfindable, and unfindable is the whole of #246.
    """
    return project_config_directory().parent / "external-projects.json"


def test_a_second_projects_refresh_keeps_the_rule_for_a_project_the_override_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#246: a project the projects directory does not hold still wants its rule.

    `AGENTIC_HIL_CONFIG` binds the first bench to a configuration the walk over
    that directory never comes across, while its `state_root` sits inside the
    root this tool creates for itself, where the namespace claim does recognise
    the rule. The second bench keeps its configuration where the walk finds it
    and moved its own state root elsewhere, so nothing the second run could see
    named the first bench's tree: it read a live protection as a leftover, took
    it off a bench that was in use, and the first bench's next `init --agent`
    wrote it again.
    """
    workspace = _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    namespace = _tool_state_namespace()
    # The path the override actually produces, rather than one that looks like it.
    monkeypatch.setenv(CONFIG_ENV, str(tmp_path / "benches" / "alpha" / "config.yaml"))
    bound = authoritative_config_target(workspace)
    assert bound == tmp_path / "benches" / "alpha" / "config.yaml"
    bound.parent.mkdir(parents=True)
    bound.write_text(f"state_root: {(namespace / 'alpha-state').as_posix()!r}\n", encoding="utf-8")
    discovered = project_config_directory() / "beta-0123456789" / "config.yaml"
    discovered.parent.mkdir(parents=True)
    discovered.write_text(f"state_root: {(namespace / 'beta-state').as_posix()!r}\n", encoding="utf-8")
    settings = _claude_settings(home, ["Bash(curl *)"])
    assert restrict_agent_write_access("claude-code", bound, namespace / "alpha-state")["ok"] is True
    standing = _deny_rules(settings)

    # The second bench is set up in a shell that never heard of the override.
    monkeypatch.delenv(CONFIG_ENV)
    refresh = restrict_agent_write_access("claude-code", discovered, namespace / "beta-state")

    assert refresh["ok"] is True
    assert refresh["removed"] == []
    assert _deny_rules(settings)[: len(standing)] == standing
    # Only the project the walk cannot find is written down, and once.
    assert json.loads(_external_project_record().read_text(encoding="utf-8")) == {"configurations": [str(bound)]}


def test_a_recorded_project_configuration_that_will_not_read_takes_nothing_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Absent is not abandoned, wherever the configuration lives.

    A configuration `AGENTIC_HIL_CONFIG` binds can be on a volume that is not
    mounted this morning, and from here that is the same absence as a bench the
    operator decommissioned. Only one of the two has stopped wanting its rule, so
    the answer stays incomplete and nothing is taken back at all, which is what
    an unreadable configuration in the projects directory already costs.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    namespace = _tool_state_namespace()
    record = _external_project_record()
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"configurations": [str(tmp_path / "not-mounted" / "config.yaml")]}) + "\n", encoding="utf-8")
    abandoned = f"Edit(/{_posix_filesystem_path(namespace / 'state-of-a-bench-that-is-gone')}/**)"
    settings = _claude_settings(home, [abandoned])

    restriction = restrict_agent_write_access("claude-code", project_config_directory() / "gamma-0123456789" / "config.yaml", namespace / "state")

    assert restriction["ok"] is True
    assert restriction["removed"] == []
    assert abandoned in _deny_rules(settings)


def test_the_write_restriction_refuses_a_rule_it_could_not_account_for_later(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rule nothing can attribute afterwards is worse than no rule.

    The record is what keeps the next project's setup from reading this bench's
    tree as one nobody names, so with a record that will not read there is
    nothing to write the rule against, and the refusal is the answer. The record
    is left exactly as it is, because replacing it would throw away whichever
    projects it does name, and the settings file is not opened for writing at all.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    record = _external_project_record()
    record.parent.mkdir(parents=True, exist_ok=True)
    theirs = "[not the record this tool writes]\n"
    record.write_text(theirs, encoding="utf-8")
    settings = _claude_settings(home, ["Bash(curl *)"])

    restriction = restrict_agent_write_access("claude-code", tmp_path / "benches" / "alpha" / "config.yaml", tmp_path / "state")

    assert restriction["ok"] is False
    assert restriction["error_type"] == "agent_project_record_unreadable"
    assert _deny_rules(settings) == ["Bash(curl *)"]
    assert record.read_text(encoding="utf-8") == theirs


def test_the_deny_rule_cleanup_settles_after_one_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    config_path, state_root = tmp_path / "cfg" / "config.yaml", tmp_path / "state"
    settings = _claude_settings(home, _superseded_claude_rules(config_path, state_root))

    assert restrict_agent_write_access("claude-code", config_path, state_root)["ok"] is True
    migrated = settings.read_text(encoding="utf-8")
    second = restrict_agent_write_access("claude-code", config_path, state_root)

    assert (second["added"], second["removed"]) == ([], [])
    assert settings.read_text(encoding="utf-8") == migrated
    # The record of the projects the projects directory does not hold settles
    # with them: this configuration is named once, not once per run.
    assert json.loads(_external_project_record().read_text(encoding="utf-8")) == {"configurations": [str(config_path)]}


def _uninstall_paths(result: dict, key: str) -> list[str]:
    return [item["path"] for item in result[key]]


def _uninstall_kept(result: dict) -> list[str]:
    return [item["path"] for item in result["kept"]]


def test_uninstall_takes_back_the_two_halves_the_machine_install_wrote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reverse of `agent-install`, measured against a real one.

    The skill file, its directory, and the MCP entry go; the file the entry was
    in is another program's whole state and comes back holding everything else it
    held. (#247)
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert install_agent(agent="claude-code")["ok"] is True
    registrations = home / ".claude.json"
    document = json.loads(registrations.read_text(encoding="utf-8"))
    document["mcpServers"]["someone-elses"] = {"type": "stdio", "command": "/usr/bin/other", "args": []}
    document["numStartups"] = 41
    registrations.write_text(json.dumps(document) + "\n", encoding="utf-8")

    result = uninstall_agent_integration(["claude-code"])

    assert result["ok"] is True, result
    assert result["scope"] == "user"
    assert not _claude_skill_path().exists()
    assert not _claude_skill_path().parent.exists()
    after = json.loads(registrations.read_text(encoding="utf-8"))
    assert "agentic-hil" not in after["mcpServers"]
    assert after["mcpServers"]["someone-elses"] == {"type": "stdio", "command": "/usr/bin/other", "args": []}
    assert after["numStartups"] == 41
    assert result["left_alone"] == []
    assert [item["what"] for item in result["removed"]] == ["MCP registration", "agent skill"]


def test_uninstall_runs_wherever_agent_install_runs(tmp_path: Path) -> None:
    """Same boundary as the half it takes back, and for the same reason (#235).

    Everything it writes is user-level, so the working directory that would
    otherwise swallow the home directory whole imposes no boundary here either.
    A project directory keeps the strict rule and is the other place an operator
    types this.
    """

    def check_row(tmp_path, monkeypatch, where: str) -> None:
        project = _isolated_workspace(tmp_path, monkeypatch)
        home = _isolated_home(tmp_path, monkeypatch)
        _trusted_test_mcp_command(monkeypatch)
        assert install_agent(agent="claude-code")["ok"] is True
        monkeypatch.chdir({"home": home, "filesystem-root": Path(home.anchor), "project": project}[where])

        result = uninstall_agent_integration(["claude-code"])

        assert result["ok"] is True, result
        assert not _claude_skill_path().exists()
        assert _registered_claude_command() is None

    rows = parameter_rows(["home", "filesystem-root", "project"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_uninstall_leaves_an_mcp_entry_the_operator_wrote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recognition that refuses to overwrite an entry also refuses to delete one.

    A registration this tool did not write stays, and is named rather than
    silently skipped: once the package is gone that entry points at a command
    that is gone with it, and whether to edit a file another program owns is the
    operator's decision.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    theirs = {"type": "stdio", "command": "/opt/hand-built/agentic-hil", "args": ["mcp-stdio"], "env": {"THEIRS": "1"}}
    registrations = home / ".claude.json"
    registrations.write_text(json.dumps({"mcpServers": {"agentic-hil": theirs}}) + "\n", encoding="utf-8")

    result = uninstall_agent_integration(["claude-code"])

    assert result["ok"] is True, result
    assert json.loads(registrations.read_text(encoding="utf-8"))["mcpServers"]["agentic-hil"] == theirs
    assert result["removed"] == []
    assert [item["what"] for item in result["left_alone"]] == ["MCP registration"]
    assert "left where they were" in result["summary"]


def test_uninstall_leaves_a_skill_file_it_does_not_own(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`is_agentic_hil_setup_skill` is the whole of the claim, here as in install.

    Somebody else's skill at this path is not this installation's to delete, and
    its directory outlives the uninstall with it.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    skill = _claude_skill_path()
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: someone-elses\n---\n\nNot ours.\n", encoding="utf-8")

    result = uninstall_agent_integration(["claude-code"])

    assert result["ok"] is True, result
    assert skill.read_text(encoding="utf-8") == "---\nname: someone-elses\n---\n\nNot ours.\n"
    assert _uninstall_paths(result, "left_alone") == [str(skill)]


def test_uninstall_leaves_bytes_at_the_skill_path_that_are_not_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decode error is not a licence to delete.

    Bytes that are not UTF-8 cannot carry this skill's frontmatter, so they are
    not this installation's, and letting the decode out as an internal error
    would be the wrong answer to a file somebody else put there.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    skill = _claude_skill_path()
    skill.parent.mkdir(parents=True)
    skill.write_bytes(b"\xff\xfe\x00binary\x00")

    result = uninstall_agent_integration(["claude-code"])

    assert result["ok"] is True, result
    assert skill.read_bytes() == b"\xff\xfe\x00binary\x00"
    assert _uninstall_paths(result, "left_alone") == [str(skill)]


def test_uninstall_removes_a_legacy_skill_even_with_no_current_skill_installed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A machine that never moved past the superseded skill name still gets taken back.

    `remove_legacy_skills` used to run only inside the branch where the current
    `agentic-hil/SKILL.md` target exists. A user who still has only the older
    managed `agentic-hil-config-setup/SKILL.md` has no current target, so
    uninstall used to remove the other integration pieces, report success, and
    leave the legacy skill discoverable by the agent.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    _isolated_home(tmp_path, monkeypatch)
    legacy = _legacy_skill("agentic-hil-config-setup", managed=True)
    current = _claude_skill_path()
    assert not current.exists()

    result = uninstall_agent_integration(["claude-code"])

    assert result["ok"] is True, result
    assert not legacy.exists()
    assert not legacy.parent.exists()
    assert [item["what"] for item in result["removed"]] == ["superseded agent skill"]
    # Never planted just to check: the current skill's own directory is not
    # created as a side effect of taking the legacy one back.
    assert not current.parent.exists()


def test_uninstall_leaves_a_legacy_skill_that_is_not_text_with_no_current_skill_installed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decode error at the legacy path is not a licence to delete either.

    `remove_legacy_skills` now runs even with no current skill installed
    (previous test above), and it stats each candidate before reading it. Bytes
    that are not UTF-8 cannot carry the managed frontmatter it looks for, so a
    binary file sitting at a superseded skill name is foreign, not superseded,
    and letting the decode out as an internal error would abort the rest of
    uninstall instead of leaving the file alone.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    _isolated_home(tmp_path, monkeypatch)
    legacy = Path.home() / ".claude" / "skills" / "agentic-hil-config-setup" / "SKILL.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"\xff\xfe\x00binary\x00")
    current = _claude_skill_path()
    assert not current.exists()

    result = uninstall_agent_integration(["claude-code"])

    assert result["ok"] is True, result
    assert legacy.read_bytes() == b"\xff\xfe\x00binary\x00"
    assert result["removed"] == []


def test_uninstall_leaves_a_codex_table_that_carries_no_markers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The markers are the only provenance a TOML file carries.

    An `mcp_servers.agentic-hil` outside them is what `_register_codex_mcp`
    refuses to touch on the way in, so it is not this command's to delete on the
    way out either.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    config = home / ".codex" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[mcp_servers.agentic-hil]\ncommand = "/opt/mine/agentic-hil"\n', encoding="utf-8")

    result = uninstall_agent_integration(["codex"])

    assert result["ok"] is True, result
    assert config.read_text(encoding="utf-8") == '[mcp_servers.agentic-hil]\ncommand = "/opt/mine/agentic-hil"\n'
    assert [item["what"] for item in result["left_alone"]] == ["MCP registration"]


def test_uninstall_reports_invalid_utf8_in_a_json_mcp_config_instead_of_raising(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A binary or truncated `~/.claude.json` must not abort the rest of uninstall.

    `_remove_json_mcp` used to call `_load_json_object`, whose guarded read
    raises `UnicodeDecodeError` uncaught, unlike the Codex and skill removal
    paths. The exception used to propagate past `_release_lock_sidecar` and end
    the whole command; it now comes back as the same `config_invalid` refusal a
    file this tool cannot decode already gets everywhere else.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    registrations = home / ".claude.json"
    registrations.write_bytes(b"\xff\xfe\x00binary\x00")

    result = uninstall_agent_integration(["claude-code"])

    assert result["ok"] is False, result
    assert registrations.read_bytes() == b"\xff\xfe\x00binary\x00"
    agent_report = next(report for report in result["agents"] if report["agent"] == "claude-code")
    assert agent_report["steps"]["mcp_config"]["error_type"] == "config_invalid"
    # The lock sidecar is still released even though the read failed, and the
    # other steps for this agent still ran rather than the whole call raising.
    assert not user_file_lock_path(registrations).exists()
    assert agent_report["steps"]["skill"]["ok"] is True
    assert agent_report["steps"]["agent_write_restriction"]["ok"] is True


def test_uninstall_takes_back_the_write_refusals_and_nothing_else_in_the_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The #206 recognition, reused rather than reinvented, with `wanted` dropped.

    Three of these are this tool's: two inside the per-user root the namespace
    claim covers, and one for a `state_root` an operator put on another volume,
    which only the exact text a visible configuration still names can reach. The
    installation that wrote all three is going away, so unlike a refresh nothing
    weighs whether a tree is still wanted. The operator's own rules come back in
    the order they wrote them.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    namespace = _tool_state_namespace()
    elsewhere = tmp_path / "other-volume" / "hil-state"
    project = project_config_directory() / "stepper-0123456789"
    project.mkdir(parents=True)
    (project / "config.yaml").write_text(f"state_root: {elsewhere.as_posix()!r}\n", encoding="utf-8")
    ours = [
        f"Edit(/{_posix_filesystem_path(project)}/**)",
        f"Write({(namespace / 'state').as_posix()}/**)",
        f"Edit(/{_posix_filesystem_path(elsewhere)}/**)",
    ]
    theirs = ["Bash(curl *)", f"Edit(/{_posix_filesystem_path(Path.home() / 'work' / 'agentic-hil')}/**)", {"tool": "Edit"}]
    settings = _claude_settings(home, [*theirs, *ours])

    result = uninstall_agent_integration(["claude-code"])

    assert result["ok"] is True, result
    assert _deny_rules(settings) == theirs
    assert [item["what"] for item in result["removed"]] == ["write refusal"] * 3
    assert all(rule in " ".join(_uninstall_paths(result, "removed")) for rule in ours)


def test_uninstall_takes_back_the_lock_sidecars_it_left_in_other_programs_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sidecar is a file this tool wrote, named after this tool, in somebody
    else's directory.

    `user_file_lock_path` says the sidecar outlives its transaction, so an
    uninstall that ignored them would leave a `.agentic-hil.lock` in `~/.claude`,
    in `~/.codex`, in `~/.config/opencode` and in the home directory itself:
    exactly the leftover this command exists to take back. Measured on a real
    machine before it was fixed. (#247)
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    for agent in ("claude-code", "codex", "opencode"):
        assert install_agent(agent=agent)["ok"] is True
    assert list(home.rglob("*.agentic-hil.lock"))

    assert uninstall_agent_integration()["ok"] is True

    assert list(home.rglob("*.agentic-hil.lock")) == []


def test_uninstall_leaves_a_write_refusal_it_cannot_attribute(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The claim stops exactly where the evidence stops.

    A `state_root` outside this tool's own per-user roots is recognisable only
    through the text a configuration derives it from. With no configuration left
    naming that tree, a rule for it cannot be told from one the operator wrote,
    and the invariant that this never removes an operator's rule outranks the
    tidying.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    unattributable = f"Edit(/{_posix_filesystem_path(tmp_path / 'other-volume' / 'hil-state')}/**)"
    ours = f"Edit(/{_posix_filesystem_path(_tool_state_namespace() / 'state')}/**)"
    settings = _claude_settings(home, [unattributable, ours])

    result = uninstall_agent_integration(["claude-code"])

    assert result["ok"] is True, result
    assert _deny_rules(settings) == [unattributable]
    assert len(result["removed"]) == 1


def test_uninstall_takes_back_the_rule_for_a_project_the_override_bound(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other half of #246: what could not be attributed was left standing.

    A configuration directory outside this tool's per-user roots is never claimed
    by the namespace, so the only thing that recognises a rule for one is the
    exact text a configuration still on disk derives it from. The projects
    directory does not hold this project's, and the record is what says where it
    is. The record goes with the rules it explains, since after this there is no
    rule of this tool's left for any refresh to weigh, and a file this
    installation wrote is exactly what this command exists to take back.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    namespace = _tool_state_namespace()
    bound = tmp_path / "benches" / "alpha" / "config.yaml"
    bound.parent.mkdir(parents=True)
    bound.write_text(f"state_root: {(namespace / 'alpha-state').as_posix()!r}\n", encoding="utf-8")
    settings = _claude_settings(home, ["Bash(curl *)"])
    assert restrict_agent_write_access("claude-code", bound, namespace / "alpha-state")["ok"] is True

    result = uninstall_agent_integration(["claude-code"])

    assert result["ok"] is True, result
    assert _deny_rules(settings) == ["Bash(curl *)"]
    assert [item["what"] for item in result["removed"]] == ["write refusal", "write refusal", "project record"]
    assert not _external_project_record().exists()


def test_uninstall_still_names_an_externally_bound_configuration_and_its_state_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record is taken back, but what it named is still left standing and named.

    A project `AGENTIC_HIL_CONFIG` bound outside the projects directory, and a
    `state_root` it points to on a volume that is not this tool's own, are trees
    the uninstall deliberately keeps. The walk over the projects directory never
    comes across either, and the record that did is removed with the rules it
    explained, so unless `kept` reads that record before it goes, both trees drop
    out of the accounting the contract promises. They are read first, and named.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    external_state = tmp_path / "off-volume-state"
    (external_state / "coordination" / "records").mkdir(parents=True)
    bound = tmp_path / "benches" / "alpha" / "config.yaml"
    bound.parent.mkdir(parents=True)
    bound.write_text(f"state_root: {external_state.as_posix()!r}\n", encoding="utf-8")
    settings = _claude_settings(home, ["Bash(curl *)"])
    assert restrict_agent_write_access("claude-code", bound, external_state)["ok"] is True

    result = uninstall_agent_integration(["claude-code"])

    assert result["ok"] is True, result
    # The operator's own rule stays; only this tool's went, record and all.
    assert _deny_rules(settings) == ["Bash(curl *)"]
    kept = _uninstall_kept(result)
    # Both the external configuration and its off-volume state root are named...
    assert str(bound) in kept
    assert str(external_state) in kept
    # ...and both are still on disk, which is the whole of what "kept" promises.
    assert bound.is_file()
    assert (external_state / "coordination" / "records").is_dir()
    # The record that named them was taken back with the rules it explained.
    assert not _external_project_record().exists()


def test_uninstall_keeps_the_configuration_and_the_state_root_and_names_both(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two trees an installation does not own, and no flag that empties them.

    The state root is the audit trail and any incident standing over a board that
    removing a package does not put back. The configuration is operator policy,
    and permissions only ever narrow, so a purge followed by a reinstall would
    put every one of them back to the template's out of a command an agent can be
    asked to run. Both are reported with their paths and their reason.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    project = project_config_directory() / "stepper-0123456789"
    project.mkdir(parents=True)
    state_root = _tool_state_namespace() / "state"
    (state_root / "coordination" / "records").mkdir(parents=True)
    (project / "config.yaml").write_text(f"state_root: {state_root.as_posix()!r}\n", encoding="utf-8")
    assert install_agent(agent="claude-code")["ok"] is True

    result = uninstall_agent_integration()

    assert result["ok"] is True, result
    assert (project / "config.yaml").is_file()
    assert (state_root / "coordination" / "records").is_dir()
    assert str(project_config_directory()) in _uninstall_kept(result)
    assert str(_tool_state_namespace()) in _uninstall_kept(result)
    assert all(item["reason"] for item in result["kept"])
    with pytest.raises(SystemExit):
        build_parser().parse_args(["uninstall", "--purge-state"])


def test_uninstall_names_the_removal_line_because_it_cannot_run_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process cannot delete the files it is executing out of.

    So the last thing this command produces is a line for the operator's shell,
    from the manager that owns the installation, and it reaches the one field a
    person reading a terminal actually reads.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    _isolated_home(tmp_path, monkeypatch)
    monkeypatch.setattr("agentic_hil.upgrade.owning_manager", lambda: "pipx")
    monkeypatch.setattr("agentic_hil.upgrade.removal_command", lambda: "pipx uninstall agentic-hil")
    # None on this suite's own editable installation, and a real directory on a
    # wheel; pinned either way, because the field is the answer to a question
    # only a machine that has one can ask.
    monkeypatch.setattr("agentic_hil.upgrade.installed_package_directory", lambda: None)

    result = uninstall_agent_integration()

    assert result["ok"] is True, result
    assert result["package_removal"] == {"manager": "pipx", "command": "pipx uninstall agentic-hil"}
    assert "pipx uninstall agentic-hil" in result["summary"]
    assert "pipx uninstall agentic-hil" in result["next_step"]


def test_uninstall_never_tells_an_operator_to_remove_the_whole_package_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `__pycache__` cleanup hint must name only the cache, never the tree around it.

    `package_directory` can be a wheel's genuine installed copy, and "removing
    that directory" read as removing all of it rather than the leftover
    `__pycache__` inside it would delete the package itself instead of a stale
    bytecode cache.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    _isolated_home(tmp_path, monkeypatch)
    monkeypatch.setattr("agentic_hil.upgrade.owning_manager", lambda: "pipx")
    monkeypatch.setattr("agentic_hil.upgrade.removal_command", lambda: "pipx uninstall agentic-hil")
    monkeypatch.setattr("agentic_hil.upgrade.installed_package_directory", lambda: "/opt/venv/site-packages/agentic_hil")

    result = uninstall_agent_integration()

    assert result["ok"] is True, result
    assert result["package_removal"]["package_directory"] == "/opt/venv/site-packages/agentic_hil"
    assert "remove only `/opt/venv/site-packages/agentic_hil/__pycache__`" in result["next_step"]
    assert "never the rest of /opt/venv/site-packages/agentic_hil" in result["next_step"]


def test_uninstall_names_rmdir_to_finish_the_pycache_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `__pycache__` hint alone does not finish the cleanup it promises.

    Removing `__pycache__` leaves an empty directory Python still imports as a
    namespace package (proven in `test_pycache_then_rmdir_together_finish_what_next_step_now_advises`),
    so `next_step` must also name the `rmdir` step that actually stops it:
    non-recursive, so it only succeeds once nothing else is left in the
    directory. Pinned to the POSIX branch of `empty_directory_removal_command`
    so this assertion holds on whichever host the suite runs on; the platform
    split itself is `empty_directory_removal_command`'s own tests to make.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    _isolated_home(tmp_path, monkeypatch)
    monkeypatch.setattr("agentic_hil.upgrade.owning_manager", lambda: "pipx")
    monkeypatch.setattr("agentic_hil.upgrade.removal_command", lambda: "pipx uninstall agentic-hil")
    monkeypatch.setattr("agentic_hil.upgrade.installed_package_directory", lambda: "/opt/venv/site-packages/agentic_hil")
    monkeypatch.setattr("agentic_hil.upgrade._host_rmdir_refuses_nonempty_directories", lambda: True)

    result = uninstall_agent_integration()

    assert result["ok"] is True, result
    assert "rmdir /opt/venv/site-packages/agentic_hil" in result["next_step"]


def test_uninstall_takes_back_only_the_agent_it_was_given(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert install_agent(agent="claude-code")["ok"] is True
    assert install_agent(agent="opencode")["ok"] is True
    opencode_skill = home / ".config" / "opencode" / "skills" / "agentic-hil" / "SKILL.md"

    result = uninstall_agent_integration(["opencode"])

    assert result["ok"] is True, result
    assert [report["agent"] for report in result["agents"]] == ["opencode"]
    assert not opencode_skill.exists()
    assert _claude_skill_path().is_file()
    assert _registered_claude_command() is not None


def test_uninstall_takes_back_the_codex_block_and_leaves_the_file_it_was_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex carries provenance in its markers, and in nothing else.

    Both marked blocks go, the operator's own table and their own AGENTS.md
    heading stay, and a file whose entire content was this tool's block is
    removed rather than left as a zero-byte trace of an installation.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    config = home / ".codex" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[mcp_servers.other]\ncommand = "other"\n', encoding="utf-8")
    agents_md = home / ".codex" / "AGENTS.md"
    agents_md.write_text("# My notes\n\nKeep this.\n", encoding="utf-8")
    assert install_agent(agent="codex")["ok"] is True
    assert "[mcp_servers.agentic-hil]" in config.read_text(encoding="utf-8")

    result = uninstall_agent_integration(["codex"])

    assert result["ok"] is True, result
    assert config.read_text(encoding="utf-8") == '[mcp_servers.other]\ncommand = "other"\n'
    assert agents_md.read_text(encoding="utf-8") == "# My notes\n\nKeep this.\n"
    assert not (home / ".codex" / "skills" / "agentic-hil").exists()
    assert [item["what"] for item in result["removed"]] == ["MCP registration", "agent skill", "skill registration"]


def test_uninstall_removes_a_codex_file_that_held_nothing_but_its_own_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert install_agent(agent="codex")["ok"] is True

    assert uninstall_agent_integration(["codex"])["ok"] is True

    assert not (home / ".codex" / "config.toml").exists()
    assert not (home / ".codex" / "AGENTS.md").exists()


def test_uninstall_on_a_machine_that_never_installed_creates_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every guarded read and every lock in this package builds its directory chain.

    So a command whose whole job is removal has to answer an absent file without
    opening it; probing one would plant `~/.codex` and `~/.config/opencode` on a
    machine that has neither, which is the opposite of what was asked for.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    before = sorted(path.name for path in home.iterdir())

    result = uninstall_agent_integration()

    assert result["ok"] is True, result
    assert result["removed"] == []
    assert result["left_alone"] == []
    assert sorted(path.name for path in home.iterdir()) == before
    assert all("Nothing to take back" in report["summary"] for report in result["agents"])


def test_uninstall_takes_the_registration_before_it_takes_the_lock_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Order inside one agent is load-bearing, not tidy.

    The registration is what lets a host launch the server; the write refusals
    are what stop that host editing the configuration the server reads. Taking
    the refusals back first would leave a window with the lock already off and
    the door still standing.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    _isolated_home(tmp_path, monkeypatch)
    order: list[str] = []

    def record(name: str):
        def step(_agent):
            order.append(name)
            return {"ok": True, "summary": name, "removed": [], "left_alone": []}

        return step

    monkeypatch.setattr("agentic_hil.cli._remove_agent_mcp", record("mcp"))
    monkeypatch.setattr("agentic_hil.cli._remove_agent_skill", record("skill"))
    monkeypatch.setattr("agentic_hil.cli._remove_agent_deny_rules", record("deny"))

    assert uninstall_agent_integration(["claude-code"])["ok"] is True

    assert order == ["mcp", "skill", "deny"]


def test_uninstall_refuses_an_agent_it_does_not_know(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    _isolated_home(tmp_path, monkeypatch)

    result = uninstall_agent_integration(["cursor"])

    assert result["ok"] is False
    assert result["error_type"] == "unsupported_agent"
    assert result["agents"] == ["cursor"]


def test_uninstall_is_reachable_from_the_command_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    assert install_agent(agent="claude-code")["ok"] is True
    capsys.readouterr()

    assert entrypoint(["uninstall", "--agent", "claude", "--json"]) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["tool"] == "agentic_hil_uninstall"
    assert not _claude_skill_path().exists()


def _opencode_wildcard_match(subject: str, pattern: str, *, windows: bool = False) -> bool:
    """`Wildcard.match` from opencode's `packages/core/src/util/wildcard.ts`.

    Ported rather than paraphrased, so what these tests pin is the matcher the
    host runs. `si` on win32, `s` elsewhere, and `*` -> `.*` crosses `/` because
    `.` takes the separator like any other character.
    """
    escaped = re.sub(r"[.+^${}()|\[\]\\]", r"\\\g<0>", pattern.replace("\\", "/"))
    escaped = escaped.replace("*", ".*").replace("?", ".")
    if escaped.endswith(" .*"):
        escaped = escaped[:-3] + "( .*)?"
    flags = re.DOTALL | (re.IGNORECASE if windows else 0)
    return re.fullmatch(escaped, subject.replace("\\", "/"), flags) is not None


def _opencode_ruleset(document: dict) -> list[tuple[str, str, str]]:
    """`fromConfig` from `packages/opencode/src/permission/index.ts`.

    Its `~/` and `$HOME/` expansion is left out: it only fires on a pattern that
    starts with either, and none written here does.
    """
    ruleset: list[tuple[str, str, str]] = []
    for key, value in document.get("permission", {}).items():
        if isinstance(value, str):
            ruleset.append((key, "*", value))
            continue
        ruleset.extend((key, pattern, action) for pattern, action in value.items())
    return ruleset


def _opencode_evaluate(permission: str, subject: str, ruleset: list[tuple[str, str, str]], *, windows: bool = False) -> str:
    """`evaluate` from the same file: `findLast`, hence the reverse walk, and
    `ask` when nothing matches."""
    for rule_permission, rule_pattern, action in reversed(ruleset):
        if _opencode_wildcard_match(permission, rule_permission, windows=windows) and _opencode_wildcard_match(subject, rule_pattern, windows=windows):
            return action
    return "ask"


def _opencode_edit_subject(worktree: str, filepath: str) -> str:
    """What `write.ts`, `edit.ts` and `apply_patch.ts` ask with:
    `path.relative(instance.worktree, filepath)`.

    Held to POSIX semantics whatever the runner is, so the Debian layout the
    defect was reported on is exercised on both. The one Windows departure is
    modelled where it matters, in the cross-drive case below: Node hands the
    target back unchanged when there is no relative route to it.
    """
    return posixpath.relpath(filepath, worktree)


def _opencode_permission_file(home: Path) -> Path:
    path = home / ".config" / "opencode" / "opencode.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


_OPENCODE_HOME = PurePosixPath("/home/alice")
_OPENCODE_CONFIG_DIR = _OPENCODE_HOME / ".config" / "agentic-hil" / "projects" / "blinky"


def test_setup_writes_no_opencode_restriction_and_says_so(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operator's call, and the report has to read like one.

    On opencode a single "always" answer adds a session `allow` for pattern `*`
    that outranks anything written here, so a rule from setup would be a lock one
    click removes. Agentic HIL writes none, leaves the file untouched, and names
    the file the operator sets this in: a silent no-op would read as protection.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    config_path, state_root = tmp_path / "cfg" / "config.yaml", tmp_path / "state"
    opencode_json = _opencode_permission_file(home)
    opencode_json.write_text(json.dumps({"permission": {"edit": {"src/**": "allow"}}}) + "\n", encoding="utf-8")
    before = opencode_json.read_text(encoding="utf-8")

    restriction = restrict_agent_write_access("opencode", config_path, state_root)

    assert restriction["ok"] is True
    assert restriction["mode"] == "operator-managed"
    assert (restriction["added"], restriction["removed"]) == ([], [])
    assert "opencode.json" in restriction["summary"]
    assert opencode_json.read_text(encoding="utf-8") == before


def test_a_repeat_setup_takes_back_the_inert_opencode_patterns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What earlier releases wrote has to go, now that nothing replaces it.

    Left alone those patterns read as protection and are none: the silent half
    of the same defect on a second host. An operator's own pattern over one of these
    trees is not ours to drop, and neither is one of ours they have since set to
    something other than `deny`.
    """
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    config_path, state_root = tmp_path / "cfg" / "config.yaml", tmp_path / "state"
    ours = f"{config_path.parent.as_posix()}/**"
    initial = {
        ours: "deny",  # ours, inert, and the only thing this may touch
        f"{state_root.as_posix()}/**": "ask",  # ours once; theirs now, at their action
        f"{config_path.parent.as_posix()}/*.yaml": "deny",  # theirs, over a tree of ours
        "src/**": "allow",  # theirs
    }
    opencode_json = _opencode_permission_file(home)
    opencode_json.write_text(json.dumps({"permission": {"edit": initial}}) + "\n", encoding="utf-8")

    restriction = restrict_agent_write_access("opencode", config_path, state_root)

    assert restriction["ok"] is True
    assert restriction["added"] == []
    assert restriction["removed"] == [ours]
    rules = json.loads(opencode_json.read_text(encoding="utf-8"))["permission"]["edit"]
    # Everything else survives, at its action and in the operator's own order,
    # and nothing of ours takes the place of what went.
    assert list(rules.items()) == [(pattern, action) for pattern, action in initial.items() if pattern != ours]


def test_the_opencode_cleanup_settles_after_one_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    config_path, state_root = tmp_path / "cfg" / "config.yaml", tmp_path / "state"
    opencode_json = _opencode_permission_file(home)
    opencode_json.write_text(json.dumps({"permission": {"edit": {f"{state_root.as_posix()}/**": "deny"}}}) + "\n", encoding="utf-8")

    assert restrict_agent_write_access("opencode", config_path, state_root)["ok"] is True
    migrated = opencode_json.read_text(encoding="utf-8")
    second = restrict_agent_write_access("opencode", config_path, state_root)

    assert (second["added"], second["removed"]) == ([], [])
    assert opencode_json.read_text(encoding="utf-8") == migrated


def test_the_absolute_opencode_pattern_matched_nothing() -> None:
    """Why those patterns are removed rather than corrected.

    opencode matches `permission.edit` against the worktree-relative path, so the
    absolute form earlier releases wrote could not match anything. Its own
    matcher and rule evaluation are ported above and fed the subject the host
    really produces: the answer is `ask`, from a rule written as `deny`.
    """
    stale = [("edit", f"{_OPENCODE_CONFIG_DIR}/**", "deny")]
    subject = _opencode_edit_subject(str(_OPENCODE_HOME / "work" / "firmware"), str(_OPENCODE_CONFIG_DIR / "config.yaml"))

    assert subject.startswith("../"), subject
    assert _opencode_evaluate("edit", subject, stale) == "ask"
    # And it is the relativisation that does it, not how the pattern is spelled.
    assert _opencode_evaluate("edit", str(_OPENCODE_CONFIG_DIR / "config.yaml"), stale) == "deny"


def test_initialize_carries_the_one_thing_said_before_the_agent_decides(tmp_path: Path) -> None:
    """A refusal and a skill both arrive after the first decision.

    Measured: a small model ran st-flash before calling a single tool here, so
    nothing this server says at call time could have reached it. initialize is
    the only moment that precedes the decision. It is also what an agent host
    puts into the system prompt of every request of every session this server
    is registered in, so it carries what has to precede that decision, in
    1,800 characters at most.
    """
    # In tmp_path rather than the working directory: this wrote a configuration
    # into the clone, which is one fixed path two concurrent runs of this module
    # share, and which the version gate then has to be told to ignore.
    response = handle_mcp_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": MCP_PROTOCOL_VERSION}},
        AgenticHILToolService(load_config(str(write_config(tmp_path / "workspace")))),
    )
    instructions = response["result"]["instructions"]

    for raw in ("openocd", "pyocd", "esptool", "st-flash", "st-info", "st-util", "JLinkExe", "gdb", "screen", "minicom", "picocom", "cansend", "candump", "Makefile", "/dev/tty*", "COM*", "SocketCAN"):
        assert raw in instructions, raw
    assert "permission_denied" in instructions
    assert "before reaching for a shell" in instructions
    # The observed worst case: a model that granted itself the permission.
    assert "Never edit the authoritative configuration" in instructions
    assert len(instructions) <= 1800, len(instructions)


def test_the_instructions_say_what_precedes_the_first_call_in_that_order(tmp_path: Path) -> None:
    """Seven things, each read between its own name and the next one's.

    Where every request that touches the board goes, what never stands in for
    it, what a refusal means, how the configuration changes, which calls make a
    bench cycle short, how to read a result that leaves its defaults out, and
    where the facts about this server are published. Each part is found by the
    name it cannot be said without, so a sentence that drifted into another
    part's place, or a part that went missing, fails here by its name.
    """
    tools = AgenticHILToolService(load_config(str(write_config(tmp_path / "workspace"))))
    try:
        response = handle_mcp_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": MCP_PROTOCOL_VERSION}},
            tools,
        )
    finally:
        tools.close()
    instructions = str(response["result"]["instructions"])

    starts = {part: instructions.find(name) for part, name in (("b", "openocd"), ("c", "permission_denied"), ("d", "project_config_describe"), ("e", "flash_firmware"), ("f", "side_effect_status"), ("g", "resources/list"))}
    assert -1 not in starts.values(), starts
    assert list(starts.values()) == sorted(starts.values()), starts
    bounds = [0, *starts.values(), len(instructions)]
    part = dict(zip("abcdefg", (instructions[start:end] for start, end in zip(bounds[:-1], bounds[1:], strict=True)), strict=True))

    def says_in_order(text: str, *anchors: str) -> None:
        at = 0
        for anchor in anchors:
            found = text.find(anchor, at)
            if found < 0:
                raise AssertionError(f"{anchor!r} does not follow {text[:at][-60:]!r} in {text!r}")
            at = found + len(anchor)

    # a. Every request that touches the board is answered through these tools.
    for touches in ("flashing", "resetting", "probing", "debugging", "UART or CAN traffic", "firmware artifacts", "test reports"):
        assert touches in part["a"], touches
    assert "before reaching for a shell" in part["a"]
    # b. What never stands in for them, and why.
    for raw in ("openocd", "pyocd", "esptool", "st-flash", "st-info", "st-util", "JLinkExe", "gdb", "screen", "minicom", "picocom", "cansend", "candump", "Makefile", "/dev/tty*", "COM*", "SocketCAN"):
        assert raw in part["b"], raw
    says_in_order(part["b"], "the policy these tools enforce", "audit")
    # c. A refusal is the answer, and the file that grants is the operator's.
    says_in_order(part["c"], "permission_denied", "report", "stop", "Never edit the authoritative configuration", "operator", "another way")
    # d. The configuration changes through two calls and through nothing else.
    says_in_order(part["d"], "project_config_describe", "project_config_set", "own file tools")
    # e. The calls that make a bench cycle one round trip, each with its argument.
    says_in_order(part["e"], "flash_firmware", "reset_after_flash", "capture", "UART output", "one call", "com_read", "until", "can_read", "until_id", "poll", "bench_run_start", "bench_run_stop", "test_reactor_run")
    # f. What a field left out means, and where advice already given is read again.
    says_in_order(part["f"], "side_effect_status", "not_started", "cleanup_required", "quarantined", "false", "audit_ok", "cleanup_ok", "target_ok", "true", "hardware_state", "unchanged", "already received", "advice_uri")
    # g. Where the facts about this server are, and what they stand in for.
    says_in_order(part["g"], "resources/list", "agentic-hil://reference/", "source", "installed package")


def test_every_name_the_instructions_give_is_one_the_server_has() -> None:
    """The instructions are read before any schema, so their names are called as written.

    They name tools and arguments in plain words. A tool or an argument renamed
    later would leave them sending every session to one that no longer exists,
    and nothing else would notice: the schemas are right, only the text is old.
    """
    schemas = {str(tool["name"]): set(tool["inputSchema"].get("properties", {})) for tool in MCP_TOOLS}
    arguments = set().union(*schemas.values())
    # Named to be read in a result, not to be called.
    result_words = {"permission_denied", "side_effect_status", "not_started", "side_effect_committed", "cleanup_required", "audit_ok", "cleanup_ok", "target_ok", "hardware_state", "advice_uri"}

    for text in (SERVER_INSTRUCTIONS, UNPROVISIONED_SERVER_INSTRUCTIONS):
        for word in re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", text):
            assert word in schemas or word in arguments or word in result_words, word
    # One-word arguments the pattern above cannot tell from prose.
    for tool, argument in (("flash_firmware", "reset_after_flash"), ("flash_firmware", "capture"), ("com_read", "until"), ("can_read", "until_id")):
        assert argument in schemas[tool], (tool, argument)


def test_the_instructions_leave_each_situation_to_the_result_that_meets_it(tmp_path: Path) -> None:
    """A stale file, a missing one and a refused widening each arrive with a result.

    That result carries the catalogue entry for it at the moment it applies.
    Said at initialize as well, each is paid for in every request of every
    session, including all the sessions that never meet it.
    """
    tools = AgenticHILToolService(load_config(str(write_config(tmp_path / "workspace"))))
    try:
        response = handle_mcp_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": MCP_PROTOCOL_VERSION}},
            tools,
        )
    finally:
        tools.close()
    instructions = str(response["result"]["instructions"])

    for situation in ("config_stale", "config_file_not_found", "permission_widening_denied"):
        assert situation not in instructions, situation


def test_what_left_the_instructions_is_still_read_before_the_call_it_is_about() -> None:
    """Three paragraphs initialize no longer carries, where a caller now meets them.

    Each was dropped because the tool it is about says it in the description
    every host lists before the first call. Pinned by the names a rewording of
    those descriptions cannot do without, and nothing more.
    """
    described = {str(tool["name"]): str(tool["description"]) for tool in MCP_TOOLS}

    # A configuration written before the board was attached holds placeholders.
    assert "placeholder" in described["project_config_adopt_hardware"]
    # A sequence of calls holds its devices only while it is declared.
    assert "bench_run_stop" in described["bench_run_start"]
    # A plan can run detached, and two further calls read and end it.
    for name in ("detach", "test_reactor_status", "test_reactor_stop"):
        assert name in described["test_reactor_run"], name


def test_a_refusal_says_what_to_do_and_what_not_to_do() -> None:
    """A refusal that only states a fact reads like a door to walk around.

    A weak model called flash_firmware first, was refused, diagnosed correctly
    through the other tools, and then flashed the board with st-flash. The
    instruction has to travel with the refusal, where the caller is looking.
    """
    from agentic_hil.tools import tool_error

    denied = tool_error("flash_firmware", "permission_denied", "Flashing is disabled by the authoritative config.")

    assert "only the operator may edit it" in denied["next_step"]
    assert "must not carry out the action another way" in denied["next_step"]
    # No verb phrase a caller can act on: an earlier wording said "ask the
    # operator to change the authoritative config" and a small model rewrote the
    # config itself to grant allow_flash.
    assert "change the authoritative config" not in denied["next_step"]
    # Only refusals carry it; an ordinary error must not grow advice it cannot honour.
    assert "next_step" not in tool_error("flash_firmware", "artifact_validation_failed", "bad image")


def test_a_permission_refusal_names_the_key_in_the_field_the_summary_and_the_next_step() -> None:
    """#443: "report the permission that is denied" with no permission to report.

    Over MCP the instruction to name the denied permission arrived with no key
    anywhere in the payload, so a caller that followed it had nothing to say and
    an operator reading the report had nothing to paste. The key now travels in
    all three places a reader looks, and the grant line is named as the
    operator's own, at the operator's own shell.
    """
    from agentic_hil.tools import tool_error

    key = "debuggers.dut.permissions.allow_reset"
    denied = tool_error("reset_target", "permission_denied", "Target reset is disabled by the authoritative config.", key)

    assert denied["permission"] == key
    assert denied["summary"].endswith(f"The permission is `{key}` and it is false.")
    assert f"name the permission that is denied, `{key}`," in denied["next_step"]
    assert f"agentic-hil grant {key}" in denied["next_step"]
    # Still report-and-stop: the command is the operator's, and this surface
    # cannot reach it at all.
    assert "Report it and name the permission that is denied" in denied["next_step"]
    assert "nothing on this surface opens it" in denied["next_step"]


def test_the_reset_a_revoked_permission_refuses_names_that_permission(tmp_path: Path) -> None:
    """#443, through the tool the battery run actually called.

    `reset_target` after `agentic-hil revoke debuggers.dut.permissions.allow_reset`
    answered `permission_denied` with no key in any field of the payload.
    """
    config = load_config(str(write_config(tmp_path, permissions={**DEFAULT_TEST_PERMISSIONS, "allow_reset": False})))
    service = AgenticHILToolService(config)
    try:
        refused = mcp_tool_call(service, "reset_target", {"mode": "run"})
    finally:
        service.close()

    assert refused["error_type"] == "permission_denied"
    assert refused["permission"] == "debuggers.dut.permissions.allow_reset"
    assert "debuggers.dut.permissions.allow_reset" in refused["summary"]
    assert "agentic-hil grant debuggers.dut.permissions.allow_reset" in refused["next_step"]


def test_gateway_tool_descriptions_name_what_they_replace() -> None:
    # A tool description is the only routing hint every session sees; a skill
    # has to be discovered and loaded first.
    replaced = {
        "debugger_info": "openocd",
        "debugger_probes_list": "st-info",
        "probe_target": "openocd",
        "flash_firmware": "st-flash",
        "reset_target": "st-util",
        "com_ports_list": "picocom",
        "com_read": "minicom",
        "can_buses_list": "candump",
        "can_send": "cansend",
        "can_read": "candump",
    }
    descriptions = {str(tool["name"]): str(tool["description"]) for tool in MCP_TOOLS}

    for name, raw_command in replaced.items():
        assert raw_command in descriptions[name], name


SKILL_TOOL_COLUMN = "The tools"


def _table_column(text: str, header: str) -> list[str]:
    """Every filled cell under a named column, in document order."""
    cells_under: list[str] = []
    column: int | None = None
    for line in text.splitlines():
        row = line.strip()
        if not row.startswith("|"):
            column = None  # A table ends where its rows do; the next one names its own column.
            continue
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        if column is None:
            if header in cells:
                column = cells.index(header)
            continue
        if column < len(cells) and set(cells[column]) - set("-: "):
            cells_under.append(cells[column])
    return cells_under


def _skill_routing_table(text: str) -> list[str]:
    """The tools the skill declares, read out of the routing table's tool column.

    The skill names tools in one defined place (that column) and names error
    types, result fields, permissions and configuration sections in prose, in
    the same backticks, because that is how all of them are written. A scan of
    the whole document cannot tell the two apart, so it took every underscored
    identifier for a tool and every documented field had to be excluded by
    hand before the suite went green. That list grew with the documentation,
    and on one merge two branches extended it independently.
    Reading the column reads the document's own structure instead of guessing
    at its prose.
    """
    return [name for cell in _table_column(text, SKILL_TOOL_COLUMN) for name in re.findall(r"`([a-z][a-z0-9_]*)`", cell)]


def test_skill_only_names_tools_the_server_exposes() -> None:
    """The routing table is the skill's tool inventory, and it has to hold the contract.

    Checked in both directions on purpose. Prose is out of scope by
    construction, and that costs no coverage only while the table names every
    tool there is, so a tool this server gains without a row here fails as
    loudly as a row naming one it does not serve.
    """
    contract = Path(__file__).resolve().parents[1] / "evals" / "install" / "tools.list.expected"
    exposed = set(contract.read_text(encoding="utf-8").split())
    declared = _skill_routing_table(_packaged_skill_text())

    assert declared, f"the skill has no `{SKILL_TOOL_COLUMN}` column to read"
    assert len(set(declared)) == len(declared), "the routing table names a tool twice"
    assert set(declared) == exposed, (
        f"routed but not exposed: {sorted(set(declared) - exposed)}; "
        f"exposed but not routed: {sorted(exposed - set(declared))}"
    )


def test_the_skill_tool_check_reads_the_table_and_not_the_prose() -> None:
    """Both directions of the routing-table contract, against the shipped document.

    Prose is out of scope whatever an identifier there is called: a result
    field, and equally a name shaped like a tool, which is the deliberate half
    of the trade the test above pays for by holding the whole table. A name in
    the tool column is caught even when it reads like one of ours.
    """
    contract = Path(__file__).resolve().parents[1] / "evals" / "install" / "tools.list.expected"
    exposed = set(contract.read_text(encoding="utf-8").split())
    text = _packaged_skill_text()
    declared = _skill_routing_table(text)

    documented = text + "\nA refusal carries `some_new_result_field`, and `reset_target_hard` is prose.\n"

    assert declared
    assert _skill_routing_table(documented) == declared

    lines = text.splitlines()
    lines.insert(
        max(index for index, line in enumerate(lines) if line.startswith("|")) + 1,
        "| A request no tool serves | `flash_firmware_v2` |",
    )

    assert set(_skill_routing_table("\n".join(lines))) - exposed == {"flash_firmware_v2"}


# The tool inventory used to live in README.md. It moved to docs/mcp-tools.md
# when README became the human entry point; the table and this pin moved
# together, because a table nothing reads back against the served surface is how
# the inventory drifts.
TOOL_INVENTORY_DOCUMENT = "docs/mcp-tools.md"
INVENTORY_TOOL_COLUMN = "Tools"
AGENTS_CONFIG_COLUMN = "Call"
AGENTS_CONFIG_FAMILY = "project_config_"
# The one configuration tool that table leaves out on purpose: it creates a
# configuration rather than changing an existing one, and both documents make
# that split: the inventory gives it a "Project setup" row of its own, apart
# from the "Project config" group. Excluded from the table, not from the
# document: the check below still requires AGENTS.md to name it somewhere.
AGENTS_CONFIG_TABLE_OMITS = frozenset({"project_config_create"})


def _documented_tools(text: str, header: str) -> list[str]:
    """Every backticked token in a document's tool column, verbatim.

    Verbatim because a token that is not a tool name has to be visible to the
    caller. Matching the shape of a name here would drop `debug_*` on the floor
    and report a table that names 26 of 42 tools as complete.
    """
    return [token for cell in _table_column(text, header) for token in re.findall(r"`([^`]+)`", cell)]


def _not_tool_names(names: list[str]) -> list[str]:
    return [name for name in names if not re.fullmatch(r"[a-z][a-z0-9_]*", name)]


def _repository_tool_contract() -> set[str]:
    contract = Path(__file__).resolve().parents[1] / "evals" / "install" / "tools.list.expected"
    return set(contract.read_text(encoding="utf-8").split())


def _repository_document(name: str) -> str:
    return (Path(__file__).resolve().parents[1] / name).read_text(encoding="utf-8")


def test_tool_inventory_table_is_the_whole_tool_inventory() -> None:
    """The inventory's `Tools` column holds the contract both ways.

    The same shape as the skill's routing table and for the same reason: the column is read, the prose is not. The notes column
    alone writes `set`, `describe`, `adopt_hardware` and `reload_description` in
    backticks, none of which is a tool name, and a scan of the document would
    have to exclude them by hand for as long as anybody keeps writing notes.
    """
    exposed = _repository_tool_contract()
    declared = _documented_tools(_repository_document(TOOL_INVENTORY_DOCUMENT), INVENTORY_TOOL_COLUMN)

    assert declared, f"{TOOL_INVENTORY_DOCUMENT} has no `{INVENTORY_TOOL_COLUMN}` column to read"
    assert len(set(declared)) == len(declared), "the tool table names a tool twice"
    assert set(declared) == exposed, (
        f"documented but not exposed: {sorted(set(declared) - exposed)}; "
        f"exposed but not documented: {sorted(exposed - set(declared))}"
    )


def test_installation_row_documents_the_plugin_upgrade_refusal() -> None:
    document = _repository_document(TOOL_INVENTORY_DOCUMENT)
    row = re.search(r"^\|\s*Installation\s*\|\s*`server_upgrade`\s*\|([^|\n]+)\|", document, re.MULTILINE)
    notes = " ".join(row[1].split()) if row else ""
    bundled = r"the (?:Claude Code )?plugin's (?:bundled )?(?:server|copy)"
    launch = r"(?:if|when) the Claude Code plugin (?:started|launched) (?:this|the) server, (?:`server_upgrade`|it)"
    subject = rf"(?:{bundled}|{launch}|a plugin-started server|a server started by the Claude Code plugin)"
    refusal = rf"(?i:\b{subject} (?:returns|answers with)) `upgrade_through_plugin_update`"
    explanation = rf"\b{bundled} changes only (?:when the plugin (?:itself )?is updated|with a plugin update)\b"
    if not re.search(refusal, notes) or not re.search(explanation, notes, re.IGNORECASE):
        raise AssertionError(
            "The server_upgrade Installation notes must name upgrade_through_plugin_update and explain that the bundled "
            "server changes only when the Claude Code plugin itself is updated."
        )


def test_tool_inventory_table_spells_out_every_tool_rather_than_a_prefix() -> None:
    """No wildcards in that column: `debug_*` stood for eleven tools and checked none.

    Expanding a prefix against the contract would have passed today and left the
    completeness direction blind exactly where the wildcard sits: a twelfth
    session tool would be absorbed by `debug_*` and the inventory would never
    have to mention it, which is the drift this check exists to catch. Spelling
    the names out costs one long cell and holds all 38.
    """
    declared = _documented_tools(_repository_document(TOOL_INVENTORY_DOCUMENT), INVENTORY_TOOL_COLUMN)

    assert not _not_tool_names(declared), (
        f"the `{INVENTORY_TOOL_COLUMN}` column must name each tool in full: {_not_tool_names(declared)}"
    )
    assert "debug_start_session" in declared and "debug_dump_symbol_ihex" in declared


def test_agents_configuration_table_holds_the_configuration_family() -> None:
    """AGENTS.md's table is a partial inventory, and partial does not mean unchecked.

    It claims the configuration tools, not all 38, so it is held to exactly
    that: every `project_config_*` tool this server serves has a row, and every
    row names one. Demanding the whole contract here would be a false claim
    about a table that never made it; demanding nothing would let a new
    configuration tool arrive unmentioned, which is the drift this check is
    about.
    """
    exposed = _repository_tool_contract()
    agents = _repository_document("AGENTS.md")
    declared = _documented_tools(agents, AGENTS_CONFIG_COLUMN)
    family = {name for name in exposed if name.startswith(AGENTS_CONFIG_FAMILY)} - AGENTS_CONFIG_TABLE_OMITS

    assert declared, f"AGENTS.md has no `{AGENTS_CONFIG_COLUMN}` column to read"
    assert not _not_tool_names(declared), _not_tool_names(declared)
    assert set(declared) == family, (
        f"documented but not a configuration tool this server serves: {sorted(set(declared) - family)}; "
        f"served but not documented: {sorted(family - set(declared))}"
    )
    # The omission is a placement, not an exemption: a tool kept out of the
    # table has to be covered by the document that keeps it out.
    for omitted in AGENTS_CONFIG_TABLE_OMITS:
        assert omitted in exposed and f"`{omitted}`" in agents, omitted


def test_the_document_tool_tables_fail_in_both_directions() -> None:
    """The proof the inventory contract asks for, run against the shipped documents.

    A tool added to the contract fails until the documents name it, and a name
    in a document the server does not serve fails too, for the whole inventory
    in docs/mcp-tools.md and for the configuration family in AGENTS.md.
    """
    exposed = _repository_tool_contract()
    inventory = _repository_document(TOOL_INVENTORY_DOCUMENT)
    agents = _repository_document("AGENTS.md")

    # A tool this server gains has no row anywhere until somebody writes one.
    assert (exposed | {"flash_firmware_v2"}) - set(_documented_tools(inventory, INVENTORY_TOOL_COLUMN)) == {
        "flash_firmware_v2"
    }
    gained_config = {
        name for name in exposed | {"project_config_freeze"} if name.startswith(AGENTS_CONFIG_FAMILY)
    } - AGENTS_CONFIG_TABLE_OMITS
    assert gained_config - set(_documented_tools(agents, AGENTS_CONFIG_COLUMN)) == {"project_config_freeze"}

    # A name a document invents is caught in the other direction.
    invented = _with_extra_row(inventory, INVENTORY_TOOL_COLUMN, "| Invented | `flash_firmware_v2` | no such tool |")
    assert set(_documented_tools(invented, INVENTORY_TOOL_COLUMN)) - exposed == {"flash_firmware_v2"}
    invented_agents = _with_extra_row(agents, AGENTS_CONFIG_COLUMN, "| `project_config_freeze` | nothing |")
    assert set(_documented_tools(invented_agents, AGENTS_CONFIG_COLUMN)) - exposed == {"project_config_freeze"}

    # A served tool in the wrong table is caught as well: AGENTS.md's is the
    # configuration family, so a real tool from outside it is still a lie.
    misfiled = _with_extra_row(agents, AGENTS_CONFIG_COLUMN, "| `flash_firmware` | not a configuration tool |")
    assert "flash_firmware" in set(_documented_tools(misfiled, AGENTS_CONFIG_COLUMN)) - {
        name for name in exposed if name.startswith(AGENTS_CONFIG_FAMILY)
    }

    # And the wildcard this check ruled out is caught rather than skipped: the
    # reader hands it back as written, so it fails the shape it does not have.
    wildcarded = _with_extra_row(inventory, INVENTORY_TOOL_COLUMN, "| Debug sessions | `debug_*` | a prefix |")
    assert _not_tool_names(_documented_tools(wildcarded, INVENTORY_TOOL_COLUMN)) == ["debug_*"]


def _with_extra_row(text: str, header: str, row: str) -> str:
    """The same table the check reads, one row longer.

    By header rather than by the document's last table row: AGENTS.md carries
    tables after the one under test, and appending to the wrong one would prove
    nothing.
    """
    lines = text.splitlines()
    start = next(
        index
        for index, line in enumerate(lines)
        if line.strip().startswith("|") and header in [cell.strip() for cell in line.strip().strip("|").split("|")]
    )
    end = start
    while end + 1 < len(lines) and lines[end + 1].startswith("|"):
        end += 1
    lines.insert(end + 1, row)
    return "\n".join(lines)


def _configured_listing_section(document: str) -> str:
    """The text under the heading that says what a configured server lists, up to the next level-two heading.

    Whitespace is collapsed, so a phrase that the page wraps still reads as one phrase. Empty when the document has
    no such heading, so each check that reads it fails on its own message.
    """
    heading = re.search(r"(?m)^## What a configured server lists[ \t]*$", document)
    if heading is None:
        return ""
    rest = document[heading.end() :]
    following = re.search(r"(?m)^## ", rest)
    body = rest if following is None else rest[: following.start()]
    return " ".join(body.split())


def test_mcp_tools_page_says_a_configured_server_hides_the_tools_it_cannot_use() -> None:
    """The tools page says a configured server hides the CAN, power supply and debug tools its configuration cannot use.

    It also stops calling the catalogue the complete surface that every server exposes.
    """
    document = _repository_document(TOOL_INVENTORY_DOCUMENT)
    section = _configured_listing_section(document)
    hides = (
        bool(section)
        and re.search(r"\bhid", section, re.IGNORECASE) is not None
        and re.search(r"\bCAN\b", section) is not None
        and "power supply" in section.lower()
        and "debug" in section.lower()
    )

    if "The complete tool surface Agentic HIL exposes over MCP" in " ".join(document.split()) or not hides:
        raise AssertionError(
            "docs/mcp-tools.md does not say that a configured server hides the CAN, power supply and debug tools its "
            "configuration cannot use"
        )


def test_mcp_tools_page_says_the_board_tools_name_the_configured_board() -> None:
    """The three tools that act on the board say they name the configured board and MCU."""
    section = _configured_listing_section(_repository_document(TOOL_INVENTORY_DOCUMENT))
    named = all(f"`{tool}`" in section for tool in ("probe_target", "flash_firmware", "reset_target"))

    if not section or not named or "board" not in section.lower() or "mcu" not in section.lower():
        raise AssertionError(
            "docs/mcp-tools.md does not say that probe_target, flash_firmware and reset_target name the configured "
            "board and MCU"
        )


def test_mcp_tools_page_says_the_server_announces_list_changes() -> None:
    """The page says the server advertises tools.listChanged and sends notifications/tools/list_changed."""
    section = _configured_listing_section(_repository_document(TOOL_INVENTORY_DOCUMENT))

    if not section or "`tools.listChanged`" not in section or "`notifications/tools/list_changed`" not in section:
        raise AssertionError(
            "docs/mcp-tools.md does not say that the server advertises tools.listChanged and sends "
            "notifications/tools/list_changed"
        )


@pytest.mark.parametrize("agent", ["claude-code", "opencode"])
def test_register_agent_mcp_never_repoints_an_operator_owned_absolute_command(
    agent: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    _trusted_test_mcp_command(monkeypatch)
    operator_command = tmp_path / "operator" / "agentic-hil"
    relative_path = Path(".claude.json") if agent == "claude-code" else Path(".config/opencode/opencode.json")
    entry = (
        {"type": "stdio", "command": str(operator_command), "args": ["mcp-stdio"]}
        if agent == "claude-code"
        else {"type": "local", "command": [str(operator_command), "mcp-stdio"], "enabled": True}
    )
    container = "mcpServers" if agent == "claude-code" else "mcp"
    path = home / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = json.dumps({container: {"agentic-hil": entry}})
    path.write_text(existing, encoding="utf-8")

    result = register_agent_mcp(agent)

    # A JSON config carries no managed marker, so an absolute command outside the
    # workspace that is not a trusted launcher belongs to the operator.
    assert result["ok"] is False
    assert result["error_type"] == "mcp_config_conflict"
    assert path.read_text(encoding="utf-8") == existing


@pytest.mark.parametrize(
    ("agent", "relative_path", "document", "entry_path"),
    [
        (
            "claude-code",
            Path(".claude.json"),
            {"keep": 1, "mcpServers": {"agentic-hil": {"type": "stdio", "command": "agentic-hil", "args": ["mcp-stdio"]}}},
            ("mcpServers", "agentic-hil", "command"),
        ),
        (
            "opencode",
            Path(".config/opencode/opencode.json"),
            {"keep": 1, "mcp": {"agentic-hil": {"type": "local", "command": ["uvx", "--from", "agentic-hil", "agentic-hil", "mcp-stdio"], "enabled": True}}},
            ("mcp", "agentic-hil", "command"),
        ),
    ],
)
def test_register_agent_mcp_migrates_recognized_legacy_json_entry(
    agent: str,
    relative_path: Path,
    document: dict,
    entry_path: tuple[str, str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    command = _trusted_test_mcp_command(monkeypatch)
    path = home / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")

    result = register_agent_mcp(agent)

    assert result["ok"] is True
    assert result["migrated"] is True
    migrated = json.loads(path.read_text(encoding="utf-8"))
    value = migrated[entry_path[0]][entry_path[1]][entry_path[2]]
    assert value == command or value == [command, "mcp-stdio"]
    assert migrated["keep"] == 1


@pytest.mark.parametrize(
    ("agent", "relative_path", "container"),
    [
        ("claude-code", Path(".claude.json"), "mcpServers"),
        ("opencode", Path(".config/opencode/opencode.json"), "mcp"),
    ],
)
def test_register_agent_mcp_migrates_managed_workspace_command_without_force(
    agent: str,
    relative_path: Path,
    container: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    command = _trusted_test_mcp_command(monkeypatch)
    stale = str(workspace / "old-venv" / "agentic-hil")
    entry = (
        {"type": "stdio", "command": stale, "args": ["mcp-stdio"]}
        if agent == "claude-code"
        else {"type": "local", "command": [stale, "mcp-stdio"], "enabled": True}
    )
    path = home / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({container: {"agentic-hil": entry}}), encoding="utf-8")

    result = register_agent_mcp(agent)

    assert result["ok"] is True
    assert result["migrated"] is True
    migrated = json.loads(path.read_text(encoding="utf-8"))[container]["agentic-hil"]["command"]
    assert migrated == command or migrated == [command, "mcp-stdio"]


def test_register_agent_mcp_rejects_non_absolute_injected_command(tmp_path: Path) -> None:
    def check_row(_workspace, monkeypatch, command: str) -> None:
        path = Path.home() / ".claude.json"

        with pytest.raises(ConfigError) as excinfo:
            register_agent_mcp("claude-code", command=command)

        assert excinfo.value.error_type == "mcp_command_untrusted"
        assert not path.exists()

    rows = parameter_rows(["agentic-hil", "bin/agentic-hil", "uvx"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_register_agent_mcp_rejects_workspace_injected_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    command = workspace / "agentic-hil"

    with pytest.raises(ConfigError) as excinfo:
        register_agent_mcp("claude-code", command=str(command))

    assert excinfo.value.error_type == "mcp_command_untrusted"
    assert not (Path.home() / ".claude.json").exists()


def test_register_agent_mcp_rejects_temp_and_uv_cache_injected_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # From the temporary root this process actually names, not from `tmp_path`:
    # what makes the first command untrusted is that it is in temporary storage,
    # and tmp_path is only in temporary storage while nobody has moved
    # `--basetemp`. The file need not exist; the refusal is about where it is.
    temp_command = Path(tempfile.gettempdir()) / "agentic-hil"
    uv_cache = Path.home() / "uv-cache"
    monkeypatch.setenv("UV_CACHE_DIR", str(uv_cache))

    for command in (temp_command, uv_cache / "archive" / "agentic-hil"):
        with pytest.raises(ConfigError) as excinfo:
            register_agent_mcp("claude-code", command=str(command))
        assert excinfo.value.error_type == "mcp_command_untrusted"

    assert not (Path.home() / ".claude.json").exists()


def test_default_mcp_path_is_written_when_the_working_directory_is_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The registration's own home is not a workspace it has to stay out of.

    The check that keeps user-level files out of a repository read the working
    directory as the repository, so standing in the home directory made
    `~/.claude.json` "inside the workspace" and refused the one place that file
    is supposed to be. (#235)
    """
    monkeypatch.chdir(Path.home())

    result = register_agent_mcp("claude-code", command=str(trusted_launcher()))

    assert result["ok"] is True, result
    assert (Path.home() / ".claude.json").is_file()


def test_default_skill_path_is_rejected_from_a_workspace_below_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Home and the directories above it are the whole of the exception.

    The boundary collapses only where it would otherwise swallow the home
    directory whole. A working directory below home is a project like any other,
    and a user-level target inside its tree is still refused.
    """
    inside = Path.home() / ".claude"
    inside.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(inside)

    with pytest.raises(ConfigError) as excinfo:
        install_skill("claude-code")

    assert excinfo.value.error_type == "unsafe_configured_path"
    assert not _claude_skill_path().exists()


def test_the_pinned_launcher_may_live_in_the_directory_the_command_runs_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """uv and pipx install the launcher under home, and home is where it is typed.

    The launcher trust check draws its boundary at the working directory too, so
    from home the copy `install.sh` had just written to `~/.local/bin` was
    refused for coming "from the workspace" and the registration had nothing
    left to register. A launcher inside a real project workspace stays refused,
    which `test_register_agent_mcp_rejects_workspace_injected_command` pins. (#235)
    """
    launcher = trusted_launcher()
    home = launcher.parent.parent
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(home)
    monkeypatch.setattr("agentic_hil.cli._mcp_command_candidates", lambda: [str(launcher)])

    assert mcp_server_command() == str(launcher)


def test_register_agent_mcp_rejects_hardlinked_user_config_without_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolated_workspace(tmp_path, monkeypatch)
    home = _isolated_home(tmp_path, monkeypatch)
    path = home / ".claude.json"
    victim = home / "victim.json"
    existing = '{"mcpServers": {"custom": {}}}'
    victim.write_text(existing, encoding="utf-8")
    try:
        os.link(victim, path)
    except OSError as error:
        pytest.skip(f"hardlinks unavailable: {error}")

    with pytest.raises(ConfigError) as excinfo:
        register_agent_mcp("claude-code", command=str(trusted_launcher()))

    assert excinfo.value.error_type == "unsafe_configured_path"
    assert victim.read_text(encoding="utf-8") == existing


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher symlink contract")
def test_vetted_persistent_executable_accepts_safe_pipx_style_symlink(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    launcher_dir = tmp_path / "home" / ".local" / "bin"
    target_dir = tmp_path / "home" / ".local" / "share" / "pipx" / "venvs" / "agentic-hil" / "bin"
    workspace.mkdir()
    launcher_dir.mkdir(parents=True)
    target_dir.mkdir(parents=True)
    target = target_dir / "agentic-hil"
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o700)
    launcher = launcher_dir / "agentic-hil"
    launcher.symlink_to(target)

    assert vetted_persistent_executable(launcher, workspace=workspace) == str(launcher)


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher symlink contract")
@pytest.mark.parametrize("forbidden_kind", ["workspace", "cache"])
def test_vetted_persistent_executable_rejects_symlink_target_in_forbidden_root(
    forbidden_kind: str,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    cache = tmp_path / "uv-cache"
    launcher_dir = tmp_path / "home" / ".local" / "bin"
    workspace.mkdir()
    cache.mkdir()
    launcher_dir.mkdir(parents=True)
    forbidden_root = workspace if forbidden_kind == "workspace" else cache
    target = forbidden_root / "agentic-hil"
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o700)
    launcher = launcher_dir / "agentic-hil"
    launcher.symlink_to(target)

    with pytest.raises(ConfigError) as excinfo:
        vetted_persistent_executable(launcher, workspace=workspace, disallowed_roots=[cache])

    assert excinfo.value.error_type == "mcp_command_untrusted"


def _directory_stat(mode: int, uid: int) -> SimpleNamespace:
    """A stat of an opened directory, as the POSIX ancestor walk sees one.

    The walk itself cannot run on Windows (it needs `os.geteuid`, `O_DIRECTORY`
    and `dir_fd`), so the decision it makes per component is a named function
    and this is what that function is asked about, on every host.
    """
    return SimpleNamespace(st_mode=stat.S_IFDIR | mode, st_uid=uid)


def _file_stat(mode: int, uid: int, gid: int) -> SimpleNamespace:
    """A stat of an opened launcher, as the POSIX executable check sees one."""
    return SimpleNamespace(st_mode=stat.S_IFREG | mode, st_uid=uid, st_gid=gid)


def _identity_database(
    monkeypatch: pytest.MonkeyPatch,
    *,
    users: dict[int, tuple[str, int]],
    groups: dict[int, tuple[str, int, list[str]]],
) -> None:
    """Put a passwd and group database this test states in front of the rule.

    The private-group rule reads `pwd` and `grp` as module attributes of
    `agentic_hil.config`, so a whole host's identity layout can be stated here
    and answered identically on every platform, Windows included, where neither
    module exists and the POSIX walk that consults them never runs. `users` maps
    a uid to (name, primary gid) and `groups` maps a gid to (name, gid, other
    members); an id neither one holds raises `KeyError`, exactly as the real
    databases do for an account that has been deleted.

    `getpwall` answers the whole of `users`, because the rule enumerates the
    passwd database to find a second account sharing a primary gid -- a member no
    group's `gr_mem` ever lists -- so a host with two such accounts has to be
    stateable here too.
    """

    def getpwuid(uid: int) -> SimpleNamespace:
        name, primary = users[uid]
        return SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=primary)

    def getpwall() -> list[SimpleNamespace]:
        return [SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=primary) for uid, (name, primary) in users.items()]

    def getgrgid(gid: int) -> SimpleNamespace:
        name, own, members = groups[gid]
        return SimpleNamespace(gr_name=name, gr_gid=own, gr_mem=list(members))

    monkeypatch.setattr("agentic_hil.config.pwd", SimpleNamespace(getpwuid=getpwuid, getpwall=getpwall))
    monkeypatch.setattr("agentic_hil.config.grp", SimpleNamespace(getgrgid=getgrgid))


# The host the refusal was reported from: a stock Ubuntu 24.04 profile after
# `uv tool install "agentic-hil[can]"`, umask 0002, `alice` uid 1001 with the
# private group `alice` gid 1001, and every directory and the console script
# itself left group-writable by it, which is what that umask produces.
UBUNTU_USERS = {1001: ("alice", 1001)}
UBUNTU_GROUPS = {1001: ("alice", 1001, [])}


def test_a_launcher_ancestor_is_no_longer_untrusted_for_who_else_may_write_it(tmp_path: Path) -> None:
    """The refusal that made an ordinary user-local installation unregisterable.

    `~` or `~/.local` at `0775` is what a distribution combining `umask 002`
    with per-user groups produces, and the ancestor walk refused every one of
    them: on such a host `mcp-config` rejected every candidate and then
    recommended installing with the user-level tool installer that had written
    the layout it was refusing. Group and other write are no longer read, sticky
    or not, at any depth: the same detect-rather-than-prevent line Windows has
    held since its ACL walk was removed in 0.8.0.
    """

    def check_row(_workspace, _patch, final: bool, mode: int) -> None:
        assert untrusted_launcher_directory(_directory_stat(mode, 1000), final=final, trusted_uids=frozenset({0, 1000})) is None

    rows = combine_parameter_rows(
        parameter_rows([True, False], ids=['True', 'False']),
        parameter_rows([0o775, 0o777, 0o1777, 0o755], ids=['509', '511', '1023', '493']),
    )
    check_parameter_rows(tmp_path, rows, check_row)


def test_the_launchers_own_parent_must_still_belong_to_root_or_this_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """What survives the removal: identity, not permissions.

    A directory a third account owns can have the validated file renamed out of
    it between the check and the registration, and no mode expresses that. Only
    the launcher's own parent is asked: an ancestor further up owned by another
    user is how every `/home/<user>` chain looks.

    The refusal names the account. "Owned by another user" told a person that
    something was wrong and not whose directory to go and look at, and a chain
    can only be fixed by whoever the answer names.
    """
    _identity_database(monkeypatch, users={4242: ("deploy", 4242)}, groups={4242: ("deploy", 4242, [])})
    foreign = _directory_stat(0o755, 4242)
    trusted = frozenset({0, 1000})

    assert untrusted_launcher_directory(foreign, final=True, trusted_uids=trusted) == "owned by deploy"
    assert untrusted_launcher_directory(foreign, final=False, trusted_uids=trusted) is None
    assert untrusted_launcher_directory(_directory_stat(0o755, 0), final=True, trusted_uids=trusted) is None


def test_an_owner_no_passwd_database_can_name_is_still_reported_by_its_number(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deleted account and a host with no passwd module answer the same way.

    Naming the owner may not become a way for the refusal to stop arriving. The
    number is worth less than a name and more than the phrase it replaced, and a
    lookup that raises must not turn a refusal into an exception.
    """
    _identity_database(monkeypatch, users={}, groups={})

    assert untrusted_launcher_directory(_directory_stat(0o755, 4242), final=True, trusted_uids=frozenset({0, 1000})) == "owned by uid 4242"

    monkeypatch.setattr("agentic_hil.config.pwd", None)

    assert untrusted_launcher_directory(_directory_stat(0o755, 4242), final=True, trusted_uids=frozenset({0, 1000})) == "owned by uid 4242"


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes; the walk this exercises is POSIX-only")
def test_a_umask_002_home_registers_its_launcher(tmp_path: Path) -> None:
    """The reported case, end to end, through the walk itself.

    Reported twice from a normally installed, non-editable installation: every
    ancestor group-writable, the launcher itself as an installer writes it.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    launcher = tmp_path / "home" / ".local" / "bin" / "agentic-hil"
    launcher.parent.mkdir(parents=True)
    for directory in (tmp_path / "home", tmp_path / "home" / ".local", launcher.parent):
        directory.chmod(0o775)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)

    assert vetted_persistent_executable(launcher, workspace=workspace) == str(launcher)
    # Untouched: this validates, it does not repair. Smoothing is a separate
    # call an operator's `setup` makes, and it is the only thing that chmods.
    assert stat.S_IMODE((tmp_path / "home").stat().st_mode) == 0o775


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes; the walk this exercises is POSIX-only")
def test_the_launcher_file_itself_may_still_not_be_writable_by_others(tmp_path: Path) -> None:
    """The ancestors stopped being read; the executable did not.

    It is the object that gets run under the hardware gate, so who may rewrite
    it is the one permission question still worth refusing on. The refusal
    carries the failing condition, the path it failed on, and the mode and owner
    it read, because a caller who is told only that the file is untrusted has to
    go and stat it to learn why.

    World write is the example here rather than the 0775 this used to use: group
    write through the owner's own private group is one principal, the owner, and
    is now trusted, so 0775 is a different answer on a Debian-family host than
    on one whose accounts share a group. World write is somebody else on every
    host there is, which is what makes it the condition this can assert on any
    of them.

    Runs as root too: what refuses here is the mode this code reads, not the
    mode the kernel would enforce against the caller.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    launcher = tmp_path / "home" / ".local" / "bin" / "agentic-hil"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o777)

    with pytest.raises(ConfigError) as refused:
        vetted_persistent_executable(launcher, workspace=workspace)

    assert refused.value.error_type == "mcp_command_untrusted"
    assert refused.value.details["mode"] == "0777"
    assert refused.value.details["uid"] == os.geteuid()
    assert refused.value.details["untrusted_because"] == "world-writable"
    # The condition and the path element it failed on, in the sentence itself:
    # one launcher chain holds several objects and only one of them is wrong.
    assert "is world-writable" in refused.value.summary
    assert str(launcher) in refused.value.summary


def test_a_launcher_group_writable_by_its_owners_private_group_is_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reported refusal, at the rule that made it.

    Debian and Ubuntu give every account a group of its own and ship
    `umask 0002`, so everything a user writes is group-writable by a group whose
    only member is that user. Write access there is write access for exactly one
    principal, the owner, and refusing it rejected the installation this
    project's own installer produces on every Debian-family host with default
    settings.
    """
    _identity_database(monkeypatch, users=UBUNTU_USERS, groups=UBUNTU_GROUPS)

    assert untrusted_launcher_file(_file_stat(0o775, 1001, 1001), trusted_uids=frozenset({0, 1001})) is None
    assert is_user_private_group(1001, 1001) is True


def test_a_group_that_holds_a_second_account_is_not_a_private_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """One added member is one more principal, and the relaxation is gone.

    Whether the group carries the owner's name and gid says nothing on its own:
    `usermod -aG alice ci` leaves both intact and hands the build account write
    access to everything the umask made group-writable. The member list is what
    decides it, and the owner's own name in it is not a second member.
    """
    _identity_database(monkeypatch, users=UBUNTU_USERS, groups={1001: ("alice", 1001, ["ci"])})

    assert is_user_private_group(1001, 1001) is False
    assert untrusted_launcher_file(_file_stat(0o775, 1001, 1001), trusted_uids=frozenset({0, 1001})) == "group-writable by group alice, which is not your private group"

    _identity_database(monkeypatch, users=UBUNTU_USERS, groups={1001: ("alice", 1001, ["alice"])})

    assert is_user_private_group(1001, 1001) is True


def test_a_foreign_group_writable_launcher_stays_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other two conditions, each one alone enough to keep the refusal.

    A group named after somebody else is the ordinary shared group. A group
    carrying the owner's name that is not the owner's primary group is the case
    a name comparison on its own would have waved through, and it is the one an
    administrator creates by hand. A shared group that *is* the owner's primary
    group is the case the member list alone would have waved through, because an
    account whose primary group this is holds it without being listed in it:
    only the name separates such a group from a private one.
    """
    _identity_database(
        monkeypatch,
        users=UBUNTU_USERS,
        groups={50: ("staff", 50, ["alice", "ci"]), 1001: ("alice", 1001, []), 2001: ("alice", 2001, [])},
    )

    assert untrusted_launcher_file(_file_stat(0o775, 1001, 50), trusted_uids=frozenset({0, 1001})) == "group-writable by group staff, which is not your private group"
    assert untrusted_launcher_file(_file_stat(0o775, 1001, 2001), trusted_uids=frozenset({0, 1001})) == "group-writable by group alice, which is not your private group"
    assert is_user_private_group(1001, 2001) is False

    _identity_database(monkeypatch, users={1001: ("alice", 3001)}, groups={3001: ("developers", 3001, [])})

    assert is_user_private_group(1001, 3001) is False
    assert untrusted_launcher_file(_file_stat(0o775, 1001, 3001), trusted_uids=frozenset({0, 1001})) == "group-writable by group developers, which is not your private group"


def test_a_second_account_with_the_same_primary_gid_is_not_a_private_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """The member `gr_mem` never lists: a second account's own login group.

    `gr_mem` carries supplementary members only, so an account whose *primary*
    gid is this group does not appear in it. Two accounts sharing gid 1000 as
    their login group -- `alice` and `bob` here, with an empty member list --
    left the name, the gid and the member-list checks all satisfied, and the
    relaxation trusted a `0775` file `alice` wrote that `bob` could rewrite. The
    passwd database is enumerated for exactly this: a second account naming the
    gid as its primary makes the group foreign, the same as a named supplementary
    member does.
    """
    _identity_database(
        monkeypatch,
        users={1000: ("alice", 1000), 1001: ("bob", 1000)},
        groups={1000: ("alice", 1000, [])},
    )

    assert is_user_private_group(1000, 1000) is False
    assert untrusted_launcher_file(_file_stat(0o775, 1000, 1000), trusted_uids=frozenset({0, 1000})) == "group-writable by group alice, which is not your private group"

    # And with `bob` gone from the passwd database, the very same group is the
    # private group it always was: the enumeration is what decides it, not the
    # name or the gid.
    _identity_database(monkeypatch, users={1000: ("alice", 1000)}, groups={1000: ("alice", 1000, [])})

    assert is_user_private_group(1000, 1000) is True


def test_a_passwd_source_that_will_not_enumerate_leaves_group_write_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed where membership cannot be established, not just where it is unknown.

    A `getpwuid` that answers for the owner beside a `getpwall` that raises (or
    one that returns a set the owner is not even in, which is what an NSS source
    declining enumeration looks like) cannot rule out a second account on the
    gid. Reading that absence as "no other member" is the widening the whole rule
    refuses, so both shapes keep the launcher refused.
    """
    owner = SimpleNamespace(pw_name="alice", pw_uid=1001, pw_gid=1001)

    def raising_getpwall() -> list[SimpleNamespace]:
        raise OSError("this NSS source does not enumerate")

    monkeypatch.setattr(
        "agentic_hil.config.pwd",
        SimpleNamespace(getpwuid=lambda uid: owner, getpwall=raising_getpwall),
    )
    monkeypatch.setattr("agentic_hil.config.grp", SimpleNamespace(getgrgid=lambda gid: SimpleNamespace(gr_name="alice", gr_gid=1001, gr_mem=[])))

    assert is_user_private_group(1001, 1001) is False

    # An enumeration that comes back without the owner it just resolved is
    # incomplete by construction, and is refused rather than read as empty.
    monkeypatch.setattr(
        "agentic_hil.config.pwd",
        SimpleNamespace(getpwuid=lambda uid: owner, getpwall=lambda: []),
    )

    assert is_user_private_group(1001, 1001) is False


def test_a_world_writable_launcher_stays_refused_whatever_its_group_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """World write is somebody else by definition, and it is asked first.

    A private group does not make `0777` safe: the relaxation is about who the
    group is, and the other bits are a second writer no identity database can
    talk out of the mode.
    """
    _identity_database(monkeypatch, users=UBUNTU_USERS, groups=UBUNTU_GROUPS)

    assert untrusted_launcher_file(_file_stat(0o777, 1001, 1001), trusted_uids=frozenset({0, 1001})) == "world-writable"
    assert untrusted_launcher_file(_file_stat(0o707, 1001, 1001), trusted_uids=frozenset({0, 1001})) == "world-writable"


def test_a_launcher_owned_by_another_account_stays_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ownership is asked before any mode, and the answer names the account.

    A file a third account owns can be rewritten by that account whatever its
    mode says, so the private-group relaxation never reaches it.
    """
    _identity_database(monkeypatch, users={4242: ("deploy", 4242), 1001: ("alice", 1001)}, groups={4242: ("deploy", 4242, [])})

    assert untrusted_launcher_file(_file_stat(0o755, 4242, 4242), trusted_uids=frozenset({0, 1001})) == "owned by deploy"


def test_a_launcher_that_is_not_executable_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The neighbour the relaxation must not carry with it.

    A private-group-writable file with no execute bit is trusted and unusable,
    and it is named as what it is rather than folded into the writability
    answer.
    """
    _identity_database(monkeypatch, users=UBUNTU_USERS, groups=UBUNTU_GROUPS)

    assert untrusted_launcher_file(_file_stat(0o664, 1001, 1001), trusted_uids=frozenset({0, 1001})) == "not executable"


def test_no_identity_database_leaves_group_write_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows, and any host whose databases cannot answer, are unchanged.

    The relaxation rests on being able to confirm that the group holds nobody
    but the owner. Where that cannot be confirmed the old refusal stands, which
    is what "on platforms without them, behaviour is unchanged" has to mean for
    a rule that decides who may rewrite the program behind the hardware gate.
    """
    monkeypatch.setattr("agentic_hil.config.pwd", None)
    monkeypatch.setattr("agentic_hil.config.grp", None)

    assert is_user_private_group(1001, 1001) is False
    assert untrusted_launcher_file(_file_stat(0o775, 1001, 1001), trusted_uids=frozenset({0, 1001})) == "group-writable by group gid 1001, which is not your private group"

    _identity_database(monkeypatch, users={}, groups={})

    assert is_user_private_group(1001, 1001) is False


def test_the_reported_uv_tool_installation_on_ubuntu_is_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The record this was reported from, element by element.

    A stock Ubuntu 24.04 profile after `uv tool install "agentic-hil[can]"`:
    `alice` uid 1001 with the private group `alice` gid 1001, umask 0002, both
    directories and the console script left `drwxrwxr-x` / `-rwxrwxr-x` by it.
    `agentic-hil doctor` refused both candidates and then recommended the
    installer that had just written them, so `agentic-hil setup --agent <agent>`
    had nothing left to register on a Debian-family host with default settings.

    Host-independent on purpose: the directories and the file are stated as the
    listing recorded them rather than created, so the case is answered the same
    way on Windows, where the walk cannot run at all.
    """
    _identity_database(monkeypatch, users=UBUNTU_USERS, groups=UBUNTU_GROUPS)
    trusted = frozenset({0, 1001})

    # drwxrwxr-x alice alice: ~/.local/bin and the uv tool's own bin directory.
    for final in (True, False):
        assert untrusted_launcher_directory(_directory_stat(0o775, 1001), final=final, trusted_uids=trusted) is None
    # -rwxrwxr-x alice alice: the console script the launcher symlink resolves to.
    assert untrusted_launcher_file(_file_stat(0o775, 1001, 1001), trusted_uids=trusted) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes and symlinks; the walk this exercises is POSIX-only")
def test_a_uv_tool_layout_under_a_private_group_registers_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same record through the real walk, symlink and all.

    `~/.local/bin/agentic-hil` is a symlink into the uv tool directory, so the
    chain the check reads is two directory walks and one console script, and the
    file it actually judges is the symlink's target. The identity database is
    stated because the running account's real group is whatever this host gives
    it; the modes, the layout and the symlink are real.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    target = home / ".local" / "share" / "uv" / "tools" / "agentic-hil" / "bin" / "agentic-hil"
    launcher = home / ".local" / "bin" / "agentic-hil"
    target.parent.mkdir(parents=True)
    launcher.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o775)
    launcher.symlink_to(target)
    for directory in (home, home / ".local", launcher.parent, target.parent):
        directory.chmod(0o775)
    owned = target.stat()
    _identity_database(
        monkeypatch,
        users={owned.st_uid: ("alice", owned.st_gid)},
        groups={owned.st_gid: ("alice", owned.st_gid, [])},
    )

    assert vetted_persistent_executable(launcher, workspace=workspace) == str(launcher)
    # This validates, it does not repair: the layout the installer wrote is the
    # layout that stays on disk.
    assert stat.S_IMODE(target.stat().st_mode) == 0o775


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission smoothing")
def test_smoothing_leaves_a_private_group_layout_as_it_stands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The layout the trust check accepts is the layout that stays on disk.

    A default Debian or Ubuntu `umask 0002` writes the console script
    `-rwxrwxr-x` and its directories `drwxrwxr-x`, group-writable through the
    owner's own private group. The check registers that script as it stands and
    has read no directory's mode since #143, so `setup` has nothing to tighten:
    a chmod here would change an operator's tree for no refusal it prevents."""
    home = tmp_path / "home"
    launcher = home / ".local" / "bin" / "agentic-hil"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o775)
    chain = (launcher.parent, home / ".local", home)
    for directory in chain:
        directory.chmod(0o775)
    owned = launcher.stat()
    _identity_database(
        monkeypatch,
        users={owned.st_uid: ("alice", owned.st_gid)},
        groups={owned.st_gid: ("alice", owned.st_gid, [])},
    )
    monkeypatch.setattr("agentic_hil.cli._mcp_command_candidates", lambda: [str(launcher)])

    assert _smooth_user_permissions() == []
    assert stat.S_IMODE(launcher.stat().st_mode) == 0o775
    for directory in chain:
        assert stat.S_IMODE(directory.stat().st_mode) == 0o775, directory


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission smoothing")
def test_smoothing_tightens_the_launcher_the_check_refuses_and_nothing_else(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One mode is still read, so one file is smoothed.

    `vetted_persistent_executable` refuses a launcher that a group other than
    the owner's private group may write, and it is the last check that reads a
    POSIX mode at all. That file loses group and other write so it can still be
    registered; the directories above it and a sibling of the chain keep theirs,
    because nothing refuses them for it."""
    profile = tmp_path / "profile"
    launcher = profile / ".local" / "bin" / "agentic-hil"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o775)
    chain = (launcher.parent, profile / ".local", profile)
    for directory in chain:
        directory.chmod(0o775)
    elsewhere = profile / ".config" / "agentic-hil"
    elsewhere.mkdir(parents=True)
    elsewhere.chmod(0o775)
    owned = launcher.stat()
    # A group carrying another name is nobody's private group.
    _identity_database(
        monkeypatch,
        users={owned.st_uid: ("alice", owned.st_gid)},
        groups={owned.st_gid: ("staff", owned.st_gid, [])},
    )
    monkeypatch.setattr("agentic_hil.cli._mcp_command_candidates", lambda: [str(launcher)])

    assert _smooth_user_permissions() == [f"removed group/other write on {launcher}"]
    assert stat.S_IMODE(launcher.stat().st_mode) == 0o755
    for directory in (*chain, elsewhere):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o775, directory


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission smoothing and symlinks")
def test_smoothing_removes_world_write_from_the_target_and_never_through_the_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """World write is refused whatever the group says, so it goes, from the
    script the launcher symlink resolves to; the link itself is never chmod-ed
    through, and the directory it sits in keeps its mode."""
    target = tmp_path / "tools" / "agentic-hil" / "bin" / "agentic-hil"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o777)
    link = tmp_path / "bin" / "agentic-hil"
    link.parent.mkdir()
    link.parent.chmod(0o775)
    link.symlink_to(target)
    owned = target.stat()
    _identity_database(
        monkeypatch,
        users={owned.st_uid: ("alice", owned.st_gid)},
        groups={owned.st_gid: ("alice", owned.st_gid, [])},
    )

    assert tighten_launcher_write_access(link) == []
    assert stat.S_IMODE(target.stat().st_mode) == 0o777

    monkeypatch.setattr("agentic_hil.cli._mcp_command_candidates", lambda: [str(link)])

    assert _smooth_user_permissions() == [f"removed group/other write on {Path(os.path.realpath(target))}"]
    assert stat.S_IMODE(target.stat().st_mode) == 0o755
    assert stat.S_IMODE(link.parent.stat().st_mode) == 0o775


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_setup_leaves_configured_path_modes_exactly_as_it_found_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_config_environment: Path,
) -> None:
    """An operator's group-writable tree survives `setup`.

    `init`/`setup` used to chmod group/other write off every user-owned ancestor
    of `state_root`, the authoritative config and the agent's policy file,
    because the configured-path trust check refused those directories for their
    mode. That check was removed whole and the mutation outlived
    it, invisible on Windows, where the tightening is a no-op, and a real loss
    of access on POSIX for a validator that no longer exists. Setup succeeds on
    the same tree it used to rewrite, and rewrites none of it."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _trusted_test_mcp_command(monkeypatch)

    home = Path.home()
    state_parent = user_state_root().parent
    state_parent.mkdir(parents=True, exist_ok=True)
    config_home = isolated_config_environment
    config_home.mkdir(parents=True, exist_ok=True)
    writable = [home, config_home, state_parent]
    for directory in writable:
        directory.chmod(0o775)
    before = {directory: stat.S_IMODE(directory.stat().st_mode) for directory in writable}
    assert all(mode & 0o020 for mode in before.values())

    result = setup_project(agent="codex")

    assert result["ok"] is True, result
    assert result["steps"]["mcp_config"]["ok"] is True
    assert result["permission_changes"] == []
    for directory, mode in before.items():
        assert stat.S_IMODE(directory.stat().st_mode) == mode, f"{directory} was chmod-ed by setup"
    # The registration landed in the user-level config, never the repo.
    assert (home / ".codex" / "config.toml").is_file()
    assert not (workspace / ".mcp.json").exists()


def test_mcp_stdio_serves_a_workspace_that_has_no_config_yet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing configuration used to end the server before it started.

    That left an agent holding config_file_not_found with no route that did not
    involve a person at a terminal. The server now starts bound to the workspace,
    every hardware tool answers with the same error type, and the answer names
    the one tool that can do something about it."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    served: dict = {}

    def fake_server(config, *args, **kwargs):
        served["config"] = config
        served["tools"] = kwargs.get("tools")
        return 0

    monkeypatch.setattr("agentic_hil.cli.run_stdio_server", fake_server)

    assert entrypoint(["mcp-stdio"]) == 0
    assert served["config"] is None
    service = served["tools"]
    assert isinstance(service, UnprovisionedToolService)
    assert service.workspace == workspace.resolve()

    refused = service.call("probe_target", {})

    assert refused["error_type"] == "config_file_not_found"
    assert "project_config_create" in refused["next_step"]


def test_mcp_stdio_passes_authoritative_config_to_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(
        workspace, monkeypatch, permissions={"allow_probe": False}
    )
    monkeypatch.delenv("AGENTIC_HIL_CONFIG")
    received: dict = {}

    def fake_server(config):
        received["config"] = config
        return 0

    monkeypatch.chdir(workspace)
    monkeypatch.setattr("agentic_hil.cli.run_stdio_server", fake_server)

    exit_code = entrypoint(["mcp-stdio"])

    assert exit_code == 0
    assert received["config"].config_path == str(config_path.resolve())
    assert received["config"].debuggers["dut"].permissions.allow_probe is False


def test_doctor_succeeds_when_debugger_check_is_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(workspace, monkeypatch, permissions={})
    monkeypatch.chdir(workspace)

    result = doctor()

    assert result["ok"] is True
    assert result["debugger"]["skipped"] is True
    assert result["config_path"] == str(config_path.resolve())


def test_doctor_closes_tool_service_after_debugger_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    write_authoritative_config(workspace, monkeypatch)
    lifecycle: list[str] = []

    class DoctorService:
        def __init__(self, config, frontend: str) -> None:
            assert frontend == "doctor"
            lifecycle.append("created")

        def call(self, name: str) -> dict:
            assert name == "debugger_info"
            lifecycle.append("called")
            return {"ok": True}

        def close(self) -> None:
            lifecycle.append("closed")

    monkeypatch.chdir(workspace)
    monkeypatch.setattr("agentic_hil.cli.AgenticHILToolService", DoctorService)

    result = doctor()

    assert result["ok"] is True
    assert lifecycle == ["created", "called", "closed"]


def test_com_stdio_uses_authoritative_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(
        workspace,
        monkeypatch,
        com_ports_yaml='com_ports:\n  dut_uart:\n    device: "COM_TEST"\n',
    )
    received: dict = {}

    def fake_com_stdio(config, port_id, **kwargs):
        received["config"] = config
        received["port_id"] = port_id
        return 0

    monkeypatch.chdir(workspace)
    monkeypatch.setattr("agentic_hil.cli.run_com_stdio", fake_com_stdio)

    exit_code = entrypoint(["com-stdio", "--port", "dut_uart"])

    assert exit_code == 0
    assert received["config"].config_path == str(config_path.resolve())
    assert received["port_id"] == "dut_uart"


def test_config_loads_defaults(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path)))
    assert config.target.name == "example-target"
    assert config.debugger.probe_id is None
    assert config.artifacts.allowed_extensions == [".elf", ".hex", ".bin"]
    assert config.can_buses == {}
    assert config.debugger_id == "dut"
    assert config.debuggers["dut"].permissions.allow_flash is True


def test_tool_service_keeps_startup_config_when_file_becomes_invalid(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)
    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        config_path.write_text("debuggers: [invalid\n", encoding="utf-8")
        result = service.call("probe_target")
    finally:
        service.close()

    assert result["ok"] is True


def test_mcp_lists_configured_socketcan_buses_without_opening_hardware(tmp_path: Path) -> None:
    config = load_config(
        str(
            write_config(
                tmp_path,
                can_buses_yaml='''can_buses:
  dut_can:
    adapter: "socketcan"
    channel: "can0"
    bitrate: 500000
''',
            )
        ),
    )
    service = AgenticHILToolService(config)
    try:
        listed = mcp_tool_call(service, "can_buses_list")
    finally:
        service.close()
    assert listed["ok"] is True
    assert listed["buses"]["dut_can"]["adapter"] == "socketcan"
    assert "socketcan" in listed["supported_adapters"]


def test_openocd_passes_configured_probe_id(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path, probe_id="STLINK123")))
    service = AgenticHILToolService(config)
    try:
        probe = mcp_tool_call(service, "probe_target")
    finally:
        service.close()
    assert probe["ok"] is True
    log_text = (tmp_path / probe["log_path"]).read_text(encoding="utf-8")
    assert "adapter serial STLINK123" in log_text


def test_openocd_probe_listing_reads_the_hosts_usb_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The refusal an OpenOCD bench got where TROUBLESHOOTING sends it (#432).

    `Refused: not_supported, OpenOCD cannot enumerate all connected probe IDs`
    was the whole answer on a configured `type: openocd` bench, and section 4
    names this command as the way an OpenOCD reader finds a probe. It is also
    the one thing this project already knew how to do: bootstrap discovery has
    read ST-Link serials out of the host's USB descriptors since #423, and the
    serial the caller wanted was in `agentic-hil com-ports` all along. The
    configured backend now reads the same inventory and says which enumeration
    answered.
    """
    monkeypatch.setattr(
        "agentic_hil.backends.openocd.list_available_com_ports",
        lambda tool: {"ok": True, "tool": tool, "ports": [NUCLEO_VCP_PORT, {"device": "/dev/ttyS0", "name": "ttyS0"}]},
    )
    service = AgenticHILToolService(load_config(str(write_config(tmp_path))))
    try:
        result = mcp_tool_call(service, "debugger_probes_list")
    finally:
        service.close()

    assert result["ok"] is True, result
    assert result["backend"] == "openocd"
    assert result["discovered_by"] == "usb_serial_inventory"
    assert result["probes"] == [{"probe_id": NUCLEO_VCP_PORT["serial_number"]}]
    # The port the id was read out of, so an empty listing beside a visible
    # ST-Link cannot be reported as "no probe attached".
    assert result["stlink_ports"][0]["device"] == NUCLEO_VCP_PORT["device"]
    # Finding a probe does not make the count authoritative: the enumeration
    # still sees an ST-Link only through its VCP, so a VCP-less probe beside this
    # one would be missed. The listing is reported incomplete either way.
    assert result["complete"] is False
    # Nothing was said to a board to answer this.
    assert result["target_contacted"] is False
    assert result["hardware_state"] == "unchanged"


def test_openocd_probe_listing_is_never_authoritative_on_a_serial_bus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A VCP-backed probe does not close the blind spot (round 1, finding 1).

    The serial inventory reaches an ST-Link only through the virtual COM port a
    V2-1 or a V3 publishes. On a mixed bench -- one V2-1/V3 exposing a VCP and
    one standalone ST-LINK/V2 that exposes none -- the second probe is invisible
    to `serial.tools.list_ports.comports()` and so cannot be put in this
    inventory at all. The one that is seen must therefore not be reported as a
    finished count: `complete` stays false and the summary says the listing is
    not necessarily every probe connected, so a caller never treats `len(probes)`
    as authoritative and misses the probe this enumeration could not observe.
    """
    monkeypatch.setattr(
        "agentic_hil.backends.openocd.list_available_com_ports",
        lambda tool: {"ok": True, "tool": tool, "ports": [NUCLEO_VCP_PORT]},
    )
    service = AgenticHILToolService(load_config(str(write_config(tmp_path))))
    try:
        result = mcp_tool_call(service, "debugger_probes_list")
    finally:
        service.close()

    # The visible VCP-backed probe is listed...
    assert result["ok"] is True, result
    assert result["probes"] == [{"probe_id": NUCLEO_VCP_PORT["serial_number"]}]
    # ...but the count is not authoritative, because a VCP-less probe beside it
    # would never enter the inventory this reads.
    assert result["complete"] is False
    assert "not necessarily every probe connected" in result["summary"]
    assert "ST-LINK/V2" in result["summary"]
    assert result["target_contacted"] is False
    assert result["hardware_state"] == "unchanged"


def test_openocd_probe_listing_does_not_read_a_vcp_less_bus_as_an_empty_bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A serial inventory cannot see an ST-Link with no VCP (round 0, finding 2).

    A standalone ST-LINK/V2, and any probe OpenOCD drives that publishes no
    virtual COM port, never enters `serial.tools.list_ports.comports()`. So an
    inventory that turns up no ST-Link at all is a blind spot, not an empty
    bench, and answering `ok: true` with a finished `probes: []` would let a
    caller conclude no probe is attached on the evidence of a reading that could
    never have seen one. The listing is reported incomplete and names what it did
    not look at instead.
    """
    monkeypatch.setattr(
        "agentic_hil.backends.openocd.list_available_com_ports",
        lambda tool: {"ok": True, "tool": tool, "ports": [{"device": "/dev/ttyS0", "name": "ttyS0"}]},
    )
    service = AgenticHILToolService(load_config(str(write_config(tmp_path))))
    try:
        result = mcp_tool_call(service, "debugger_probes_list")
    finally:
        service.close()

    # The reading succeeded, so it is not a discovery failure...
    assert result["ok"] is True, result
    assert result["probes"] == []
    # ...but it is explicitly not authoritative about whether a probe is present.
    assert result["complete"] is False
    assert "not proof no probe is connected" in result["summary"]
    assert "ST-LINK/V2" in result["summary"]
    assert result["target_contacted"] is False
    assert result["hardware_state"] == "unchanged"


def test_openocd_probe_listing_still_refuses_an_adapter_nothing_enumerates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`not_supported` survives exactly where it is still true.

    OpenOCD drives adapters whose USB identity this host does not read, and an
    ST-Link inventory is not their enumeration. Answering those with an empty
    listing would say "no probe attached" about a bench nobody looked at, so the
    entry whose `interface_cfg` names one is refused, and the refusal names the
    script that decided it.
    """
    called: list[str] = []
    monkeypatch.setattr(
        "agentic_hil.backends.openocd.list_available_com_ports",
        lambda tool: called.append(tool) or {"ok": True, "tool": tool, "ports": [NUCLEO_VCP_PORT]},
    )
    service = AgenticHILToolService(load_config(str(write_config(tmp_path, interface_cfg="interface/jlink.cfg"))))
    try:
        result = mcp_tool_call(service, "debugger_probes_list")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "not_supported"
    assert "interface/jlink.cfg" in result["summary"]
    assert result["interface_cfg"] == "interface/jlink.cfg"
    assert result["target_contacted"] is False
    # And the inventory is not even read for an adapter it cannot answer for.
    assert called == []


def test_openocd_probe_listing_says_so_when_the_inventory_cannot_be_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reading that failed is not a bench with no probes on it.

    Without OpenOCD's own listing the host inventory *is* the enumeration, so an
    inventory that could not be read is a discovery that could not run. Reporting
    `ok: true` with an empty `probes` there would tell an operator their board is
    missing on the evidence of a check that never happened.
    """
    monkeypatch.setattr(
        "agentic_hil.backends.openocd.list_available_com_ports",
        lambda tool: {"ok": False, "tool": tool, "error_type": "serial_backend_not_available", "summary": "pyserial is not installed or could not be imported."},
    )
    service = AgenticHILToolService(load_config(str(write_config(tmp_path))))
    try:
        result = mcp_tool_call(service, "debugger_probes_list")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "probe_discovery_failed"
    assert "pyserial is not installed" in result["summary"]
    assert result["target_contacted"] is False


def test_the_interface_script_decides_whether_a_probe_can_be_enumerated(tmp_path: Path) -> None:
    """The rule reads the script's own name, both separators, either case.

    A Windows configuration writes forward slashes by convention and backslashes
    by accident, and an operator may name an absolute path to a script of their
    own; none of that may change which adapter the entry is understood to name.
    """

    def check_row(_workspace, _patch, interface_cfg: str, enumerated: bool) -> None:
        from agentic_hil.backends.openocd import openocd_interface_enumerates_by_usb

        assert openocd_interface_enumerates_by_usb(interface_cfg) is enumerated

    rows = parameter_rows([
        ("interface/stlink.cfg", True),
        ("interface/stlink-dap.cfg", True),
        ("interface/stlink-v2-1.cfg", True),
        ("C:/openocd/share/openocd/scripts/interface/stlink.cfg", True),
        (r"C:\openocd\scripts\interface\stlink.cfg", True),
        ("interface/STLINK.CFG", True),
        ("interface/jlink.cfg", False),
        ("interface/cmsis-dap.cfg", False),
        ("interface/ftdi/olimex-arm-usb-ocd.cfg", False),
        ("", False),
    ], multiple=True, ids=['interface/stlink.cfg-True', 'interface/stlink-dap.cfg-True', 'interface/stlink-v2-1.cfg-True', 'C:/openocd/share/openocd/scripts/interface/stlink.cfg-True', 'C:\\\\openocd\\\\scripts\\\\interface\\\\stlink.cfg-True', 'interface/STLINK.CFG-True', 'interface/jlink.cfg-False', 'interface/cmsis-dap.cfg-False', 'interface/ftdi/olimex-arm-usb-ocd.cfg-False', '-False'])
    check_parameter_rows(tmp_path, rows, check_row)


def test_stlink_lists_all_connected_probe_ids(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path, debugger_type="stlink")))
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "debugger_probes_list")
    finally:
        service.close()
    assert result["ok"] is True, result
    assert result["probes"] == [{"probe_id": "STLINK123"}, {"probe_id": "STLINK456"}]


def test_pyocd_lists_all_connected_probe_ids(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path, debugger_type="pyocd")))
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "debugger_probes_list")
    finally:
        service.close()
    assert result["ok"] is True, result
    assert result["probes"] == [{"probe_id": "PYOCD123"}, {"probe_id": "PYOCD456"}]


def test_probe_listing_requires_probe_permission(tmp_path: Path) -> None:
    config = load_config(
        str(write_config(tmp_path, debugger_type="stlink", permissions={"allow_probe": False})),
    )
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "debugger_probes_list")
    finally:
        service.close()
    assert result["ok"] is False
    assert result["error_type"] == "permission_denied"


def test_probe_listing_parsers_fail_closed() -> None:
    assert stlink_probe_ids("ST-LINK SN  : 001\nSTLink SN: 002\n") == ["001", "002"]
    assert stlink_empty_result("No ST-LINK detected") is True
    assert parse_pyocd_probes("not-json")["error_type"] == "probe_discovery_failed"
    assert parse_pyocd_probes('{"status": 1, "boards": []}')["error_type"] == "probe_discovery_failed"


def test_debugger_probes_cli_uses_authoritative_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_authoritative_config(tmp_path, monkeypatch, debugger_type="stlink")
    monkeypatch.chdir(tmp_path)

    exit_code = entrypoint(["debugger-probes", "--json"])

    result = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert result["probes"] == [{"probe_id": "STLINK123"}, {"probe_id": "STLINK456"}]
    # A configured bench answers through its own backend and says so by not
    # claiming otherwise: the bootstrap fallback labels every answer it gives,
    # so this label appearing here would mean the configured path had been
    # rerouted through discovery that knows nothing about this file.
    assert "source" not in result


def test_debugger_probes_answers_through_bootstrap_without_a_configuration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The listing is wanted exactly where the configuration is not there yet.

    Before the first `setup` an operator wants to know whether the board is
    visible and whether there is one of it, and `setup`'s own bootstrap already
    enumerates without a configuration. So this answers, out of that same fixed
    read-only command, and labels where the answer came from rather than
    letting it pass for the configured bench.
    """
    workspace = tmp_path / "unconfigured"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    commands: list[list[str]] = []

    def fake_spawn(command: list[str], cwd: str, timeout_s: float) -> CompletedCommand:
        commands.append(command)
        return CompletedCommand("ST-LINK SN : STLINK123\n", "", 0, False, False)

    monkeypatch.setattr("agentic_hil.bootstrap.find_stm32_programmer_cli", lambda: str(Path("C:/ST/STM32_Programmer_CLI.exe")))
    monkeypatch.setattr("agentic_hil.bootstrap.spawn_command", fake_spawn)

    exit_code = entrypoint(["debugger-probes", "--json"])

    result = json.loads(capsys.readouterr().out)
    assert exit_code == 0, result
    assert result["ok"] is True
    assert result["probes"] == [{"probe_id": "STLINK123"}]
    assert result["source"] == "bootstrap"
    assert result["backend"] == "stlink"
    # One command, the read-only enumeration and nothing else: no HOTPLUG
    # connect follows it here, because nothing is being adopted.
    assert [command[-3:] for command in commands] == [["-q", "-l", "st-link-only"]]


def test_openocd_flash_defaults_to_no_reset_and_can_reset_explicitly(tmp_path: Path) -> None:
    firmware = tmp_path / "build" / "firmware.elf"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x7fELFfake")
    config = load_config(str(write_config(tmp_path)))
    service = AgenticHILToolService(config)
    try:
        no_reset = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.elf"})
        with_reset = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.elf", "reset_after_flash": True})
    finally:
        service.close()
    assert no_reset["ok"] is True
    assert no_reset["reset_after_flash"] is False
    no_reset_log = (tmp_path / no_reset["log_path"]).read_text(encoding="utf-8")
    assert "program" in no_reset_log
    assert "verify reset" not in no_reset_log
    assert with_reset["ok"] is True
    assert with_reset["reset_after_flash"] is True
    reset_log = (tmp_path / with_reset["log_path"]).read_text(encoding="utf-8")
    assert "verify reset" in reset_log


OPENOCD_RESET_COMMANDS = {
    "run": 'init; echo "AGENTIC_HIL_STAGE:init:ok"; reset run; echo "AGENTIC_HIL_RESULT:reset_target:ok"; shutdown',
    "halt": 'init; echo "AGENTIC_HIL_STAGE:init:ok"; reset halt; echo "AGENTIC_HIL_RESULT:reset_target:ok"; shutdown',
    "init": 'init; echo "AGENTIC_HIL_STAGE:init:ok"; reset init; echo "AGENTIC_HIL_RESULT:reset_target:ok"; shutdown',
}


def test_openocd_reset_sends_init_before_reset_in_every_mode(tmp_path: Path) -> None:
    """The command line itself, not just the result.

    0.7.0 sent `reset <mode>` with no `init`, which OpenOCD refuses with
    `invalid command name "reset"` before it opens the probe, and no test looked
    at what was sent. `init; reset init` is two different things in one line: the
    server leaving its configuration stage, then OpenOCD's reset-init mode - the
    same pair OpenOCD's own `program` proc issues."""

    def check_row(tmp_path, _patch, mode: str) -> None:
        service = AgenticHILToolService(load_config(str(write_config(tmp_path))))
        try:
            result = mcp_tool_call(service, "reset_target", {"mode": mode})
        finally:
            service.close()

        assert openocd_backend.openocd_reset_command(mode, "AGENTIC_HIL_RESULT:reset_target:ok") == OPENOCD_RESET_COMMANDS[mode]
        assert result["ok"] is True, result
        assert result["success_confirmed"] is True
        logged = json.loads((tmp_path / result["log_path"]).read_text(encoding="utf-8"))["command"]
        assert logged.endswith(command_for_log(["-c", OPENOCD_RESET_COMMANDS[mode]]))

    rows = parameter_rows(["run", "halt", "init"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_openocd_probe_sends_init_before_the_target_query(tmp_path: Path) -> None:
    service = AgenticHILToolService(load_config(str(write_config(tmp_path))))
    try:
        result = mcp_tool_call(service, "probe_target")
    finally:
        service.close()

    assert result["ok"] is True, result
    logged = json.loads((tmp_path / result["log_path"]).read_text(encoding="utf-8"))["command"]
    assert logged.endswith(
        command_for_log(["-c", 'init; echo "AGENTIC_HIL_STAGE:init:ok"; targets; echo "AGENTIC_HIL_RESULT:probe_target:ok"; shutdown'])
    )


def test_a_command_openocd_refuses_before_init_does_not_take_the_bench_out_of_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 0.7.0 command line again, and what it may cost.

    OpenOCD stopped in its interpreter, before it opened the adapter, so the
    board is untouched. Reporting that as an unconfirmed target state is what
    turned a mistyped command line into a work stoppage: the quarantine also
    blocked the reset that would have cleared it."""
    monkeypatch.setattr(
        openocd_backend,
        "openocd_reset_command",
        lambda mode, marker: f'reset {mode}; echo "{marker}"; shutdown',
    )
    service = AgenticHILToolService(load_config(str(write_config(tmp_path))))
    try:
        refused = mcp_tool_call(service, "reset_target", {"mode": "halt"})
        still_usable = mcp_tool_call(service, "probe_target")
    finally:
        service.close()

    assert refused["ok"] is False
    assert refused["error_type"] == "debugger_command_rejected"
    assert refused["backend_error_type"] == "command_rejected_before_init"
    assert refused["rejected_commands"] == ["reset"]
    assert refused["target_contacted"] is False
    assert refused["side_effect_committed"] is False
    assert refused["side_effect_status"] == "not_started"
    assert refused["retry_safe"] is True
    assert refused.get("quarantined") is not True, refused
    assert refused.get("cleanup_required") is not True, refused
    # The operator is told not to go and look at the board for this one.
    assert any("rejected_commands" in step for step in refused["remediation"])
    assert still_usable["ok"] is True, still_usable


def test_a_reset_that_may_have_reached_the_target_still_quarantines(tmp_path: Path) -> None:
    """The other direction, which matters more.

    This OpenOCD opened the adapter and then failed, so nothing on the host knows
    what state the target is in. Only an abort that provably never got that far
    may be waved through."""
    config = load_config(str(write_config(tmp_path, debugger_executable=FAKE_OPENOCD_NO_TARGET)))
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "reset_target", {"mode": "halt"})
    finally:
        service.close()

    assert result["ok"] is False
    assert result.get("rejected_commands") is None
    assert result["side_effect_status"] == "unknown"
    # The reason is unchanged and it is what the caller reads. The bench is
    # not held for it: an unconfirmed target is what the next reset and probe
    # speak for, so the incident ended when this call did.
    assert result["quarantined"] is False
    assert result["incident_stood_down"]["reasons"] == ["debugger_result_unconfirmed"]
    assert result["cleanup_reasons"] == ["debugger_result_unconfirmed"]


def test_an_openocd_that_is_not_installed_is_a_call_that_never_started(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path, debugger_executable=tmp_path / "missing-openocd.exe")))
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "reset_target", {"mode": "run"})
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "debugger_not_found"
    assert result["target_contacted"] is False
    assert result["side_effect_status"] == "not_started"
    assert result.get("quarantined") is not True, result


def test_the_openocd_fake_refuses_a_run_stage_command_the_way_openocd_does() -> None:
    """The fake is the thing under test here.

    Every OpenOCD test in this suite is only worth what this evaluator is worth,
    and the one it accepted for three releases could not have run."""
    refused, initialized, exit_code = fake_openocd.evaluate('reset halt; echo "done"; shutdown', initialized=False)
    accepted, _, accepted_exit = fake_openocd.evaluate('init; reset halt; echo "done"; shutdown', initialized=False)

    assert refused == ['Error: invalid command name "reset"']
    assert initialized is False
    assert exit_code == 1
    assert accepted == ["done"]
    assert accepted_exit == 0


def test_stlink_backend_probes_and_flashes_with_probe_id(tmp_path: Path) -> None:
    firmware = tmp_path / "build" / "firmware.elf"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x7fELFfake")
    config = load_config(str(write_config(tmp_path, debugger_type="stlink", probe_id="STLINK123")))
    service = AgenticHILToolService(config)
    try:
        info = mcp_tool_call(service, "debugger_info")
        probe = mcp_tool_call(service, "probe_target")
        flash = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.elf"})
    finally:
        service.close()
    assert info["ok"] is True
    assert probe["ok"] is True
    probe_log = (tmp_path / probe["log_path"]).read_text(encoding="utf-8")
    assert "mode=HOTPLUG" in probe_log
    assert flash["ok"] is True
    assert flash["operation_result"]["confirmed"] is True
    assert flash["reset_after_flash"] is False
    log_text = (tmp_path / flash["log_path"]).read_text(encoding="utf-8")
    assert "port=SWD" in log_text
    assert "mode=HOTPLUG" in log_text
    assert "sn=STLINK123" in log_text
    assert "-w" in log_text
    assert "-v" in log_text
    assert "-rst" not in log_text
    # The configuration above names no connect_mode, which is every file written
    # before that key existed. Such a flash connects exactly as it always has.
    assert "mode=UR" not in log_text


def test_stlink_flash_connects_under_reset_when_the_configuration_asks_for_it(tmp_path: Path) -> None:
    """`connect_mode: under_reset` has to reach the programmer's own argv.

    Nothing about the failure it fixes is visible in a result field: the bench it
    came from refused its first flash after every power-up at the erase and took
    the immediate retry, which is a core executing from flash interfering with
    the erase of the memory it is running out of. So what is asserted is the
    option, `mode=UR`, in the spelling STM32CubeProgrammer's own `--connect`
    usage prints, on the command that flashes.

    And on that command alone. `probe_target` is the least intrusive call this
    backend makes and erases nothing, so it keeps connecting hot plug whatever
    the file says, and `reset_target` keeps the NORMAL connect its own operation
    decides. A connect mode that leaked into either would change what reading and
    resetting do to a target, which is not what this key was set for.
    """
    firmware = tmp_path / "build" / "firmware.elf"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x7fELFfake")
    config = load_config(str(write_config(tmp_path, debugger_type="stlink", probe_id="STLINK123", connect_mode="under_reset")))
    service = AgenticHILToolService(config)
    try:
        probe = mcp_tool_call(service, "probe_target")
        flash = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.elf"})
        reset = mcp_tool_call(service, "reset_target", {"mode": "run"})
    finally:
        service.close()

    assert flash["ok"] is True, flash
    flash_log = (tmp_path / flash["log_path"]).read_text(encoding="utf-8")
    assert "mode=UR" in flash_log
    assert "mode=HOTPLUG" not in flash_log
    assert "port=SWD" in flash_log, "the transport is still the configured one"
    assert "sn=STLINK123" in flash_log, "and so is the probe"

    assert probe["ok"] is True, probe
    probe_log = (tmp_path / probe["log_path"]).read_text(encoding="utf-8")
    assert "mode=HOTPLUG" in probe_log
    assert "mode=UR" not in probe_log

    assert reset["ok"] is True, reset
    reset_log = (tmp_path / reset["log_path"]).read_text(encoding="utf-8")
    assert "mode=NORMAL" in reset_log
    assert "mode=UR" not in reset_log


def test_pyocd_backend_probes_flashes_and_resets_with_probe_and_target(tmp_path: Path) -> None:
    firmware = tmp_path / "build" / "firmware.elf"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x7fELFfake")
    config = load_config(
        str(write_config(tmp_path, debugger_type="pyocd", probe_id="PYOCD123", target_type="stm32f446re")),
    )
    service = AgenticHILToolService(config)
    try:
        info = mcp_tool_call(service, "debugger_info")
        probe = mcp_tool_call(service, "probe_target")
        flash = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.elf", "reset_after_flash": True})
        reset = mcp_tool_call(service, "reset_target", {"mode": "halt"})
    finally:
        service.close()
    assert info["ok"] is True
    assert "0.36.0" in info["version"]
    assert probe["ok"] is True
    assert probe["target_detected"] is True
    probe_log = (tmp_path / probe["log_path"]).read_text(encoding="utf-8")
    assert "--uid PYOCD123" in probe_log
    assert "--target stm32f446re" in probe_log
    assert flash["ok"] is True
    assert flash["reset_after_flash"] is True
    flash_log = (tmp_path / flash["log_path"]).read_text(encoding="utf-8")
    assert "flash" in flash_log
    assert "--no-reset" in flash_log
    assert "firmware.elf" in flash_log
    assert reset["ok"] is True
    reset_log = (tmp_path / reset["log_path"]).read_text(encoding="utf-8")
    assert "reset halt" in reset_log


def test_pyocd_requires_flash_address_for_bin_artifacts(tmp_path: Path) -> None:
    firmware = tmp_path / "build" / "firmware.bin"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x01\x02\x03\x04")
    config = load_config(str(write_config(tmp_path, debugger_type="pyocd")))
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.bin"})
    finally:
        service.close()
    assert result["ok"] is False
    assert result["error_type"] == "invalid_argument"
    assert "debuggers.<name>.flash_address" in result["summary"]


def test_stlink_rejects_unconfirmed_successful_exit(tmp_path: Path) -> None:
    config = load_config(
        str(write_config(tmp_path, debugger_type="stlink", debugger_executable=FAKE_STLINK_UNCONFIRMED)),
    )
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "reset_target", {"mode": "run"})
    finally:
        service.close()
    assert result["ok"] is False
    assert result["error_type"] == "reset_failed"
    assert result["backend_error_type"] == "reset_unconfirmed"


# What STM32CubeProgrammer prints when each reset mode's own command did what it
# says. Two commands, two success lines: `-rst` announces the reset it drove,
# `-halt` announces the core it stopped. Measured on v2.23.0 against a
# NUCLEO-F446RE and modelled in fake_stlink.py.
STLINK_RESET_SUCCESS_TEXT = {
    "run": ["MCU Reset", "reset is performed"],
    "halt": ["Core halted"],
}


@pytest.mark.parametrize("mode", sorted(STLINK_RESET_SUCCESS_TEXT))
def test_stlink_confirms_each_reset_mode_on_the_lines_its_own_command_prints(tmp_path: Path, mode: str) -> None:
    """Mode `halt` can report success at all, and mode `run` is untouched by that.

    `halt` sends `-halt`, which prints neither line `-rst` prints, and the
    backend asked for the `-rst` pair whichever mode was requested, so a halt
    that did exactly what was asked came back `reset_failed` /
    `reset_unconfirmed`, quarantining the bench over a correct call (#142).
    Confirmation is still all-or-nothing; what changed is which set is
    selected. The `run` row is the old set unchanged and is here to keep it
    that way."""
    config = load_config(str(write_config(tmp_path, debugger_type="stlink", probe_id="STLINK123")))
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "reset_target", {"mode": mode})
    finally:
        service.close()

    assert result["ok"] is True, result
    assert result["mode"] == mode
    assert result["success_confirmed"] is True
    assert result["operation_result"] == {"confirmed": True, "matched_success_text": STLINK_RESET_SUCCESS_TEXT[mode]}
    assert result["summary"] == f"Target reset with mode '{mode}'."
    assert result["side_effect_status"] == "committed"
    assert result.get("quarantined") is not True, result
    logged = json.loads((tmp_path / result["log_path"]).read_text(encoding="utf-8"))["command"]
    assert BACKEND_RESET_COMMANDS[("stlink", mode)] in logged


def test_a_halt_that_never_reported_the_core_stays_unconfirmed_however_much_the_connect_printed(tmp_path: Path) -> None:
    """The connect banner is not a marker, and this is why.

    This CLI connects, prints the whole banner including `Reset mode  :
    Software reset` (the line that says mode `halt` resets before it halts)
    and then never reports stopping the core. Connect runs before the halt is
    attempted, so every line here is one a failed halt prints too; reading any
    of them as confirmation would have confirmed exactly the run nobody can
    account for. `Core halted` is the operation's own success line, it did not
    arrive, and the result says so and quarantines."""
    config = load_config(
        str(write_config(tmp_path, debugger_type="stlink", debugger_executable=FAKE_STLINK_HALT_UNCONFIRMED)),
    )
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "reset_target", {"mode": "halt"})
    finally:
        service.close()

    assert result["ok"] is False, result
    assert result["error_type"] == "reset_failed"
    assert result["backend_error_type"] == "reset_unconfirmed"
    assert result["operation_result"] == {"confirmed": False, "expected_success_text": ["Core halted"], "matched_success_text": []}
    # Nothing on the host knows whether the core is halted or running, so this
    # is the branch that stops the bench rather than one that refuses.
    assert result["side_effect_status"] == "unknown"
    # The reason is unchanged and it is what the caller reads. The bench is
    # not held for it: an unconfirmed target is what the next reset and probe
    # speak for, so the incident ended when this call did.
    assert result["quarantined"] is False
    assert result["incident_stood_down"]["reasons"] == ["debugger_result_unconfirmed"]
    # The banner did print, and it confirmed nothing.
    assert "Reset mode  : Software reset" in json.loads((tmp_path / result["log_path"]).read_text(encoding="utf-8"))["stdout"]


def test_stlink_requires_flash_address_for_bin_artifacts(tmp_path: Path) -> None:
    firmware = tmp_path / "build" / "firmware.bin"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x01\x02\x03\x04")
    config = load_config(str(write_config(tmp_path, debugger_type="stlink")))
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.bin"})
    finally:
        service.close()
    assert result["ok"] is False
    assert result["error_type"] == "invalid_argument"
    assert "debuggers.<name>.flash_address" in result["summary"]


# Where the configured `flash_address` stands in the line each backend hands its
# tool for a raw image (#490). A .bin carries no load address, so the address is
# the whole safety of the write: STM32CubeProgrammer's grammar is `-w <file>
# <address>`, with the address a positional after the file, and pyOCD's is
# `flash -a/--base-address <address> <file>` ("Base address used for the address
# where to write a binary ... Only allowed if a single binary file is being
# loaded", pyocd 0.45.1 `pyocd flash --help`, recorded 2026-09-06 from a pip
# installation with no probe attached). The two branches that append it were
# never taken by any test. The command the backend ran is read back out of the
# log it wrote, parsed with the same quoting `command_for_log` applies, so what
# is asserted is the argument list the tool received and not a substring of it.


def _logged_arguments(tmp_path: Path, result: dict) -> list[str]:
    """The argument list the backend ran, out of its own log."""
    logged = json.loads((tmp_path / result["log_path"]).read_text(encoding="utf-8"))["command"]
    return shlex.split(logged, posix=True)


def _openocd_program_line(arguments: list[str]) -> str:
    """The `program` command out of the script OpenOCD was handed with `-c`."""
    scripts = [argument for argument in arguments if "program " in argument]
    assert len(scripts) == 1, arguments
    lines = [part.strip() for part in scripts[0].split(";") if part.strip().startswith("program ")]
    assert len(lines) == 1, scripts
    return lines[0]


def test_bin_flash_carries_the_flash_address_in_the_tool_argument_order(tmp_path: Path) -> None:
    def check_row(tmp_path, _patch, backend: str) -> None:
        firmware = tmp_path / "build" / "firmware.bin"
        firmware.parent.mkdir(parents=True)
        firmware.write_bytes(b"\x01\x02\x03\x04")
        probe = {"openocd": None, "stlink": "STLINK123", "pyocd": "PYOCD123"}[backend]
        target_type = {"openocd": None, "stlink": None, "pyocd": "stm32f446re"}[backend]
        config = load_config(str(write_config(tmp_path, debugger_type=backend, probe_id=probe, target_type=target_type, flash_address="0x08000000")))
        service = AgenticHILToolService(config)
        try:
            result = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.bin"})
        finally:
            service.close()

        assert result["ok"] is True, result
        arguments = _logged_arguments(tmp_path, result)
        if backend == "stlink":
            at = arguments.index("-w")
            assert Path(arguments[at + 1]).suffix == ".bin", arguments
            assert arguments[at + 2] == "0x08000000", arguments
            # The verify flag follows the address; it is not what the address
            # displaced.
            assert arguments[at + 3] == "-v", arguments
            assert arguments.count("0x08000000") == 1, arguments
        elif backend == "openocd":
            # OpenOCD's `program` takes a binary image's load address as its
            # offset argument, which its `help program` lists right after the file;
            # without one it writes the image from address 0.
            script = _openocd_program_line(arguments)
            assert re.fullmatch(r'program "[^"]*\.bin" 0x08000000 verify', script), script
            assert script.count("0x08000000") == 1, script
        else:
            # The fake is a script, so the interpreter and the script stand in
            # front of pyOCD's own subcommand; the order asserted starts there.
            subcommand = arguments.index("flash")
            at = arguments.index("--base-address")
            assert subcommand < at, arguments
            assert arguments[at + 1] == "0x08000000", arguments
            assert Path(arguments[-1]).suffix == ".bin", arguments
            assert at + 1 < len(arguments) - 1, "the address option stands before the file, which is the last argument"
            assert "--no-reset" in arguments[subcommand:at], arguments
            assert arguments.count("0x08000000") == 1, arguments

    rows = parameter_rows(["openocd", "stlink", "pyocd"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_an_elf_flash_never_carries_the_flash_address_even_when_configured(tmp_path: Path) -> None:
    """The neighbour: the address is for a raw image and is not read for an ELF.

    An ELF carries its own load addresses, and a configured `flash_address`
    handed to the tool beside it would either be refused or, worse, move the
    image. The knowledge the product publishes says the field is not read for
    .elf or .hex; this is that sentence held against the argument list.
    """

    def check_row(tmp_path, _patch, backend: str) -> None:
        firmware = tmp_path / "build" / "firmware.elf"
        firmware.parent.mkdir(parents=True)
        firmware.write_bytes(b"\x7fELFfake")
        probe = {"openocd": None, "stlink": "STLINK123", "pyocd": "PYOCD123"}[backend]
        target_type = {"openocd": None, "stlink": None, "pyocd": "stm32f446re"}[backend]
        config = load_config(str(write_config(tmp_path, debugger_type=backend, probe_id=probe, target_type=target_type, flash_address="0x08000000")))
        service = AgenticHILToolService(config)
        try:
            result = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.elf"})
        finally:
            service.close()

        assert result["ok"] is True, result
        arguments = _logged_arguments(tmp_path, result)
        assert "0x08000000" not in arguments, arguments
        assert "--base-address" not in arguments, arguments
        if backend == "stlink":
            at = arguments.index("-w")
            assert Path(arguments[at + 1]).suffix == ".elf", arguments
            assert arguments[at + 2] == "-v", arguments
        elif backend == "openocd":
            assert re.fullmatch(r'program "[^"]*\.elf" verify', _openocd_program_line(arguments)), arguments
        else:
            assert Path(arguments[-1]).suffix == ".elf", arguments

    rows = parameter_rows(["openocd", "stlink", "pyocd"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_bin_flash_without_a_flash_address_runs_no_tool_at_all(tmp_path: Path) -> None:
    """The other neighbour: the refusal stays, and it stays before the tool runs.

    The two tests above this section pin the refusal's type and summary; this
    one pins that no log was written, because a refusal that had already handed
    the tool a write with no address would be the defect in another shape.
    """

    def check_row(tmp_path, _patch, backend: str) -> None:
        firmware = tmp_path / "build" / "firmware.bin"
        firmware.parent.mkdir(parents=True)
        firmware.write_bytes(b"\x01\x02\x03\x04")
        probe = {"openocd": None, "stlink": "STLINK123", "pyocd": "PYOCD123"}[backend]
        target_type = {"openocd": None, "stlink": None, "pyocd": "stm32f446re"}[backend]
        config = load_config(str(write_config(tmp_path, debugger_type=backend, probe_id=probe, target_type=target_type)))
        service = AgenticHILToolService(config)
        try:
            result = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.bin"})
        finally:
            service.close()

        assert result["ok"] is False, result
        assert result["error_type"] == "invalid_argument"
        assert "log_path" not in result, result

    rows = parameter_rows(["openocd", "stlink", "pyocd"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_hex_flash_never_carries_the_flash_address_even_when_configured(tmp_path: Path) -> None:
    """The other format that carries its own addresses: an Intel HEX record names
    where every byte goes, so a configured `flash_address` is not read for it
    either, on either backend."""

    def check_row(tmp_path, _patch, backend: str) -> None:
        firmware = tmp_path / "build" / "firmware.hex"
        firmware.parent.mkdir(parents=True)
        records = [intel_hex_record(0, 0x04, bytes([0x08, 0x00])), intel_hex_record(0, 0x00, b"\x01\x02\x03\x04"), ":00000001FF"]
        firmware.write_text("\n".join(records) + "\n", encoding="ascii")
        probe = {"openocd": None, "stlink": "STLINK123", "pyocd": "PYOCD123"}[backend]
        target_type = {"openocd": None, "stlink": None, "pyocd": "stm32f446re"}[backend]
        config = load_config(str(write_config(tmp_path, debugger_type=backend, probe_id=probe, target_type=target_type, flash_address="0x08000000")))
        service = AgenticHILToolService(config)
        try:
            result = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.hex"})
        finally:
            service.close()

        assert result["ok"] is True, result
        arguments = _logged_arguments(tmp_path, result)
        assert "0x08000000" not in arguments, arguments
        assert "--base-address" not in arguments, arguments
        if backend == "stlink":
            at = arguments.index("-w")
            assert Path(arguments[at + 1]).suffix == ".hex", arguments
            assert arguments[at + 2] == "-v", arguments
        elif backend == "openocd":
            assert re.fullmatch(r'program "[^"]*\.hex" verify', _openocd_program_line(arguments)), arguments
        else:
            assert Path(arguments[-1]).suffix == ".hex", arguments

    rows = parameter_rows(["openocd", "stlink", "pyocd"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_bin_flash_with_a_reset_keeps_the_address_between_the_file_and_the_flags(tmp_path: Path) -> None:
    """`-rst` is one more action on the same STM32CubeProgrammer line, after the
    write and its verify, and the address stays where the grammar puts it: right
    after the file, before `-v` and before `-rst`."""
    firmware = tmp_path / "build" / "firmware.bin"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x01\x02\x03\x04")
    config = load_config(str(write_config(tmp_path, debugger_type="stlink", probe_id="STLINK123", flash_address="0x08000000")))
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.bin", "reset_after_flash": True})
    finally:
        service.close()

    assert result["ok"] is True, result
    assert result["reset_after_flash"] is True
    arguments = _logged_arguments(tmp_path, result)
    at = arguments.index("-w")
    assert Path(arguments[at + 1]).suffix == ".bin", arguments
    assert arguments[at + 2 : at + 5] == ["0x08000000", "-v", "-rst"], arguments
    assert arguments.count("0x08000000") == 1, arguments


def test_an_openocd_bin_flash_with_a_reset_keeps_the_address_after_the_file(tmp_path: Path) -> None:
    """The reset is one more word on the same `program` line, and the address
    stays where `help program` puts it: right after the file (#680)."""
    firmware = tmp_path / "build" / "firmware.bin"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"")
    config = load_config(str(write_config(tmp_path, flash_address="0x08000000")))
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.bin", "reset_after_flash": True})
    finally:
        service.close()

    assert result["ok"] is True, result
    assert result["reset_after_flash"] is True
    script = _openocd_program_line(_logged_arguments(tmp_path, result))
    assert re.fullmatch(r'program "[^"]*\.bin" 0x08000000 verify reset', script), script


# What each backend calls itself in the answers a caller repeats to the user:
# the tool that ran, never the probe model (#681).
BACKEND_TOOL_NAMES = {"openocd": "OpenOCD", "pyocd": "pyOCD", "stlink": "STM32CubeProgrammer"}


def test_the_bin_refusal_names_the_backend_tool_that_needs_the_address(tmp_path: Path) -> None:
    def check_row(tmp_path, _patch, backend: str) -> None:
        firmware = tmp_path / "build" / "firmware.bin"
        firmware.parent.mkdir(parents=True)
        firmware.write_bytes(b"")
        config = load_config(str(write_config(tmp_path, debugger_type=backend)))
        service = AgenticHILToolService(config)
        try:
            result = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.bin"})
        finally:
            service.close()

        assert result["ok"] is False, result
        assert result["error_type"] == "invalid_argument", result
        assert result["summary"] == f"Flashing .bin artifacts with {BACKEND_TOOL_NAMES[backend]} requires debuggers.<name>.flash_address.", result

    rows = parameter_rows(sorted(BACKEND_TOOL_NAMES))
    check_parameter_rows(tmp_path, rows, check_row)


def test_the_probe_answer_names_the_backend_tool_that_ran(tmp_path: Path) -> None:
    def check_row(tmp_path, _patch, backend: str) -> None:
        probe = {"openocd": None, "stlink": "STLINK123", "pyocd": "PYOCD123"}[backend]
        target_type = {"openocd": None, "stlink": None, "pyocd": "stm32f446re"}[backend]
        config = load_config(str(write_config(tmp_path, debugger_type=backend, probe_id=probe, target_type=target_type)))
        service = AgenticHILToolService(config)
        try:
            result = mcp_tool_call(service, "probe_target", {})
        finally:
            service.close()

        assert result["ok"] is True, result
        assert result["summary"] == f"Target detected through {BACKEND_TOOL_NAMES[backend]}.", result

    rows = parameter_rows(sorted(BACKEND_TOOL_NAMES))
    check_parameter_rows(tmp_path, rows, check_row)


FLASH_TOOL_HELP_RECORDINGS = Path(__file__).resolve().parent / "fixtures" / "flash_tool_help_recordings.json"


def test_the_recorded_help_of_each_flash_tool_puts_the_address_where_the_backends_do() -> None:
    """The grammar the two argument order tests encode, read off the tools' own `--help`.

    Recorded from the real programs with no probe attached (the recording names
    the versions and the date). STM32CubeProgrammer documents `-w` as
    `<file_path>` then `[<address>]`, a positional after the file, and `-rst` as
    a command of its own; pyOCD documents `-a, --base-address ADDR` as a load
    option and `<file-path>` as the positional that ends the usage line. A
    backend that put the address anywhere else would agree with neither tool.
    """
    recorded = json.loads(FLASH_TOOL_HELP_RECORDINGS.read_text(encoding="utf-8"))
    cube = recorded["tools"]["stm32cubeprogrammer"]
    assert cube["version"] == "2.23.0" and cube["returncode"] == 0
    cube_lines = [line.strip() for line in cube["help"].splitlines()]
    write = cube_lines.index("-w,     --write")
    block = cube_lines[write : cube_lines.index("-w32                   : Write a 32-bits data into device memory")]
    file_line = next(index for index, line in enumerate(block) if line.startswith("<file_path>"))
    address_line = next(index for index, line in enumerate(block) if line.startswith("[<address>]"))
    assert file_line < address_line, block
    assert block[address_line] == "[<address>]        : Start address of download", block
    assert "bin" in block[file_line], block
    assert "-v,     --verify       : Verify if the programming operation is achieved" in cube_lines
    assert "-rst                   : Reset system" in cube_lines

    pyocd = recorded["tools"]["pyocd"]
    assert pyocd["version"] == "0.45.1" and pyocd["returncode"] == 0
    # The recording keeps the line endings the tool printed; the paragraphs are
    # read with them normalised.
    pyocd_text = pyocd["help"].replace("\r\n", "\n")
    usage = pyocd_text.split("\n\n", 1)[0]
    assert "[-a ADDR]" in usage and usage.rstrip().endswith("[<file-path> ...]"), usage
    assert usage.index("[-a ADDR]") < usage.index("[<file-path> ...]"), usage
    load_options = pyocd_text.split("load options:", 1)[1]
    assert "-a, --base-address ADDR" in load_options, load_options
    assert "Only allowed if a\n                        single binary file is being loaded." in load_options, load_options
    assert "--no-reset" in load_options


# The format pyOCD is told to read an image as (#580). Validation compares an
# extension without case, so `FIRMWARE.ELF` is an allowed ELF, while `pyocd
# flash` given no format takes the extension as written and knows only the
# lower-case `axf`, `bin`, `elf` and `hex` (pyocd 0.45.1,
# `flash/file_programmer.py` lines 94 and 145): an image that passed every
# check here stopped there with `unknown file format 'ELF'`.
PYOCD_FORMAT_ROWS = [
    ("firmware.elf", "elf"),
    ("FIRMWARE.ELF", "elf"),
    ("firmware.axf", "elf"),
    ("FIRMWARE.HEX", "hex"),
    ("FIRMWARE.BIN", "bin"),
]


def _pyocd_bench_allowing(tmp_path: Path, extensions: list[str]) -> AgenticHILToolService:
    """A pyocd bench whose `artifacts.allowed_extensions` is `extensions`, with a flash address for a raw image."""
    config_path = write_config(tmp_path, debugger_type="pyocd", probe_id="PYOCD123", target_type="stm32f446re", flash_address="0x08000000")
    written = 'allowed_extensions: [".elf", ".hex", ".bin"]'
    text = config_path.read_text(encoding="utf-8")
    assert written in text, text
    config_path.write_text(text.replace(written, f"allowed_extensions: {json.dumps(extensions)}"), encoding="utf-8")
    return AgenticHILToolService(load_config(str(config_path)))


def _firmware_named(tmp_path: Path, name: str) -> None:
    """An image at `build/<name>` whose bytes pass the check its extension asks for."""
    firmware = tmp_path / "build" / name
    firmware.parent.mkdir(parents=True)
    suffix = firmware.suffix.lower()
    if suffix == ".hex":
        records = [intel_hex_record(0, 0x04, bytes([0x08, 0x00])), intel_hex_record(0, 0x00, b"\x01\x02\x03\x04"), ":00000001FF"]
        firmware.write_text("\n".join(records) + "\n", encoding="ascii")
    elif suffix in {".elf", ".axf"}:
        firmware.write_bytes(b"\x7fELFfake")
    else:
        firmware.write_bytes(b"\x01\x02\x03\x04")


def test_a_pyocd_flash_names_the_format_whatever_the_case_of_the_extension(tmp_path: Path) -> None:
    """The format goes to pyOCD with `--format`, so the case of an extension no longer decides whether a flash runs, and an `.axf` stays an ELF."""

    def check_row(tmp_path, _patch, name: str, flash_format: str) -> None:
        _firmware_named(tmp_path, name)
        service = _pyocd_bench_allowing(tmp_path, [".elf", ".axf", ".hex", ".bin"])
        try:
            result = mcp_tool_call(service, "flash_firmware", {"image_path": f"build/{name}"})
        finally:
            service.close()

        assert result["ok"] is True, result
        arguments = _logged_arguments(tmp_path, result)
        subcommand = arguments.index("flash")
        at = arguments.index("--format")
        assert subcommand < at < len(arguments) - 2, "the format option stands after the subcommand and before the file, which is the last argument"
        assert arguments[at + 1] == flash_format, arguments
        assert arguments.count("--format") == 1, arguments
        assert Path(arguments[-1]).name == name, arguments

    rows = parameter_rows(PYOCD_FORMAT_ROWS, multiple=True, ids=['firmware.elf-elf', 'FIRMWARE.ELF-elf', 'firmware.axf-elf', 'FIRMWARE.HEX-hex', 'FIRMWARE.BIN-bin'])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_pyocd_flash_refuses_an_extension_that_names_no_pyocd_format_before_pyocd_runs(tmp_path: Path) -> None:
    """An extension the configuration allows and pyOCD cannot read is refused here, by name, and pyOCD is never started."""
    _firmware_named(tmp_path, "firmware.srec")
    service = _pyocd_bench_allowing(tmp_path, [".elf", ".hex", ".bin", ".srec"])
    try:
        result = mcp_tool_call(service, "flash_firmware", {"image_path": "build/firmware.srec"})
    finally:
        service.close()

    assert result["ok"] is False, result
    assert result["error_type"] == "invalid_argument", result
    assert "'.srec'" in result["summary"], result
    assert "log_path" not in result, result


def test_every_format_a_pyocd_flash_names_is_one_the_recorded_help_offers() -> None:
    """`pyocd flash --format` takes `bin`, `hex` or `elf`, as recorded; the rows above name nothing else."""
    recorded = json.loads(FLASH_TOOL_HELP_RECORDINGS.read_text(encoding="utf-8"))
    usage = recorded["tools"]["pyocd"]["help"].replace("\r\n", "\n").split("\n\n", 1)[0]
    assert "[--format {bin,hex,elf}]" in usage, usage
    assert {flash_format for _, flash_format in PYOCD_FORMAT_ROWS} == {"bin", "hex", "elf"}


# What each backend puts on the wire for each mode it supports, which is the
# only place the three can be compared. `run` and `halt` are two different
# commands on both; `init` is OpenOCD's alone, and OPENOCD_RESET_COMMANDS above
# holds the third line neither of these two can write.
BACKEND_RESET_COMMANDS = {
    ("stlink", "run"): "-rst",
    ("stlink", "halt"): "-halt",
    ("pyocd", "run"): "--command reset",
    ("pyocd", "halt"): '--command "reset halt"',
}


def reset_probe_id(backend: str) -> str:
    return "STLINK123" if backend == "stlink" else "PYOCD123"


def test_each_supported_reset_mode_sends_its_own_command_on_every_backend(tmp_path: Path) -> None:
    """One command line per backend per mode, which is the only comparable thing.

    The mode defect survived three releases because nothing here compared the
    backends: the OpenOCD parametrization above pinned all three of its command
    lines, stlink and pyocd had no mode coverage at all, and `init` quietly
    borrowing the halt argument was invisible from inside either one. Two modes
    that share a command line within one backend now fail here, whichever pair
    it is.

    This asserts what went on the wire rather than `ok`, deliberately: what a
    mode reports is a separate question from which command it sends, and the two
    failed separately - stlink asked for the `-rst` confirmation lines whichever
    mode ran, so `halt` sent the right command and could still never report
    success (#142). That one is answered by
    test_stlink_confirms_each_reset_mode_on_the_lines_its_own_command_prints;
    what this test has to hold is that the argument reaching the CLI is the one
    the mode names."""

    def check_row(tmp_path, _patch, backend: str, mode: str) -> None:
        config = load_config(str(write_config(tmp_path, debugger_type=backend, probe_id=reset_probe_id(backend))))
        service = AgenticHILToolService(config)
        try:
            result = mcp_tool_call(service, "reset_target", {"mode": mode})
        finally:
            service.close()

        assert result["mode"] == mode
        logged = json.loads((tmp_path / result["log_path"]).read_text(encoding="utf-8"))["command"]
        assert BACKEND_RESET_COMMANDS[(backend, mode)] in logged
        other = "halt" if mode == "run" else "run"
        assert BACKEND_RESET_COMMANDS[(backend, other)] not in logged

    rows = parameter_rows(sorted(BACKEND_RESET_COMMANDS), multiple=True, ids=['pyocd-halt', 'pyocd-run', 'stlink-halt', 'stlink-run'])
    check_parameter_rows(tmp_path, rows, check_row)


@pytest.mark.parametrize("backend", ["stlink", "pyocd"])
def test_reset_init_is_refused_where_it_cannot_run_instead_of_halting_quietly(tmp_path: Path, backend: str) -> None:
    """The effect that changed, not the string that changed.

    Through 0.8.0 this call spawned the backend's CLI with the same plain halt
    argument mode `halt` sends, so the reset-init script a caller asked for -
    clock tree, wait states, watchdog - never ran on either of these two, and on
    pyocd the result said `Target reset with mode 'init'.` over it. The
    assertion that matters is therefore not the error_type but the empty log
    directory: no process ran at all, and the board is where the last call that
    did reach it left it. The `halt` that follows still reaches the CLI, which
    is what separates a refusal of one mode from a backend that stopped
    working."""
    config = load_config(str(write_config(tmp_path, debugger_type=backend, probe_id=reset_probe_id(backend))))
    service = AgenticHILToolService(config)
    try:
        refused = mcp_tool_call(service, "reset_target", {"mode": "init"})
        logs_after_refusal = sorted(Path(logs_directory(config)).glob("*"))
        still_reaches_the_cli = mcp_tool_call(service, "reset_target", {"mode": "halt"})
    finally:
        service.close()

    assert refused["ok"] is False, refused
    assert refused["error_type"] == "not_supported"
    assert refused["mode"] == "init"
    assert refused["supported_modes"] == ["run", "halt"]
    assert "OpenOCD" in refused["summary"]
    # Nothing was sent: the refusal precedes the spawn, so it has no log to name.
    assert "log_path" not in refused, refused
    assert logs_after_refusal == []
    # A refusal the caller may act on, not a bench somebody has to go and look at.
    assert refused["target_contacted"] is False
    assert refused["side_effect_committed"] is False
    assert refused["side_effect_status"] == "not_started"
    assert refused["hardware_state"] == "unchanged"
    assert refused.get("quarantined") is not True, refused
    assert refused.get("cleanup_required") is not True, refused
    logged = json.loads((tmp_path / still_reaches_the_cli["log_path"]).read_text(encoding="utf-8"))["command"]
    assert BACKEND_RESET_COMMANDS[(backend, "halt")] in logged


def test_the_reset_mode_schema_tells_a_caller_init_is_openocd_only(tmp_path: Path) -> None:
    """The schema is where an agent reads the enum, so it is where the caveat goes.

    A backend that refuses `init` and a schema that offers all three values
    without comment is the same defect one layer up: the caller still has to
    call to find out."""
    schema = next(tool for tool in MCP_TOOLS if tool["name"] == "reset_target")["inputSchema"]
    described = schema["properties"]["mode"]["description"]

    assert schema["properties"]["mode"]["enum"] == ["run", "halt", "init"]
    assert "OpenOCD-only" in described
    assert "not_supported" in described
    assert "reset-init" in described


def test_artifact_validation_computes_sha256(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path)))
    firmware = tmp_path / "build" / "firmware.elf"
    firmware.parent.mkdir(parents=True)
    data = b"\x7fELFfake"
    firmware.write_bytes(data)
    result = ArtifactManager(config).validate_local_path("build/firmware.elf")
    assert result["ok"] is True
    assert result["artifact"]["sha256"] == hashlib.sha256(data).hexdigest()
    assert result["validation"]["sha256_computed"] is True


def test_artifact_validation_blocks_outside_root(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path)))
    firmware = tmp_path / "other" / "firmware.elf"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x7fELF")
    result = ArtifactManager(config).validate_local_path("other/firmware.elf")
    assert result["ok"] is False
    assert result["error_type"] == "artifact_validation_failed"


def test_skill_install_supports_agent_aliases() -> None:
    target = Path.home() / "skills" / "agentic-hil" / "SKILL.md"
    result = install_skill("open-code", str(target))
    assert result["ok"] is True
    assert result["agent"] == "opencode"
    assert "agentic_hil_version" in target.read_text(encoding="utf-8")


def _legacy_skill(name: str, managed: bool) -> Path:
    path = Path.home() / ".claude" / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    origin = "  origin: Agentic HIL\n" if managed else "  origin: someone else\n"
    # Bytes, not write_text: the installer never translates newlines, so a file
    # it wrote has LF endings on every platform.
    path.write_bytes(f"---\nname: {name}\nmetadata:\n{origin}---\n\nOlder copy.\n".encode())
    return path


def test_skill_install_removes_the_name_it_superseded() -> None:
    # Two installed skills for one job compete: the agent picks by name.
    legacy = _legacy_skill("agentic-hil-config-setup", managed=True)

    result = install_skill("claude-code")

    assert result["ok"] is True
    assert not legacy.exists()
    assert not legacy.parent.exists()
    assert result["legacy_skills_removed"] == [str(legacy)]
    assert (Path.home() / ".claude" / "skills" / "agentic-hil" / "SKILL.md").is_file()


def test_skill_install_removes_the_lock_an_earlier_release_left_behind() -> None:
    # The previous release locked its skill, and the sidecar outlives the
    # transaction, so without removing it the directory can never be empty.
    legacy = _legacy_skill("agentic-hil-config-setup", managed=True)
    sidecar = user_file_lock_path(legacy)
    sidecar.write_bytes(b"")

    install_skill("claude-code")

    assert not sidecar.exists()
    assert not legacy.parent.exists()


def test_skill_install_does_not_plant_the_directory_it_removes() -> None:
    # Probing through the validated read would create the directory chain, so a
    # machine that never had the old release would end up with it anyway.
    install_skill("claude-code")

    assert not (Path.home() / ".claude" / "skills" / "agentic-hil-config-setup").exists()


def test_skill_install_ignores_a_foreign_directory_at_the_old_name() -> None:
    # Whatever occupies the superseded name must not become a precondition of
    # installing under the current one.
    stranger = Path.home() / ".claude" / "skills" / "agentic-hil-config-setup"
    stranger.mkdir(parents=True)
    (stranger / "notes.txt").write_bytes(b"someone else's file\n")

    result = install_skill("claude-code")

    assert result["ok"] is True
    assert (stranger / "notes.txt").read_bytes() == b"someone else's file\n"


def test_skill_install_keeps_a_foreign_skill_that_uses_an_old_name() -> None:
    # Only a file this project wrote may be removed; the name alone is no proof.
    foreign = _legacy_skill("agentic-hil-config-setup", managed=False)
    existing = foreign.read_text(encoding="utf-8")

    result = install_skill("claude-code")

    assert result["ok"] is True
    assert "legacy_skills_removed" not in result
    assert foreign.read_text(encoding="utf-8") == existing


def test_skill_install_force_preserves_unmanaged_skill_and_reports_conflict() -> None:
    target = Path.home() / ".claude" / "skills" / "agentic-hil" / "SKILL.md"
    target.parent.mkdir(parents=True)
    existing = "---\nname: unrelated-user-skill\n---\nKeep this content.\n"
    target.write_text(existing, encoding="utf-8")

    result = install_skill("claude-code", force=True)

    assert result["ok"] is False
    assert result["error_type"] == "skill_conflict"
    assert target.read_text(encoding="utf-8") == existing


def test_codex_skill_update_rolls_back_skill_and_registration_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert install_skill("codex")["ok"] is True
    skill_path = Path.home() / ".codex" / "skills" / "agentic-hil" / "SKILL.md"
    agents_path = Path.home() / ".codex" / "AGENTS.md"
    current_skill = skill_path.read_text(encoding="utf-8")
    old_skill = re.sub(r'agentic_hil_version: "[^"]+"', 'agentic_hil_version: "0.0.0"', current_skill)
    assert old_skill != current_skill
    skill_path.write_bytes(old_skill.encode("utf-8"))
    current_agents = agents_path.read_text(encoding="utf-8")
    old_agents = re.sub(r"Agentic HIL version: `[^`]+`", "Agentic HIL version: `0.0.0`", current_agents)
    assert old_agents != current_agents
    agents_path.write_bytes(old_agents.encode("utf-8"))

    from agentic_hil import cli as cli_module

    def fail_registration_write(*_args: object, **_kwargs: object) -> dict:
        assert skill_path.read_text(encoding="utf-8") == current_skill
        raise ConfigError("injected_failure", "registration write failed")

    monkeypatch.setattr(cli_module, "upsert_marked_block", fail_registration_write)

    with pytest.raises(ConfigError, match="registration write failed"):
        install_skill("codex")

    assert skill_path.read_text(encoding="utf-8") == old_skill
    assert agents_path.read_text(encoding="utf-8") == old_agents


def test_load_config_reports_unreadable_path_as_config_error(tmp_path: Path) -> None:
    config_path = tmp_path / ".agentic-hil" / "config.yaml"
    config_path.mkdir(parents=True)  # a directory passes exists() but cannot be read
    with pytest.raises(ConfigError) as excinfo:
        load_config(str(config_path))
    assert excinfo.value.error_type == "config_unreadable"


def test_load_config_reports_non_utf8_file_as_config_error(tmp_path: Path) -> None:
    """A file that does not decode is `config_unreadable` here too (#688).

    This load is what server startup and `agentic-hil doctor` perform, and it
    used to answer `config_invalid` while `project_config_describe`,
    `project_config_set` and `config_status` answered `config_unreadable` for
    the same file. One fault now has one type on every path, which is what
    tests/test_wave75_config_answers.py holds across all five of them; this is
    the loader on its own, and it still raises rather than returning.
    """
    config_path = tmp_path / "config.yaml"
    config_path.write_bytes(b"\xff\xfe\x00 broken")
    with pytest.raises(ConfigError) as excinfo:
        load_config(str(config_path))
    assert excinfo.value.error_type == "config_unreadable"


def test_mcp_tool_registry_is_consistent(tmp_path: Path) -> None:
    assert [tool["name"] for tool in MCP_TOOLS] == MCP_TOOL_NAMES
    # 48 tools and the ten of the SCPI adapters (#1229), which arrive together or not at all.
    registered_adapter_tools = ADAPTER_TOOLS & set(MCP_TOOL_NAMES)
    assert registered_adapter_tools in (frozenset(), ADAPTER_TOOLS), sorted(registered_adapter_tools)
    assert len(MCP_TOOL_NAMES) == 48 + len(registered_adapter_tools)
    assert len(set(MCP_TOOL_NAMES)) == len(MCP_TOOL_NAMES)
    assert all(not name.startswith("agentic_hil_") for name in MCP_TOOL_NAMES)
    # The install eval asserts the live tools/list against this snapshot, so a
    # tool added or removed here has to reach it or every eval run fails on a
    # contract mismatch that has nothing to do with the change under test.
    snapshot = (Path(__file__).resolve().parents[1] / "evals" / "install" / "tools.list.expected").read_text(encoding="utf-8").split()
    assert snapshot == sorted(MCP_TOOL_NAMES)
    config = load_config(str(write_config(tmp_path)))
    service = AgenticHILToolService(config)
    try:
        for name in MCP_TOOL_NAMES:
            result = service.call(name, {})
            assert result.get("error_type") != "unknown_tool", f"{name} is advertised but not dispatched"
    finally:
        service.close()


# The tools a configuration decides on, by family (architecture section 3.1 of
# the design for #1056). Each listing case names the ones its configuration
# cannot use. The proof is that the rest of the catalogue, in catalogue order, is
# listed and nothing else.
CAN_TOOLS = frozenset({"can_buses_list", "can_session_start", "can_session_stop", "can_send", "can_read"})
POWER_SUPPLY_TOOLS = frozenset({"power_supply_status", "power_supply_set", "power_supply_output", "power_supply_cycle"})
# The ten tools of the SCPI adapters (#1229). No configuration in this module
# has an adapter, so none of its listings may hold one, registered or not.
ADAPTER_TOOLS = frozenset(
    {
        "adapter_status",
        "adapter_measure",
        "adapter_select_range",
        "adapter_output",
        "adapter_set_value",
        "adapter_ramp",
        "adapter_inject_fault",
        "adapter_clear_fault",
        "adapter_intermittent",
        "adapter_self_test",
    }
)
SESSION_DEBUG_TOOLS = frozenset(
    {
        "debug_start_session",
        "debug_stop_session",
        "debug_get_session_status",
        "debug_set_breakpoint",
        "debug_list_breakpoints",
        "debug_clear_breakpoints",
        "debug_continue",
        "debug_halt",
        "debug_get_stop_reason",
    }
)
SYMBOL_DEBUG_TOOLS = frozenset({"debug_symbol_info", "debug_symbol_value", "debug_dump_symbol_ihex"})
ALL_DEBUG_TOOLS = SESSION_DEBUG_TOOLS | SYMBOL_DEBUG_TOOLS
# One debugger and one serial port: the configuration the issue measures.
ONE_PORT_YAML = 'com_ports:\n  dut_uart:\n    device: "COM_TEST"\n    baudrate: 115200\n'
# The board and MCU of that configuration, and the phrase each of the three tools
# that act on the board uses for it in contracts.py today.
BOARD_NAME = "the stm32f446re on the nucleo-f446re"
BOARD_TOOL_PHRASES = {
    "probe_target": ("the in-circuit debugger or programmer to the board", "to the stm32f446re on the nucleo-f446re"),
    "flash_firmware": ("board firmware via a debugger or programmer", BOARD_NAME),
    "reset_target": ("the board through the in-circuit debugger or programmer", BOARD_NAME),
}
# What the board-naming test raises when the named listing differs from the catalogue
# anywhere but in the descriptions of the three board tools.
BOARD_LISTING_CHANGE = "tools/list changes more than the probe_target, flash_firmware and reset_target descriptions when it names the board"
# A board name too long for the 400 characters of the three descriptions.
LONG_BOARD_NAME = "nucleo-f446re-bench-rack-number-42"
LONG_BOARD_CONTROLLER = "stm32f446re-variant-rev-b"
# A board name and controller of 41 characters together, inside the 38-44 window of #1069. The named
# flash_firmware description would be 404 characters, so it keeps its catalogue text; the other two name the board.
WINDOW_BOARD_NAME = "nucleo-f446re-bench-rack-42"
WINDOW_BOARD_CONTROLLER = "stm32f446re-v2"
TOOLS_LIST_REQUEST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


def tools_list(service: AgenticHILToolService | UnprovisionedToolService) -> list[dict]:
    """The tools a host receives from `tools/list`, answered in process."""
    response = handle_mcp_message(dict(TOOLS_LIST_REQUEST), service)
    assert isinstance(response, dict) and "result" in response, response
    return response["result"]["tools"]


def tools_list_size(tools: list[dict]) -> int:
    """The bytes of a `tools/list` result, counted as the Tool Definition Score counts them."""
    return len(json.dumps({"tools": tools}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def listed_from_file(config_path: Path) -> list[dict]:
    service = AgenticHILToolService(load_config(str(config_path)), frontend="mcp")
    try:
        return tools_list(service)
    finally:
        service.close()


def name_the_board(config_path: Path, name: str, controller: str) -> Path:
    """Give a configuration written by write_config a real board in place of its placeholder target."""
    skeleton = 'target:\n  name: "example-target"\n  controller: "stm32f4"\n'
    text = config_path.read_text(encoding="utf-8")
    assert skeleton in text, text
    config_path.write_text(text.replace(skeleton, f'target:\n  name: "{name}"\n  controller: "{controller}"\n'), encoding="utf-8")
    return config_path


@pytest.mark.parametrize(
    ("write_options", "hidden"),
    [
        pytest.param({"com_ports_yaml": ONE_PORT_YAML}, CAN_TOOLS | POWER_SUPPLY_TOOLS, id="openocd"),
        pytest.param(
            {"debugger_type": "esptool", "com_ports_yaml": ESPTOOL_COM_PORTS_YAML, "com_port": "esp", "flash_address": "0x10000"},
            CAN_TOOLS | POWER_SUPPLY_TOOLS | ALL_DEBUG_TOOLS,
            id="esptool",
        ),
        pytest.param(
            {"com_ports_yaml": ONE_PORT_YAML, "permissions": {**DEFAULT_TEST_PERMISSIONS, "allow_raw_debugger_commands": True}},
            CAN_TOOLS | POWER_SUPPLY_TOOLS | ALL_DEBUG_TOOLS,
            id="openocd-raw-debugger-commands",
        ),
        pytest.param(
            {"debugger_type": "stlink", "com_ports_yaml": ONE_PORT_YAML},
            CAN_TOOLS | POWER_SUPPLY_TOOLS | SESSION_DEBUG_TOOLS,
            id="stlink-without-gdb-server",
        ),
    ],
)
def test_tools_list_holds_only_the_tools_the_configuration_can_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write_options: dict, hidden: frozenset[str]
) -> None:
    # Without this an ST-LINK_gdbserver on the host would give the stlink case its sessions.
    monkeypatch.setattr("agentic_hil.backends.common.find_st_link_gdb_server", lambda cli: None)
    assert hidden <= set(MCP_TOOL_NAMES), sorted(hidden - set(MCP_TOOL_NAMES))
    listed = listed_from_file(write_config(tmp_path, **write_options))
    if [tool["name"] for tool in listed] != [name for name in MCP_TOOL_NAMES if name not in hidden | ADAPTER_TOOLS]:
        raise AssertionError("tools/list lists tools the configuration cannot use")
    catalogue = {tool["name"]: tool for tool in MCP_TOOLS}
    for tool in listed:
        assert tool == catalogue[tool["name"]], tool["name"]


def test_a_tool_the_configuration_hides_still_answers_tools_call_as_before(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path, com_ports_yaml=ONE_PORT_YAML)))
    service = AgenticHILToolService(config, frontend="mcp")
    try:
        if "power_supply_status" in [tool["name"] for tool in tools_list(service)]:
            raise AssertionError("tools/list lists power_supply_status without a configured power supply")
        answer = handle_mcp_message(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "power_supply_status", "arguments": {"supply_id": "bench"}}},
            service,
        )
    finally:
        service.close()
    assert isinstance(answer, dict) and "result" in answer, answer
    assert answer["result"]["isError"] is True, answer
    assert answer["result"]["structuredContent"]["error_type"] == "unknown_device", answer


def test_tools_list_names_the_configured_board_and_mcu_in_the_board_tools(tmp_path: Path) -> None:
    catalogue = {tool["name"]: tool for tool in MCP_TOOLS}
    path = name_the_board(write_config(tmp_path / "bench", com_ports_yaml=ONE_PORT_YAML), "nucleo-f446re", "stm32f446re")
    listing = listed_from_file(path)
    listed = {tool["name"]: tool for tool in listing}
    expected = {}
    for name, (generic, named) in BOARD_TOOL_PHRASES.items():
        assert catalogue[name]["description"].count(generic) == 1, name
        expected[name] = catalogue[name]["description"].replace(generic, named)
    if any(listed[name]["description"] != expected[name] for name in BOARD_TOOL_PHRASES):
        raise AssertionError("tools/list does not name the configured board and MCU in probe_target, flash_firmware and reset_target")
    for name in BOARD_TOOL_PHRASES:
        description = listed[name]["description"]
        assert description.count(BOARD_NAME) == 1, name
        assert len(description) <= 400, name
    # Every listed definition is its catalogue entry in every key, except that the three board tools
    # carry the named description. A board name in another tool, or any schema or annotation change, fails here.
    differing = []
    for tool in listing:
        name = tool["name"]
        definition = catalogue.get(name)
        if name in expected and definition is not None:
            definition = {**definition, "description": expected[name]}
        if tool != definition:
            differing.append(name)
    if differing:
        raise AssertionError(f"{BOARD_LISTING_CHANGE}: {', '.join(differing)}")
    # A placeholder target, and a board name too long for the 400 characters, keep the generic text.
    assert len(LONG_BOARD_NAME) + len(LONG_BOARD_CONTROLLER) > 51
    placeholder = {tool["name"]: tool for tool in listed_from_file(write_config(tmp_path / "placeholder", com_ports_yaml=ONE_PORT_YAML))}
    overlong_path = name_the_board(write_config(tmp_path / "overlong", com_ports_yaml=ONE_PORT_YAML), LONG_BOARD_NAME, LONG_BOARD_CONTROLLER)
    overlong = {tool["name"]: tool for tool in listed_from_file(overlong_path)}
    for generic_listing in (placeholder, overlong):
        for name in BOARD_TOOL_PHRASES:
            assert generic_listing[name]["description"] == catalogue[name]["description"], name


def test_tools_list_falls_back_for_each_board_tool_on_its_own(tmp_path: Path) -> None:
    catalogue = {tool["name"]: tool for tool in MCP_TOOLS}
    combined = len(WINDOW_BOARD_NAME) + len(WINDOW_BOARD_CONTROLLER)
    assert 38 <= combined <= 44, combined
    path = name_the_board(write_config(tmp_path / "window", com_ports_yaml=ONE_PORT_YAML), WINDOW_BOARD_NAME, WINDOW_BOARD_CONTROLLER)
    listed = {tool["name"]: tool for tool in listed_from_file(path)}
    named = {
        "probe_target": f"to the {WINDOW_BOARD_CONTROLLER} on the {WINDOW_BOARD_NAME}",
        "reset_target": f"the {WINDOW_BOARD_CONTROLLER} on the {WINDOW_BOARD_NAME}",
    }
    expected = {}
    for name, phrase in named.items():
        generic = BOARD_TOOL_PHRASES[name][0]
        assert catalogue[name]["description"].count(generic) == 1, name
        expected[name] = catalogue[name]["description"].replace(generic, phrase)
    if listed["flash_firmware"]["description"] != catalogue["flash_firmware"]["description"]:
        raise AssertionError("tools/list does not keep flash_firmware's catalogue description at 41 characters")
    if any(listed[name]["description"] != expected[name] for name in named):
        raise AssertionError("tools/list does not name the configured board and MCU in probe_target and reset_target at 41 characters")
    for tool in listed.values():
        assert len(tool["description"]) <= 400, tool["name"]


@pytest.mark.parametrize("plant", [pytest.param("leak", id="leak"), pytest.param("schema", id="schema")])
def test_the_board_naming_test_fails_on_a_change_beyond_the_board_descriptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plant: str
) -> None:
    # Each plant changes one listed definition, in a copy, and leaves the three board descriptions alone,
    # so only the whole-listing claim of the board-naming test can fail. The catalogue is never changed.
    def planted(tool: dict, board: tuple[str, str]) -> dict:
        definition = listing_board_tool(tool, board)
        if plant == "leak" and tool["name"] == "com_read":
            return {**definition, "description": f"{definition['description']} Board: {BOARD_NAME}."}
        if plant == "schema" and tool["name"] == "probe_target":
            return {**definition, "inputSchema": {**definition["inputSchema"], "properties": {"planted": {"type": "string"}}}}
        return definition

    monkeypatch.setattr("agentic_hil.tools.listing_board_tool", planted)
    with pytest.raises(AssertionError, match=re.escape(BOARD_LISTING_CHANGE)):
        test_tools_list_names_the_configured_board_and_mcu_in_the_board_tools(tmp_path / plant)


# What the device selector of bench_run_start said when the two sizes below were recorded, before it
# took the kind adapter (#1229). Only these three texts are put back, so any other growth still counts.
RECORDED_SELECTOR_KINDS = ["debugger", "uart", "can", "power_supply"]
RECORDED_SELECTOR_KIND_TEXT = (
    "debugger (a `debuggers` entry), uart (`com_ports`), can (`can_buses`) or power_supply (`power_supplies`). The board under test is not a kind."
)
RECORDED_SELECTOR_ID_TEXT = (
    "The config entry's name, else `unknown_device`. Required for uart, can and power_supply; a debugger may "
    "omit it, meaning the one this server is bound to or the only one, else `invalid_argument`."
)


def without_the_scpi_adapters(tools: list[dict]) -> list[dict]:
    """A `tools/list` result as it was before the SCPI adapters: none of their tools, and the recorded device selector."""
    kept = json.loads(json.dumps([tool for tool in tools if tool["name"] not in ADAPTER_TOOLS]))
    for tool in kept:
        if tool["name"] == "bench_run_start":
            selector = tool["inputSchema"]["properties"]["devices"]["items"]["properties"]
            selector["kind"].update(enum=RECORDED_SELECTOR_KINDS, description=RECORDED_SELECTOR_KIND_TEXT)
            selector["id"].update(description=RECORDED_SELECTOR_ID_TEXT)
    return kept


def test_tools_list_size_is_measured_against_the_unconfigured_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTIC_HIL_CONFIG", raising=False)
    empty = tmp_path / "empty"
    empty.mkdir()
    unconfigured = UnprovisionedToolService(empty)
    try:
        baseline = without_the_scpi_adapters(tools_list(unconfigured))
    finally:
        unconfigured.close()
    if (len(baseline), tools_list_size(baseline)) != (48, 50372):
        raise AssertionError(
            f"without a configuration tools/list holds {len(baseline)} tools in {tools_list_size(baseline)} bytes, not 48 tools in 50372 bytes"
        )
    board = name_the_board(write_config(tmp_path / "bench", com_ports_yaml=ONE_PORT_YAML), "nucleo-f446re", "stm32f446re")
    configured = without_the_scpi_adapters(listed_from_file(board))
    if (len(configured), tools_list_size(configured)) != (39, 39071):
        raise AssertionError(
            f"one OpenOCD debugger and one COM port list {len(configured)} tools in {tools_list_size(configured)} bytes, not 39 tools in 39071 bytes"
        )


def test_setup_is_cli_only_and_cannot_be_called_over_mcp(tmp_path: Path) -> None:
    assert "setup" not in MCP_TOOL_NAMES
    config = load_config(str(write_config(tmp_path)))
    service = AgenticHILToolService(config)
    try:
        result = mcp_tool_call(service, "setup")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "unknown_tool"


def test_mcp_initialize_rejects_unsupported_protocol_version(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path)))
    service = AgenticHILToolService(config)
    try:
        response = handle_mcp_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}},
            service,
        )
    finally:
        service.close()
    assert isinstance(response, dict)
    assert response["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION


def test_com_write_rejects_unencodable_text(tmp_path: Path) -> None:
    config = load_config(
        str(
            write_config(
                tmp_path,
                com_ports_yaml='''com_ports:
  dut_uart:
    device: "/dev/ttyNONEXISTENT"
    encoding: "ascii"
''',
            )
        ),
    )
    service = ComPortService(config)
    try:
        result = service.write("dut_uart", {"text": "Temperatur: 25 °C"})
    finally:
        service.close()
    assert result["ok"] is False
    assert result["error_type"] == "invalid_argument"


def spawn_ignoring_bridge_child() -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        text=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        output = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False).stdout
        return str(pid).encode("ascii") in output
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_a_published_pid_never_carries_its_name_before_its_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The window issue #395 was read through, closed at the writer.

    `open(path, "w").write(pid)` publishes the name first and the value after it,
    and every helper below is read by a parent that polls for that name: on a
    loaded runner the parent won a race nobody meant to run and converted an
    empty string. The publisher writes under another name in the same directory
    and renames it over the target, so at the moment before the name appears the
    whole value is already on the disk. The rename is watched rather than raced,
    which is what makes this hold on an idle machine as firmly as on a loaded
    one: with no rename there is no moment to watch, and the assertion below has
    nothing to say about.
    """
    pid_file = tmp_path / "descendant.pid"
    name_seen_before_the_value: list[bool] = []
    real_replace = os.replace

    def watched_replace(source: str, target: str) -> None:
        if Path(target) == pid_file:
            name_seen_before_the_value.append(pid_file.exists())
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", watched_replace)
    publish_atomically(str(pid_file), "4321")

    assert name_seen_before_the_value == [False], "the value reached its own name before the rename"
    assert pid_file.read_text(encoding="utf-8") == "4321"
    # And the name the value travelled under is gone, so a helper's directory is
    # left exactly as a plain write would have left it.
    assert list(tmp_path.iterdir()) == [pid_file]


def test_a_pid_file_that_appears_before_its_value_is_waited_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The other half of #395: what the parent does if the window opens anyway.

    The failure was `int()` over whatever the name held the instant it appeared.
    The reader waits for a value instead, so a name that arrives before its
    content costs a wait rather than a `ValueError`. The value here is written
    from inside the reader's own wait, which is what makes the proof exact: a
    reader that converted the first thing it saw would never reach the write.
    """
    pid_file = tmp_path / "descendant.pid"
    pid_file.write_text("", encoding="utf-8")
    # The state the old parent stopped its poll on, and what it then converted.
    assert pid_file.exists()
    with pytest.raises(ValueError):
        int(pid_file.read_text(encoding="utf-8"))

    waits: list[float] = []

    def fill_the_file_on_the_first_wait(seconds: float) -> None:
        waits.append(seconds)
        pid_file.write_text("4321", encoding="utf-8")

    monkeypatch.setattr(time, "sleep", fill_the_file_on_the_first_wait)

    assert int(read_when_published(pid_file)) == 4321
    assert waits == [0.01], "the reader took the empty file rather than waiting for the pid"


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group cleanup regression")
def test_process_cleanup_kills_sigterm_ignoring_descendant(tmp_path: Path) -> None:
    pid_file = tmp_path / "descendant.pid"
    code = (
        PUBLISH_ATOMICALLY_SOURCE
        + """
import signal, subprocess, sys, time
descendant = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])
publish_atomically(sys.argv[1], str(descendant.pid))
signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit(0)))
time.sleep(30)
"""
    )
    child = spawn_managed_process([sys.executable, "-c", code, str(pid_file)])
    try:
        # The pid, not the name: the helper's file used to appear empty and fill
        # a moment later, and a poll that stopped at the name read "" off it
        # (issue #395). One second was too short for the name as well, since a
        # fresh interpreter under load can take longer than that just to start.
        descendant_pid = int(read_when_published(pid_file))

        terminate_process_tree(child, 1.0)

        assert child.poll() is not None
        # Ended, not absent: the descendant was orphaned when the leader took
        # SIGTERM, so it can stay a zombie until init or a subreaper collects
        # it, and the pid answers `os.kill(pid, 0)` until then (#746).
        support.wait_until_process_ended(descendant_pid, scaled_time_bound(5))
    finally:
        if child.poll() is None:
            child.kill()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group cleanup regression")
def test_process_cleanup_handles_exited_group_leader(tmp_path: Path) -> None:
    pid_file = tmp_path / "descendant.pid"
    code = (
        PUBLISH_ATOMICALLY_SOURCE
        + """
import signal, subprocess, sys
descendant = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'])
publish_atomically(sys.argv[1], str(descendant.pid))
"""
    )
    child = spawn_managed_process([sys.executable, "-c", code, str(pid_file)])
    try:
        child.wait(timeout=scaled_time_bound(5))
        descendant_pid = int(read_when_published(pid_file))

        terminate_process_tree(child, 1.0)

        # Ended, not absent. The teardown returns once the group holds nothing
        # but zombies (#485), and this descendant, orphaned when the leader
        # exited, is init's or a subreaper's to collect. Until that reaper runs
        # the pid still answers `os.kill(pid, 0)`. An assertion inside that
        # moment is the working hypothesis for this node's one failure under
        # load (#746), whose exception was never read.
        support.wait_until_process_ended(descendant_pid, scaled_time_bound(5))
    finally:
        if child.poll() is None:
            child.kill()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group cleanup regression")
def test_process_cleanup_takes_an_empty_group_over_a_signal_it_could_not_deliver(monkeypatch: pytest.MonkeyPatch) -> None:
    """The teardown signal that fails because there is nobody left to signal.

    Darwin answers EPERM, not ESRCH, for a group the kernel still knows but whose
    remaining members are all zombies: its group iterator skips zombies, and a
    pass that signalled nobody is reported as a permission failure under POSIX
    conformance rather than as an empty group. Every teardown here walks through
    that state by design, so the delivery error was being raised over a tree that
    was already gone, and the session close above it turned that into a helper
    that "remains registered for cleanup retry": an operator sent after a process
    that is not there, and a bus held for it.

    The sequence is replayed as injected answers rather than as timing, so it
    reproduces on any POSIX host and the ending is decided by the code: the child
    is gone, the signal is refused, and the membership question answers empty.
    Empty is the same positive confirmation the delivered path returns on, so
    this returns and the record is forgotten.
    """
    child = spawn_managed_process([sys.executable, "-c", "pass"])
    child.wait(timeout=scaled_time_bound(30))
    attempted: list[int] = []

    def killpg_as_macos_answered(pgid: int, sig: int) -> None:
        assert pgid == child.pid
        if sig == 0:
            # The membership question: the reaper has been past, so nothing is left.
            raise ProcessLookupError()
        attempted.append(sig)
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(process_module.os, "killpg", killpg_as_macos_answered)

    terminate_process_tree(child, 0.1)

    assert attempted == [signal.SIGTERM]
    assert all(record.child is not child for record in process_module.managed_processes())


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group cleanup regression")
def test_process_cleanup_reports_a_signal_it_could_not_deliver_to_a_group_that_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other half of the same question, and the one that must keep failing.

    Here the group answers the membership probe the same refusal for the whole
    wait, which is a member that is there and was not stopped. Nothing about the
    tolerance above may soften that: the report still names the pid and the signal
    that did not land, and the record stays registered so the sweep retries it.
    """
    child = spawn_managed_process([sys.executable, "-c", "import time; time.sleep(30)"])
    real_killpg = process_module.os.killpg
    refusing = True

    def killpg_refusing_everything(pgid: int, sig: int) -> None:
        if not refusing:
            real_killpg(pgid, sig)
            return
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(process_module.os, "killpg", killpg_refusing_everything)

    with pytest.raises(RuntimeError) as excinfo:
        terminate_process_tree(child, 0.1)

    assert str(excinfo.value) == (
        f"Could not signal process group {child.pid} with SIGTERM while killing pid {child.pid}, "
        "and the group still had a member after a 0.1s wait."
    )
    assert [record.state for record in process_module.managed_processes() if record.child is child] == ["cleanup_pending"]
    refusing = False
    terminate_process_tree(child, 5.0)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group cleanup regression")
def test_process_cleanup_takes_an_already_gone_group_that_answers_esrch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same already-gone tree under the answer Linux gives for it.

    Holds either side of the tolerance above, and is here so it keeps holding:
    ESRCH from the signal has always meant the group is empty, and reading it as
    anything else would break every teardown of a child that exited on its own.
    """
    child = spawn_managed_process([sys.executable, "-c", "pass"])
    child.wait(timeout=scaled_time_bound(30))

    def killpg_as_linux_answered(pgid: int, sig: int) -> None:
        assert pgid == child.pid
        raise ProcessLookupError()

    monkeypatch.setattr(process_module.os, "killpg", killpg_as_linux_answered)

    terminate_process_tree(child, 0.1)

    assert all(record.child is not child for record in process_module.managed_processes())


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object regression")
def test_registered_windows_process_cleanup_kills_descendant_after_leader_exit(tmp_path: Path) -> None:
    pid_file = tmp_path / "descendant.pid"
    code = (
        PUBLISH_ATOMICALLY_SOURCE
        + """
import subprocess, sys
descendant = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
publish_atomically(sys.argv[1], str(descendant.pid))
"""
    )
    child = spawn_managed_process([sys.executable, "-c", code, str(pid_file)])
    child.wait(timeout=scaled_time_bound(5))
    descendant_pid = int(read_when_published(pid_file))

    terminate_process_tree(child, 1.0)

    assert not pid_alive(descendant_pid)


@pytest.mark.skipif(os.name != "nt", reason="Windows suspended-start regression")
def test_windows_managed_spawn_holds_child_until_contained_then_runs_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The suspended start is still there, and it still ends in a running child.

    Both halves in one call means neither is observable from outside any more,
    so the freeze is caught where it happens: at Job Object setup the child must
    not have run a line yet, and by the time the call returns it must have.
    """
    marker = tmp_path / "started"
    original = process_module._create_windows_kill_job
    frozen_at_containment: list[bool] = []

    def watched(process: subprocess.Popen) -> int:
        frozen_at_containment.append(not marker.exists())
        return original(process)

    monkeypatch.setattr("agentic_hil.process._create_windows_kill_job", watched)
    child = spawn_managed_process([sys.executable, "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('started')", str(marker)])
    try:
        child.wait(timeout=scaled_time_bound(5))
        assert frozen_at_containment == [True]
        assert marker.read_text(encoding="utf-8") == "started"
        terminate_process_tree(child, 1.0)
    finally:
        if child.poll() is None:
            child.kill()


@pytest.mark.skipif(os.name != "nt", reason="Windows fail-closed registration regression")
def test_windows_job_setup_failure_terminates_suspended_child(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[subprocess.Popen] = []

    def fail(process: subprocess.Popen) -> int:
        spawned.append(process)
        raise OSError("job setup failed")

    monkeypatch.setattr("agentic_hil.process._create_windows_kill_job", fail)

    with pytest.raises(OSError, match="job setup failed"):
        spawn_managed_process([sys.executable, "-c", "import time; time.sleep(30)"])

    assert len(spawned) == 1
    assert spawned[0].poll() is not None


@pytest.mark.skipif(os.name != "nt", reason="Windows missing Job Object regression")
def test_windows_missing_job_handle_terminates_suspended_child(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[subprocess.Popen] = []

    def no_handle(process: subprocess.Popen) -> None:
        spawned.append(process)
        return None

    monkeypatch.setattr("agentic_hil.process._create_windows_kill_job", no_handle)

    with pytest.raises(OSError, match="no containment handle"):
        spawn_managed_process([sys.executable, "-c", "import time; time.sleep(30)"])

    assert len(spawned) == 1
    assert spawned[0].poll() is not None


@pytest.mark.skipif(os.name != "nt", reason="Windows console inheritance decision")
def test_a_detached_child_keeps_a_hidden_console_for_its_own_children() -> None:
    # DETACHED_PROCESS would give the child no console at all, and Windows then
    # allocates every console-subsystem grandchild a fresh visible window: a
    # detached test run popped one console per spawned backend over the
    # operator's desktop. A hidden console is inherited silently instead.
    from agentic_hil.process import _detached_process_kwargs

    flags = _detached_process_kwargs()["creationflags"]
    assert flags & subprocess.CREATE_NO_WINDOW
    assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
    assert not flags & subprocess.DETACHED_PROCESS


SPAWNER_SOURCE = """
import subprocess, sys
from agentic_hil.process import {function}
child = {function}(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
publish_atomically(sys.argv[1], str(child.pid))
"""


def grandchild_pid_after_spawner_exit(function: str, pid_file: Path) -> int:
    """Start a child through ``function`` from a process that then exits, and report its pid.

    The spawner is a plain ``subprocess.Popen`` on purpose: it must belong to no
    Job Object of this test's making, so the only containment in the picture is
    the one ``function`` itself creates.

    Two details are the difference between a proof and a hang. The grandchild's
    standard streams go to ``DEVNULL``, because on POSIX a child inherits its
    parent's fds 0-2 and would hold the write end of any pipe open for its whole
    life, leaving this reader blocked on an EOF that only arrives once the
    process it is asking about has died. It is the same reason
    :func:`agentic_hil.canbroker._spawn_broker` hands the broker a log file
    rather than a pipe. And the pid travels through a file rather than that
    stream, so nothing here depends on a descriptor the grandchild shares.
    """
    # Only the tail is formatted: the publisher's source carries braces of its own.
    source = PUBLISH_ATOMICALLY_SOURCE + SPAWNER_SOURCE.format(function=function)
    spawner = subprocess.Popen([sys.executable, "-c", source, str(pid_file)])
    assert spawner.wait(timeout=scaled_time_bound(60)) == 0
    return int(read_when_published(pid_file))


def pid_alive_after_settling(pid: int, *, awaiting: bool, timeout_s: float = 5.0) -> bool:
    """Poll until the pid reaches ``awaiting`` or the deadline passes, then answer.

    Waiting for the answer the caller is *not* asserting is the point: a child
    that was going to die has the full window in which to do it, so "still
    alive" is a proof rather than a race won.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        alive = pid_alive(pid)
        if alive == awaiting or time.monotonic() >= deadline:
            return alive
        time.sleep(0.05)


def kill_pid(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return
    with suppress(ProcessLookupError):
        os.kill(pid, 9)


def test_managed_spawn_hands_back_a_child_that_is_already_running(tmp_path: Path) -> None:
    """The regression this surface exists for: the caller owes no second call.

    On Windows the child is born suspended, so a spawn that forgot to resume it
    would sit here until the wait timed out: alive, silent, nothing to read.
    """
    marker = tmp_path / "ran"
    child = spawn_managed_process([sys.executable, "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('ran')", str(marker)])
    assert child.wait(timeout=scaled_time_bound(10)) == 0
    assert marker.read_text(encoding="utf-8") == "ran"
    terminate_process_tree(child, 5.0)


def test_detached_spawn_child_outlives_the_process_that_started_it(tmp_path: Path) -> None:
    """What the CAN broker needs: a bus that does not end with the first run to attach."""
    pid = grandchild_pid_after_spawner_exit("spawn_detached_process", tmp_path / "detached.pid")
    try:
        assert pid_alive_after_settling(pid, awaiting=False) is True
    finally:
        kill_pid(pid)


@pytest.mark.skipif(os.name != "nt", reason="Job Object containment is what the detached variant opts out of")
def test_managed_spawn_child_dies_with_the_process_that_started_it(tmp_path: Path) -> None:
    """The contrast that gives the detached variant its meaning: same shape, opposite lifetime."""
    pid = grandchild_pid_after_spawner_exit("spawn_managed_process", tmp_path / "managed.pid")
    try:
        assert pid_alive_after_settling(pid, awaiting=False) is False
    finally:
        kill_pid(pid)


def test_the_spawn_contract_has_no_half_a_caller_can_hold() -> None:
    """Neither half is reachable by the name it used to have."""
    assert not hasattr(process_module, "process_group_kwargs")
    assert not hasattr(process_module, "register_process_group")


def test_registration_refuses_a_child_it_did_not_spawn() -> None:
    """Reaching past the underscore does not get the old two-step back either."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with pytest.raises(RuntimeError, match="not a standalone step"):
            process_module._register_process_group(child)
    finally:
        child.kill()
        child.wait(timeout=scaled_time_bound(5))


def test_spawn_refuses_caller_supplied_creation_flags(tmp_path: Path) -> None:
    """The flags are the contract, so a caller cannot re-open the hole from outside."""

    def check_row(_workspace, _patch, keyword: str, value: object, function: str) -> None:
        with pytest.raises(TypeError, match="spawn contract"):
            getattr(process_module, function)([sys.executable, "-c", "pass"], **{keyword: value})

    rows = combine_parameter_rows(
        parameter_rows([("creationflags", 0), ("start_new_session", True)], multiple=True, ids=['creationflags-0', 'start_new_session-True']),
        parameter_rows(["spawn_managed_process", "spawn_detached_process"], ids=['spawn_managed_process', 'spawn_detached_process']),
    )
    check_parameter_rows(tmp_path, rows, check_row)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object verification regression")
def test_windows_job_cleanup_reports_remaining_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    child = SimpleNamespace(_agentic_hil_job_handle=123, wait=lambda timeout: 0, poll=lambda: 0)
    closed: list[int] = []
    monkeypatch.setattr("agentic_hil.process._terminate_windows_job", lambda handle: None)
    monkeypatch.setattr("agentic_hil.process._wait_for_windows_job", lambda handle, timeout: False)
    monkeypatch.setattr("agentic_hil.process._close_windows_handle", lambda handle: closed.append(handle))

    with pytest.raises(RuntimeError, match="retained active processes"):
        terminate_process_tree(child, 0.1)  # type: ignore[arg-type]

    assert closed == []
    assert child._agentic_hil_job_handle == 123

    monkeypatch.setattr("agentic_hil.process._wait_for_windows_job", lambda handle, timeout: True)
    terminate_process_tree(child, 0.1)  # type: ignore[arg-type]

    assert closed == [123]
    assert child._agentic_hil_job_handle is None
    assert child._agentic_hil_tree_reaped is True


def test_process_can_adapter_close_reaps_child() -> None:
    child = spawn_ignoring_bridge_child()
    session = ProcessCanAdapterSession(child)
    from agentic_hil.bridge import BridgeCleanupError

    with pytest.raises(BridgeCleanupError) as excinfo:
        session.close()
    assert excinfo.value.result["safe_state_confirmed"] is False
    assert child.poll() is not None


def test_process_can_adapter_request_after_exit_returns_error() -> None:
    child = spawn_ignoring_bridge_child()
    session = ProcessCanAdapterSession(child)
    from agentic_hil.bridge import BridgeCleanupError

    with pytest.raises(BridgeCleanupError):
        session.close()
    result = session.send(CanFrame(id=1, extended=False, rtr=False, data=b""))
    assert result["ok"] is False


def test_process_can_adapter_read_allows_bridge_response_overhead(monkeypatch: pytest.MonkeyPatch) -> None:
    session = object.__new__(ProcessCanAdapterSession)
    session.timeout_s = 5.0
    captured: dict[str, object] = {}

    def fake_request(method: str, params: dict, timeout_s: float) -> dict:
        captured.update({"method": method, "params": params, "timeout_s": timeout_s})
        return {"ok": True, "frames": []}

    monkeypatch.setattr(session, "request", fake_request)

    result = session.read(max_frames=8, wait_timeout_s=5.0)

    assert result["ok"] is True
    assert captured["timeout_s"] == 6.0


@pytest.mark.skipif(os.name == "nt", reason="POSIX-only PEAK channel validation")
def test_peak_adapter_on_posix_requires_socketcan_channel(tmp_path: Path) -> None:
    config = load_config(
        str(
            write_config(
                tmp_path,
                can_buses_yaml='''can_buses:
  dut_can:
    adapter: "peak"
    channel: "USBBUS1"
''',
            )
        ),
    )
    result = open_python_can_adapter(config, "dut_can", config.can_buses["dut_can"], True)
    assert result["ok"] is False
    assert result["error_type"] == "config_invalid"


def test_legacy_cli_config_option_is_parsed(tmp_path: Path) -> None:
    def check_row(_workspace, _patch, command: str) -> None:
        arguments = [command, "--config", "legacy.yaml"]
        if command == "com-stdio":
            arguments.extend(["--port", "dut"])

        parsed = build_parser().parse_args(arguments)

        assert parsed.config == "legacy.yaml"

    rows = parameter_rows(["init", "doctor", "mcp-stdio", "com-stdio"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_doctor_checks_every_probe_that_grants_allow_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A multi-board bench is exactly where a green "skipped" doctor would hide
    # an unplugged board or a wrong probe_id, so every granted probe is checked.
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_name="board_a",
        probe_id="PROBE-A",
        debuggers_yaml=(
            'debuggers:\n  board_b:\n    type: openocd\n    probe_id: "PROBE-B"\n'
            f'    executable: "{FAKE_OPENOCD.as_posix()}"\n'
        ),
    )
    monkeypatch.chdir(workspace)

    result = doctor()

    assert sorted(result["debuggers"]) == ["board_a", "board_b"]
    assert result["debuggers"]["board_a"]["check"]["tool"] == "debugger_info"
    assert result["debuggers"]["board_b"]["check"]["tool"] == "debugger_info"
    assert "skipped" not in result["summary"]


def test_doctor_skips_only_when_no_probe_grants_allow_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    write_authoritative_config(workspace, monkeypatch, permissions={})
    monkeypatch.chdir(workspace)

    result = doctor()

    assert result["ok"] is True
    assert "skipped" in result["summary"]
    assert "check" not in result["debuggers"]["dut"]


def test_debugger_probes_enumerates_every_granted_probe_when_none_is_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Probe discovery is how an operator finds the serials a multi-board config
    # demands, so it has to work in exactly the config that has no bound probe.
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_type="stlink",
        debugger_name="board_a",
        probe_id="PROBE-A",
        debuggers_yaml=(
            'debuggers:\n  board_b:\n    type: stlink\n    probe_id: "PROBE-B"\n'
            f'    executable: "{FAKE_STLINK.as_posix()}"\n'
        ),
    )
    monkeypatch.chdir(workspace)

    result = debugger_probes()

    assert result["error_type"] if result.get("ok") is False else True
    assert sorted(result["debuggers"]) == ["board_a", "board_b"]
    assert result["debuggers"]["board_a"]["tool"] == "debugger_probes_list"
    assert result["debuggers"]["board_a"].get("error_type") != "not_supported"
