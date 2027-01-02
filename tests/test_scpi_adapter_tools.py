"""The ten adapter tools against a stand-in program: what each sends, and what is refused before contact (issue #1229).

The event log of the stand-in is the evidence. A call that reached the program
is judged by the exact lines it received, a call that had to be refused by the
log staying empty: no program was ever started.
"""

from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from scpi_adapter_support import (
    ADAPTER,
    ENDING,
    GRANT,
    OPENING,
    OUTPUT_LINES,
    STATUS_LINES,
    adapter_bench,
    call,
    release,
    switch_on,
)
from support import scaled_time_bound

# Every form that changes what the instrument does, and so needs the grant.
DRIVING_CALLS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("adapter_select_range", {"range": "LOW"}),
    ("adapter_output", {"on": True}),
    ("adapter_output", {"on": False}),
    ("adapter_set_value", {"quantity": "voltage", "value": 1.5}),
    ("adapter_set_value", {"quantity": "current", "value": 0.01}),
    ("adapter_ramp", {"quantity": "voltage", "start": 0.5, "target": 2.5, "duration_ms": 50}),
    ("adapter_ramp", {"quantity": "current", "start": 0, "target": 0.01, "duration_ms": 50}),
    ("adapter_inject_fault", {"fault": "OPEN"}),
    ("adapter_clear_fault", {}),
    ("adapter_intermittent", {"period_ms": 100, "duty": 0.25, "seed": 7}),
    ("adapter_self_test", {}),
)


def test_each_tool_sends_its_command_and_reads_the_error_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch, scenario={"replies": {"MEAS:VOLT?": "+1.50200E+00", "MEAS:CURR?": "-3.4E-03"}})
    rows: list[tuple[str, dict[str, Any], list[str], dict[str, Any]]] = [
        ("adapter_status", {}, STATUS_LINES, {"output_on": False}),
        ("adapter_measure", {"quantity": "voltage"}, ["MEAS:VOLT?", "SYST:ERR?"], {"quantity": "voltage", "value": 1.502}),
        ("adapter_measure", {"quantity": "current"}, ["MEAS:CURR?", "SYST:ERR?"], {"quantity": "current", "value": -0.0034}),
        ("adapter_select_range", {"range": "LOW"}, ["SOUR:RANG LOW", "SYST:ERR?"], {}),
        ("adapter_set_value", {"quantity": "voltage", "value": 1.5}, ["SOUR:VOLT 1.5", "SYST:ERR?"], {}),
        ("adapter_set_value", {"quantity": "current", "value": 0.01}, ["SOUR:CURR 0.01", "SYST:ERR?"], {}),
        # Python writes this number as 1e-05. The instrument gets plain decimals.
        ("adapter_set_value", {"quantity": "current", "value": 0.00001}, ["SOUR:CURR 0.00001", "SYST:ERR?"], {}),
        ("adapter_output", {"on": True}, ["OUTP ON", "SYST:ERR?", *OUTPUT_LINES], {"output_on": True}),
        ("adapter_status", {}, STATUS_LINES, {"output_on": True}),
        (
            "adapter_ramp",
            {"quantity": "voltage", "start": 0.5, "target": 2.5, "duration_ms": 50},
            ["SOUR:RAMP VOLT,0.5,2.5,50", "SYST:ERR?"],
            {},
        ),
        (
            "adapter_ramp",
            {"quantity": "current", "start": 0, "target": 0.02, "duration_ms": 60},
            ["SOUR:RAMP CURR,0,0.02,60", "SYST:ERR?"],
            {},
        ),
        ("adapter_inject_fault", {"fault": "OPEN"}, ["SOUR:FAULT OPEN", "SYST:ERR?"], {}),
        ("adapter_clear_fault", {}, ["SOUR:FAULT:CLE", "SYST:ERR?"], {}),
        ("adapter_intermittent", {"period_ms": 100, "duty": 0.25, "seed": 7}, ["SOUR:FAULT:INT 100,0.25,7", "SYST:ERR?"], {}),
        ("adapter_output", {"on": False}, ["OUTP OFF", "SYST:ERR?", *OUTPUT_LINES], {"output_on": False}),
        ("adapter_self_test", {}, [*OUTPUT_LINES, "*TST?", "SYST:ERR?"], {"self_test_code": 0}),
        (
            "adapter_output",
            {"on": False, "release": True},
            ENDING,
            {"was_active": True, "output_off_confirmed": True, "exit_code": 0, "killed": False},
        ),
    ]
    with bench.service() as service:
        # The call that opens the session checks the instrument first, and then
        # still sends everything it sends on an open one.
        opened = call(service, "adapter_status")
        assert opened["ok"] is True, opened
        assert bench.lines() == [*OPENING, *STATUS_LINES]

        for name, arguments, expected, fields in rows:
            sent_before = len(bench.lines())
            result = call(service, name, **arguments)
            row = (name, arguments, result)
            assert result["ok"] is True, row
            assert (result["tool"], result["adapter_id"]) == (name, ADAPTER), row
            assert {key: result.get(key) for key in fields} == fields, row
            assert bench.lines()[sent_before:] == expected, row
    assert len(bench.pids()) == 1


