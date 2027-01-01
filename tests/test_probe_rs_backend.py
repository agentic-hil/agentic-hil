"""Acceptance tests for the native probe-rs backend, without access to a board."""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import get_args, get_type_hints
from unittest.mock import patch

import pytest
import yaml
from conftest import DEFAULT_TEST_PERMISSIONS, write_config
from fixtures import fake_probe_rs as fake
from httpserver_fakes import short_settings
from support import process_is_running, scaled_time_bound

from agentic_hil import config as configuration
from agentic_hil import process
from agentic_hil.backends.common import CONTACT_UNPROVEN, NOT_CONTACTED
from agentic_hil.benchview import BenchView
from agentic_hil.config import ConfigError, bind_debugger, load_config
from agentic_hil.contracts import MCP_TOOLS
from agentic_hil.coordination import (
    DEBUGGER_READONLY_RESULT_REASON,
    debugger_effect_devices,
    debugger_effect_resources,
    record_auto_recoverable,
)
from agentic_hil.debugger import create_debugger_backend
from agentic_hil.knowledge import (
    BACKENDS,
    DEBUGGER_BACKENDS_URI,
    TARGET_SUPPORT_URI,
    catalogue_entry,
    config_schema_document,
    debugger_backends_document,
    read_resource,
)
from agentic_hil.mcp import SERVER_INSTRUCTIONS
from agentic_hil.runevidence import write_run_evidence
from agentic_hil.test_reactor import TestReactor, load_test_config
from agentic_hil.tools import AgenticHILToolService
from agentic_hil.types import DebuggerConfig

ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(fake.__file__).resolve()
SOURCE = FAKE.with_name("probe_rs_0_32_0.txt")
BACKEND = "probe-rs"
HOST_DEBUGGER_EXECUTABLE = configuration.host_debugger_executable
FLASH_ADDRESS = "0x08000000"
MASS_ERASE = "allow_mass_erase"
RAW_COMMANDS = "allow_raw_debugger_commands"
ST_LINK = f"ST-LINK/V2-1 -- {fake.SELECTOR} (ST-LINK)"
DUPLICATE = f"Second ST-LINK -- 0483:374a:{fake.SERIAL} (ST-LINK)"
ACCESS_DENIED = "Failed to open probe: Permission denied"


