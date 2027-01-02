"""A bench with one SCPI adapter, and the stand-in program behind it (issue #1229).

`adapter_bench` writes a configuration with an `adapters` section, loads it in
this process, and hands back what a test reads: the loaded configuration, a way
to build services on it, and the event log of the stand-in program
(tests/fixtures/fake_scpi_adapter.py), which is a real child process.

Every new test of the feature loads its configuration through this helper as
its first product action, outside every fixture and every `pytest.raises`.
"""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import ROOT, write_authoritative_config
from power_supply_fakes import FakeDebugger
from support import process_is_running, scaled_time_bound

STAND_IN = ROOT / "tests" / "fixtures" / "fake_scpi_adapter.py"

ADAPTER = "source"
RESOURCE = "bench-source"
LOCK_KEY = f"physical:{RESOURCE}"
MANUFACTURER = "ACME"
MODEL = "SIG-1"
SERIAL = "SN-ADAPTER-0042"
GRANT = f"adapters.{ADAPTER}.permissions.allow_drive"

ADAPTER_TOOLS = (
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
)

# One use of each of the ten tools, in an order that succeeds on one session.
# Every interface is held to the same calls, so what reaches the program cannot
# depend on which of them made the call.
SAME_CALLS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("adapter_status", {}),
    ("adapter_self_test", {}),
    ("adapter_select_range", {"range": "LOW"}),
    ("adapter_set_value", {"quantity": "voltage", "value": 1.5}),
    ("adapter_output", {"on": True}),
    ("adapter_measure", {"quantity": "voltage"}),
    ("adapter_ramp", {"quantity": "voltage", "start": 0.5, "target": 2.5, "duration_ms": 50}),
    ("adapter_inject_fault", {"fault": "OPEN"}),
    ("adapter_clear_fault", {}),
    ("adapter_intermittent", {"period_ms": 100, "duty": 0.25, "seed": 7}),
)

# What opening a session sends, what its first change is preceded by while the
# output state is not known, and what ending one sends under the grant.
OPENING = ["*IDN?", "SYST:ERR?"]
OUTPUT_LINES = ["OUTP?", "SYST:ERR?"]
STATUS_LINES = ["*IDN?", "SYST:ERR?", "OUTP?", "SYST:ERR?"]
ENDING = ["OUTP OFF", "SYST:ERR?", "OUTP?", "SYST:ERR?"]

# Every line the program receives for SAME_CALLS on one session, its opening
# and its ending included.
SAME_LINES = [
    *OPENING,
    *STATUS_LINES,
    *OUTPUT_LINES, "*TST?", "SYST:ERR?",
    # A self-test may leave the output in any state, so the next change asks again.
    *OUTPUT_LINES, "SOUR:RANG LOW", "SYST:ERR?",
    "SOUR:VOLT 1.5", "SYST:ERR?",
    "OUTP ON", "SYST:ERR?", "OUTP?", "SYST:ERR?",
    "MEAS:VOLT?", "SYST:ERR?",
    "SOUR:RAMP VOLT,0.5,2.5,50", "SYST:ERR?",
    "SOUR:FAULT OPEN", "SYST:ERR?",
    "SOUR:FAULT:CLE", "SYST:ERR?",
    "SOUR:FAULT:INT 100,0.25,7", "SYST:ERR?",
    *ENDING,
]  # fmt: skip

# The commands that change what the instrument does. A call that only reads, or
# an adapter without the grant, sends none of them.
DRIVING_PREFIXES = ("SOUR:", "OUTP ON", "OUTP OFF", "*TST?")


def with_adapter(arguments: Mapping[str, Any]) -> dict[str, Any]:
    return {"adapter_id": ADAPTER, **arguments}


def adapter_entry(scenario_path: Path, log_path: Path, changes: Mapping[str, Any] | None = None, drop: Sequence[str] = ()) -> dict[str, Any]:
    """The standard `source` entry. `changes` replaces whole keys, `drop` removes them.

    The timeouts are generous and follow the runner's time scale: a child that
    starts slowly on a loaded host is not what these tests are about. A test
    about a timeout names its own."""
    entry: dict[str, Any] = {
        "executable": STAND_IN.as_posix(),
        "args": [str(scenario_path), str(log_path)],
        "resource_id": RESOURCE,
        "identity": {"manufacturer": MANUFACTURER, "model": MODEL, "serial_number": SERIAL},
        "limits": {"voltage": {"min": 0, "max": 3.3}, "current": {"min": 0, "max": 0.02}},
        "ranges": ["LOW", "HIGH"],
        "faults": ["OPEN"],
        "permissions": {"allow_drive": True},
        "start_timeout_s": min(scaled_time_bound(20), 60),
        "reply_timeout_s": min(scaled_time_bound(10), 60),
        "shutdown_timeout_s": min(scaled_time_bound(10), 30),
        "self_test_timeout_s": min(scaled_time_bound(30), 600),
    }
    entry.update(copy.deepcopy(dict(changes or {})))
    for key in drop:
        del entry[key]
    return entry


def write_adapter_config(
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    adapters: Mapping[str, Any],
    *,
    workspace: Path | None = None,
    config_version: int = 2,
    **options: Any,
) -> tuple[Path, Path]:
    """Write a configuration with this `adapters` section and make it the authoritative one. Loads nothing."""
    workspace = (workspace or directory / "workspace").resolve()
    path = write_authoritative_config(
        workspace,
        monkeypatch,
        config_version=config_version,
        # Inserted verbatim as a top-level section, which is all this argument does.
        power_supplies_yaml=yaml.safe_dump({"adapters": dict(adapters)}, sort_keys=False),
        **options,
    )
    monkeypatch.chdir(workspace)
    return workspace, path


