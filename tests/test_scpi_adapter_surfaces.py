"""The adapter tools through every interface that reaches them (issue #1229).

MCP, the command line, the pytest plugin and test plans are held to one list of
calls and to the same lines at the program, so none of them has a command, a
limit or an ending of its own. The last test follows a serial number through
everything a caller can read.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from scpi_adapter_support import (
    ADAPTER_TOOLS,
    LOCK_KEY,
    MANUFACTURER,
    MODEL,
    SAME_CALLS,
    SAME_LINES,
    SERIAL,
    AdapterBench,
    adapter_bench,
    call,
    plan_step,
    text_of,
    whole_ending,
    with_adapter,
    write_plan,
)
from support import scaled_time_bound
from test_mcp_envelope import INITIALIZE, INITIALIZED, TOOLS_LIST, lines, run_child, tools_call
from test_pytest_plugin import PLUGIN_ARGS

from agentic_hil import scheduler
from agentic_hil.config import ConfigError
from agentic_hil.contracts import DEVICE_SELECTOR
from agentic_hil.devices import DEVICE_KINDS
from agentic_hil.mcp import handle_mcp_message
from agentic_hil.test_reactor import TestReactor, load_test_config

# What each tool takes beside `adapter_id`. Only `release` may be left out.
ARGUMENTS: dict[str, set[str]] = {
    "adapter_status": set(),
    "adapter_measure": {"quantity"},
    "adapter_select_range": {"range"},
    "adapter_output": {"on", "release"},
    "adapter_set_value": {"quantity", "value"},
    "adapter_ramp": {"quantity", "start", "target", "duration_ms"},
    "adapter_inject_fault": {"fault"},
    "adapter_clear_fault": set(),
    "adapter_intermittent": {"period_ms", "duty", "seed"},
    "adapter_self_test": set(),
}
SET_VOLTAGE = {"quantity": "voltage", "value": 1.5}
SET_STEP = plan_step("adapter_set_value", SET_VOLTAGE)
OUTPUT_ON = plan_step("adapter_output", {"on": True})


def run_cli(bench: AdapterBench, calls: Sequence[tuple[str, dict[str, Any]]], *flags: str) -> subprocess.CompletedProcess[str]:
    """`agentic-hil adapter` with one `--call` for each of `calls`, in a process of its own."""
    arguments = [part for tool, given in calls for part in ("--call", tool, json.dumps(with_adapter(given)))]
    finished = subprocess.run(
        [sys.executable, "-m", "agentic_hil", "adapter", *flags, *arguments],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(bench.workspace),
        timeout=scaled_time_bound(180),
        check=False,
    )
    bench.wait_until_programs_ended()
    return finished


def load_plan(bench: AdapterBench, steps: Sequence[dict[str, Any]], **options: Any) -> Any:
    return load_test_config(str(write_plan(bench.workspace, steps, **options)), str(bench.workspace))


def test_the_ten_tools_are_listed_only_for_a_configured_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch)
    with bench.service() as service:
        listed = {tool["name"]: tool["inputSchema"] for tool in handle_mcp_message(TOOLS_LIST, service)["result"]["tools"]}

    assert set(ARGUMENTS) == set(ADAPTER_TOOLS)
    assert set(ADAPTER_TOOLS) <= set(listed), sorted(listed)
    for name, arguments in ARGUMENTS.items():
        assert set(listed[name]["properties"]) == {"adapter_id", *arguments}, (name, listed[name])
        assert set(listed[name]["required"]) == {"adapter_id", *arguments} - {"release"}, (name, listed[name])

    assert "adapter" in DEVICE_KINDS
    assert "adapter" in DEVICE_SELECTOR["properties"]["kind"]["enum"]

    def without_adapters(document: dict[str, Any]) -> None:
        del document["adapters"]

    bench.rewrite_config(without_adapters)
    bench.reload()
    with bench.service() as service:
        names = {tool["name"] for tool in handle_mcp_message(TOOLS_LIST, service)["result"]["tools"]}
    assert names and not names & set(ADAPTER_TOOLS), sorted(names & set(ADAPTER_TOOLS))
    assert bench.log() == []


def test_the_same_calls_work_over_mcp_stdio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch)
    requests = [tools_call(number, tool, with_adapter(arguments)) for number, (tool, arguments) in enumerate(SAME_CALLS, start=2)]

    finished = run_child(bench.workspace, lines(INITIALIZE, INITIALIZED, *requests).encode("utf-8"))
    bench.wait_until_programs_ended()

    assert finished.returncode == 0, finished.stderr.decode("utf-8", "replace")
    replies = [json.loads(line) for line in finished.stdout.decode("utf-8").splitlines()]
    assert [reply["id"] for reply in replies] == [1, *(request["id"] for request in requests)], replies
    for (tool, _arguments), reply in zip(SAME_CALLS, replies[1:], strict=True):
        assert reply["result"]["isError"] is False, reply
        assert reply["result"]["structuredContent"]["ok"] is True, reply
        assert reply["result"]["structuredContent"]["tool"] == tool, reply
    # The end of the server's input ends the session as a release would.
    assert bench.lines() == SAME_LINES
    assert len(bench.pids()) == 1


def test_the_same_calls_work_on_the_command_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path / "all", monkeypatch)
    finished = run_cli(bench, SAME_CALLS, "--json")

    assert finished.returncode == 0, finished.stdout + finished.stderr
    document = json.loads(finished.stdout)
    assert document["ok"] is True, document
    assert [(result["tool"], result["ok"]) for result in document["results"]] == [(tool, True) for tool, _arguments in SAME_CALLS], document
    assert document["ending"]["output_off_confirmed"] is True, document
    assert bench.lines() == SAME_LINES
    assert len(bench.pids()) == 1

    # The first failure ends the sequence. The output is switched off all the same.
    failing = adapter_bench(tmp_path / "failing", monkeypatch, scenario={"errors": {"MEAS:VOLT?": [[-230, "Data stale"]]}})
    stopped = run_cli(
        failing,
        [("adapter_set_value", SET_VOLTAGE), ("adapter_output", {"on": True}), ("adapter_measure", {"quantity": "voltage"}), ("adapter_clear_fault", {})],
        "--json",
    )

    assert stopped.returncode != 0, stopped.stdout + stopped.stderr
    document = json.loads(stopped.stdout)
    assert document["ok"] is False, document
    assert [result["ok"] for result in document["results"]] == [True, True, False], document
    assert document["results"][2]["error_type"] == "adapter_instrument_error", document
    assert document["ending"]["output_off_confirmed"] is True, document
    assert "SOUR:FAULT:CLE" not in failing.lines()
    assert whole_ending(failing.log()), failing.log()


def test_the_same_calls_work_through_the_pytest_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pytester: pytest.Pytester) -> None:
    bench = adapter_bench(tmp_path / "bench", monkeypatch, workspace=pytester.path)
    calls = [(tool, with_adapter(arguments)) for tool, arguments in SAME_CALLS]
    pytester.makepyfile(f"""