class ProbeRsFixture:
    def __init__(self, root, monkeypatch):
        self.root = root
        self.patch = monkeypatch
        self.log = root / "probe-rs.jsonl"
        self.set(LOG=self.log)

    def set(self, **settings):
        for name, value in settings.items():
            self.patch.setenv(fake.PREFIX + name, str(value))

    def raw(self, command, *, stdout="", stderr="", status=0):
        self.set(RAW_COMMAND=command, STDOUT=stdout, STDERR=stderr, EXIT=status)

    def records(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def opened(self):
        return [
            record for record in self.records()
            if record["argv"][:2] != ["chip", "info"] and fake.PROBE_COMMANDS.intersection(record["argv"])
        ]

    def clear(self):
        self.log.unlink(missing_ok=True)


@pytest.fixture
def probe_rs(tmp_path, monkeypatch):
    return ProbeRsFixture(tmp_path, monkeypatch)


def direct_fake(probe_rs, *argv, input_text=None, **settings):
    env = {
        key: value for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE"}
    }
    env.update({fake.PREFIX + key: str(value) for key, value in {"LOG": probe_rs.log, **settings}.items()})
    return subprocess.run(
        [sys.executable, str(FAKE), *argv], cwd=probe_rs.root, env=env,
        stdin=subprocess.DEVNULL if input_text is None else None, input=input_text,
        capture_output=True, text=True, timeout=scaled_time_bound(5), check=False,
    )


def test_fake_stdin_closed_accepts_devnull_and_rejects_a_pipe_carrying_input(probe_rs):
    closed = direct_fake(probe_rs, "--version")
    assert closed.returncode == 0, closed.stderr
    piped = direct_fake(probe_rs, "--version", input_text="unexpected input")
    assert piped.returncode == 0, piped.stderr
    closed_record, piped_record = probe_rs.records()
    assert closed_record["stdin_closed"] is True
    assert piped_record["stdin_closed"] is False


def test_fake_matches_verbatim_cli_and_refuses_unpinned_or_forbidden_commands(probe_rs):
    source = SOURCE.read_text(encoding="utf-8")
    option_names = {"--chip-erase", "--allow-erase-all", "--cycle-power", "--dry-run", "--preset", "--prefer-flash-algorithm"}
    assert option_names <= fake.FORBIDDEN
    version = direct_fake(probe_rs, "--version")
    assert version.returncode == 0 and version.stdout.strip() == fake.VERSION
    assert f"`{version.stdout.strip()}`" in source

    listing = direct_fake(probe_rs, "list")
    assert listing.returncode == 0
    assert listing.stdout.splitlines() == [fake.HEADER, *(f"[{i}]: {row}" for i, row in enumerate(fake.ROWS))]
    empty = direct_fake(probe_rs, "list", ROWS="[]")
    assert empty.returncode == 0 and f"`{empty.stdout.strip()}`" in source
    assert f"`{fake.HEADER}`" in source and " (inaccessible)" in listing.stdout
    assert direct_fake(probe_rs, "list", "--probe", fake.SELECTOR).returncode != 0

    pinned = ("--probe", fake.SELECTOR, "--chip", fake.CHIP, "--non-interactive")
    chip_info = direct_fake(probe_rs, "chip", "info", fake.CHIP)
    lines = chip_info.stdout.splitlines()
    assert chip_info.returncode == 0 and lines[0] == fake.CHIP
    assert "    - main (Armv7em)" in lines
    assert "NVM: 0x08000000..0x08080000 (512.0 KiB)" in lines
    assert f"RAM: {fake.RAM_START:#010x}..{fake.RAM_START + 0x20000:#010x} (128.0 KiB)" in lines
    assert probe_rs.records()[-1]["argv"] == ["chip", "info", fake.CHIP]
    assert not probe_rs.opened()

    missing_selector = ("--chip", fake.CHIP, "--non-interactive")
    partial_selector = ("--probe", "0483:374b", *missing_selector)
    for command in fake.PROBE_COMMANDS:
        words = ("b32", hex(fake.RAM_START), "1") if command == "read" else ()
        for arguments in (missing_selector, partial_selector, pinned[:-1], (*pinned[:2], pinned[-1])):
            assert direct_fake(probe_rs, command, *words, *arguments).returncode != 0
    for option in option_names:
        assert direct_fake(probe_rs, "download", *pinned, f"{option}=true").returncode != 0

    reset = direct_fake(probe_rs, "reset", *pinned)
    assert (reset.returncode, reset.stdout, reset.stderr) == (0, "", "")
    flashed = direct_fake(probe_rs, "download", *pinned, "--binary-format", "elf", "--verify", "image.elf")
    assert flashed.returncode == 0 and flashed.stderr == fake.FINISHED + "\n" and not flashed.stdout
    assert "`     Finished in <seconds>s` on **stderr**" in source
    for expected in (fake.VERIFY_OK, fake.VERIFY_FAILED):
        verified = direct_fake(
            probe_rs, "verify", *pinned, "image.elf", VERIFY_MISMATCH="1" if expected == fake.VERIFY_FAILED else "",
        )
        assert verified.returncode == 0 and verified.stdout.strip() == expected and f"`{expected}`" in source
    last = probe_rs.records()[-1]
    assert last["argv"] == ["verify", *pinned, "image.elf"]
    assert last["env"][fake.PREFIX + "VERIFY_MISMATCH"] == "1"
    assert last["stdin_closed"] is True


def test_fake_models_info_chip_autodetection_failure_and_pinned_read_b32_of_one_ram_word(probe_rs):
    pinned = ("--probe", fake.SELECTOR, "--chip", fake.CHIP, "--non-interactive")
    info = direct_fake(probe_rs, "info", *pinned)
    assert (info.returncode, info.stdout, info.stderr.splitlines()) == (
        1, "", [fake.INFO_CHIP_WARNING, fake.INFO_AUTODETECT_ERROR],
    )

    address = hex(fake.RAM_START)
    read = ("read", "b32", address, "1", *pinned)
    table_line = f"{fake.RAM_START:08x}: {fake.READ_WORD}\n"
    table = (*read, "--format", "hex-table")
    simple = (*read, "--format", "simple-hex")
    for argv, stdout in ((read, table_line), (table, table_line), (simple, f"{fake.READ_WORD}\n")):
        result = direct_fake(probe_rs, *argv)
        assert (result.returncode, result.stdout, result.stderr) == (0, stdout, "")
    assert [row["argv"] for row in probe_rs.opened()] == [
        ["info", *pinned], list(read), list(table), list(simple),
    ]
    assert direct_fake(probe_rs, *read, "--format", "unsupported").returncode != 0
    assert direct_fake(probe_rs, "reset", *pinned, "--format", "simple-hex").returncode != 0

    for words in (
        ("b16", address, "1"), ("b32", address, "2"),
        ("b32", hex(fake.RAM_START + 1), "1"), ("b32", hex(fake.RAM_START + 4), "1"),
    ):
        assert direct_fake(probe_rs, "read", *words, *pinned).returncode != 0
    assert direct_fake(probe_rs, "read", "b32", address, "1", *pinned, "--reset").returncode != 0


def test_ordinary_tests_cannot_launch_host_probe_rs(tmp_path, monkeypatch):
    # The candidate is never run. It gives the lookup a genuine executable to hide.
    name = "probe-rs.exe" if os.name == "nt" else "probe-rs"
    candidate = tmp_path / name
    candidate.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    candidate.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert shutil.which(name) is None
    with pytest.raises(AssertionError, match="must use the probe-rs fixture"):
        process.subprocess.Popen([str(candidate), "--version"])
    child = subprocess.run(
        [sys.executable, "-c", f"import shutil; assert shutil.which({name!r}) is None"],
        capture_output=True, text=True, timeout=scaled_time_bound(5), check=False,
    )
    assert child.returncode == 0, child.stderr


def yaml_config(workspace, **fields):
    path = write_config(workspace, debugger_executable=FAKE, probe_id=fake.SERIAL, timeout_s=17)
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    entry = document["debuggers"]["dut"]
    for field in ("interface_cfg", "target_cfg"):
        entry.pop(field, None)
    entry.update(type=BACKEND, target_type=fake.CHIP)
    for field, value in fields.items():
        if value is None:
            entry.pop(field, None)
        else:
            entry[field] = value
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def test_load_dut_yaml_requires_safe_serial_and_chip_and_pins_explicit_or_native_path(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    debugger = load_config(str(yaml_config(workspace, connect_mode="under_reset"))).debuggers["dut"]
    assert (debugger.type, debugger.probe_id, debugger.target_type) == (BACKEND, fake.SERIAL, fake.CHIP)
    assert (debugger.timeout_s, debugger.connect_mode) == (17, "under_reset")
    assert Path(debugger.executable) == FAKE
    assert debugger.permissions.allow_flash and debugger.permissions.allow_reset
    for field in ("probe_id", "target_type"):
        for bad in (None, "", "-option", "@args"):
            with pytest.raises(ConfigError) as caught:
                load_config(str(yaml_config(workspace, **{field: bad})))
            assert caught.value.to_dict()["error_type"] == "config_invalid"
            assert field in json.dumps(caught.value.to_dict()), caught.value.to_dict()

    # Supply only the test double for the native program name.
    monkeypatch.setattr(configuration, "host_debugger_executable", HOST_DEBUGGER_EXECUTABLE)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: str(FAKE) if name in {BACKEND, "probe-rs.exe"} else None)
    on_path = load_config(str(yaml_config(workspace, executable=None))).debuggers["dut"]
    assert Path(on_path.executable) == FAKE
    assert on_path.connect_mode == "hotplug"


def test_field_matrix_types_and_mcp_references_match_docs_skills_unreleased_and_hardware_scope():
    matrix = debugger_backends_document()["backends"]
    if BACKEND not in matrix:
        raise AssertionError("probe-rs is missing from the debugger field matrix")
    assert BACKEND in get_args(get_type_hints(DebuggerConfig)["type"])
    assert BACKEND in configuration.DEBUGGER_TYPES and BACKEND in BACKENDS
    schema = config_schema_document()
    assert BACKEND in schema["properties"]["debuggers"]["additionalProperties"]["properties"]["type"]["enum"]
    assert matrix[BACKEND]["probe_id"]["status"] == matrix[BACKEND]["target_type"]["status"] == "required"
    assert matrix[BACKEND]["probe_id"]["unset"] == matrix[BACKEND]["target_type"]["unset"] == "refused"
    assert matrix[BACKEND]["executable"]["status"] == "discovered"
    assert matrix[BACKEND]["flash_address"]["status"] == "conditional"
    assert "bin" in json.dumps(matrix[BACKEND]["flash_address"]).lower()
    assert json.loads(read_resource(DEBUGGER_BACKENDS_URI)["text"])["backends"][BACKEND] == matrix[BACKEND]
    assert BACKEND in read_resource(TARGET_SUPPORT_URI)["text"].lower()
    discovery = next(tool for tool in MCP_TOOLS if tool["name"] == "debugger_probes_list")
    assert BACKEND in discovery["description"] and BACKEND in SERVER_INSTRUCTIONS
    for path in (
        "docs/configuration.md", "docs/installation.md", "docs/mcp-tools.md", "TROUBLESHOOTING.md",
        "src/agentic_hil/skills/agentic-hil/SKILL.md", "plugins/agentic-hil/skills/agentic-hil/SKILL.md",
    ):
        assert BACKEND in (ROOT / path).read_text(encoding="utf-8").lower(), path
    support = (ROOT / "docs/support.md").read_text(encoding="utf-8").lower()
    row = next(line for line in support.splitlines() if line.startswith("|") and BACKEND in line)
    assert "stm32f446re" in row and "st-link/v2-1" in row
    assert re.search(r"unproven|not (?:yet )?(?:proven|verified|demonstrated|tested)|only", row)
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = re.search(r"(?ms)^## \[Unreleased\]\n(.*?)(?=^## |\Z)", changelog)
    assert unreleased and BACKEND in unreleased[1].lower()


def test_every_public_error_has_scoped_remediation_for_drivers_chip_and_probe_owners():
    remedy = catalogue_entry("debugger_not_found:probe-rs")
    if remedy is None:
        raise AssertionError("debugger_not_found:probe-rs is missing from the error catalogue")
    assert "0.32" in json.dumps(remedy) and "install" in json.dumps(remedy).lower()
    entries = {}
    for error in (
        "adapter_not_found", "device_busy", "probe_discovery_failed", "target_type_invalid", "target_not_detected",
        "invalid_argument", "permission_denied", "not_supported", "flash_failed", "verify_failed", "reset_failed", "timeout",
    ):
        entries[error] = catalogue_entry(f"{error}:probe-rs")
        assert entries[error] and entries[error]["remediation"], error
    open_probe = json.dumps(entries["adapter_not_found"]).lower()
    assert "udev" in open_probe and "winusb" in open_probe
    assert "target_type" in json.dumps(entries["target_type_invalid"])
    owners = json.dumps(entries["device_busy"]).lower()
    assert re.search(r"(?:other|another|competing).*(?:program|process|session|owner)", owners)


def runtime_config(
    workspace, *, serial=fake.SERIAL, chip=fake.CHIP, executable=FAKE, alias=None, connect_mode=None, **options,
):
    path = write_config(
        workspace, debugger_executable=FAKE, probe_id=serial, auto_recover="off",
        state_root=workspace.parent / f"{workspace.name}-state", **options,
    )
    base = load_config(str(path))
    debugger = replace(
        base.debuggers["dut"], type=BACKEND, executable=str(executable) if executable is not None else None,
        probe_id=serial, target_type=chip, resource_id=alias, connect_mode=connect_mode or "hotplug",
    )
    return replace(base, debuggers={"dut": debugger}, debugger=debugger)


@contextmanager
def service(config):
    tools = AgenticHILToolService(config)
    try:
        yield tools
    finally:
        tools.close()


def call(config, tool, args=None):
    with service(config) as tools:
        return tools.call(tool, args or {})


def firmware(workspace, extension="bin"):
    build = workspace / "build"
    build.mkdir(parents=True, exist_ok=True)
    file = build / f"image.{extension}"
    base = int(FLASH_ADDRESS, 16)
    data = bytes(range(32))
    if extension == "elf":
        ident = b"\x7fELF\x01\x01\x01" + bytes(9)
        header = struct.pack("<HHIIIIIHHHHHH", 2, 40, 1, base + 1, 52, 0, 0, 52, 32, 1, 0, 0, 0)
        segment = struct.pack("<8I", 1, 84, base, base, len(data), len(data), 5, 4)
        data = ident + header + segment + data
    elif extension == "hex":
        data = b":020000040800F2\n:0400000001020304F2\n:00000001FF\n"
    file.write_bytes(data)
    return {"image_path": file.relative_to(workspace).as_posix()}


def assert_contact(result, expected):
    for key, value in expected.items():
        assert result.get(key) == value, (key, result)
    if expected is CONTACT_UNPROVEN:
        assert result.get("target_contacted") is not False, result


def option_value(argv, key):
    for index, value in enumerate(argv):
        if value == key:
            return argv[index + 1]
        if value.startswith(key + "="):
            return value.partition("=")[2]
    return None


def assert_pinned(record, command, selector=fake.SELECTOR):
    argv = record["argv"]
    assert command in argv, record
    assert option_value(argv, "--probe") == selector, record
    assert option_value(argv, "--chip") == fake.CHIP, record
    assert "--non-interactive" in argv and record["stdin_closed"], record
    assert not {value.split("=", 1)[0] for value in argv} & fake.FORBIDDEN, record
    return argv


def assert_pinned_ram_read(record, ram_start=fake.RAM_START, selector=fake.SELECTOR):
    argv = assert_pinned(record, "read", selector)
    command, width, address, count = fake.shell_arguments(argv).words
    assert (command, width, int(address, 0), count) == ("read", "b32", ram_start, "1"), argv
    assert option_value(argv, "--format") == "simple-hex", argv
    assert not {"--reset", "--connect-under-reset", "--verify"} & set(argv), argv


def assert_core_halted(result):
    state = {
        key: value for key, value in result.items()
        if "state" in key or "halt" in key or key == "summary"
    }
    words = json.dumps(state).lower()
    assert re.search(r"\bhalt(?:ed|s)?\b|\bstopped\b", words), result
    assert not re.search(r"\b(?:not|never) halted\b", words), result


def color(text):
    return f"\x1b[31m{text}\x1b[0m\n"


def test_missing_executable_and_versions_outside_0_32_x_fail_before_contact(probe_rs):
    for index, version in enumerate((None, "0.31.9", "0.33.0", "1.32.0")):
        probe_rs.clear()
        if version is not None:
            probe_rs.set(VERSION=f"probe-rs {version} (git commit: 48f5e4d)")
        executable = FAKE if version else probe_rs.root / "missing-probe-rs"
        config = runtime_config(probe_rs.root / f"version-{index}", executable=executable)
        result = call(config, "probe_target")
        assert result["ok"] is False and result["error_type"] == "debugger_not_found", result
        expected = "probe_rs_version_unsupported" if version else "probe_rs_not_found"
        assert result["backend_error_type"] == expected, result
        assert_contact(result, NOT_CONTACTED)
        assert [row["argv"] for row in probe_rs.records()] == ([["--version"]] if version else [])
    probe_rs.set(VERSION="probe-rs 0.32.7 (git commit: 48f5e4d)")
    config = runtime_config(probe_rs.root / "supported-patch")
    assert call(config, "probe_target")["ok"] is True


def test_chip_info_checks_registry_without_hardware_and_refuses_wrong_chip(probe_rs):
    supported = runtime_config(probe_rs.root / "supported")
    with service(supported) as tools:
        result = tools.backend.target_support()
    assert result["ok"] is True and result["status"] == "supported", result
    assert any(row["argv"] == ["chip", "info", fake.CHIP] for row in probe_rs.records())
    assert not probe_rs.opened()
    probe_rs.clear()
    wrong_chip = "NotInTheProbeRsRegistry"
    unsupported = runtime_config(probe_rs.root / "unsupported", chip=wrong_chip)
    with service(unsupported) as tools:
        result = tools.backend.target_support()
        assert result["ok"] is False and result["error_type"] == "target_type_invalid", result
        assert result["status"] == "unsupported", result
        assert any(row["argv"] == ["chip", "info", wrong_chip] for row in probe_rs.records())
        assert not probe_rs.opened()
        result = tools.call("probe_target")
    assert result["ok"] is False and result["error_type"] == "target_type_invalid", result
    assert_contact(result, NOT_CONTACTED)


def test_discovery_lists_interface_driver_inaccessible_and_duplicate_rows_and_distinguishes_empty_from_failure(probe_rs):
    config = runtime_config(probe_rs.root / "workspace")
    probe_rs.set(ROWS=json.dumps([*fake.ROWS, DUPLICATE]))
    result = call(config, "debugger_probes_list")
    assert result["ok"] is True, result
    assert len(result["probes"]) == 4, result
    rows = result["probes"]
    assert sum(bool(re.search(rf"{fake.SERIAL}(?!\w)", json.dumps(row))) for row in rows) == 2, rows
    [inaccessible] = [row for row in rows if fake.OTHER_SERIAL in json.dumps(row)]
    description = json.dumps(inaccessible).lower()
    assert "cmsis-dap" in description, inaccessible
    assert (
        re.search(r'"interface(?:_number)?": "?2\b', description) or "1209:0002-2" in description
    ), inaccessible
    assert (
        inaccessible.get("accessible") is False or inaccessible.get("inaccessible") is True
        or "inaccessible" in inaccessible.values()
    ), inaccessible
    accessible = [row for row in rows if "st-link" in json.dumps(row).lower()]
    assert len(accessible) == 2, rows

    with BenchView(config, short_settings(), activity=lambda: {}) as view:
        inventory = view.probes()
    assert inventory["probes"]["dut"]["status"] == "present", inventory
    assert fake.SERIAL not in json.dumps(inventory), inventory

    probe_rs.set(ROWS="[]")
    empty = call(config, "debugger_probes_list")
    assert empty["ok"] is True and empty["probes"] == [], empty
    probe_rs.raw("list", stderr="Failed to open the debug probe.\n", status=1)
    failure = call(config, "debugger_probes_list")
    assert failure["ok"] is False and failure["error_type"] == "probe_discovery_failed", failure
    assert_contact(failure, NOT_CONTACTED)
    assert not probe_rs.opened()
    listings = [row for row in probe_rs.records() if "list" in row["argv"]]
    assert len(listings) == 4 and all(row["argv"] == ["list"] for row in listings), listings


def test_exact_serial_pins_vid_pid_chip_and_noninteractive_or_refuses_absent_inaccessible_and_ambiguous_probes(probe_rs):
    config = runtime_config(probe_rs.root / "workspace")
    result = call(config, "probe_target")
    assert result["ok"] is True, result
    [record] = probe_rs.opened()
    assert_pinned_ram_read(record)
    assert any(row["argv"] == ["list"] for row in probe_rs.records())

    probe_rs.clear()
    selector = f"1209:4321:{fake.SERIAL}"
    probe_rs.set(ROWS=json.dumps([f"Test adapter -- {selector} (CMSIS-DAP)"]))
    result = call(config, "probe_target")
    assert result["ok"] is True, result
    [record] = probe_rs.opened()
    assert_pinned_ram_read(record, selector=selector)

    inaccessible_row = ST_LINK + " (inaccessible)"
    for rows in ([fake.ROWS[0]], [inaccessible_row], [ST_LINK, DUPLICATE], [ST_LINK, inaccessible_row]):
        probe_rs.clear()
        probe_rs.set(ROWS=json.dumps(rows))
        result = call(config, "probe_target")
        assert result["ok"] is False, result
        assert_contact(result, NOT_CONTACTED)
        assert any(row["argv"] == ["list"] for row in probe_rs.records())
        assert not probe_rs.opened()


def write_hostile_configs(directory):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ".probe-rs.toml").write_text('chip = "WrongChip"\n', encoding="utf-8")
    (directory / ".probe-rs.json").write_text('{"chip": "WrongChip"}\n', encoding="utf-8")
    (directory / ".probe-rs.yaml").write_text("chip: WrongChip\n", encoding="utf-8")


