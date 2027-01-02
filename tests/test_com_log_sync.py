"""COM writes, COM reads and plan steps do not wait for the disk their log goes to (#1230).

Every entry is written before the call that caused it returns, and the fsync
runs beside the session. So a slow disk costs a call nothing, and what the log
promises has to be shown in the cases where the disk is behind: a sync that
fails later, too much text not yet synced, a stop, and a process that ends.

No port and no real disk is involved. `Line` stands in for pyserial, and `Disk`
for `os.fsync`. An append that fails at once is covered in `test_hardening.py`.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import write_config
from support import publish_atomically, published, read_when_published, scaled_time_bound

from agentic_hil import comports
from agentic_hil import test_reactor as reactor_module
from agentic_hil.comports import ComPortService, ComPortSession
from agentic_hil.config import load_config
from agentic_hil.reactorrun import run_plan
from agentic_hil.report import canonical_audit_evidence, canonical_audit_log_path
from agentic_hil.test_reactor import TestReactor, load_test_config
from agentic_hil.tools import AgenticHILToolService
from agentic_hil.types import AgenticHILConfig, JsonObject

TESTS = Path(__file__).resolve().parent
PORT = "log_sync_uart"
COM_PORTS_YAML = f'com_ports:\n  {PORT}:\n    device: "/dev/ttyLOGSYNC0"\n'

# How long the slow fsync of the issue takes. Scaled like the work measured
# against it, so a loaded host cannot lift that work above the stall.
STALL_S = scaled_time_bound(2.0)
# The longest a held fsync is held. Code that waits for it then ends by itself.
HOLD_LIMIT_S = scaled_time_bound(10.0)
# How long something that must not happen yet is given to happen.
GRACE_S = scaled_time_bound(0.5)
# Shorter than HOLD_LIMIT_S: the child's fsync is still held when this runs out.
CHILD_ANSWERS_S = scaled_time_bound(5.0)
CHILD_END_S = scaled_time_bound(30.0)

PAUSE_MS = 300

# What `os.path.samestat` compares. It survives a rename and holds on Windows.
Identity = tuple[int, int]


def identity(status: os.stat_result) -> Identity:
    return status.st_dev, status.st_ino


class Disk:
    """Stands in for `os.fsync`: syncs nothing, and notes which file each call covered and how long it was.

    The size is taken when the call begins, because nothing written later is
    covered by it. A call that a `fault` ends with an error covered nothing.
    With a `journal`, the notes can be read after this process has ended.
    """

    def __init__(self, journal: Path | None = None) -> None:
        self.fault: Callable[[Identity], None] | None = None
        self.synced: list[tuple[int, int, int]] = []
        self.journal = journal

    def fsync(self, descriptor: int) -> None:
        status = os.fstat(descriptor)
        fault = self.fault
        if fault is not None:
            fault(identity(status))
        note = (*identity(status), status.st_size)
        self.synced.append(note)
        if self.journal is not None:
            with self.journal.open("a", encoding="utf-8") as journal:
                journal.write(json.dumps(note) + "\n")


def synced_in_full(path: Path, synced: list[tuple[int, int, int]]) -> bool:
    """Whether one of these fsync calls covered the whole file now at ``path``."""
    status = path.stat()
    return status.st_size > 0 and (*identity(status), status.st_size) in synced


class Stall:
    """An fsync of ``files`` that takes STALL_S. ``begun`` is set once one runs."""

    def __init__(self, files: set[Identity]) -> None:
        self.files = files
        self.begun = threading.Event()

    def __call__(self, file: Identity) -> None:
        if file in self.files:
            self.begun.set()
            time.sleep(STALL_S)


class Hold:
    """An fsync of ``files`` that does not return while this is the disk's fault. ``begun`` is set once one is held.

    ``released`` is a second way to let it go, for a process that is told from
    outside. ``error`` is what the held call then raises. A hold that reached
    HOLD_LIMIT_S is ``expired``, and holds and raises nothing from then on.
    """

    def __init__(self, disk: Disk, files: set[Identity], *, error: OSError | None = None, released: Callable[[], bool] = lambda: False) -> None:
        self.disk = disk
        self.files = files
        self.error = error
        self.released = released
        self.begun = threading.Event()
        self.expired = False

    def __call__(self, file: Identity) -> None:
        if file not in self.files or self.expired:
            return
        self.begun.set()
        deadline = time.monotonic() + HOLD_LIMIT_S
        while self.disk.fault is self and not self.released():
            if time.monotonic() >= deadline:
                self.expired = True
                return
            time.sleep(0.01)
        if self.error is not None:
            raise self.error


class Line:
    """A pyserial handle whose far end answers `PING n` with `PONG n`, and sends what a test lets it `offer`.

    An answer is handed out whole or not at all, so it is one `rx` entry. A
    read that was sized before the answer arrived gets nothing.
    """

    def __init__(self) -> None:
        self.is_open = False
        self.sent: list[bytes] = []
        self.answer = b""
        self.supply: list[bytes] = []
        self.lock = threading.Lock()
        self.first_sent_at: float | None = None
        self.closed_at: float | None = None

    @property
    def in_waiting(self) -> int:
        with self.lock:
            return len(self.answer)

    def open(self) -> None:
        self.is_open = True

    def read(self, size: int) -> bytes:
        with self.lock:
            if size < len(self.answer):
                return b""
            answer, self.answer = self.answer, (self.supply.pop(0) if self.supply else b"")
            return answer

    def offer(self, pieces: list[bytes]) -> None:
        """Input without a request. Each piece arrives once the one before it was read."""
        with self.lock:
            self.answer, *self.supply = pieces

    def write(self, data: bytes) -> int:
        if self.first_sent_at is None:
            self.first_sent_at = time.monotonic()
        self.sent.append(bytes(data))
        if data.startswith(b"PING"):
            with self.lock:
                self.answer += bytes(data).replace(b"PING", b"PONG")
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.is_open = False
        if self.closed_at is None:
            self.closed_at = time.monotonic()


class ManualClock:
    """The reactor's `time`, which moves only when a test or a sleep moves it."""

    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def disk(monkeypatch: pytest.MonkeyPatch) -> Disk:
    standing_in = Disk()
    monkeypatch.setattr(os, "fsync", standing_in.fsync)
    return standing_in


