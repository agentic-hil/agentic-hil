"""What a misbehaving adapter program or instrument turns into (issue #1229).

Every way the exchange can go wrong has its own error type, and each says
whether the session is still there afterwards. Nothing the program reports is
dropped: entries of the error queue and text on stderr reach the result beside
whatever else the call ran into.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from scpi_adapter_support import (
    MANUFACTURER,
    MODEL,
    OPENING,
    SERIAL,
    STATUS_LINES,
    adapter_bench,
    call,
    release,
    text_of,
)
from support import scaled_time_bound

SET_VOLTAGE = ("adapter_set_value", {"quantity": "voltage", "value": 1.5})
MEASURE = ("adapter_measure", {"quantity": "voltage"})
# What a line of the protocol, and what is kept of stderr, may hold at most.
LINE_BYTES = 4096


def entries(*pairs: tuple[int, str]) -> list[dict[str, Any]]:
    return [{"code": code, "text": text} for code, text in pairs]


def test_every_error_queue_entry_fails_the_call_with_its_code_and_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    after_set = ((-222, "Data out of range"), (-310, "System error"))
    after_measure = ((-230, "Data stale"),)
    bench = adapter_bench(tmp_path / "after", monkeypatch, scenario={"errors": {"SOUR:VOLT 1.5": after_set, "MEAS:VOLT?": after_measure}})
    with bench.service() as service:
        driven = call(service, SET_VOLTAGE[0], **SET_VOLTAGE[1])
        assert driven["ok"] is False, driven
        assert driven["error_type"] == "adapter_instrument_error", driven
        assert driven["instrument_errors"] == entries(*after_set), driven
        # Read to the answer that says the queue is empty.
        assert bench.lines() == [*OPENING, "SOUR:VOLT 1.5", "SYST:ERR?", "SYST:ERR?", "SYST:ERR?"]

        sent_before = len(bench.lines())
        read = call(service, MEASURE[0], **MEASURE[1])
        assert read["ok"] is False, read
        assert read["error_type"] == "adapter_instrument_error", read
        assert read["instrument_errors"] == entries(*after_measure), read
        assert bench.lines()[sent_before:] == ["MEAS:VOLT?", "SYST:ERR?", "SYST:ERR?"]

        # The session went on through both.
        working = call(service, "adapter_select_range", range="LOW")
        assert working["ok"] is True, working
        assert len(bench.pids()) == 1

    # An entry that was there before the first call belongs to nobody's command.
    # It fails the call before that command is sent, unless the command switches off.
    waiting = ((-100, "Command error"),)
    opening = [*OPENING, "SYST:ERR?"]
    driving = adapter_bench(tmp_path / "before-set", monkeypatch, scenario={"errors": {"*IDN?": waiting}})
    with driving.service() as service:
        held_back = call(service, SET_VOLTAGE[0], **SET_VOLTAGE[1])
        assert held_back["ok"] is False, held_back
        assert held_back["error_type"] == "adapter_instrument_error", held_back
        assert held_back["instrument_errors"] == entries(*waiting), held_back
        assert driving.lines() == opening
        repeated = call(service, SET_VOLTAGE[0], **SET_VOLTAGE[1])
        assert repeated["ok"] is True, repeated
        assert len(driving.pids()) == 1

    switching = adapter_bench(tmp_path / "before-off", monkeypatch, scenario={"errors": {"*IDN?": waiting}})
    with switching.service() as service:
        switched = call(service, "adapter_output", on=False)
        assert switched["ok"] is False, switched
        assert switched["error_type"] == "adapter_instrument_error", switched
        assert switched["instrument_errors"] == entries(*waiting), switched
        assert switching.lines() == [*opening, "OUTP OFF", "SYST:ERR?", "OUTP?", "SYST:ERR?"]


def test_an_error_queue_that_never_empties_ends_the_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch, scenario={"endless_errors": True})
    with bench.service() as service:
        failed = call(service, SET_VOLTAGE[0], **SET_VOLTAGE[1])

        assert failed["ok"] is False, failed
        assert failed["error_type"] == "adapter_instrument_error", failed
        expected = entries(*((-350, f"Queue entry {number}") for number in range(1, 33)))
        assert failed["instrument_errors"][:32] == expected, failed
        lines = bench.lines()
        assert lines[:33] == ["*IDN?", *["SYST:ERR?"] * 32], lines
        # The reading stopped there: what follows is the ending, not a 33rd entry.
        assert lines[33:34] != ["SYST:ERR?"], lines
        assert "SOUR:VOLT 1.5" not in lines

        bench.wait_until_programs_ended()
        ended = release(service)
        assert ended["was_active"] is False, ended
    assert len(bench.pids()) == 1


def test_another_identity_is_refused_before_any_other_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    right = [MANUFACTURER, MODEL, SERIAL, "1.0"]
    rows = [
        ("manufacturer", ["OTHER", *right[1:]]),
        ("model", [right[0], "SIG-2", *right[2:]]),
        ("serial", [*right[:2], "SN-ADAPTER-0043", right[3]]),
    ]
    for name, identity in rows:
        bench = adapter_bench(tmp_path / name, monkeypatch, scenario={"identity": identity})
        with bench.service() as service, bench.service() as neighbour:
            refused = call(service, "adapter_output", on=True)

            assert refused["ok"] is False, (name, refused)
            assert refused["error_type"] == "adapter_identity_mismatch", (name, refused)
            assert [event["event"] for event in bench.log()] == ["start", "line", "eof", "exit"], name
            assert bench.lines() == ["*IDN?"], name

            # Nothing was driven, so nothing is held: another holder gets the adapter at once.
            bench.rewrite_scenario({})
            taken = call(neighbour, "adapter_status")
            assert taken["ok"] is True, (name, taken)


def test_each_process_failure_has_its_own_error_type(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unstartable = adapter_bench(tmp_path / "unstartable", monkeypatch)

    def refuse_to_spawn(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no such program")

    with unstartable.service() as service:
        with monkeypatch.context() as patch:
            patch.setattr("agentic_hil.scpi_adapter.spawn_managed_process", refuse_to_spawn)
            failed = call(service, "adapter_status")
        assert failed["ok"] is False, failed
        assert failed["error_type"] == "adapter_start_failed", failed
        assert release(service)["was_active"] is False
    assert unstartable.log() == []

    short = {"start_timeout_s": min(scaled_time_bound(2), 60)}
    impatient = {"reply_timeout_s": min(scaled_time_bound(1), 60)}
    status = ("adapter_status", {})
    rows: list[tuple[str, dict[str, Any], dict[str, Any], tuple[str, dict[str, Any]], str]] = [
        ("exit-at-start", {"start_exit": 3}, {}, status, "adapter_process_exited"),
        ("exit-on-a-command", {"exit_on": {"SOUR:VOLT 1.5": 4}}, {}, SET_VOLTAGE, "adapter_process_exited"),
        ("no-identity-answer", {"silent": ["*IDN?"]}, short, status, "adapter_timeout"),
        ("no-measurement-answer", {"silent": ["MEAS:VOLT?"]}, impatient, MEASURE, "adapter_timeout"),
        ("line-too-long", {"replies": {"MEAS:VOLT?": "1" * (LINE_BYTES + 1)}}, {}, MEASURE, "adapter_reply_oversized"),
        ("not-a-number", {"replies": {"MEAS:VOLT?": "volts"}}, {}, MEASURE, "adapter_reply_malformed"),
        ("not-finite", {"replies": {"MEAS:VOLT?": "nan"}}, {}, MEASURE, "adapter_reply_malformed"),
        ("not-ascii", {"replies": {"MEAS:VOLT?": "1.5\u00b5"}}, {}, MEASURE, "adapter_reply_malformed"),
        ("empty-line", {"replies": {"MEAS:VOLT?": ""}}, {}, MEASURE, "adapter_reply_malformed"),
        ("three-identity-fields", {"replies": {"*IDN?": f"{MANUFACTURER},{MODEL},{SERIAL}"}}, {}, status, "adapter_reply_malformed"),
        ("output-neither-on-nor-off", {"replies": {"OUTP?": "2"}}, {}, status, "adapter_reply_malformed"),
        ("error-without-a-code", {"replies": {"SYST:ERR?": "No error"}}, {}, status, "adapter_reply_malformed"),
        ("line-nobody-asked-for", {"unasked": {"SOUR:VOLT 1.5": "READY"}}, {}, SET_VOLTAGE, "adapter_reply_malformed"),
    ]
    for name, scenario, entry, (tool, arguments), error_type in rows:
        bench = adapter_bench(tmp_path / name, monkeypatch, scenario=scenario, entry=entry)
        with bench.service() as service:
            failed = call(service, tool, **arguments)
            assert failed["ok"] is False, (name, failed)
            assert failed["error_type"] == error_type, (name, failed)
            # The session ended with the failure, so there is none left to release.
            ended = release(service)
            assert ended["was_active"] is False, (name, ended)
        assert len(bench.pids()) <= 1, name


def test_stderr_text_fails_the_call_without_changing_the_exchange(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clean = adapter_bench(tmp_path / "clean", monkeypatch)
    with clean.service() as service:
        for name, arguments in (SET_VOLTAGE, MEASURE):
            assert call(service, name, **arguments)["ok"] is True
        undisturbed = clean.lines()

    # Beside valid answers: the call fails, the lines are the same, the session stays.
    noisy = adapter_bench(tmp_path / "noisy", monkeypatch, scenario={"stderr": {"SOUR:VOLT 1.5": "heatsink 81 C"}})
    with noisy.service() as service:
        failed = call(service, SET_VOLTAGE[0], **SET_VOLTAGE[1])
        assert failed["ok"] is False, failed
        assert failed["error_type"] == "adapter_stderr_output", failed
        assert "heatsink 81 C" in failed["stderr"], failed
        assert failed["stderr_truncated"] is False, failed
        following = call(service, MEASURE[0], **MEASURE[1])
        assert following["ok"] is True, following
        assert noisy.lines() == undisturbed
        assert len(noisy.pids()) == 1

    # Before the first answer, from the right instrument.
    at_start = adapter_bench(tmp_path / "at-start", monkeypatch, scenario={"stderr_at_start": "calibration overdue"})
    with at_start.service() as service:
        failed = call(service, "adapter_status")
        assert failed["error_type"] == "adapter_stderr_output", failed
        assert "calibration overdue" in failed["stderr"], failed
        assert at_start.lines() == [*OPENING, *STATUS_LINES]

    # More than is kept: cut, and marked as cut.
    flooding = adapter_bench(tmp_path / "flooding", monkeypatch, scenario={"stderr": {"SOUR:VOLT 1.5": "x" * (LINE_BYTES + 900)}})
    with flooding.service() as service:
        failed = call(service, SET_VOLTAGE[0], **SET_VOLTAGE[1])
        assert failed["error_type"] == "adapter_stderr_output", failed
        assert failed["stderr_truncated"] is True, failed
        assert failed["stderr"].startswith("x") and len(failed["stderr"].encode("utf-8")) <= LINE_BYTES, len(failed["stderr"])

    # A line on stderr that reads like an answer is still not one.
    misplaced = adapter_bench(
        tmp_path / "misplaced",
        monkeypatch,
        scenario={"silent": ["MEAS:VOLT?"], "stderr": {"MEAS:VOLT?": "1.5"}},
        entry={"reply_timeout_s": min(scaled_time_bound(1), 60)},
    )
    with misplaced.service() as service:
        failed = call(service, MEASURE[0], **MEASURE[1])
        assert failed["ok"] is False, failed
        assert failed["error_type"] == "adapter_timeout", failed
        assert "1.5" in failed["stderr"], failed
        assert "value" not in failed, failed

    # Text written between two calls belongs to the next one.
    trigger = tmp_path / "late" / "write-now"
    late = adapter_bench(tmp_path / "late", monkeypatch, scenario={"stderr_on_file": {"path": str(trigger), "text": "fan stopped"}})
    with late.service() as service:
        before = call(service, SET_VOLTAGE[0], **SET_VOLTAGE[1])
        assert before["ok"] is True, before
        trigger.write_text("", encoding="utf-8")
        late.wait_for_event("stderr")
        failed = call(service, MEASURE[0], **MEASURE[1])
        assert failed["ok"] is False, failed
        assert failed["error_type"] == "adapter_stderr_output", failed
        assert "fan stopped" in failed["stderr"], failed

    # Beside an entry of the error queue, which names the fault more exactly.
    both = adapter_bench(
        tmp_path / "both",
        monkeypatch,
        scenario={"errors": {"SOUR:VOLT 1.5": [[-310, "System error"]]}, "stderr": {"SOUR:VOLT 1.5": "relay stuck"}},
    )
    with both.service() as service:
        failed = call(service, SET_VOLTAGE[0], **SET_VOLTAGE[1])
        assert failed["error_type"] == "adapter_instrument_error", failed
        assert failed["instrument_errors"] == entries((-310, "System error")), failed
        assert "relay stuck" in failed["stderr"], failed


def test_a_failed_self_test_and_an_output_that_does_not_switch_fail_the_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unfit = adapter_bench(tmp_path / "self-test", monkeypatch, scenario={"replies": {"*TST?": "5"}})
    with unfit.service() as service:
        failed = call(service, "adapter_self_test")
        assert failed["ok"] is False, failed
        assert failed["error_type"] == "adapter_self_test_failed", failed
        assert failed["self_test_code"] == 5, failed

    stays_off = adapter_bench(tmp_path / "stays-off", monkeypatch, scenario={"replies": {"OUTP?": "0"}})
    with stays_off.service() as service:
        failed = call(service, "adapter_output", on=True)
        assert failed["ok"] is False, failed
        assert failed["error_type"] == "adapter_output_unconfirmed", failed
        assert "OUTP ON" in stays_off.lines(), text_of(stays_off.log())

    stays_on = adapter_bench(tmp_path / "stays-on", monkeypatch, scenario={"replies": {"OUTP?": "1"}})
    with stays_on.service() as service:
        switched = call(service, "adapter_output", on=True)
        assert switched["ok"] is True, switched
        failed = call(service, "adapter_output", on=False)
        assert failed["ok"] is False, failed
        assert failed["error_type"] == "adapter_output_unconfirmed", failed
        # An output that cannot be switched off is not left behind an open session.
        ended = release(service)
        assert ended["was_active"] is False, ended
    assert len(stays_on.pids()) == 1