def test_all_children_isolate_stdin_probe_rs_environment_and_workspace_home_and_executable_configs(probe_rs):
    workspace = probe_rs.root / "workspace"
    home = probe_rs.root / "home"
    for directory in (workspace, home):
        write_hostile_configs(directory)
    probe_rs.patch.chdir(workspace)
    probe_rs.patch.setenv("HOME", str(home))
    probe_rs.patch.setenv("USERPROFILE", str(home))
    facts = SOURCE.read_text(encoding="utf-8").split("**Configuration from outside the command line:**", 1)[1]
    settings = set(re.findall(r"\x60(PROBE_RS_\w+)\x60", facts)) | {"PROBE_RS_FUTURE_OPTION"}
    for setting in settings:
        probe_rs.patch.setenv(setting, "hostile-value")

    config = runtime_config(workspace, flash_address=FLASH_ADDRESS)
    with service(config) as tools:
        for tool, args in (
            ("debugger_probes_list", {}), ("probe_target", {}), ("flash_firmware", firmware(workspace)),
            ("reset_target", {"mode": "run"}),
        ):
            result = tools.call(tool, args)
            assert result["ok"] is True, result
        assert tools.backend.target_support()["ok"] is True

    isolated = probe_rs.records()
    assert isolated
    for row in isolated:
        assert row["stdin_closed"] is True, row["argv"]
        assert not any(key.startswith("PROBE_RS_") for key in row["env"]), row["argv"]
        assert Path(row["cwd"]).resolve() != workspace and not row["configs"], row["argv"]

    # A configuration beside the configured program needs isolation as well.
    # A preflight refusal is safe if the backend cannot isolate this installation.
    probe_rs.clear()
    tools_dir = probe_rs.root / "hostile-tools"
    write_hostile_configs(tools_dir)
    executable = tools_dir / FAKE.name
    shutil.copyfile(FAKE, executable)
    guarded = runtime_config(workspace, executable=executable)
    result = call(guarded, "probe_target")
    for row in probe_rs.records():
        assert not row["configs"], row["argv"]
        assert row["stdin_closed"] is True, row["argv"]
        assert not any(key.startswith("PROBE_RS_") for key in row["env"]), row["argv"]
    if result["ok"]:
        [record] = probe_rs.opened()
        assert_pinned_ram_read(record)
    else:
        assert_contact(result, NOT_CONTACTED)
        assert not probe_rs.opened()