def test_a_ramp_may_answer_at_its_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reply_timeout_s = min(scaled_time_bound(1.5), 30)
    ramp_s = 1.5 * reply_timeout_s
    bench = adapter_bench(tmp_path, monkeypatch, scenario={"ramp_delay_s": ramp_s}, entry={"reply_timeout_s": reply_timeout_s})
    with bench.service() as service:
        opened = call(service, "adapter_status")
        assert opened["ok"] is True, opened
        started = time.monotonic()
        result = call(service, "adapter_ramp", quantity="voltage", start=0, target=3, duration_ms=round(ramp_s * 1000))
        elapsed = time.monotonic() - started

        assert result["ok"] is True, result
        # The answer really came later than an ordinary reply may.
        assert elapsed > reply_timeout_s, elapsed


def test_a_self_test_has_a_wait_of_its_own_and_needs_the_output_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reply_timeout_s = min(scaled_time_bound(1), 30)
    slow = {"self_test_delay_s": 1.5 * reply_timeout_s}
    patient = adapter_bench(tmp_path / "patient", monkeypatch, scenario=slow, entry={"reply_timeout_s": reply_timeout_s, "self_test_timeout_s": 60})
    with patient.service() as service:
        passed = call(service, "adapter_self_test")
        assert passed["ok"] is True, passed

        assert switch_on(service)["ok"] is True
        sent_before = len(patient.lines())
        refused = call(service, "adapter_self_test")
        assert refused["ok"] is False, refused
        assert refused["error_type"] == "adapter_output_on", refused
        assert patient.lines()[sent_before:] == OUTPUT_LINES
        # The session and the output it switched on are still there.
        assert call(service, "adapter_status")["output_on"] is True

    impatient = adapter_bench(tmp_path / "impatient", monkeypatch, scenario={"self_test_delay_s": 2}, entry={"self_test_timeout_s": 0.2})
    with impatient.service() as service:
        failed = call(service, "adapter_self_test")
        assert failed["error_type"] == "adapter_timeout", failed
        assert failed["timeout_s"] == 0.2, failed


