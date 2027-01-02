"""The `adapters` section: what loads, what is refused, and what an agent may change in it (issue #1229).

The section names a local program that speaks SCPI over stdio, the instrument it
stands for, and the limits its owner sets. Loading it is where every rule about
the entry is enforced, so a file that breaks one never reaches a program.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import ROOT
from scpi_adapter_support import (
    ADAPTER,
    GRANT,
    MANUFACTURER,
    MODEL,
    RESOURCE,
    SAME_CALLS,
    SERIAL,
    STAND_IN,
    adapter_bench,
    adapter_entry,
    call,
    text_of,
    whole_ending,
    with_adapter,
    write_adapter_config,
)

from agentic_hil.config import ConfigError, load_authoritative_config

IDENTITY = {"manufacturer": MANUFACTURER, "model": MODEL, "serial_number": SERIAL}


def test_an_adapter_entry_is_accepted_with_its_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    declared = {
        "args": ["--unit", "1", "two words"],
        "limits": {"voltage": {"min": -0.1, "max": 3.3}, "current": {"min": 0, "max": 0.00001}},
        "ranges": ["LOW", "HIGH-2.5"],
        "faults": ["OPEN", "SHORT_1"],
        "permissions": {"allow_drive": True},
        "start_timeout_s": 12,
        "reply_timeout_s": 2.5,
        "shutdown_timeout_s": 3,
        "self_test_timeout_s": 90,
    }
    for version in (2, 3, 4):
        bench = adapter_bench(tmp_path / f"version-{version}", monkeypatch, entry=declared, config_version=version)

        assert set(bench.config.adapters) == {ADAPTER}, version
        entry = bench.config.adapters[ADAPTER]
        assert Path(entry.executable) == STAND_IN, version
        assert entry.args == ("--unit", "1", "two words"), version
        assert entry.resource_id == RESOURCE, version
        assert (entry.identity.manufacturer, entry.identity.model, entry.identity.serial_number) == (MANUFACTURER, MODEL, SERIAL), version
        # Exact decimals: a limit read through a binary float would not be the number in the file.
        assert set(entry.limits) == {"voltage", "current"}, version
        assert (entry.limits["voltage"].min, entry.limits["voltage"].max) == (Decimal("-0.1"), Decimal("3.3")), version
        assert (entry.limits["current"].min, entry.limits["current"].max) == (Decimal("0"), Decimal("0.00001")), version
        assert entry.ranges == ("LOW", "HIGH-2.5"), version
        assert entry.faults == ("OPEN", "SHORT_1"), version
        assert entry.permissions.allow_drive is True, version
        assert (entry.start_timeout_s, entry.reply_timeout_s, entry.shutdown_timeout_s, entry.self_test_timeout_s) == (12, 2.5, 3, 90), version

    minimal = adapter_bench(
        tmp_path / "minimal",
        monkeypatch,
        drop=("ranges", "faults", "permissions", "start_timeout_s", "reply_timeout_s", "shutdown_timeout_s", "self_test_timeout_s"),
    )
    entry = minimal.config.adapters[ADAPTER]
    assert entry.permissions.allow_drive is False
    assert (entry.start_timeout_s, entry.reply_timeout_s, entry.shutdown_timeout_s, entry.self_test_timeout_s) == (10, 5, 5, 30)
    assert (entry.ranges, entry.faults) == ((), ())


def test_each_broken_entry_rule_is_refused_without_the_serial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    valid = adapter_bench(tmp_path / "valid", monkeypatch)
    assert set(valid.config.adapters) == {ADAPTER}

    def entry(changes: dict[str, Any] | None = None, drop: tuple[str, ...] = ()) -> dict[str, Any]:
        return adapter_entry(valid.scenario_path, valid.log_path, changes, drop)

    def one(changes: dict[str, Any] | None = None, drop: tuple[str, ...] = ()) -> dict[str, Any]:
        return {ADAPTER: entry(changes, drop)}

    def without(field: str) -> dict[str, Any]:
        return {"identity": {key: value for key, value in IDENTITY.items() if key != field}}

    # Each row is the valid entry with one rule broken. The row's name is also
    # its directory, which the row about the workspace needs to know.
    inside = tmp_path / "executable-inside-the-workspace" / "workspace" / "source.py"
    inside.parent.mkdir(parents=True)
    inside.write_text("print('not run')\n", encoding="utf-8")
    directory = tmp_path / "programs"
    directory.mkdir()
    short_serial = "Q7Z"
    rows: list[tuple[str, dict[str, Any], int]] = [
        ("executable-relative", one({"executable": "tools/scpi-source"}), 2),
        ("executable-bare-name", one({"executable": "scpi-source"}), 2),
        ("executable-inside-the-workspace", one({"executable": inside.as_posix()}), 2),
        ("executable-is-a-directory", one({"executable": directory.as_posix()}), 2),
        ("args-not-a-list", one({"args": "--unit 1"}), 2),
        ("args-with-a-number", one({"args": ["--unit", 1]}), 2),
        ("no-manufacturer", one(without("manufacturer")), 2),
        ("no-model", one(without("model")), 2),
        ("no-serial-number", one(without("serial_number")), 2),
        ("serial-too-short", one({"identity": {**IDENTITY, "serial_number": short_serial}}), 2),
        ("no-limits", one(drop=("limits",)), 2),
        ("no-min", one({"limits": {"voltage": {"max": 3.3}}}), 2),
        ("no-max", one({"limits": {"voltage": {"min": 0}}}), 2),
        ("min-equals-max", one({"limits": {"voltage": {"min": 1, "max": 1}}}), 2),
        ("min-above-max", one({"limits": {"voltage": {"min": 2, "max": 1}}}), 2),
        ("range-with-a-comma", one({"ranges": ["LOW,HIGH"]}), 2),
        ("range-with-a-space", one({"ranges": ["LOW HIGH"]}), 2),
        ("range-with-a-line-feed", one({"ranges": ["LOW\nOUTP ON"]}), 2),
        ("fault-with-a-comma", one({"faults": ["OPEN,1"]}), 2),
        ("fault-with-a-space", one({"faults": ["OPEN 1"]}), 2),
        ("fault-with-a-line-feed", one({"faults": ["OPEN\n"]}), 2),
        ("resource-id-twice", {ADAPTER: entry(), "second": entry()}, 2),
        ("identity-twice", {ADAPTER: entry(), "second": entry({"resource_id": "bench-second"})}, 2),
        ("identity-twice-in-another-case", {ADAPTER: entry(), "second": entry({"resource_id": "bench-second", "identity": {**IDENTITY, "serial_number": SERIAL.lower()}})}, 2),
        ("resource-id-with-the-serial", one({"resource_id": f"bench-{SERIAL}"}), 2),
        ("allow-read", one({"permissions": {"allow_drive": True, "allow_read": True}}), 2),
        ("unknown-key", one({"baudrate": 9600}), 2),
        ("start-timeout-too-short", one({"start_timeout_s": 0.05}), 2),
        ("start-timeout-too-long", one({"start_timeout_s": 61}), 2),
        ("reply-timeout-too-short", one({"reply_timeout_s": 0.05}), 2),
        ("reply-timeout-too-long", one({"reply_timeout_s": 61}), 2),
        ("shutdown-timeout-too-short", one({"shutdown_timeout_s": 0.05}), 2),
        ("shutdown-timeout-too-long", one({"shutdown_timeout_s": 31}), 2),
        ("self-test-timeout-too-short", one({"self_test_timeout_s": 0.05}), 2),
        ("self-test-timeout-too-long", one({"self_test_timeout_s": 601}), 2),
        ("config-version-1", one(), 1),
    ]
    problems: list[str] = []
    for name, adapters, version in rows:
        workspace, _ = write_adapter_config(tmp_path / name, monkeypatch, adapters, config_version=version)
        try:
            load_authoritative_config(workspace)
        except ConfigError as error:
            printed = f"{error} {error!r} {text_of(error.to_dict())}".lower()
            problems.extend(f"{name}: the refusal prints the serial: {error}" for serial in (SERIAL, short_serial) if serial.lower() in printed)
        else:
            problems.append(f"{name}: the file loaded")
    # Another unit of the same model beside it is a second instrument.
    pair = {ADAPTER: entry(), "second": entry({"resource_id": "bench-second", "identity": {**IDENTITY, "serial_number": "SN-ADAPTER-0043"}})}
    workspace, _ = write_adapter_config(tmp_path / "two-units", monkeypatch, pair)
    assert set(load_authoritative_config(workspace).adapters) == set(pair)
    assert not problems, "\n".join(problems)


def test_only_the_drive_grant_can_be_written_and_only_to_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path / "grant", monkeypatch)
    bench.rewrite_config(lambda document: document.update(permissions={"allow_config_description_write": True, "allow_config_permissions_write": True}))
    bench.reload()
    limit = f"adapters.{ADAPTER}.limits.voltage.max"

    with bench.service(frontend="mcp") as service:
        before = bench.path.read_text(encoding="utf-8")
        raised = service.call("project_config_set", {"changes": [{"key": limit, "value": 5}]})
        assert raised["ok"] is False, raised
        assert bench.path.read_text(encoding="utf-8") == before

        narrowed = service.call("project_config_set", {"changes": [{"key": GRANT, "value": False}]})
        assert narrowed["ok"] is True, narrowed
        written = yaml.safe_load(bench.path.read_text(encoding="utf-8"))
        assert written["adapters"][ADAPTER]["permissions"]["allow_drive"] is False
        assert written["adapters"][ADAPTER]["limits"] == yaml.safe_load(before)["adapters"][ADAPTER]["limits"]

        after = bench.path.read_text(encoding="utf-8")
        widened = service.call("project_config_set", {"changes": [{"key": GRANT, "value": True}]})
        assert widened["ok"] is False, widened
        assert widened["error_type"] == "permission_widening_denied", widened
        assert bench.path.read_text(encoding="utf-8") == after

    # A reload takes device descriptions. The adapters section is not one of
    # them: the limits that were loaded stay the limits until a restart.
    edited = adapter_bench(tmp_path / "limits", monkeypatch)
    with edited.service(backend=None, frontend="mcp") as service:
        edited.rewrite_config(lambda document: document["adapters"][ADAPTER]["limits"]["voltage"].update(max=5))
        reloaded = service.call("project_config_reload_description")

        assert reloaded["ok"] is True, reloaded
        assert [key for key in reloaded["restart_required_for"] if key == "adapters" or key.startswith("adapters.")], reloaded
        assert service.config.adapters[ADAPTER].limits["voltage"].max == Decimal("3.3")
        refused = call(service, "adapter_set_value", quantity="voltage", value=4)
        assert refused["ok"] is False, refused
        assert refused["error_type"] == "adapter_limit_exceeded", refused
    assert edited.log() == []


def test_the_documentation_shows_the_configuration_one_example_and_every_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path / "commands", monkeypatch)
    page = (ROOT / "docs" / "scpi-adapters.md").read_text(encoding="utf-8")

    # Every command the program received is explained to whoever writes one.
    with bench.service() as service:
        for name, arguments in (*SAME_CALLS, ("adapter_set_value", {"quantity": "current", "value": 0.01}), ("adapter_measure", {"quantity": "current"})):
            result = service.call(name, with_adapter(arguments))
            assert result["ok"] is True, result
    received = {line if line.startswith("OUTP") else line.partition(" ")[0] for line in bench.lines()}
    assert {"OUTP ON", "OUTP OFF", "SOUR:RAMP", "SOUR:CURR"} <= received
    assert not sorted(command for command in received if command not in page)

    # The configuration it shows is one that loads, with a program that exists.
    blocks = [yaml.safe_load(block) for block in re.findall(r"^```ya?ml\n(.*?)^```", page, re.MULTILINE | re.DOTALL)]
    documented = next(block["adapters"] for block in blocks if isinstance(block, dict) and block.get("adapters"))
    for entry in documented.values():
        entry["executable"] = STAND_IN.as_posix()
    workspace, _ = write_adapter_config(tmp_path / "documented", monkeypatch, documented)
    assert set(load_authoritative_config(workspace).adapters) == set(documented)

    # The example is a whole bench. Only what belongs to this machine, and the
    # grant its owner decides on, is filled in.
    demo = ROOT / "examples" / "scpi_adapter_demo"
    example = yaml.safe_load((demo / "config.example.yaml").read_text(encoding="utf-8"))
    ((name, entry),) = example["adapters"].items()
    identity = entry["identity"]
    run = adapter_bench(
        tmp_path / "demo", monkeypatch, scenario={"identity": [identity["manufacturer"], identity["model"], identity["serial_number"], "1.0"]}
    )

    def fill_in(document: dict[str, Any]) -> None:
        roots = {key: document[key] for key in ("workspace_root", "state_root")}
        program = {"executable": STAND_IN.as_posix(), "args": [str(run.scenario_path), str(run.log_path)]}
        entry.update(program, permissions={"allow_drive": True})
        document.clear()
        document.update({**example, **roots})

    run.rewrite_config(fill_in)
    run.reload()
    assert set(run.config.adapters) == {name}

    from agentic_hil.test_reactor import TestReactor, load_test_config

    plan_path = run.workspace / ".agentic-hil" / "testconfig.yaml"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_bytes((demo / "testconfig.yaml").read_bytes())
    plan = load_test_config(str(plan_path), str(run.workspace))
    with run.service(backend=None) as service:
        result = TestReactor(run.config, service).run(plan)
        assert result["ok"] is True, json.dumps(result, indent=2, default=str)
        assert run.driving_lines()
        assert whole_ending(run.log())