def test_probe_uses_pinned_read_b32_at_aligned_chip_info_ram_start_without_write_or_reset_and_reports_attach_state(probe_rs):
    grants = {**DEFAULT_TEST_PERMISSIONS, "allow_reset": False, "allow_flash": False}
    chip_info = ["chip", "info", fake.CHIP]
    for ram_start in (fake.RAM_START, 0x20001000):
        probe_rs.clear()
        probe_rs.set(RAM_START=hex(ram_start))
        config = runtime_config(probe_rs.root / f"ram-{ram_start:x}", permissions=grants)
        result = call(config, "probe_target")
        assert result["ok"] is True and result["target_detected"] is True, result
        assert result.get("target_state") in {"halted", "running", "unknown"}, result
        [record] = probe_rs.opened()
        assert_pinned_ram_read(record, ram_start)
        records = probe_rs.records()
        assert chip_info in [row["argv"] for row in records[:records.index(record)]]
        assert all(row == record or row["argv"] in (["--version"], ["list"], chip_info) for row in records)


def test_probe_read_requires_exit_zero_one_eight_digit_hex_word_on_stdout_and_no_error_diagnostic(probe_rs):
    word = f"{fake.READ_WORD}\n"
    cases = (
        (1, word, ""),
        (0, "", ""),
        (0, "", word),
        (0, f"{fake.READ_WORD[:-1]}\n", ""),
        (0, "0123abcg\n", ""),
        (0, f"{fake.RAM_START:08x}: {word}", ""),
        (0, word + word, ""),
        (0, word + fake.INFO_AUTODETECT_ERROR + "\n", ""),
        (0, word, "Could not attach to target. Try running with --verbose for more information.\n"),
    )
    for index, (status, stdout, stderr) in enumerate(cases):
        probe_rs.clear()
        probe_rs.raw("read", stdout=stdout, stderr=stderr, status=status)
        case = runtime_config(probe_rs.root / f"probe-failure-{index}")
        result = call(case, "probe_target")
        assert result["ok"] is False and result.get("target_detected") is not True, result
        assert result.get("target_contacted") is not False, result
        assert "side_effect_status" in result and "retry_safe" in result, result
        [record] = probe_rs.opened()
        assert_pinned_ram_read(record)


