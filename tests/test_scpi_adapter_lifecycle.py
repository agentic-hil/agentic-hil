"""How long an adapter program lives, and what is known about the output when it ends (issue #1229).

One program serves every call until something ends the session: a release, the
end of a run, or the end of the server. Each of those switches the output off
and asks whether it is off before the program is let go, and only the answer to
that question decides whether the bench may go on.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from power_supply_fakes import fake_inventory, host_port, install_fake_serial, synthetic_device
from scpi_adapter_support import (
    ENDING,
    LOCK_KEY,
    OPENING,
    STATUS_LINES,
    adapter_bench,
    call,
    declare_adapter,
    release,
    whole_ending,
)
from support import process_is_running, scaled_time_bound

UNCONFIRMED = "adapter_output_unconfirmed"


def test_one_program_serves_every_call_until_the_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch)
    with bench.service() as service:
        idle = release(service)
        assert idle["ok"] is True, idle
        assert idle["was_active"] is False, idle
        assert bench.log() == []

        for name, arguments in (
            ("adapter_status", {}),
            ("adapter_set_value", {"quantity": "voltage", "value": 1.5}),
            ("adapter_measure", {"quantity": "voltage"}),
        ):
            result = call(service, name, **arguments)
            assert result["ok"] is True, (name, result)
        assert len(bench.pids()) == 1

        ended = release(service)
        assert ended["ok"] is True, ended
        assert (ended["was_active"], ended["output_off_confirmed"]) == (True, True), ended
        assert (ended["exit_code"], ended["killed"]) == (0, False), ended
        assert whole_ending(bench.log()), bench.log()
        assert not process_is_running(bench.pids()[0])

        again = call(service, "adapter_status")
        assert again["ok"] is True, again
        assert len(bench.pids()) == 2


def test_a_run_end_switches_the_output_off_before_the_devices_are_released(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch)
    seen: list[list[dict[str, Any]]] = []
    with bench.service() as service:
        end_run = service.coordinator.end_run

        def watched(*args: Any, **kwargs: Any) -> Any:
            seen.append(bench.log())
            return end_run(*args, **kwargs)

        monkeypatch.setattr(service.coordinator, "end_run", watched)
        declare_adapter(service)
        switched = call(service, "adapter_output", on=True)
        assert switched["ok"] is True, switched
        stopped = service.call("bench_run_stop")
        assert stopped["ok"] is True, stopped

        # By the time the run gives its devices back, the output is known to be
        # off and the program is gone.
        assert seen and whole_ending(seen[0]), seen
    assert len(bench.pids()) == 1


def test_a_server_stop_switches_the_output_off_before_processes_are_killed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch)

    from agentic_hil import tools

    cleanup = tools.cleanup_registered_processes
    seen: list[list[dict[str, Any]]] = []

    def watched(*args: Any, **kwargs: Any) -> Any:
        seen.append(bench.log())
        return cleanup(*args, **kwargs)

    monkeypatch.setattr(tools, "cleanup_registered_processes", watched)
    with bench.service() as service:
        switched = call(service, "adapter_output", on=True)
        assert switched["ok"] is True, switched
        service.close()

        assert seen and whole_ending(seen[0]), seen
    assert len(bench.pids()) == 1


def test_the_output_query_alone_decides_whether_off_is_confirmed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queued = {"errors": {"OUTP OFF": [[-310, "System error"]]}}
    spoken = {"stderr": {"OUTP OFF": "relay slow"}}
    rows: list[tuple[str, dict[str, Any], str | None, bool]] = [
        ("off", {}, None, True),
        ("off-with-a-queue-entry", queued, "adapter_instrument_error", True),
        ("off-with-stderr", spoken, "adapter_stderr_output", True),
        ("still-on", {"replies": {"OUTP?": "1"}}, UNCONFIRMED, False),
        ("still-on-with-both", {"replies": {"OUTP?": "1"}, **queued, **spoken}, UNCONFIRMED, False),
        ("no-valid-answer", {"replies": {"OUTP?": "on"}}, UNCONFIRMED, False),
    ]
    for name, scenario, error_type, confirmed in rows:
        bench = adapter_bench(tmp_path / name, monkeypatch, scenario=scenario)
        with bench.service() as service:
            declare_adapter(service)
            opened = call(service, "adapter_set_value", quantity="voltage", value=1.5)
            assert opened["ok"] is True, (name, opened)

            ended = release(service)
            row = (name, ended)
            assert ended.get("error_type") == error_type, row
            assert ended["ok"] is (error_type is None), row
            assert ended["output_off_confirmed"] is confirmed, row
            if "errors" in scenario:
                assert ended["instrument_errors"] == [{"code": -310, "text": "System error"}], row
            if "stderr" in scenario:
                assert "relay slow" in ended["stderr"], row

            following = call(service, "adapter_set_value", quantity="voltage", value=1)
            if confirmed:
                assert following["ok"] is True, (name, following)
            else:
                assert following["ok"] is False, (name, following)
                assert following["error_type"] == "resource_quarantined", (name, following)
                assert len(bench.pids()) == 1, name
            service.call("bench_run_stop")

    # An exchange that lost its place cannot be trusted with a question, so the
    # output is switched off blind and nobody claims it is off.
    lost = adapter_bench(
        tmp_path / "after-a-timeout", monkeypatch, scenario={"silent": ["MEAS:VOLT?"]}, entry={"reply_timeout_s": min(scaled_time_bound(1), 60)}
    )
    with lost.service() as service:
        declare_adapter(service)
        failed = call(service, "adapter_measure", quantity="voltage")
        assert failed["error_type"] == "adapter_timeout", failed
        assert failed["output_off_confirmed"] is False, failed
        assert lost.lines() == [*OPENING, "MEAS:VOLT?", "OUTP OFF"]
        following = call(service, "adapter_status")
        assert following["ok"] is False, following
        assert following["error_type"] == "resource_quarantined", following
        service.call("bench_run_stop")

    # Without the grant there was nothing to switch and nothing is sent.
    reading = adapter_bench(tmp_path / "without-the-grant", monkeypatch, entry={"permissions": {"allow_drive": False}})
    with reading.service() as service:
        declare_adapter(service)
        assert call(service, "adapter_status")["ok"] is True
        ended = release(service)
        assert ended["ok"] is True, ended
        assert ended["output_off_confirmed"] is None, ended
        assert reading.lines() == [*OPENING, *STATUS_LINES]
        service.call("bench_run_stop")


def test_a_program_that_ignores_the_end_of_stdin_is_killed_in_bounded_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shutdown_timeout_s = 0.5
    bench = adapter_bench(tmp_path, monkeypatch, scenario={"ignore_eof": True}, entry={"shutdown_timeout_s": shutdown_timeout_s})
    with bench.service() as service:
        switched = call(service, "adapter_output", on=True)
        assert switched["ok"] is True, switched

        started = time.monotonic()
        ended = release(service)
        elapsed = time.monotonic() - started

        assert ended["was_active"] is True, ended
        assert ended["killed"] is True, ended
        # The output was asked for before stdin was closed, so how the program
        # ended says nothing against it.
        assert ended["output_off_confirmed"] is True, ended
        assert elapsed < scaled_time_bound(shutdown_timeout_s + 10), elapsed
        bench.wait_until_programs_ended()
    assert bench.lines()[-len(ENDING) :] == ENDING


def test_an_unconfirmed_off_quarantines_the_adapter_until_the_run_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = adapter_bench(tmp_path, monkeypatch, scenario={"replies": {"OUTP?": "1"}})
    with bench.service() as service:
        declare_adapter(service)
        opened = call(service, "adapter_output", on=True)
        assert opened["ok"] is True, opened
        ended = release(service)
        assert ended["error_type"] == UNCONFIRMED, ended

        # The next program would answer properly. It is not started.
        bench.rewrite_scenario({})
        for name, arguments in (("adapter_status", {}), ("adapter_output", {"on": True})):
            refused = call(service, name, **arguments)
            assert refused["ok"] is False, (name, refused)
            assert refused["error_type"] == "resource_quarantined", (name, refused)
        assert len(bench.pids()) == 1

        stopped = service.call("bench_run_stop")
        assert stopped["ok"] is True, stopped
        usable = call(service, "adapter_status")
        assert usable["ok"] is True, usable
        assert len(bench.pids()) == 2

    from agentic_hil.knowledge import QUARANTINE_REASON_GUIDES

    guide = QUARANTINE_REASON_GUIDES[UNCONFIRMED].as_json(UNCONFIRMED)
    assert guide["reason"] == UNCONFIRMED, guide
    assert all(guide.get(field) for field in ("attempted", "confirmed", "unknown", "physical_check")), guide


def test_an_adapter_is_leased_like_the_other_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    device = synthetic_device()
    console = {"com_ports_yaml": f'com_ports:\n  console:\n    device: "{device}"\n    baudrate: 115200\n'}
    bench = adapter_bench(tmp_path, monkeypatch, **console)
    fake_inventory(monkeypatch, host_port(device, None))
    install_fake_serial(monkeypatch)

    with bench.service() as holder, bench.service() as other:
        opened = call(holder, "adapter_status")
        assert opened["ok"] is True, opened
        held = holder.call("hardware_lease_status", {})
        assert LOCK_KEY in held["held_devices"], held
        refused = call(other, "adapter_status")
        assert refused["ok"] is False, refused
        assert len(bench.pids()) == 1
        assert release(holder)["ok"] is True
        free = holder.call("hardware_lease_status", {})
        assert LOCK_KEY not in free["held_devices"], free

        # A serial port held by an open session answers a second holder the same way.
        session = holder.call("com_session_start", {"port_id": "console"})
        assert session["ok"] is True, session
        busy = other.call("com_session_start", {"port_id": "console"})
        assert busy["ok"] is False, busy
        assert refused["error_type"] == busy["error_type"], (refused, busy)
        assert holder.call("com_session_stop", {"port_id": "console"})["ok"] is True

    with bench.service() as service:
        started = service.call("bench_run_start", {"devices": [{"kind": "uart", "id": "console"}]})
        assert started["ok"] is True, started
        undeclared = call(service, "adapter_status")
        assert undeclared["ok"] is False, undeclared
        assert undeclared["error_type"] == "undeclared_device", undeclared
        assert service.call("bench_run_stop")["ok"] is True
    assert len(bench.pids()) == 1
