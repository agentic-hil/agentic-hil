"""Verify the effective environment at each backend subprocess boundary."""

from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from conftest import write_config
from power_supply_fakes import FakeDebugger
from scpi_adapter_support import ADAPTER, adapter_entry
from support import scaled_time_bound

from agentic_hil import can, canbroker, gdbmi, process, scpi_adapter
from agentic_hil.backends import common, esptool, gdbdebug, stlink_server
from agentic_hil.config import load_config
from agentic_hil.tools import AgenticHILToolService

CREDENTIALS = {
    "AGENTIC_HIL_BENCH_TOKEN": "fixture-bench-token",
    "OPENAI_API_KEY": "fixture-api-key",
    "UNRELATED_BACKEND_CREDENTIAL": "fixture-unrelated-credential",
    "PIP_INDEX_URL": "https://fixture:fixture-password@example.invalid/simple",
}
PLATFORM = {
    "PATH": "fixture-executable-search-path",
    "LANG": "C",
}
LOADER = {"LD_LIBRARY_PATH": "fixture-library-search-path"}
TOOLCHAIN = {**LOADER, "OPENOCD_SCRIPTS": "fixture-openocd-scripts"}
ESPTOOL_OVERRIDES = {
    "NO_COLOR": "1",
    "COLUMNS": "400",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUTF8": "1",
    "PYTHONUNBUFFERED": "1",
}