def test_verified_elf_hex_bin_downloads_honor_reset_state_flash_only_under_reset_and_bin_only_address(probe_rs):
    cases = (
        ("elf", False, None, None),
        ("hex", True, "under_reset", None),
        ("bin", False, "under_reset", FLASH_ADDRESS),
        ("elf", True, None, FLASH_ADDRESS),
    )
    for extension, reset, mode, address in cases:
        probe_rs.clear()
        workspace = probe_rs.root / f"{extension}-{reset}"
        config = runtime_config(workspace, connect_mode=mode, flash_address=address)
        payload = {**firmware(workspace, extension), "reset_after_flash": reset}
        result = call(config, "flash_firmware", payload)
        assert result["ok"] is True and result["verify"] is True, result
        assert result["reset_after_flash"] is reset, result
        if not reset:
            assert_core_halted(result)
        [record] = probe_rs.opened()
        argv = assert_pinned(record, "download")
        assert option_value(argv, "--binary-format") == extension
        assert "--verify" in argv and ("--reset" in argv) is reset
        assert ("--connect-under-reset" in argv) is (mode == "under_reset")
        base = option_value(argv, "--base-address")
        if extension == "bin":
            assert base is not None and int(base, 0) == int(FLASH_ADDRESS, 0)
        else:
            assert base is None
        assert any(arg.endswith(f".{extension}") for arg in argv)

    for tool, args, command in (("probe_target", {}, "read"), ("reset_target", {"mode": "run"}, "reset")):
        probe_rs.clear()
        config = runtime_config(probe_rs.root / f"under-reset-{command}", connect_mode="under_reset")
        assert call(config, tool, args)["ok"] is True
        [record] = probe_rs.opened()
        assert "--connect-under-reset" not in assert_pinned(record, command)


def test_missing_bin_address_refuses_before_contact(probe_rs):
    workspace = probe_rs.root / "workspace"
    config = runtime_config(workspace)
    result = call(config, "flash_firmware", firmware(workspace))
    assert result["ok"] is False and result["error_type"] == "invalid_argument", result
    assert "flash_address" in json.dumps(result), result
    assert_contact(result, NOT_CONTACTED)
    assert not probe_rs.opened()


def test_download_requires_final_stderr_confirmation_and_rejects_zero_exit_verify_errors(probe_rs):
    completion = color(fake.FINISHED)
    for index, (stdout, stderr, status, verify_failure) in enumerate((
        ("", "", 0, False),
        (completion, "", 0, False),
        ("", completion + "An unexpected diagnostic after completion\n", 0, False),
        ("", completion, 1, False),
        (fake.VERIFY_FAILED + "\n", completion, 0, True),
        ("", "The flashing procedure failed for '{artifact}'.\n" + color(fake.FLASH_MISMATCH) + completion, 0, True),
    )):
        probe_rs.clear()
        probe_rs.raw("download", stdout=stdout, stderr=stderr, status=status)
        workspace = probe_rs.root / f"download-{index}"
        config = runtime_config(workspace)
        result = call(config, "flash_firmware", firmware(workspace, "elf"))
        assert result["ok"] is False and result.get("success_confirmed") is not True, result
        if verify_failure:
            assert result["error_type"] == "verify_failed", result
        assert result.get("target_contacted") is not False, result
        assert result["retry_safe"] is False, result
        [record] = probe_rs.opened()
        assert_pinned(record, "download")

    probe_rs.raw("download", stderr=completion)
    workspace = probe_rs.root / "confirmed"
    result = call(runtime_config(workspace), "flash_firmware", firmware(workspace, "elf"))
    assert result["ok"] is True and result["verify"] is True, result


def test_silent_run_reset_succeeds_and_halt_and_init_refuse_before_spawn(probe_rs):
    config = runtime_config(probe_rs.root / "workspace")
    with service(config) as tools:
        for mode in ("halt", "init"):
            result = tools.call("reset_target", {"mode": mode})
            assert result["ok"] is False and result["error_type"] == "not_supported", result
            assert_contact(result, NOT_CONTACTED)
        assert probe_rs.records() == []
        result = tools.call("reset_target", {"mode": "run"})
        assert result["ok"] is True and result["mode"] == "run", result
    [record] = probe_rs.opened()
    assert_pinned(record, "reset")

    for status in (1, 0):
        probe_rs.clear()
        probe_rs.raw("reset", stderr=color("Connecting to the chip was unsuccessful."), status=status)
        config = runtime_config(probe_rs.root / f"reset-failure-{status}")
        with service(config) as tools:
            result = tools.call("reset_target", {"mode": "run"})
            assert result["ok"] is False, result
            assert_contact(result, CONTACT_UNPROVEN)
            assert_scoped_remediation(tools, result)
        [record] = probe_rs.opened()
        assert_pinned(record, "reset")


DEBUG_CALLS = {
    "debug_start_session": {"image_path": "build/image.elf"},
    "debug_stop_session": {},
    "debug_get_session_status": {},
    "debug_set_breakpoint": {"location": "main"},
    "debug_list_breakpoints": {},
    "debug_clear_breakpoints": {},
    "debug_continue": {},
    "debug_halt": {},
    "debug_get_stop_reason": {},
    "debug_symbol_info": {"symbol": "main"},
    "debug_symbol_value": {"symbol": "main"},
    "debug_dump_symbol_ihex": {"symbol": "main", "output_path": "build/symbol.hex"},
}


def quarantine_probe_incident(tools, reason):
    lease = tools.coordinator.acquire(*debugger_effect_resources(tools.config))
    lease.quarantine(reason)
    tools._quarantined_lease = lease


def test_default_probe_rs_failed_run_reaps_and_rereads_once_without_dispatching_reset(probe_rs):
    config = load_config(str(yaml_config(probe_rs.root / "workspace")))
    with service(config) as tools:
        # A halt request is refused before a child starts, so the argv log alone
        # cannot establish that recovery never dispatched a reset.
        with patch.object(tools.backend, "reset_target", wraps=tools.backend.reset_target) as reset:
            recovery = tools.recover_after_failed_run(["dut"])

        if (
            recovery.get("attempted") is not True
            or recovery.get("outcome") != "recovered"
            or recovery.get("actions") != ["reap_processes", "probe_target"]
            or recovery.get("safe_state_predicate") != "readonly_probe"
            or recovery.get("auto_recover_policy") != "reset_halt"
            or recovery.get("auto_recover_policy_source") != "default"
            or "reset_halt_attempts" in recovery
            or "failed_action" in recovery
            or reset.called
            or len(probe_rs.opened()) != 1
        ):
            raise AssertionError(
                "Default reset_halt recovery must report reap_processes and probe_target with readonly_probe and default attribution, with one pinned RAM read and no reset attempt"
            )
        [read] = probe_rs.opened()
        assert_pinned_ram_read(read)