@pytest.fixture
def line(monkeypatch: pytest.MonkeyPatch) -> Line:
    standing_in = Line()
    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=lambda: standing_in))
    return standing_in


@pytest.fixture
def config(tmp_path: Path) -> AgenticHILConfig:
    return load_config(str(write_config(tmp_path / "workspace", com_ports_yaml=COM_PORTS_YAML)))


def wait_until(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + scaled_time_bound(5.0)
    while not condition():
        assert time.monotonic() < deadline, f"never came true: {what}"
        time.sleep(0.01)


def start_session(service: ComPortService, disk: Disk) -> tuple[Path, Path]:
    """Start the session and name its log and its ledger, once their start entry is on the disk.

    A fault set earlier could hit the sync of the start entry instead of the
    one the test is about.
    """
    started = service.session_start(PORT)
    assert started["ok"] is True, started
    log = Path(service.sessions[PORT].log_path)
    ledger = canonical_audit_log_path(service.config, log)
    wait_until(lambda: synced_in_full(log, disk.synced) and synced_in_full(ledger, disk.synced), "the start entry is on the disk")
    return log, ledger


@contextmanager
def open_session(config: AgenticHILConfig, disk: Disk) -> Iterator[tuple[ComPortService, Path, Path]]:
    """A service with a started session, its log and its ledger. The disk is healthy again before the close."""
    service = ComPortService(config)
    try:
        yield (service, *start_session(service, disk))
    finally:
        disk.fault = None
        with suppress(RuntimeError):  # a stop that already failed in the test
            service.close()
        service.coordinator.close()


def identities(*paths: Path) -> set[Identity]:
    return {identity(path.stat()) for path in paths}


def entries(path: Path) -> list[JsonObject]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def story(path: Path) -> list[str]:
    """What the file says happened, in order: the text of an exchange, or the name of an event."""
    return [entry.get("text", entry.get("event")) for entry in entries(path)]


def assert_two_exchanges_are_on_record(config: AgenticHILConfig, log: Path, ledger: Path) -> None:
    """Every entry once and in order, the stop last, and the ledger without what was received, as always."""
    assert story(log) == ["start", "PING 1\r\n", "PONG 1\r\n", "PING 2\r\n", "PONG 2\r\n", "stop"]
    assert story(ledger) == ["start", "PING 1\r\n", "PING 2\r\n", "stop"]
    evidence = canonical_audit_evidence(config, log)
    assert evidence["log_sequence"] == 4, evidence
    assert evidence["workspace_log_verified"] is True, evidence


def exchange(number: int) -> list[JsonObject]:
    return [
        {"action": "uart_write", "text": f"PING {number}\r\n"},
        {"action": "uart_expect", "text": f"PONG {number}", "timeout_s": scaled_time_bound(5.0)},
    ]


def write_plan(config: AgenticHILConfig, *steps: JsonObject) -> str:
    """A plan that opens the port, runs ``steps`` and closes it."""
    path = Path(config.work_dir) / "plan.json"
    routed = [{"port_id": PORT, **step} for step in ({"action": "uart_open"}, *steps, {"action": "uart_close"})]
    path.write_text(json.dumps({"version": 3, "name": "log-sync", "steps": routed}), encoding="utf-8")
    return str(path)


def test_writes_and_reads_do_not_wait_for_a_slow_log(config: AgenticHILConfig, disk: Disk, line: Line) -> None:
    with open_session(config, disk) as (service, log, ledger):
        slow = Stall(identities(log, ledger))
        disk.fault = slow
        began = time.monotonic()
        answers = [service.write(PORT, {"text": "PING 1\r\n"}), service.read(PORT, wait_timeout_s=scaled_time_bound(5.0))]
        # The second write has to meet a sync that is running: it replaces the
        # ledger's digest, which Windows refuses while a sync holds it open.
        slow.begun.wait(STALL_S)
        answers += [service.write(PORT, {"text": "PING 2\r\n"}), service.read(PORT, wait_timeout_s=scaled_time_bound(5.0))]
        if time.monotonic() - began >= STALL_S:
            raise AssertionError("COM writes and reads must return while the fsync of the session log is still running.")
        assert slow.begun.is_set(), "no sync of the log ran beside the second write"
        assert [answer["ok"] for answer in answers] == [True] * 4, answers
        assert [answer["data"]["text"] for answer in answers] == ["PING 1\r\n", "PONG 1\r\n", "PING 2\r\n", "PONG 2\r\n"]

        # The disk stays slow for the stop, which has to wait for it and still succeed.
        stopped = service.session_stop(PORT)

        assert stopped["ok"] is True, stopped
        assert_two_exchanges_are_on_record(config, log, ledger)


def test_plan_steps_keep_their_timing_while_every_fsync_is_slow(config: AgenticHILConfig, disk: Disk, line: Line) -> None:
    """Every fsync, not only the log's: a step also waits for its audit probe, its report and the run's progress."""
    # Two are enough to fail a plan that waits for one, and keep that run short.
    stalls = threading.Semaphore(2)

    def slow_during_the_exchanges(file: Identity) -> None:
        if line.first_sent_at is not None and line.closed_at is None and stalls.acquire(blocking=False):
            time.sleep(STALL_S)

    disk.fault = slow_during_the_exchanges

    report = run_plan(config, write_plan(config, *exchange(1), *exchange(2)))

    assert report["ok"] is True, report
    if line.closed_at - line.first_sent_at >= STALL_S:
        raise AssertionError("The exchanges of a plan must finish in less time than one slow fsync takes.")
    log = Path(config.work_dir) / report["steps"][0]["result"]["session"]["log_path"]
    assert_two_exchanges_are_on_record(config, log, canonical_audit_log_path(config, log))


def test_a_sync_that_fails_after_a_write_stops_the_session_and_names_the_write(config: AgenticHILConfig, disk: Disk, line: Line) -> None:
    with open_session(config, disk) as (service, log, ledger):
        session = service.sessions[PORT]
        hold = Hold(disk, identities(log, ledger), error=OSError(errno.EIO, "scripted fsync failure"))
        disk.fault = hold
        answered = service.write(PORT, {"text": "first"})
        if answered["ok"] is not True or hold.expired:
            raise AssertionError("A write must be answered before the fsync of its log entry fails.")

        # Let go, the held fsync fails, and every later one succeeds.
        wait_until(hold.begun.is_set, "the log's fsync is running")
        disk.fault = None
        wait_until(lambda: session.audit_broken and bool(session.lease.status()["cleanup_reasons"]), "the session knows that the sync failed")
        reasons = session.lease.status()["cleanup_reasons"]
        refused = service.write(PORT, {"text": "second"})
        status = service.list_ports()["ports"][PORT]
        stopped = service.session_stop(PORT)

        assert reasons == ["com_write_audit_broken"]
        assert line.sent == [b"first"]
        assert (refused["ok"], refused["error_type"]) == (False, "resource_quarantined"), refused
        assert stopped["ok"] is False, stopped
        unconfirmed = {"count": 1, "bytes": len(b"first"), "first_time": entries(log)[1]["time"]}
        assert refused["unconfirmed_writes"] == unconfirmed
        assert status["unconfirmed_writes"] == unconfirmed
        assert stopped["unconfirmed_writes"] == unconfirmed


def test_a_write_at_the_bound_waits_before_it_sends_and_says_so(
    config: AgenticHILConfig, disk: Disk, line: Line, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = "x" * 1000
    sent_at_release: list[bytes] = []

    def release() -> None:
        sent_at_release.extend(line.sent)
        disk.fault = None

    with open_session(config, disk) as (service, log, ledger):
        disk.fault = Hold(disk, identities(log, ledger))
        service.write(PORT, {"text": first})
        # Less than the first write's own entry, which is not synced yet.
        monkeypatch.setattr(comports, "UNSYNCED_LOG_LIMIT_BYTES", 1024, raising=False)
        timer = threading.Timer(GRACE_S, release)
        timer.start()
        second = service.write(PORT, {"text": "second"})
        timer.join()
        if sent_at_release != [first.encode()] or "log_wait_ms" not in second:
            raise AssertionError("A write at the bound on unsynced log text must wait before it sends.")

        assert second["ok"] is True, second
        assert second["log_wait_ms"] > 0
        assert line.sent == [first.encode(), b"second"]
        assert service.list_ports()["ports"][PORT]["log_wait_ms"] >= second["log_wait_ms"]


def test_a_session_that_only_receives_stops_taking_input_at_the_bound(
    config: AgenticHILConfig, disk: Disk, line: Line, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Input the log has not taken yet waits in memory, so at the bound the port is left unread."""
    supply = b"".join(b"%07d\n" % number for number in range(4000))

    with open_session(config, disk) as (service, log, ledger):

        def taken() -> int:
            status = service.list_ports()["ports"][PORT]
            return status["rx_buffer_bytes"] + status["overflow_bytes"]

        hold = Hold(disk, identities(log, ledger))
        disk.fault = hold
        monkeypatch.setattr(comports, "UNSYNCED_LOG_LIMIT_BYTES", 1024, raising=False)
        line.offer([supply[start : start + 1000] for start in range(0, len(supply), 1000)])
        wait_until(hold.begun.is_set, "the log's fsync is running")
        time.sleep(GRACE_S)
        # Not an exact number: an entry not yet synced, the input waiting for
        # the next one and a read in progress add up to several times the bound.
        if taken() >= len(supply) // 2:
            raise AssertionError("A session that only receives must stop taking input at the bound on unsynced log text.")

        disk.fault = None
        wait_until(lambda: taken() == len(supply), "the rest of the input is taken")
        assert service.list_ports()["ports"][PORT]["log_wait_ms"] > 0
        stopped = service.session_stop(PORT)

        assert stopped["ok"] is True, stopped
        assert bytes.fromhex("".join(entry["hex"] for entry in entries(log) if entry.get("direction") == "rx")) == supply


def test_a_stop_reports_only_once_every_entry_is_on_the_disk(config: AgenticHILConfig, disk: Disk, line: Line) -> None:
    with open_session(config, disk) as (service, log, ledger):
        hold = Hold(disk, identities(log, ledger))
        disk.fault = hold
        answered = service.write(PORT, {"text": "first"})
        if answered["ok"] is not True or hold.expired:
            raise AssertionError("A write must be answered while the fsync of its log entry is held.")

        before_the_stop = len(disk.synced)
        stopped: list[JsonObject] = []
        stopping = threading.Thread(target=lambda: stopped.append(service.session_stop(PORT)), daemon=True)
        stopping.start()
        try:
            wait_until(lambda: story(log)[-1] == "stop", "the stop entry is in the log")
            stopping.join(timeout=GRACE_S)
            assert stopped == [], "the stop reported while the log was not on the disk"
        finally:
            disk.fault = None
            stopping.join(timeout=scaled_time_bound(10.0))

        assert [result["ok"] for result in stopped] == [True], stopped
        assert story(log) == story(ledger) == ["start", "first", "stop"]
        for path in (log, ledger, ledger.with_name(ledger.name + ".digest")):
            assert synced_in_full(path, disk.synced[before_the_stop:]), f"{path.name} was not synced to its end"


def child_main(config_path: str, signals: str) -> None:
    """The process of the test below: two answered writes whose fsync is held, and an end without a close.

    It ends when its standard input does, so it cannot outlive the test.
    """
    directory = Path(signals)
    disk, line = Disk(journal=directory / "synced"), Line()
    os.fsync = disk.fsync
    sys.modules["serial"] = SimpleNamespace(Serial=lambda: line)
    service = ComPortService(load_config(config_path))
    log, ledger = start_session(service, disk)
    disk.fault = Hold(disk, identities(log, ledger), released=(directory / "release").exists)
    publish_atomically(str(directory / "log"), str(log))
    answers = [service.write(PORT, {"text": text}) for text in ("first", "second")]
    publish_atomically(str(directory / "answers"), json.dumps([answer["ok"] for answer in answers]))
    sys.stdin.read()


@pytest.mark.parametrize("ending", ["ended", "killed"])
def test_a_process_that_ends_while_entries_wait_leaves_every_answered_write(ending: str, config: AgenticHILConfig, tmp_path: Path) -> None:
    signals = tmp_path / "signals"
    signals.mkdir()
    search_path = [str(TESTS), str(TESTS.parent / "src"), os.environ["PYTHONPATH"]]
    with (tmp_path / "stderr").open("w", encoding="utf-8") as stderr:
        process = subprocess.Popen(
            [sys.executable, "-c", "import sys; from test_com_log_sync import child_main; child_main(*sys.argv[1:])", config.config_path, str(signals)],
            cwd=tmp_path, env={**os.environ, "PYTHONPATH": os.pathsep.join(search_path)},
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr,
        )
    try:
        log = Path(read_when_published(signals / "log", timeout_s=scaled_time_bound(30.0)))
        ledger = canonical_audit_log_path(config, log)
        deadline = time.monotonic() + CHILD_ANSWERS_S
        while canonical_audit_evidence(config, log).get("log_sequence", 0) < 3 or not published(signals / "answers"):
            if time.monotonic() >= deadline:
                raise AssertionError("Both writes must be answered and in the ledger while their fsync is held.")
            time.sleep(0.02)
        assert json.loads((signals / "answers").read_text(encoding="utf-8")) == [True, True]

        if ending == "killed":
            process.kill()
            process.wait(timeout=CHILD_END_S)
        else:
            process.stdin.close()
            # Time for an exit that does not wait for the sync to come first.
            time.sleep(GRACE_S)
            (signals / "release").touch()
            assert process.wait(timeout=CHILD_END_S) == 0, (tmp_path / "stderr").read_text(encoding="utf-8")
            synced = [tuple(json.loads(note)) for note in (signals / "synced").read_text(encoding="utf-8").splitlines()]
            assert synced_in_full(log, synced) and synced_in_full(ledger, synced)
    finally:
        process.kill()
        process.wait(timeout=CHILD_END_S)
        process.stdin.close()

    assert story(log) == story(ledger) == ["start", "first", "second"]
    assert canonical_audit_evidence(config, log)["workspace_log_verified"] is True


@pytest.mark.parametrize("pause", ["between_steps", "after_send"])
def test_the_step_after_a_host_pause_says_how_late_it_started(
    pause: str, config: AgenticHILConfig, line: Line, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan opens, writes, expects and closes. The host pauses once, after the write's bytes are sent."""
    clock = ManualClock()
    monkeypatch.setattr(reactor_module, "time", clock)
    append_audit = ComPortSession.append_audit

    def on_progress(progress: JsonObject) -> None:
        if pause == "between_steps" and progress["step"] == 3:
            clock.sleep(PAUSE_MS / 1000)

    def append_after_the_pause(session: ComPortSession, event: JsonObject, config: AgenticHILConfig | None = None) -> Exception | None:
        if pause == "after_send" and event.get("direction") == "tx":
            clock.sleep(PAUSE_MS / 1000)
        return append_audit(session, event, config)

    monkeypatch.setattr(ComPortSession, "append_audit", append_after_the_pause)
    service = AgenticHILToolService(config)
    reactor = TestReactor(config, service, on_progress=on_progress)
    try:
        result = reactor.run(load_test_config(write_plan(config, *exchange(1)), config.work_dir))
    finally:
        try:
            reactor.close()
        finally:
            service.close()

    assert result["ok"] is True, result
    late = {record["index"]: record["late_start_ms"] for record in result["steps"] if "late_start_ms" in record}
    if late != {3: PAUSE_MS}:
        raise AssertionError("The step after a host pause, and no other step, must carry late_start_ms with the length of the pause.")