@dataclass
class AdapterBench:
    """A loaded configuration with one adapter, and the log of the program behind it."""

    workspace: Path
    path: Path
    config: Any
    scenario_path: Path
    log_path: Path

    def rewrite_scenario(self, scenario: Mapping[str, Any]) -> None:
        """What the next program started on this bench does. A running one has read its own already."""
        self.scenario_path.write_text(json.dumps(dict(scenario)), encoding="utf-8")

    def rewrite_config(self, edit: Callable[[dict[str, Any]], None]) -> None:
        document = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        edit(document)
        self.path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    def reload(self) -> Any:
        """Load the file as it stands, as a restart does, and make that this bench's configuration."""
        from agentic_hil.config import load_authoritative_config

        self.config = load_authoritative_config(self.workspace)
        return self.config

    @contextmanager
    def service(self, **options: Any) -> Iterator[Any]:
        """A tool service on this bench, closed at the end whatever the test did with it.

        The debugger is a stand-in unless the test brings its own backend or
        asks for the configured one with `backend=None`."""
        from agentic_hil.tools import AgenticHILToolService

        service = AgenticHILToolService(self.config, **{"backend": FakeDebugger(), **options})
        try:
            yield service
        finally:
            service.close()
        self.wait_until_programs_ended()

    def log(self) -> list[dict[str, Any]]:
        """Every event the stand-in programs of this bench have written, oldest first."""
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.endswith("}")]

    def lines(self) -> list[str]:
        """Every line the programs received, oldest first."""
        return [event["text"] for event in self.log() if event["event"] == "line"]

    def pids(self) -> list[int]:
        """The pid of every program started on this bench, oldest first."""
        return [event["pid"] for event in self.log() if event["event"] == "start"]

    def driving_lines(self) -> list[str]:
        return [line for line in self.lines() if line.startswith(DRIVING_PREFIXES)]

    def wait_for_event(self, name: str, timeout_s: float = 20) -> None:
        wait_until(lambda: any(event["event"] == name for event in self.log()), f"the program logged no {name} event", timeout_s)

    def wait_until_programs_ended(self, timeout_s: float = 20) -> None:
        wait_until(
            lambda: not [pid for pid in self.pids() if process_is_running(pid)], "a stand-in program outlived the service that started it", timeout_s
        )


def adapter_bench(
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    scenario: Mapping[str, Any] | None = None,
    entry: Mapping[str, Any] | None = None,
    drop: Sequence[str] = (),
    **options: Any,
) -> AdapterBench:
    """Write and load a bench with the one adapter `source`, whose program follows `scenario`."""
    from agentic_hil.config import load_authoritative_config

    directory.mkdir(parents=True, exist_ok=True)
    scenario_path = (directory / "scenario.json").resolve()
    log_path = (directory / "events.jsonl").resolve()
    scenario_path.write_text(json.dumps(dict(scenario or {})), encoding="utf-8")
    workspace, path = write_adapter_config(directory, monkeypatch, {ADAPTER: adapter_entry(scenario_path, log_path, entry, drop)}, **options)
    config = load_authoritative_config(workspace)
    return AdapterBench(workspace=workspace, path=path, config=config, scenario_path=scenario_path, log_path=log_path)


def call(service: Any, name: str, **arguments: Any) -> dict[str, Any]:
    """One tool call on the standard adapter."""
    return service.call(name, with_adapter(arguments))


def switch_on(service: Any) -> dict[str, Any]:
    """Set a value and switch the output on, which needs one."""
    chosen = call(service, "adapter_set_value", quantity="voltage", value=1.5)
    assert chosen["ok"] is True, chosen
    return call(service, "adapter_output", on=True)


def release(service: Any) -> dict[str, Any]:
    return call(service, "adapter_output", on=False, release=True)


def declare_adapter(service: Any) -> dict[str, Any]:
    """Open a run that holds the adapter."""
    started = service.call("bench_run_start", {"devices": [{"kind": "adapter", "id": ADAPTER}]})
    assert started["ok"] is True, started
    return started


def whole_ending(log: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the log ends with a confirmed switch-off, the end of stdin and a clean exit."""
    lines = [event["text"] for event in log if event["event"] == "line"]
    return lines[-len(ENDING) :] == ENDING and [dict(event) for event in log[-2:]] == [{"event": "eof"}, {"event": "exit", "code": 0}]


def write_plan(workspace: Path, steps: Sequence[Mapping[str, Any]], *, version: int = 9, name: str = "plan.yaml") -> Path:
    path = workspace / ".agentic-hil" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"version": version, "name": "adapter-plan", "steps": [dict(step) for step in steps]}, sort_keys=False), encoding="utf-8")
    return path


def plan_step(action: str, arguments: Mapping[str, Any], *, route: str = "adapter_id") -> dict[str, Any]:
    return {"action": action, route: ADAPTER, **arguments}


def wait_until(condition: Callable[[], bool], complaint: str, timeout_s: float) -> None:
    bound = scaled_time_bound(timeout_s)
    deadline = time.monotonic() + bound
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(f"{complaint} within {bound:g}s")
        time.sleep(0.02)


def text_of(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)