def assert_probe_rs_flash_quarantine_guidance(result):
    guidance = result.get("quarantine_guidance")
    assert isinstance(guidance, list), guidance
    entries = [item for item in guidance if isinstance(item, dict) and item.get("reason") == "debugger_result_unconfirmed"]
    assert entries, guidance
    fields = ("attempted", "confirmed", "unknown", "physical_check")
    # Match the behavior described by the guidance without requiring exact prose.
    reset_into_halt = r"\b(?:reset\w*(?: [\w'-]+){0,6} halt\w*|halt\w* reset\w*)\b"
    automatic = r"\b(?:automat\w*|service|server|machine recovery|itself|on its own|next hardware call)\b"
    unavailable = (
        r"\b(?:cannot|can't|will not|won't|does not|doesn't|never|unable to|no) (?:automatic(?:ally)? )?"
        r"(?:reset|settle|clear|resolve|recover|perform|attempt|support|offer|apply)\w*\b"
        r"|\b(?:unsupported|unavailable|not supported|not available|not possible|not attempted)\b"
    )
    requires_halt_support = (
        r"\b(?:if|when|where|with|on|for|requires|needs)\b.*?"
        r"(?:\bhalt capable\b|\b(?:backend|debugger|probe)\b (?:that |which )?(?:supports?|can) "
        rf"(?:halt\b|{reset_into_halt}|(?:this|that) mode\b)|{reset_into_halt} (?:is )?supported\b)"
    )
    for entry in entries:
        for field in fields:
            assert isinstance(entry.get(field), str) and entry[field].strip(), (field, entry)
        physical_check = " ".join(entry["physical_check"].casefold().split())
        assert re.search(r"\b(?:check|verify|confirm|observe|inspect|compare|read|look|watch|monitor)\w*\b", physical_check), entry
        assert re.search(
            r"\b(?:banner|version|behaviou?r|console|serial output|uart|heartbeat|led|checksum|read[ -]?back|"
            r"(?:boot|startup) (?:message|output)\w*|(?:application|firmware|board|target) (?:responds|runs|boots))\b",
            physical_check,
        ), entry
        for field in fields:
            value = entry[field].casefold().replace("’", "'")
            value = " ".join(re.sub(r"[`*]", "", re.sub(r"[_-]", " ", value)).split())
            for clause in re.split(r"(?<=[.!?;])\s+|\b(?:but|however|yet)\b", value):
                if (
                    re.search(reset_into_halt, clause)
                    and re.search(automatic, clause)
                    and not re.search(unavailable, clause)
                    and not re.search(requires_halt_support, clause)
                ):
                    pytest.fail(f"{field} promises automatic halt recovery for probe-rs: {entry[field]}")


def test_default_probe_rs_failed_flash_without_reset_grant_rereads_and_explains_unsupported_halt(probe_rs):
    workspace = probe_rs.root / "workspace"
    path = yaml_config(workspace, permissions={"allow_probe": True, "allow_flash": True, "allow_reset": False})
    config = load_config(str(path))
    probe_rs.raw("download", stdout=fake.VERIFY_FAILED + "\n")

    with service(config) as tools:
        result = tools.call("flash_firmware", firmware(workspace, "elf"))

    recovery = result.get("recovery", {})
    explanation = " ".join(
        str(report.get(field, ""))
        for report in (result, recovery)
        for field in ("summary", "incident_summary", "reason_not_attempted")
    ).lower()
    if (
        result.get("ok") is not False
        or result.get("error_type") != "verify_failed"
        or recovery.get("actions") != ["reap_processes", "probe_target"]
        or recovery.get("incident_resolved") is True
        or "allow_reset_missing" in explanation
        or "halt" not in explanation
        or not re.search(r"unsupported|not.support|does not support|unavailable|cannot|can't|run.only|only.supports.run|supports.only.run", explanation)
        or len(probe_rs.opened()) != 2
    ):
        raise AssertionError(
            "An unconfirmed probe-rs flash must stay failed, re-read without reset and explain the unsupported halt without blaming allow_reset_missing"
        )
    download, read = probe_rs.opened()
    assert "--reset" not in assert_pinned(download, "download")
    assert_pinned_ram_read(read)
    assert_probe_rs_flash_quarantine_guidance(result)


def test_default_probe_rs_halt_incident_is_ineligible_locally_and_on_disk_and_survives_reread(probe_rs):
    config = load_config(str(yaml_config(probe_rs.root / "workspace")))
    reason = "debugger_result_unconfirmed"
    with service(config) as tools:
        quarantine_probe_incident(tools, reason)
        status = tools.hardware_lease_status()
        assert status["blocked"] is True and status["cleanup_reasons"] == [reason], status
        if status["auto_recoverable"] is not False or record_auto_recoverable(status["record"]) is not False:
            raise AssertionError(
                "A probe-rs debugger_result_unconfirmed incident must have auto_recoverable false in status and the persisted claim and cannot be resolved by a read"
            )

        recovery = tools.recover_after_failed_run(["dut"])
        assert recovery["safe_state_predicate"] == "readonly_probe", recovery
        assert recovery["incident_resolved"] is False, recovery
        assert tools.coordinator.blocked is True
        [read] = probe_rs.opened()
        assert_pinned_ram_read(read)


def two_debugger_config(probe_rs):
    path = write_config(
        probe_rs.root / "workspace",
        debugger_name="openocd_board",
        probe_id="OPENOCD-RECOVERY-TEST",
        permissions={"allow_probe": True, "allow_reset": True},
        debuggers_yaml=yaml.safe_dump({
            "debuggers": {
                "probe_rs_board": {
                    "type": BACKEND,
                    "executable": str(FAKE),
                    "probe_id": fake.SERIAL,
                    "target_type": fake.CHIP,
                },
            },
        }),
    )
    return load_config(str(path))


def test_default_reset_halt_shared_unbound_coordinator_reports_auto_recoverable_per_debugger(probe_rs):
    config = two_debugger_config(probe_rs)
    assert config.debugger is None
    assert config.recovery.auto_recover == "reset_halt" and not config.recovery.auto_recover_explicit
    reason = "debugger_result_unconfirmed"
    claims = {}
    with service(config) as tools:
        for debugger_id in ("openocd_board", "probe_rs_board"):
            bound = bind_debugger(config, debugger_id)
            assert bound.debugger is not None and bound.debugger.permissions.allow_reset
            assert bound.probe_allowed()
            lease = tools.coordinator.acquire(*debugger_effect_devices(bound))
            lease.quarantine(reason)
            status = tools.hardware_lease_status()
            assert status["blocked"] is True and status["cleanup_reasons"] == [reason], status
            claims[debugger_id] = (status["auto_recoverable"], record_auto_recoverable(status["record"]))
            assert tools.coordinator.stand_down() is not None
            assert lease.release()

    openocd_live, openocd_persisted = claims["openocd_board"]
    probe_rs_live, probe_rs_persisted = claims["probe_rs_board"]
    if openocd_live is not True or openocd_persisted is not True or probe_rs_live is not False or probe_rs_persisted is not False:
        raise AssertionError(
            "With probing and reset permitted under default reset_halt, separate debugger_result_unconfirmed quarantines on one unbound coordinator must yield true for OpenOCD and false for probe-rs in both hardware_lease_status and record_auto_recoverable"
        )


