"""What a misbehaving adapter program or instrument turns into (issue #1229).

Every way the exchange can go wrong has its own error type, and each says
whether the session is still there afterwards. Nothing the program reports is
dropped: entries of the error queue and text on stderr reach the result beside
whatever else the call ran into.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from scpi_adapter_support import (
    MANUFACTURER,
    MODEL,
    OPENING,
    OUTPUT_LINES,
    SERIAL,
    STATUS_LINES,
    adapter_bench,
    call,
    release,
    switch_on,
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
        assert bench.lines() == [*OPENING, *OUTPUT_LINES, "SOUR:VOLT 1.5", "SYST:ERR?", "SYST:ERR?", "SYST:ERR?"]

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
        # Entries without end also stand behind every answer, so none of them proves the output off.
        assert failed["error_type"] == "adapter_output_unconfirmed", failed
        assert "adapter_instrument_error" in [error["error_type"] for error in failed["further_errors"]], failed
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
            refused = call(service, SET_VOLTAGE[0], **SET_VOLTAGE[1])

            assert refused["ok"] is False, (name, refused)
            assert refused["error_type"] == "adapter_identity_mismatch", (name, refused)
            assert [event["event"] for event in bench.log()] == ["start", "line", "eof", "exit"], name
            assert bench.lines() == ["*IDN?"], name

            # Nothing was driven, so nothing is held: another holder gets the adapter at once.
            bench.rewrite_scenario({})
            taken = call(neighbour, "adapter_status")
            assert taken["ok"] is True, (name, taken)


def test_a_reserved_number_is_no_measurement_and_keeps_the_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    not_a_number = ("9.91E+37", "9.91e37", "+9.9100000E+37", "991E35", "991" + "0" * 35, "9.90999983E+37", "NAN", "nan")
    overflow = ("9.9E37", "9.90000E+37", "1E38", "1E400")
    rows = [*((answer, "not_a_number") for answer in not_a_number), *((answer, "overflow") for answer in overflow), ("-9.9E37", "negative_overflow"), ("-9.91E37", "negative_overflow")]
    stale = [[-230, "Data corrupt or stale"]]
    bench = adapter_bench(tmp_path / "answers", monkeypatch, scenario={"replies": {"MEAS:VOLT?": [answer for answer, _reason in rows] + ["9.8E37"]}})
    with bench.service() as service:
        for answer, reason in rows:
            failed = call(service, MEASURE[0], **MEASURE[1])
            row = (answer, failed)
            assert failed["ok"] is False, row
            assert failed["error_type"] == "adapter_no_measurement", row
            assert failed["reason"] == reason, row
            assert "value" not in failed, row
        assert call(service, MEASURE[0], **MEASURE[1])["value"] == 9.8e37
    assert len(bench.pids()) == 1

    # The entry that goes with it is read and told, and the next measurement is an ordinary one.
    explained = adapter_bench(tmp_path / "explained", monkeypatch, scenario={"replies": {"MEAS:CURR?": "9.91E+37"}, "errors": {"MEAS:CURR?": stale}})
    with explained.service() as service:
        failed = call(service, "adapter_measure", quantity="current")
        assert failed["error_type"] == "adapter_no_measurement", failed
        assert failed["instrument_errors"] == entries((-230, "Data corrupt or stale")), failed
        assert [error["error_type"] for error in failed["further_errors"]] == ["adapter_instrument_error"], failed
        assert "value" not in failed, failed
        following = call(service, MEASURE[0], **MEASURE[1])
        assert following["ok"] is True, following
        assert release(service)["output_off_confirmed"] is True
    assert len(explained.pids()) == 1


def test_a_refused_query_is_told_from_a_hang_and_keeps_the_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reason = (-221, 'Settings conflict; "range" first, then measure')
    spelled = [reason[0], reason[1].replace('"', '""')]
    rows: list[tuple[str, str, str, dict[str, Any]]] = [
        ("measurement", "MEAS:VOLT?", *MEASURE),
        ("self-test", "*TST?", "adapter_self_test", {}),
        ("output-state", "OUTP?", "adapter_status", {}),
        # A change that would be made without knowing the state is not made.
        ("output-state-before-a-change", "OUTP?", *SET_VOLTAGE),
    ]
    for name, query, tool, arguments in rows:
        # A wait for an answer that never comes would outlast the bound below.
        patience = {"reply_timeout_s": 60, "self_test_timeout_s": 600}
        bench = adapter_bench(tmp_path / name, monkeypatch, scenario={"refused": {query: spelled}}, entry=patience)
        with bench.service() as service:
            started = time.monotonic()
            failed = call(service, tool, **arguments)
            assert time.monotonic() - started < scaled_time_bound(30), name
            row = (name, failed)
            assert failed["ok"] is False, row
            assert failed["error_type"] == "adapter_instrument_error", row
            assert failed["refused_query"] == query, row
            assert failed["instrument_errors"] == entries(reason), row
            assert "Settings conflict" in failed["summary"], row
            assert not {"value", "self_test_code"} & set(failed), row
            assert failed.get("output_on") is None, row
            assert "SOUR:VOLT 1.5" not in bench.lines(), row
            # In step: the same program answers the next question.
            other = ("adapter_measure", {"quantity": "current"})
            assert call(service, other[0], **other[1])["ok"] is True, name
            ended = release(service)
            # Only an answer proves the output off.
            assert ended["output_off_confirmed"] is (query != "OUTP?"), (name, ended)
        assert len(bench.pids()) == 1, name

    # The output was switched, and the question about it was refused.
    unread = adapter_bench(tmp_path / "switching-off", monkeypatch, scenario={"refused": {"OUTP?": spelled}})
    with unread.service() as service:
        failed = call(service, "adapter_output", on=False)
        assert failed["error_type"] == "adapter_output_unconfirmed", failed
        assert failed["output_on"] is None and failed["output_off_confirmed"] is False, failed
        assert failed["instrument_errors"][0] == entries(reason)[0], failed
        assert release(service)["was_active"] is False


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
        ("no-measurement-answer", {"mute_after": ["MEAS:VOLT?"]}, impatient, MEASURE, "adapter_timeout"),
        # Neither an answer nor a reason: the answer may still come, so nothing later could be matched.
        ("no-answer-and-no-entry", {"silent": ["MEAS:VOLT?"]}, {}, MEASURE, "adapter_reply_malformed"),
        ("answer-after-a-stale-one", {"replies": {"MEAS:VOLT?": "0\n1.5"}}, {}, MEASURE, "adapter_reply_malformed"),
        ("unquoted-entry-for-an-answer", {"replies": {"MEAS:VOLT?": "-113,Undefined header"}}, {}, MEASURE, "adapter_reply_malformed"),
        ("line-too-long", {"replies": {"MEAS:VOLT?": "1" * (LINE_BYTES + 1)}}, {}, MEASURE, "adapter_reply_oversized"),
        ("not-a-number", {"replies": {"MEAS:VOLT?": "volts"}}, {}, MEASURE, "adapter_reply_malformed"),
        ("infinity-as-text", {"replies": {"MEAS:VOLT?": "INF"}}, {}, MEASURE, "adapter_reply_malformed"),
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
    )
    with misplaced.service() as service:
        failed = call(service, MEASURE[0], **MEASURE[1])
        assert failed["ok"] is False, failed
        assert failed["error_type"] == "adapter_reply_malformed", failed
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

    stays_off = adapter_bench(tmp_path / "stays-off", monkeypatch, scenario={"ignored": ["OUTP ON"]})
    with stays_off.service() as service:
        failed = switch_on(service)
        assert failed["ok"] is False, failed
        assert failed["error_type"] == "adapter_output_unconfirmed", failed
        assert "OUTP ON" in stays_off.lines(), text_of(stays_off.log())

    stays_on = adapter_bench(tmp_path / "stays-on", monkeypatch, scenario={"ignored": ["OUTP OFF"]})
    with stays_on.service() as service:
        switched = switch_on(service)
        assert switched["ok"] is True, switched
        failed = call(service, "adapter_output", on=False)
        assert failed["ok"] is False, failed
        assert failed["error_type"] == "adapter_output_unconfirmed", failed
        # An output that cannot be switched off is not left behind an open session.
        ended = release(service)
        assert ended["was_active"] is False, ended
    assert len(stays_on.pids()) == 1