def test_the_output_goes_on_only_with_a_value_set_since_the_last_range(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch, scenario={"errors": {"SOUR:VOLT 2": [[-222, "Data out of range"]]}})
    ramp = {"quantity": "voltage", "start": 0, "target": 1, "duration_ms": 50}

    def refused(service: Any) -> None:
        sent_before = len(bench.lines())
        result = call(service, "adapter_output", on=True)
        assert result["ok"] is False, result
        assert result["error_type"] == "adapter_value_not_set", result
        assert result["side_effect_status"] == "not_started" and result["remediation"], result
        assert len(bench.lines()) == sent_before

    with bench.service() as service:
        refused(service)
        assert bench.log() == []
        assert call(service, "adapter_status")["ok"] is True
        refused(service)
        for name, arguments in (("adapter_set_value", {"quantity": "voltage", "value": 1}), ("adapter_ramp", ramp)):
            assert call(service, name, **arguments)["ok"] is True, name
            assert call(service, "adapter_output", on=True)["ok"] is True, name
            assert call(service, "adapter_output", on=False)["ok"] is True, name
            # The value set is still the one the session chose, until the range changes.
            assert call(service, "adapter_output", on=True)["ok"] is True, name
            assert call(service, "adapter_select_range", range="LOW")["ok"] is True, name
            refused(service)
        # A value the instrument reported an error for may be half set.
        assert call(service, "adapter_set_value", quantity="voltage", value=1)["ok"] is True
        assert call(service, "adapter_set_value", quantity="voltage", value=2)["ok"] is False
        refused(service)
        # Nor does a value outlive its session.
        assert call(service, "adapter_set_value", quantity="voltage", value=1)["ok"] is True
        assert release(service)["ok"] is True
        refused(service)


def test_driving_needs_the_grant_and_reading_does_not(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch, entry={"permissions": {"allow_drive": False}})
    with bench.service() as service:
        for name, arguments in DRIVING_CALLS:
            refused = call(service, name, **arguments)
            row = (name, arguments, refused)
            assert refused["ok"] is False, row
            assert refused["error_type"] == "permission_denied", row
            assert refused["permission"] == GRANT, row
        assert bench.log() == []

        status = call(service, "adapter_status")
        assert status["ok"] is True, status
        measured = call(service, "adapter_measure", quantity="voltage")
        assert measured["ok"] is True, measured
        ended = release(service)
        assert ended["ok"] is True, ended
        assert ended["was_active"] is True, ended
        # Nothing may be switched without the grant, so nothing is claimed about the output.
        assert ended["output_off_confirmed"] is None, ended
    assert bench.driving_lines() == []
    assert bench.lines() == [*OPENING, *STATUS_LINES, "MEAS:VOLT?", "SYST:ERR?"]


def test_an_unlisted_name_or_quantity_answers_unsupported_without_contact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path / "listed", monkeypatch, entry={"limits": {"voltage": {"min": 0, "max": 3.3}}})
    without_faults = adapter_bench(tmp_path / "without-faults", monkeypatch, drop=("faults",))
    rows: list[tuple[Any, str, dict[str, Any], str]] = [
        (bench, "adapter_select_range", {"range": "MID"}, "MID"),
        (bench, "adapter_inject_fault", {"fault": "SHORT"}, "SHORT"),
        (bench, "adapter_set_value", {"quantity": "current", "value": 0.01}, "current"),
        (bench, "adapter_ramp", {"quantity": "current", "start": 0, "target": 0.01, "duration_ms": 50}, "current"),
        (bench, "adapter_measure", {"quantity": "current"}, "current"),
        (without_faults, "adapter_inject_fault", {"fault": "OPEN"}, "faults"),
        (without_faults, "adapter_clear_fault", {}, "faults"),
        (without_faults, "adapter_intermittent", {"period_ms": 100, "duty": 0.25, "seed": 7}, "faults"),
    ]
    for where, name, arguments, capability in rows:
        with where.service() as service:
            refused = call(service, name, **arguments)
        row = (name, arguments, refused)
        assert refused["ok"] is False, row
        assert refused["error_type"] == "not_supported", row
        assert refused["status"] == "unsupported", row
        assert refused["capability"] == capability, row
        assert refused["remediation"], row
    assert bench.log() == [] and without_faults.log() == []