def test_openocd_recovery_settles_its_own_incident_and_leaves_the_probe_rs_incident_open(probe_rs):
    reason = "debugger_result_unconfirmed"
    answers = {
        "reset_target": {"ok": True, "tool": "reset_target", "backend": "openocd", "mode": "halt"},
        "probe_target": {"ok": True, "tool": "probe_target", "backend": "openocd", "target_detected": True},
    }

    def openocd(config):
        backend = create_debugger_backend(config)
        assert backend.config.debugger_id == "openocd_board", config
        for call, answer in answers.items():
            setattr(backend, call, lambda *_, _answer=answer, **__: dict(_answer))
        return backend

    config = two_debugger_config(probe_rs)
    for debugger_id, settled in (("probe_rs_board", False), ("openocd_board", True)):
        with service(config) as tools, patch("agentic_hil.tools.create_debugger_backend", openocd):
            lease = tools.coordinator.acquire(*debugger_effect_devices(bind_debugger(config, debugger_id)))
            lease.quarantine(reason)
            tools._quarantined_lease = lease
            quarantine_id = tools.coordinator.quarantine_id
            # The coordinator itself must refuse a recovery that verified another debugger.
            if not settled:
                assert tools.coordinator.resolve_retryable_incident(
                    reason, allowed=frozenset({reason}),
                    recovery_config=bind_debugger(config, "openocd_board"), quarantine_id=quarantine_id,
                ) is False

            report = tools._attempt_machine_recovery("OPENOCD-RECOVERY-TEST", "openocd_board")

            ledger = tools.coordinator.root / "recovery.jsonl"
            lines = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()] if ledger.exists() else []
            verified = [
                line for line in lines
                if line.get("quarantine_id") == quarantine_id and "recovery_action_verified" in json.dumps(line)
            ]
            assert (report is not None) is settled, report
            assert tools.coordinator.blocked is not settled
            assert bool(verified) is settled, lines
            if not settled:
                assert tools.coordinator.quarantine_id == quarantine_id
                assert tools.coordinator.stand_down() is not None
                assert lease.release()
    assert probe_rs.opened() == []


def test_bench_run_stop_recovery_report_masks_the_probe_serial(probe_rs):
    config = load_config(str(yaml_config(probe_rs.root / "workspace")))
    with service(config) as tools:
        started = tools.call("bench_run_start", {"devices": [{"kind": "debugger", "id": "dut"}]})
        assert started["ok"] is True, started
        quarantine_probe_incident(tools, "debugger_result_unconfirmed")
        stopped = tools.call("bench_run_stop", {})
    recovery = stopped["recovery"]
    assert recovery["actions"] == ["reap_processes", "probe_target"], recovery
    assert recovery["devices"], recovery
    assert fake.SERIAL.lower() not in json.dumps(recovery).lower(), recovery


def test_default_probe_rs_v1_probe_denied_withholds_recovery_and_excludes_readonly_incidents(probe_rs):
    path = yaml_config(probe_rs.root / "workspace", permissions={"allow_probe": False, "allow_reset": True})
    config = load_config(str(path))
    assert config.config_version == 1 and not config.probe_allowed()
    with service(config) as tools:
        quarantine_probe_incident(tools, DEBUGGER_READONLY_RESULT_REASON)
        status = tools.hardware_lease_status()
        recovery = tools.recover_after_failed_run(["dut"])
        assert status["blocked"] is True and status["cleanup_reasons"] == [DEBUGGER_READONLY_RESULT_REASON], status
        if (
            status["auto_recoverable"] is not False
            or recovery.get("reason_not_attempted") != "probe_not_permitted"
            or recovery.get("attempted") is not False
            or recovery.get("actions") != []
            or probe_rs.records()
        ):
            raise AssertionError(
                "Denied probing must make a read-only incident ineligible and report probe_not_permitted without running any command"
            )


def test_default_probe_rs_readonly_incident_is_eligible_and_clears_on_one_pinned_machine_reread(probe_rs):
    config = load_config(str(yaml_config(probe_rs.root / "workspace")))
    with service(config) as tools:
        quarantine_probe_incident(tools, DEBUGGER_READONLY_RESULT_REASON)
        status = tools.hardware_lease_status()
        assert status["blocked"] is True and status["auto_recoverable"] is True, status

        recovery = tools._attempt_machine_recovery()
        assert recovery is not None
        assert recovery["safe_state_predicate"] == "readonly_probe", recovery
        assert recovery["verification"]["target_detected"] is True, recovery
        assert tools.coordinator.blocked is False
        [read] = probe_rs.opened()
        assert_pinned_ram_read(read)


def test_configuration_guide_explains_default_probe_rs_recovery_and_halt_limit():
    guide = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    section = guide.partition("## A debug probe through probe-rs\n")[2].partition("\n## ")[0]
    paragraph_text = " ".join(section.replace("`", "").lower().split())
    if (
        "reset_halt" not in paragraph_text
        or "default" not in paragraph_text
        or not re.search(r"re[- ]?reads?|read[- ]only|reads? (?:the )?probe again", paragraph_text)
        or not re.search(
            r"(?:cannot|can't|does not|won't|will not|never) [^.]*\b(?:settle\w*|resolv\w*|clear\w*)\b"
            r"[^.]*\bunconfirmed\b[^.]*\bflash\w*\b[^.]*\breset\w*\b",
            paragraph_text,
        )
    ):
        raise AssertionError(
            "The probe-rs section must describe the default reset_halt re-read and why it cannot settle an unconfirmed flash or reset"
        )


def test_all_debug_and_symbol_calls_refuse_before_spawn_and_debug_plan_rejects_before_first_flash(probe_rs):
    workspace = probe_rs.root / "workspace"
    config = runtime_config(workspace)
    payload = firmware(workspace, "elf")
    with service(config) as tools:
        assert not tools.backend.opens_debug_sessions()
        assert not tools.backend.sessionless_debug_tools()
        # Give symbol tools a remembered ELF, so a missing image cannot mask
        # a failure to refuse unsupported reads.
        flash = tools.call("flash_firmware", payload)
        assert flash["ok"] is True, flash
        probe_rs.clear()
        for tool, args in DEBUG_CALLS.items():
            result = tools.call(tool, args)
            assert result["ok"] is False and result["error_type"] == "not_supported", (tool, result)
        assert probe_rs.records() == []

        plan = workspace / "debug-plan.yaml"
        plan.write_text(
            "version: 6\nsteps:\n"
            "  - {device: dut, action: flash, image_path: build/image.elf}\n"
            "  - {device: dut, action: read_symbol, symbol: counter, size_bytes: 4, comparator: {equals: 1}}\n",
            encoding="utf-8",
        )
        result = TestReactor(config, tools).run(load_test_config(str(plan), config.work_dir))
    assert result["ok"] is False, result
    error = result["validation_error"]
    assert (error["step"], error["action"], error["debugger_type"]) == (2, "read_symbol", BACKEND), error
    assert probe_rs.records() == []