CALLS = {calls!r}


def test_same_calls(agentic_hil):
    for tool, arguments in CALLS:
        result = agentic_hil.call(tool, arguments)
        assert result["ok"] is True, result
""")

    result = pytester.runpytest(*PLUGIN_ARGS)

    result.assert_outcomes(passed=1)
    bench.wait_until_programs_ended()
    assert bench.lines() == SAME_LINES
    assert len(bench.pids()) == 1


def test_the_same_calls_work_as_plan_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for route in ("adapter_id", "device"):
        bench = adapter_bench(tmp_path / route, monkeypatch)
        steps = [plan_step(tool, arguments, route=route) for tool, arguments in SAME_CALLS]
        plan = load_plan(bench, steps)
        with bench.service() as service:
            result = TestReactor(bench.config, service).run(plan)

            assert result["ok"] is True, (route, result)
            assert [step["action"] for step in result["steps"]] == [tool for tool, _arguments in SAME_CALLS], (route, result)
            # The plan's own end sent the ending, not the end of the service.
            assert bench.lines() == SAME_LINES, route
        assert len(bench.pids()) == 1, route

        with pytest.raises(ConfigError) as refused:
            load_plan(bench, steps, version=8, name="outdated.yaml")
        assert refused.value.error_type == "test_config_invalid", refused.value.to_dict()
        assert refused.value.details["requires_plan_version"] == 9, refused.value.to_dict()


def test_a_failed_and_a_stopped_plan_switch_the_output_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steps = [SET_STEP, OUTPUT_ON, plan_step("adapter_select_range", {"range": "LOW"}), plan_step("adapter_clear_fault", {})]

    failing = adapter_bench(tmp_path / "failed", monkeypatch, scenario={"errors": {"SOUR:RANG LOW": [[-221, "Settings conflict"]]}})
    with failing.service() as service:
        failed = TestReactor(failing.config, service).run(load_plan(failing, steps))

        assert failed["ok"] is False, failed
        assert failed["failed_step"] == 3, failed
        assert failed["step_error_type"] == "adapter_instrument_error", failed
        assert failed["cleanup_ok"] is True, failed
        assert "SOUR:FAULT:CLE" not in failing.lines()
        assert whole_ending(failing.log()), failing.log()

    stopping = adapter_bench(tmp_path / "stopped", monkeypatch)
    with stopping.service() as service:
        reactor = TestReactor(stopping.config, service, stop_requested=lambda: "OUTP ON" in stopping.lines())
        stopped = reactor.run(load_plan(stopping, steps))

        assert stopped["ok"] is False, stopped
        assert stopped["stopped"] is True, stopped
        assert stopped["stopped_after_step"] == 2, stopped
        assert stopped["cleanup_ok"] is True, stopped
        assert "SOUR:RANG LOW" not in stopping.lines()
        assert whole_ending(stopping.log()), stopping.log()

    # Every step passed, and the output that does not go off still fails the plan.
    staying_on = adapter_bench(tmp_path / "staying-on", monkeypatch, scenario={"ignored": ["OUTP OFF"]})
    with staying_on.service() as service:
        unconfirmed = TestReactor(staying_on.config, service).run(load_plan(staying_on, [SET_STEP, OUTPUT_ON]))

        assert [step["result"]["ok"] for step in unconfirmed["steps"]] == [True, True], unconfirmed
        assert unconfirmed["ok"] is False, unconfirmed
        assert unconfirmed["cleanup_ok"] is False, unconfirmed
        assert "adapter_output_unconfirmed" in text_of(unconfirmed["cleanup_errors"]), unconfirmed


def test_a_plan_with_a_step_outside_the_limits_starts_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch)
    plan = load_plan(bench, [OUTPUT_ON, plan_step("adapter_set_value", {"quantity": "voltage", "value": 3.4})])
    with bench.service() as service:
        refused = TestReactor(bench.config, service).run(plan)

    assert refused["ok"] is False, refused
    assert refused["steps"] == [], refused
    assert refused["failed_step"] == 2, refused
    assert refused["validation_error"]["step"] == 2, refused
    assert bench.log() == []


def test_a_queued_plan_holds_the_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch)
    plan = load_plan(bench, [plan_step("adapter_status", {})])

    # The scheduler queues a plan under these keys.
    assert LOCK_KEY in scheduler.plan_devices(bench.config, plan).lock_keys
    assert bench.log() == []


def test_the_serial_is_masked_in_every_public_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spoken = {
        "errors": {"SOUR:VOLT 1.5": [[-310, f"unit {SERIAL} relay welded"]]},
        "stderr": {"SOUR:VOLT 1.5": f"{SERIAL} heatsink overheated"},
    }
    other_serial = "SN-OTHER-7781"
    rows: list[tuple[str, dict[str, Any], str, dict[str, Any], str, tuple[str, ...]]] = [
        ("repeated-by-the-program", spoken, "adapter_set_value", SET_VOLTAGE, "adapter_instrument_error", ("relay welded", "heatsink overheated")),
        ("another-unit", {"identity": [MANUFACTURER, MODEL, other_serial, "1.0"]}, "adapter_status", {}, "adapter_identity_mismatch", ()),
    ]
    for name, scenario, tool, arguments, error_type, words in rows:
        bench = adapter_bench(tmp_path / name, monkeypatch, scenario=scenario)
        # Everything a caller can read, and whether the program's own words have to be in it.
        outputs: list[tuple[str, str, bool]] = []
        with bench.service() as service:
            failed = call(service, tool, **arguments)
            assert failed["error_type"] == error_type, (name, failed)
            outputs.append(("tool result", text_of(failed), True))
            outputs.append(("last report", text_of(service.call("get_last_report", {})), True))
            outputs.append(("lease status", text_of(service.call("hardware_lease_status", {})), False))
            outputs.append(("MCP reply", text_of(handle_mcp_message(tools_call(1, tool, with_adapter(arguments)), service)), True))
        with bench.service() as service:
            planned = TestReactor(bench.config, service).run(load_plan(bench, [plan_step(tool, arguments)]))
            assert planned["step_error_type"] == error_type, (name, planned)
            outputs.append(("plan result", text_of(planned), True))
        for flags, complete in ((("--json",), True), ((), False)):
            finished = run_cli(bench, [(tool, arguments)], *flags)
            assert finished.returncode != 0, (name, flags, finished.stdout, finished.stderr)
            outputs.append((f"command line {flags}", finished.stdout + finished.stderr, complete))
        reports = [path for path in (bench.workspace / ".agentic-hil" / "reports").rglob("*") if path.is_file()]
        assert reports, name
        outputs.append(("report files", "\n".join(path.read_text(encoding="utf-8") for path in reports), True))

        for where, text, complete in outputs:
            for serial in (SERIAL, other_serial):
                assert serial.lower() not in text.lower(), (name, where, text)
            if complete:
                assert all(word in text for word in (error_type, *words)), (name, where, text)