@pytest.mark.parametrize(
    ("boundary", "message"),
    [
        pytest.param("shared-command", "The shared backend command must retain platform and toolchain settings and exclude unrelated credentials.", id="shared-command"),
        pytest.param("esptool", "The esptool child must retain its private configuration and output overrides and exclude unrelated credentials.", id="esptool"),
        pytest.param("debug-server", "The debug server must retain platform and toolchain settings and exclude unrelated credentials.", id="debug-server"),
        pytest.param("gdb-mi", "The GDB/MI child must retain platform and toolchain settings and exclude unrelated credentials.", id="gdb-mi"),
        pytest.param("stlink-server", "The detached ST-Link sharing server must retain platform and toolchain settings and exclude unrelated credentials.", id="stlink-server"),
        pytest.param("can-bridge", "The CAN bridge must retain its runtime settings and exclude broker-only settings and unrelated credentials.", id="can-bridge"),
        pytest.param("socketcan-link", "The SocketCAN link query must receive only platform settings and exclude unrelated credentials.", id="socketcan-link"),
        pytest.param("can-broker", "The detached CAN broker must retain Python runtime settings, AGENTIC_HIL_CONFIG and XDG_RUNTIME_DIR and exclude unrelated credentials.", id="can-broker"),
        pytest.param("stlink-taskkill", "The Windows ST-Link cleanup child must receive only platform settings and exclude unrelated credentials.", id="stlink-taskkill"),
        pytest.param("process-taskkill-and-retry", "Both Windows process cleanup attempts must receive only platform settings and exclude unrelated credentials.", id="process-taskkill-and-retry"),
        pytest.param("scpi-adapter", "The SCPI adapter program must retain its runtime settings and exclude unrelated credentials.", id="scpi-adapter"),
    ],
)
def test_launch_double_checks_effective_environment_and_parent_is_unchanged(
    boundary: str, message: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = tmp_path / "backend"
    executable.touch()
    broker_settings = {"AGENTIC_HIL_CONFIG": str(tmp_path / "authoritative.yaml"), "XDG_RUNTIME_DIR": str(tmp_path)}
    operator_esptool = {
        "ESPTOOL_CFGFILE": str(tmp_path / "operator.cfg"),
        "ESPTOOL_PORT": "operator-port",
        "NO_COLOR": "operator-color",
        "COLUMNS": "59",
        "PYTHONIOENCODING": "latin-1",
    }
    bus_yaml = (
        "can_buses:\n"
        "  fixture-bus:\n"
        "    adapter: process\n"
        "    channel: fixture-bus\n"
        f'    executable: "{executable.as_posix()}"\n'
    )
    settings: dict[str, Any] = {"can_buses_yaml": bus_yaml}
    if boundary == "scpi-adapter":
        entry = adapter_entry(tmp_path / "scenario.json", tmp_path / "events.jsonl")
        # Written verbatim as its own top-level section, which config version 2 is the first to take.
        settings = {"config_version": 2, "power_supplies_yaml": yaml.safe_dump({"adapters": {ADAPTER: entry}}, sort_keys=False)}
    config = load_config(str(write_config(tmp_path, **settings)))
    parent = {**PLATFORM, **TOOLCHAIN, **broker_settings, **operator_esptool, **CREDENTIALS}
    for name, value in parent.items():
        monkeypatch.setenv(name, value)
    launches: list[list[str]] = []

    def check_launch(command: list[str], env: dict[str, str] | None) -> None:
        effective = {name.upper(): value for name, value in (os.environ if env is None else env).items()}
        required = dict(PLATFORM)
        allowed = set(required)
        if boundary in {"shared-command", "debug-server", "gdb-mi", "stlink-server"}:
            required.update(TOOLCHAIN)
        elif boundary in {"esptool", "can-bridge", "can-broker", "scpi-adapter"}:
            required.update(LOADER)
            allowed.update(TOOLCHAIN)
        if boundary == "can-broker":
            required.update(broker_settings)
        if boundary == "esptool":
            required.update(ESPTOOL_OVERRIDES)
            allowed.add("ESPTOOL_CFGFILE")
        allowed.update(required)

        if (
            any(effective.get(name) != value for name, value in required.items())
            or ((parent.keys() - allowed) & effective.keys())
            or not set(CREDENTIALS.values()).isdisjoint(effective.values())
        ):
            raise AssertionError(message)
        launches.append(command)

    def command_child(command, *, cwd, env=None, **options):
        check_launch(command, env)
        if boundary == "esptool":
            private_config = Path(env["ESPTOOL_CFGFILE"])
            assert private_config == Path(cwd) / "esptool.cfg"
            assert private_config.read_text(encoding="utf-8") == "[esptool]\n"
        return SimpleNamespace(communicate=lambda **kwargs: (b"", b""), returncode=0)

    def refuse_child(command, *, env=None, **options):
        check_launch(command, env)
        raise FileNotFoundError("test double did not start a child")

    def exit_child(command, *, env=None, **options):
        check_launch(command, env)
        return SimpleNamespace(
            returncode=0, poll=lambda: 0, wait=lambda **kwargs: 0, stdout=io.StringIO(), stderr=io.StringIO(),
        )

    if boundary in {"shared-command", "esptool"}:
        monkeypatch.setattr(common, "spawn_managed_process", command_child)
        monkeypatch.setattr(common, "terminate_process_tree", lambda *args: None)
        if boundary == "esptool":
            result = esptool.EsptoolBackend(config)._spawn_esptool([str(executable), "version"], 0)
        else:
            result = common.spawn_command([str(executable), "--version"], str(tmp_path), 0)
        assert result.returncode == 0
    elif boundary == "debug-server":
        monkeypatch.setattr(gdbdebug, "spawn_managed_process", refuse_child)
        monkeypatch.setattr(gdbdebug, "reserve_tcp_port", lambda: SimpleNamespace(port=3333, release=lambda: None))
        sessions = gdbdebug.GdbDebugSessions(
            config, "openocd", lambda: {}, lambda path, port, halt: [path], lambda text: "", gdbdebug.GdbServerSteps(ready_line=None),
        )
        result = sessions._start_attempt("debug_start_session", {}, "attach", {"executable_path": str(executable)}, {}, 0, "", 0)
        assert result["error_type"] == "debugger_not_found"
    elif boundary == "gdb-mi":
        monkeypatch.setattr(gdbmi, "spawn_managed_process", exit_child)
        client = gdbmi.GdbMiClient(str(executable), str(tmp_path))
        for reader in client.reader_threads:
            reader.join(timeout=scaled_time_bound(1))
            assert not reader.is_alive()
    elif boundary == "stlink-server":
        monkeypatch.setattr(stlink_server, "snapshot_process_images", tuple)
        monkeypatch.setattr(stlink_server, "_read_record", lambda port: None)
        monkeypatch.setattr(stlink_server, "stlink_server_listening", lambda port: False)
        monkeypatch.setattr(stlink_server, "spawn_detached_process", refuse_child)
        share = stlink_server._take_share(7184, lambda: str(executable), tmp_path / "stlink.log", str, 0)
        assert share.record["mode"] == "direct"
    elif boundary == "can-bridge":
        monkeypatch.setattr(can, "spawn_managed_process", refuse_child)
        result = can.open_process_adapter(config, "fixture-bus", config.can_buses["fixture-bus"], False)
        assert result["error_type"] == "can_adapter_process_start_failed"
    elif boundary == "socketcan-link":
        monkeypatch.setattr(can, "IP_COMMAND_PATHS", (str(executable),))
        monkeypatch.setattr(can, "subprocess", SimpleNamespace(
            run=refuse_child, SubprocessError=subprocess.SubprocessError,
        ))
        result = can.socketcan_link_listen_only("can0")
        assert result["listen_only"] is False
    elif boundary == "can-broker":
        monkeypatch.setattr(canbroker, "spawn_detached_process", exit_child)
        canbroker._spawn_broker(config, "fixture-bus", "fixture-bus-key", tmp_path)
    elif boundary == "scpi-adapter":
        monkeypatch.setattr(scpi_adapter, "spawn_managed_process", refuse_child)
        service = AgenticHILToolService(config, backend=FakeDebugger())
        try:
            result = service.call("adapter_status", {"adapter_id": ADAPTER})
        finally:
            service.close()
        assert result["error_type"] == "adapter_start_failed"
    elif boundary == "stlink-taskkill":
        monkeypatch.setattr(stlink_server, "os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(stlink_server, "subprocess", SimpleNamespace(run=exit_child, DEVNULL=subprocess.DEVNULL))
        stlink_server._signal(123, force=True)
    else:
        monkeypatch.setattr(process, "os", SimpleNamespace(name="nt"))
        monkeypatch.setattr(process, "subprocess", SimpleNamespace(
            run=exit_child, DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired,
        ))
        attempts = 0

        def wait(*, timeout):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise subprocess.TimeoutExpired("fixture-child", timeout)
            return 0

        child = SimpleNamespace(pid=123, wait=wait, poll=lambda: 0 if attempts == 2 else None)
        process._terminate_process_tree(child, 0)
        assert attempts == 2
        assert child._agentic_hil_tree_reaped is True

    assert len(launches) == (2 if boundary == "process-taskkill-and-retry" else 1)
    assert {name: os.environ[name] for name in parent} == parent


def test_esptool_filters_the_supplied_base_without_mutating_it(tmp_path: Path) -> None:
    config_file = str(tmp_path / "esptool.cfg")
    base = {**PLATFORM, **LOADER, **CREDENTIALS, "ESPTOOL_CFGFILE": "operator.cfg", "ESPTOOL_BAUD": "9600"}
    snapshot = dict(base)
    environment = esptool.esptool_environment(config_file, base=base)
    required = {**PLATFORM, **LOADER, **ESPTOOL_OVERRIDES, "ESPTOOL_CFGFILE": config_file}
    if (
        any(environment.get(name) != value for name, value in required.items())
        or {"ESPTOOL_BAUD", *CREDENTIALS} & environment.keys()
        or not set(CREDENTIALS.values()).isdisjoint(environment.values())
    ):
        raise AssertionError("The supplied esptool base must exclude unrelated credentials before private overrides are applied.")
    assert base == snapshot


def test_spawn_command_preserves_explicit_replacements_including_empty(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    environments = []

    def spawn(command, *, env=None, **kwargs):
        environments.append(None if env is None else dict(env))
        return SimpleNamespace(communicate=lambda **kwargs: (b"", b""), returncode=0)

    monkeypatch.setattr(common, "spawn_managed_process", spawn)
    monkeypatch.setattr(common, "terminate_process_tree", lambda *args: None)
    common.spawn_command(["fixture-tool"], str(tmp_path), 0, env={})
    common.spawn_command(["fixture-tool"], str(tmp_path), 0, env={"FIXTURE_SETTING": "explicit"})
    assert environments == [{}, {"FIXTURE_SETTING": "explicit"}]