def test_probe_flash_reset_grants_and_raw_command_and_mass_erase_interlocks(probe_rs):
    cases = (
        ("probe_target", "allow_probe", False, False),
        ("debugger_probes_list", "allow_probe", False, False),
        ("flash_firmware", "allow_flash", False, False),
        ("reset_target", "allow_reset", False, False),
        ("flash_firmware", "allow_reset", False, True),
        ("flash_firmware", RAW_COMMANDS, True, False),
        ("flash_firmware", MASS_ERASE, True, False),
    )
    for index, (tool, permission, enabled, reset) in enumerate(cases):
        workspace = probe_rs.root / f"permissions-{index}"
        config = runtime_config(workspace, permissions={**DEFAULT_TEST_PERMISSIONS, permission: enabled})
        args = {**firmware(workspace, "elf"), "reset_after_flash": reset} if tool == "flash_firmware" else {}
        result = call(config, tool, args)
        assert result["ok"] is False and result["error_type"] == "permission_denied", result
        assert result["permission"] == f"debuggers.dut.permissions.{permission}", result
        assert probe_rs.records() == []

    for key in (MASS_ERASE, RAW_COMMANDS):
        config = runtime_config(probe_rs.root / key, permissions={**DEFAULT_TEST_PERMISSIONS, key: True})
        with service(config) as tools:
            result = tools.backend.flash_firmware({"path": "unused.elf"})
        assert result["ok"] is False and result["error_type"] == "permission_denied", result
        assert probe_rs.records() == []

    v2 = runtime_config(probe_rs.root / "version-two", config_version=2)
    assert call(v2, "probe_target")["ok"] is True


def test_same_serial_contends_with_openocd_stlink_and_pyocd_despite_resource_aliases(probe_rs):
    config = runtime_config(probe_rs.root / "probe-rs", alias="probe-rs-alias")
    device = {"devices": [{"kind": "debugger", "id": "dut"}]}
    with service(config) as holder:
        started = holder.call("bench_run_start", device)
        assert started["ok"] is True, started
        for kind in ("openocd", "stlink", "pyocd"):
            path = write_config(
                probe_rs.root / kind, debugger_type=kind, probe_id=fake.SERIAL,
                target_type="stm32f446re" if kind == "pyocd" else None,
            )
            peer = load_config(str(path))
            debugger = replace(peer.debuggers["dut"], resource_id=f"{kind}-alias")
            peer = replace(peer, debuggers={"dut": debugger}, debugger=debugger)
            with service(peer) as contender:
                refused = contender.call("bench_run_start", device)
                assert refused["ok"] is False and refused["error_type"] == "device_busy", refused
        assert probe_rs.records() == []
        stopped = holder.call("bench_run_stop")
        assert stopped["ok"] is True, stopped


def assert_scoped_remediation(tools, failure):
    error = failure["error_type"]
    entry = catalogue_entry(f"{error}:probe-rs")
    assert entry and entry["remediation"], failure
    assert failure.get("remediation") == entry["remediation"], failure
    classified = tools.call("classify_last_error")
    assert classified["ok"] is True and classified["error_type"] == error, classified
    assert classified["remediation"] == entry["remediation"], classified


def test_color_diagnostics_classify_contact_and_preserve_scoped_last_error(probe_rs):
    for index, (message, expected, contact) in enumerate((
        ("No connected probes were found.", "adapter_not_found", NOT_CONTACTED),
        ("Probe not found", "adapter_not_found", NOT_CONTACTED),
        (ACCESS_DENIED, "adapter_not_found", NOT_CONTACTED),
        ("Failed to open the debug probe.", "adapter_not_found", NOT_CONTACTED),
        ("Probe is already in use", "device_busy", NOT_CONTACTED),
        ("Connecting to the chip was unsuccessful.", "target_not_detected", CONTACT_UNPROVEN),
        ("The protocol speed could not be set to '4000' kHz.", None, CONTACT_UNPROVEN),
    )):
        fingerprints = []
        for ansi in (False, True):
            config = runtime_config(probe_rs.root / f"diagnostic-{index}-{ansi}")
            diagnostic = color(message) if ansi else message + "\n"
            probe_rs.raw("read", stderr=diagnostic, status=1)
            with service(config) as tools:
                result = tools.call("probe_target")
                assert result["ok"] is False, result
                if expected is not None:
                    assert result["error_type"] == expected, result
                assert_contact(result, contact)
                assert_scoped_remediation(tools, result)
            fingerprints.append((result["error_type"], result.get("backend_error_type"), result["remediation"]))
        assert fingerprints[0] == fingerprints[1], fingerprints


def test_timeout_reaps_process_tree_and_reports_uncertain_contact(probe_rs):
    probe_rs.set(HANG="read")
    config = runtime_config(probe_rs.root / "workspace", timeout_s=scaled_time_bound(2))
    start = time.monotonic()
    result = call(config, "probe_target")
    assert time.monotonic() - start < scaled_time_bound(15), result
    assert result["ok"] is False and result["error_type"] == "timeout", result
    assert_contact(result, CONTACT_UNPROVEN)
    [record] = probe_rs.opened()
    assert_pinned_ram_read(record)
    pids = (record["pid"], record["child_pid"])
    assert all(isinstance(pid, int) for pid in pids), record
    deadline = time.monotonic() + scaled_time_bound(3)
    while any(process_is_running(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not any(process_is_running(pid) for pid in pids), pids


def assert_redacted(content, values):
    normalized = content.replace("\\\\", "\\").replace("\\", "/").lower()
    assert all(value.replace("\\", "/").lower() not in normalized for value in values), (
        "A probe serial or host path was disclosed"
    )


def test_live_probe_ids_and_host_paths_are_redacted_from_logs_reports_and_exported_evidence(probe_rs):
    workspace = probe_rs.root / "workspace"
    tools_dir = probe_rs.root / "private-tool-install"
    tools_dir.mkdir()
    executable = tools_dir / FAKE.name
    shutil.copyfile(FAKE, executable)
    config = runtime_config(workspace, executable=executable, flash_address=FLASH_ADDRESS)
    listing = call(config, "debugger_probes_list")
    assert listing["ok"] is True, listing
    assert fake.SERIAL in json.dumps(listing["probes"]) and fake.OTHER_SERIAL in json.dumps(listing["probes"])
    discovery_report = (workspace / listing["report_path"]).read_text(encoding="utf-8")
    assert json.loads(discovery_report)["tool"] == "debugger_probes_list"
    private_values = (fake.SERIAL, fake.OTHER_SERIAL, str(executable))
    assert_redacted(discovery_report, private_values)

    diagnostic_path = probe_rs.root / "private-diagnostic-path"
    probe_rs.raw(
        "download", stdout=f"Opened probe {fake.SELECTOR}\n{diagnostic_path}\n{executable}\n",
        stderr="The flashing procedure failed for '{artifact}'.\n" + fake.FLASH_MISMATCH + "\n", status=1,
    )
    flash = call(config, "flash_firmware", firmware(workspace))
    assert flash["ok"] is False and flash["error_type"] == "verify_failed", flash
    [download] = probe_rs.opened()
    staged = next(arg for arg in download["argv"] if arg.endswith(".bin"))
    values = (*private_values, str(diagnostic_path), staged)

    evidence = workspace / "evidence"
    report = workspace / flash["report_path"]
    log = workspace / flash["log_path"]
    assert fake.FLASH_MISMATCH in log.read_text(encoding="utf-8")
    write_run_evidence(str(report), str(evidence), workspace=workspace, environ={})
    exported = [path for path in evidence.rglob("*") if path.is_file()]
    assert exported
    checked = [json.dumps(flash)]
    for directory in ("logs", "reports"):
        checked.extend(
            path.read_text(encoding="utf-8") for path in (workspace / ".agentic-hil" / directory).rglob("*")
            if path.is_file()
        )
    checked.extend(path.read_text(encoding="utf-8") for path in exported)
    for content in checked:
        assert_redacted(content, values)