def test_a_value_outside_the_limits_is_refused_without_contact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path / "standard", monkeypatch)
    fine = adapter_bench(tmp_path / "fine", monkeypatch, entry={"limits": {"voltage": {"min": 0, "max": 0.3}}})

    def ramp(quantity: str, start: float, target: float) -> dict[str, Any]:
        return {"quantity": quantity, "start": start, "target": target, "duration_ms": 50}

    rows: list[tuple[Any, str, dict[str, Any], float, float]] = [
        (bench, "adapter_set_value", {"quantity": "voltage", "value": -0.1}, -0.1, 0),
        (bench, "adapter_set_value", {"quantity": "voltage", "value": 3.4}, 3.4, 3.3),
        (bench, "adapter_set_value", {"quantity": "current", "value": -0.001}, -0.001, 0),
        (bench, "adapter_set_value", {"quantity": "current", "value": 0.021}, 0.021, 0.02),
        (bench, "adapter_ramp", ramp("voltage", -0.1, 1), -0.1, 0),
        (bench, "adapter_ramp", ramp("voltage", 3.4, 1), 3.4, 3.3),
        (bench, "adapter_ramp", ramp("voltage", 1, -0.1), -0.1, 0),
        (bench, "adapter_ramp", ramp("voltage", 1, 3.4), 3.4, 3.3),
        (bench, "adapter_ramp", ramp("current", 0.021, 0.01), 0.021, 0.02),
        (bench, "adapter_ramp", ramp("current", 0.01, 0.021), 0.021, 0.02),
        # One step of a binary float above the limit is above the limit.
        (fine, "adapter_set_value", {"quantity": "voltage", "value": 0.30000000000000004}, 0.30000000000000004, 0.3),
    ]
    for where, name, arguments, requested, limit in rows:
        with where.service() as service:
            refused = call(service, name, **arguments)
        row = (name, arguments, refused)
        assert refused["ok"] is False, row
        assert refused["error_type"] == "adapter_limit_exceeded", row
        assert refused["quantity"] == arguments["quantity"], row
        assert Decimal(str(refused["requested_value"])) == Decimal(str(requested)), row
        assert Decimal(str(refused["limit"])) == Decimal(str(limit)), row
        assert str(requested) in refused["summary"] and str(limit) in refused["summary"], row
    assert bench.log() == [] and fine.log() == []

    # The limits themselves are allowed.
    with bench.service() as service:
        for name, arguments in (
            ("adapter_set_value", {"quantity": "voltage", "value": 0}),
            ("adapter_set_value", {"quantity": "voltage", "value": 3.3}),
            ("adapter_set_value", {"quantity": "current", "value": 0.02}),
            ("adapter_ramp", ramp("voltage", 0, 3.3)),
        ):
            accepted = call(service, name, **arguments)
            assert accepted["ok"] is True, (name, arguments, accepted)
    assert "SOUR:VOLT 3.3" in bench.lines() and "SOUR:RAMP VOLT,0,3.3,50" in bench.lines()


def test_a_missing_seed_and_out_of_range_arguments_are_refused_without_contact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch)
    rows: list[tuple[str, dict[str, Any], str]] = [
        ("adapter_intermittent", {"period_ms": 100, "duty": 0.25}, "invalid_argument"),
        ("adapter_intermittent", {"period_ms": 100, "duty": -0.01, "seed": 7}, "invalid_argument"),
        ("adapter_intermittent", {"period_ms": 100, "duty": 1.01, "seed": 7}, "invalid_argument"),
        ("adapter_intermittent", {"period_ms": 0, "duty": 0.25, "seed": 7}, "invalid_argument"),
        ("adapter_ramp", {"quantity": "voltage", "start": 0, "target": 1, "duration_ms": 0}, "invalid_argument"),
        ("adapter_output", {"on": True, "release": True}, "invalid_argument"),
        ("adapter_set_value", {"quantity": "voltage", "value": float("nan")}, "invalid_argument"),
        ("adapter_set_value", {"quantity": "voltage", "value": float("inf")}, "invalid_argument"),
        ("adapter_set_value", {"quantity": "voltage", "value": "1.5"}, "invalid_argument"),
        ("adapter_ramp", {"quantity": "voltage", "start": float("nan"), "target": 1, "duration_ms": 50}, "invalid_argument"),
        ("adapter_status", {"adapter_id": "elsewhere"}, "unknown_device"),
    ]
    with bench.service() as service:
        for name, arguments, error_type in rows:
            refused = service.call(name, {"adapter_id": ADAPTER, **arguments})
            row = (name, arguments, refused)
            assert refused["ok"] is False, row
            assert refused["error_type"] == error_type, row
    assert bench.log() == []
