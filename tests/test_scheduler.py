"""The fair queue, driven explicitly with controlled observations and time."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
import yaml
from conftest import FAKE_OPENOCD, write_authoritative_config
from test_can_broker import FAKE_CAN_BRIDGE, reaped_brokers  # noqa: F401  (fixture)
from test_test_reactor import RecordingService

from agentic_hil import reactorrun, runlifecycle
from agentic_hil.bench import BenchMutex, BenchOwner, resource_digest
from agentic_hil.canbroker import bus_lock_key
from agentic_hil.config import bind_debugger, load_authoritative_config
from agentic_hil.coordination import HardwareCoordinator, debugger_effect_resources, project_resource
from agentic_hil.jobstore import SchedulerSettings
from agentic_hil.scheduler import BenchHolderSource, RecordedIncidentSource, Scheduler
from agentic_hil.test_reactor import TestReactor, load_test_config, plan_devices
from agentic_hil.types import AgenticHILConfig


@dataclass
class Clock:
    now: float = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@dataclass
class Holders:
    records: dict = field(default_factory=dict)

    def holder(self, lock_key):
        return copy.deepcopy(self.records.get(lock_key))

    def hold(self, keys):
        for key in keys:
            self.records[key] = {
                "state": "held", "resource": key,
                "acquired_at": "2026-01-01T00:00:00+00:00",
                "heartbeat_at": "2026-01-01T00:00:00+00:00",
                "owner": {"frontend": "local-cli", "label": "scripted holder"},
            }

    def release(self, keys):
        for key in keys:
            self.records.pop(key, None)


@dataclass
class Incidents:
    reasons: dict = field(default_factory=dict)
    reads: list = field(default_factory=list)

    def standing(self, lock_keys: Sequence[str]) -> Mapping[str, dict]:
        self.reads.append(tuple(lock_keys))
        return {key: copy.deepcopy(self.reasons[key]) for key in lock_keys if key in self.reasons}


class Workers:
    """Only worker observations. No queue, admission or reservation decisions."""

    def __init__(self):
        self.records = {}
        self.gone = set()
        self.starts = []
        self.stops = []
        self.terminations = []
        self.allocated = 0
        self.publish_running = True

    def new_handle(self):
        self.allocated += 1
        return f"run-{self.allocated:016x}"

    def start(self, config, handle, plan, *, wait_s):
        assert wait_s == 0
        self.starts.append((handle, config, Path(plan), wait_s))
        self.records[handle] = {
            "state": "running" if self.publish_running else "starting",
            "run": handle,
        }

    def record(self, config, handle):
        return copy.deepcopy(self.records.get(handle))

    def is_gone(self, config, handle):
        return handle in self.gone

    def stop(self, config, handle):
        self.stops.append(handle)

    def terminate(self, config, handle):
        # Death is a separate observation, deliberately controlled by the test.
        self.terminations.append(handle)

    def finish(self, handle, **fields):
        self.records[handle] = {**self.records[handle], "state": "finished", "run_ok": True, **fields}
        self.gone.add(handle)


class RealWorkerAttempts(Workers):
    """Scripted workers, except for the named plans, whose attempts run the reactor's own worker code.

    That code runs here, in process and to its end, under the handle the
    scheduler allocated: the record the scheduler then reads is the one
    `RunRegistration` wrote around a real `TestReactor` run, and the report is
    the reactor's own. Nothing is spawned, so the broker that run starts is one
    `reaped_brokers` sees.
    """

    def __init__(self, real_plans):
        super().__init__()
        self.real_plans = set(real_plans)
        self.real = set()

    def start(self, config, handle, plan, *, wait_s):
        assert wait_s == 0
        if Path(plan).name not in self.real_plans:
            super().start(config, handle, plan, wait_s=wait_s)
            return
        self.real.add(handle)
        reactorrun.run_plan(config, str(plan), wait_s=wait_s, run_handle=handle, return_failed_report=True)

    def record(self, config, handle):
        if handle in self.real:
            return runlifecycle.read_run_record(config, handle)
        return super().record(config, handle)

    def is_gone(self, config, handle):
        if handle in self.real:
            return runlifecycle.worker_is_gone(config, handle)
        return super().is_gone(config, handle)


@pytest.fixture
def ended_worker_holds(monkeypatch):
    """End the device holds an in-process worker run leaves, as its process's exit would.

    A run whose CAN lease a bus incident quarantined keeps that hold until its
    bench run ends, which for a detached worker is when its process exits. Run
    here, inside the test process, the hold would outlive the test, so every
    owner the test makes is released once the test is over.
    """
    made = []
    original = BenchMutex.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(BenchMutex, "__init__", init)
    yield made
    for mutex in made:
        mutex.release_all()


@dataclass
class Bench:
    workspace: Path
    config: AgenticHILConfig
    clock: Clock
    workers: Workers
    holders: Holders
    incidents: Incidents
    settings: SchedulerSettings

    def scheduler(self, **injected):
        return Scheduler(
            self.config, self.settings, clock=self.clock,
            worker_source=injected.pop("worker_source", self.workers),
            holder_source=injected.pop("holder_source", self.holders),
            incident_source=injected.pop("incident_source", self.incidents), **injected,
        )

    def plan(self, name, steps, *, version=4):
        path = self.workspace / "plans" / f"{name}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump({"version": version, "name": name, "steps": steps}), encoding="utf-8")
        return path

    def keys(self, plan):
        loaded = load_test_config(str(plan), str(self.workspace))
        return plan_devices(self.config, loaded).lock_keys


def make_bench(tmp_path, monkeypatch, *, can_bridge=False, **settings):
    """The bench every test here queues on.

    ``can_bridge`` puts the scripted CAN bridge behind both buses, so a run can
    really open them through the broker, and gives ``ecu_a`` a budget of one
    frame. Without it the configuration is the one the scripted workers need.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    executable = tmp_path / "fake_openocd.py"
    executable.write_bytes(FAKE_OPENOCD.read_bytes())
    extra = {}
    for name, identity in (("other", "second"),):
        extra[name] = {
            "type": "openocd", "executable": executable.as_posix(),
            "probe_id": f"fixture-{identity}", "interface": "SWD",
            "permissions": {"allow_probe": True, "allow_flash": True, "allow_reset": True,
                            "allow_debug_execution": True, "allow_raw_debugger_commands": False,
                            "allow_mass_erase": False},
        }
    budget = {"ecu_a": {"max_frames": 1}} if can_bridge else {}
    buses = {
        name: {
            "adapter": "process", "channel": name,
            "executable": FAKE_CAN_BRIDGE.as_posix() if can_bridge else executable.as_posix(),
            "permissions": {"allow_read": True, "allow_write": True},
            "shares": {participant: {"permissions": {"allow_read": True, "allow_write": True},
                                     **budget.get(participant, {})}
                       for participant in ("ecu_a", "ecu_b")},
        }
        for name in ("shared", "unrelated")
    }
    write_authoritative_config(
        workspace, monkeypatch, debugger_executable=executable, probe_id="fixture-first",
        debuggers_yaml=yaml.safe_dump({"debuggers": extra}),
        can_buses_yaml=yaml.safe_dump({"can_buses": buses}), allowed_roots=["build"],
        com_ports_yaml=yaml.safe_dump({"com_ports": {
            name: {"device": "fixture-unopened-port", "serial_number": "fixture-uart",
                   "permissions": {"allow_read": True, "allow_write": True}}
            for name in ("alias_a", "alias_b")
        }}),
    )
    monkeypatch.chdir(workspace)
    config = load_authoritative_config(str(workspace))
    return Bench(workspace, config, Clock(), Workers(), Holders(), Incidents(),
                 SchedulerSettings(job_root=workspace / "jobs", **settings))


def delay(device="dut", seconds=2):
    return {"action": "delay", "device": device, "duration_ms": int(seconds * 1000)}


def can_steps(participant, bus="shared"):
    return [
        {"action": "can_open", "bus_id": bus, "participant": participant, "clear_rx_queue": False},
        {"action": "can_close", "bus_id": bus, "participant": participant},
    ]


def submit(scheduler, plan, label="alice", **kwargs):
    return scheduler.submit(plan=plan, artifacts={}, submitter_label=label, **kwargs)


def status(scheduler, job):
    return scheduler.status(job.job_id)


def device_status(scheduler, job, key):
    return status(scheduler, job)["devices"][resource_digest(key)]


def running(scheduler, job):
    scheduler.tick()
    assert status(scheduler, job)["state"] == "running", status(scheduler, job)
    return status(scheduler, job)["attempt_handle"]


def run_worker_code_from_this_tree(monkeypatch):
    """Let the broker a run starts import this tree's package, as `owned_workers` does for a worker."""
    source = str(Path(__file__).resolve().parents[1] / "src")
    monkeypatch.setenv("PYTHONPATH", source + os.pathsep + os.environ.get("PYTHONPATH", ""))


def run_report(record):
    """The run's own report, the per-run copy its record names."""
    return json.loads(Path(record["canonical_report_path"]).read_text(encoding="utf-8"))


def test_passing_then_reservation(tmp_path, monkeypatch):
    bench = make_bench(tmp_path, monkeypatch, retry_interval_s=3600)
    scheduler = bench.scheduler()
    single = bench.plan("single", [delay()])
    seed = submit(scheduler, single)
    scheduler.tick()
    handle = running(scheduler, seed)
    bench.clock.advance(20)
    bench.workers.finish(handle)
    scheduler.tick()
    pair = bench.plan("pair", [delay(), delay("other")])
    key_a, key_b = bench.keys(single)[0], bench.keys(bench.plan("b", [delay("other")]))[0]
    bench.holders.hold([key_b])
    oldest = submit(scheduler, pair)
    young1 = submit(scheduler, single, "bob")
    young2 = submit(scheduler, single, "carol")
    assert device_status(scheduler, oldest, key_a)["position"] == 1
    assert device_status(scheduler, young1, key_a)["position"] == 2
    assert device_status(scheduler, young2, key_a)["position"] == 3
    assert device_status(scheduler, oldest, key_b)["position"] == 1
    estimate = status(scheduler, young1)["estimate"]
    assert estimate["lower_bound_s"] == 2
    assert estimate["history_samples"] == 1
    assert estimate["duration_s"] >= 20
    scheduler.tick()
    assert status(scheduler, oldest)["state"] == "queued"
    h1 = running(scheduler, young1)
    assert status(scheduler, young2)["state"] == "queued"
    bench.clock.advance(40)
    bench.workers.finish(h1)
    scheduler.tick()
    h2 = running(scheduler, young2)
    assert status(scheduler, young2)["estimate"]["history_samples"] == 2
    assert status(scheduler, young2)["estimate"]["duration_s"] > estimate["duration_s"]
    bench.workers.finish(h2)
    scheduler.tick()
    later = submit(scheduler, single, "dave")
    bench.clock.advance(bench.settings.reserve_after_s + 1)
    scheduler.tick()
    for key in bench.keys(pair):
        assert device_status(scheduler, oldest, key)["reserved_for"] == oldest.job_id
    assert status(scheduler, later)["state"] == "queued"
    bench.holders.release([key_b])
    scheduler.tick()
    running(scheduler, oldest)
    assert status(scheduler, later)["state"] == "queued"
    assert all(start[3] == 0 for start in bench.workers.starts)


def test_zero_reservation_is_strict_fifo(tmp_path, monkeypatch):
    bench = make_bench(tmp_path, monkeypatch, reserve_after_s=0)
    scheduler = bench.scheduler()
    plan_a = bench.plan("a", [delay()])
    plan_b = bench.plan("b", [delay("other")])
    bench.holders.hold(bench.keys(plan_a))
    oldest = submit(scheduler, plan_a)
    same = submit(scheduler, plan_a, "bob")
    disjoint = submit(scheduler, plan_b, "carol")
    scheduler.tick()
    assert not bench.workers.starts
    assert all(status(scheduler, job)["state"] == "queued" for job in (oldest, same, disjoint))
    bench.holders.release(bench.keys(plan_a))
    scheduler.tick()
    first_handle = running(scheduler, oldest)
    assert status(scheduler, same)["state"] == "queued"
    assert status(scheduler, disjoint)["state"] == "queued"
    bench.workers.finish(first_handle)
    scheduler.tick()
    running(scheduler, same)
    running(scheduler, disjoint)
    assert [entry[0] for entry in bench.workers.starts] == [
        status(scheduler, job)["attempt_handle"] for job in (oldest, same, disjoint)
    ]


def test_disjoint_devices_and_can_participants_run_together(tmp_path, monkeypatch):
    bench = make_bench(tmp_path, monkeypatch)
    scheduler = bench.scheduler()
    a = bench.plan("a", [delay()])
    b = bench.plan("b", [delay("other")])
    uart = bench.plan("uart", [delay("alias_a")])
    alias = bench.plan("alias", [delay("alias_b")])
    ca = bench.plan("ca", can_steps("ecu_a"), version=6)
    cb = bench.plan("cb", can_steps("ecu_b"), version=6)
    first = submit(scheduler, a)
    jobs = [first, submit(scheduler, b), submit(scheduler, ca), submit(scheduler, cb), submit(scheduler, uart)]
    duplicate = submit(scheduler, alias, "bob")
    assert bench.keys(uart) == bench.keys(alias)
    assert not set(bench.keys(a)) & set(bench.keys(b))
    assert bench.keys(ca)[0].endswith("#ecu_a")
    assert bench.keys(cb)[0].endswith("#ecu_b")
    assert bench.keys(ca)[0].rsplit("#", 1)[0] == bench.keys(cb)[0].rsplit("#", 1)[0]
    assert bench.keys(ca)[0].startswith("can:process:")
    scheduler.tick()
    for job in jobs:
        running(scheduler, job)
    assert status(scheduler, duplicate)["state"] == "queued"
    assert len(bench.workers.starts) == 5


@pytest.mark.parametrize("outcome", ["expired", "withdrawn"], ids=["expired", "withdrawn"])
def test_queued_terminal_outcomes(tmp_path, monkeypatch, outcome):
    bench = make_bench(tmp_path, monkeypatch, max_queue_s=20, retry_interval_s=3600)
    scheduler = bench.scheduler()
    plan = bench.plan("wait", [delay()])
    bench.holders.hold(bench.keys(plan))
    job = submit(scheduler, plan, max_queue_s=5)
    capped = submit(scheduler, plan, "bob", max_queue_s=200)
    assert status(scheduler, job)["queue_deadline"] == bench.clock() + 5
    assert status(scheduler, capped)["queue_deadline"] == bench.clock() + 20
    before = status(scheduler, job)
    with pytest.raises(PermissionError):
        scheduler.withdraw(job.job_id, submitter_label="administrator")
    assert status(scheduler, job) == before
    if outcome == "expired":
        bench.clock.advance(6)
        scheduler.tick()
        assert (status(scheduler, job)["state"], status(scheduler, capped)["state"]) == ("expired", "queued")
        bench.clock.advance(15)
        scheduler.tick()
        assert status(scheduler, capped)["state"] == "expired"
    else:
        scheduler.withdraw(job.job_id, submitter_label="alice")
        assert status(scheduler, job)["state"] == "withdrawn"
        assert device_status(scheduler, capped, bench.keys(plan)[0])["position"] == 1
    assert status(scheduler, job)["state"] == outcome
    assert status(scheduler, job)["started"] is False
    assert not bench.workers.starts
    assert not bench.workers.stops


def test_restart_reconciles_workers_and_preserves_queue(tmp_path, monkeypatch):
    for variant in ("gone", "cooperative", "forced"):
        bench = make_bench(tmp_path / variant, monkeypatch)
        scheduler = bench.scheduler()
        plan = bench.plan("restart", [delay()])
        active = submit(scheduler, plan)
        scheduler.tick()
        handle = running(scheduler, active)
        waiting = [submit(scheduler, plan, label) for label in ("bob", "carol")]
        old = [status(scheduler, job) for job in waiting]
        if variant == "gone":
            bench.workers.gone.add(handle)
        restarted = bench.scheduler()
        restarted.tick()
        if variant != "gone":
            assert bench.workers.stops == [handle]
            assert len(bench.workers.starts) == 1
            assert status(restarted, waiting[0])["state"] == "queued"
            if variant == "forced":
                bench.clock.advance(bench.settings.stop_grace_s + 1)
                restarted.tick()
                assert bench.workers.terminations == [handle]
                assert len(bench.workers.starts) == 1
                assert status(restarted, active)["state"] != "worker_gone"
            bench.workers.gone.add(handle)
            restarted.tick()
        terminal = status(restarted, active)
        assert terminal["state"] == "worker_gone"
        assert terminal["started"] is True
        report = json.loads(Path(terminal["report_path"]).read_text(encoding="utf-8"))
        assert report["run_record"]["run"] == handle
        assert report["canonical_report_missing"] is True
        assert report["cleanup_confirmed"] is False
        for job, original in zip(waiting, old, strict=True):
            current = status(restarted, job)
            assert (current["sequence"], current["queued_at"]) == (original["sequence"], original["queued_at"])
        assert status(restarted, waiting[0])["state"] in {"starting", "running"}
        assert status(restarted, waiting[1])["state"] == "queued"
        next_job = submit(restarted, plan, "dave")
        assert status(restarted, next_job)["sequence"] == old[-1]["sequence"] + 1


def test_local_holder_status_and_release(tmp_path, monkeypatch):
    bench = make_bench(tmp_path, monkeypatch)
    scheduler = bench.scheduler(holder_source=BenchHolderSource())
    plan = bench.plan("local", [delay()])
    key = bench.keys(plan)[0]
    local = BenchMutex(frontend="mcp-stdio", label="local soak")
    local.owner = BenchOwner("private-owner-token", 123456789, "private-host", "mcp-stdio", "local soak")
    local.acquire([key], wait_s=0)
    try:
        job = submit(scheduler, plan)
        original_record = local.holder(key)
        # A read must never probe an OS lock, including a take-and-release probe.
        with monkeypatch.context() as no_probe:
            no_probe.setattr(BenchMutex, "acquire", lambda *a, **k: pytest.fail("scheduler probed a device lock"))
            scheduler.tick()
            view = device_status(scheduler, job, key)
        assert status(scheduler, job)["state"] == "queued"
        assert view["holder"]["frontend"] == "mcp-stdio"
        assert view["holder"]["label"] == "local soak"
        assert view["held_since"] == original_record["acquired_at"]
        assert view["position"] == 1
        assert view["estimated_free_at"] is None
        assert view["estimate_unknown_reason"]
        assert status(scheduler, job)["submitter_label_source"] == "caller_supplied"
        public = json.dumps(status(scheduler, job))
        for secret in ("private-owner-token", "123456789", "private-host", key, str(local.root)):
            assert secret not in public
        assert not bench.workers.starts
        local.release_all()
        scheduler.tick()
        running(scheduler, job)
        assert device_status(scheduler, job, key)["holder"] is None
        bench.workers.finish(status(scheduler, job)["attempt_handle"])
        scheduler.tick()
        # Reproduce a stale advisory record after release without acquiring a lock.
        held_reader = local.holder
        monkeypatch.setattr(BenchMutex, "holder", lambda self, resource: original_record if resource == key else held_reader(resource))
        stale = submit(scheduler, plan, "bob")
        scheduler.tick()
        assert status(scheduler, stale)["state"] == "queued"
        bench.clock.advance(bench.settings.retry_interval_s + 0.1)
        scheduler.tick()
        running(scheduler, stale)
    finally:
        local.release_all()


def leave_incident(config, resources, reason="debugger_result_unconfirmed", *, audit_broken=False):
    """Leave the record of an owner that ended before it settled its incident."""
    gone = HardwareCoordinator(config, "gone")
    gone.acquire(*resources).quarantine(reason, audit_broken=audit_broken)
    incident = gone.quarantine_id
    gone.close()
    return incident


@pytest.mark.parametrize("devices", ["one_debugger", "two_debuggers", "no_debugger"])
def test_incident_the_next_run_settles_holds_no_job(tmp_path, monkeypatch, devices):
    """`recover` has nothing to clear here, so a held job would wait forever."""
    bench = make_bench(tmp_path, monkeypatch)
    config = replace(bench.config, recovery=replace(bench.config.recovery, auto_recover="off"))
    plan = bench.plan("a", can_steps("ecu_a"), version=6)
    needed = list(bench.keys(plan))
    debuggers = {"one_debugger": ["other"], "two_debuggers": list(config.debuggers), "no_debugger": []}[devices]
    probes = [
        key for name in debuggers
        for key in debugger_effect_resources(bind_debugger(config, name), include_discovery=False)
    ]
    resources = [*needed, *probes]
    incident = leave_incident(config, resources)
    with closing(HardwareCoordinator(config, "reader")) as reader:
        status_now = reader.status(settle_dead_owner=False)
        assert status_now["quarantine_id"] == incident, status_now
        assert status_now["auto_recoverable"] is False and status_now["incident_stands"] is False, status_now

    scheduler = bench.scheduler(incident_source=RecordedIncidentSource(config))
    job = submit(scheduler, plan)
    scheduler.tick()
    running(scheduler, job)
    with closing(HardwareCoordinator(config, "next-run")) as next_run:
        assert next_run.acquire(*resources).release()


def test_broken_audit_holds_jobs_until_recover_and_then_they_start(tmp_path, monkeypatch):
    bench = make_bench(tmp_path, monkeypatch)
    plan = bench.plan("a", can_steps("ecu_a"), version=6)
    keys = bench.keys(plan)
    incident = leave_incident(bench.config, keys, "debug_report_audit_broken", audit_broken=True)
    scheduler = bench.scheduler(incident_source=RecordedIncidentSource(bench.config))
    job = submit(scheduler, plan)
    scheduler.tick()
    assert status(scheduler, job)["state"] == "queued"
    assert device_status(scheduler, job, keys[0])["blocked_by_incident"]["quarantine_id"] == incident

    with closing(HardwareCoordinator(bench.config, "operator")) as operator:
        recovered = operator.recover(safe_state_confirmed=True, quarantine_id=incident)
        assert recovered["ok"] is True, recovered
    scheduler.tick()
    running(scheduler, job)


def test_another_projects_incident_holds_jobs_until_that_project_settles_it(tmp_path, monkeypatch):
    bench = make_bench(tmp_path, monkeypatch)
    plan = bench.plan("a", can_steps("ecu_a"), version=6)
    keys = bench.keys(plan)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    neighbour = replace(
        bench.config, work_dir=str(elsewhere), recovery=replace(bench.config.recovery, auto_recover="off"),
    )
    assert project_resource(neighbour) != project_resource(bench.config)
    incident = leave_incident(neighbour, keys)
    scheduler = bench.scheduler(incident_source=RecordedIncidentSource(bench.config))
    job = submit(scheduler, plan)
    scheduler.tick()
    assert status(scheduler, job)["state"] == "queued"
    assert device_status(scheduler, job, keys[0])["blocked_by_incident"]["quarantine_id"] == incident

    with closing(HardwareCoordinator(neighbour, "next-run")) as owner:
        lease = owner.acquire(*keys)
        assert owner.stand_down() is not None
        assert lease.release()
    scheduler.tick()
    running(scheduler, job)


def test_incident_blocking_and_bus_cause(tmp_path, monkeypatch):
    bench = make_bench(tmp_path, monkeypatch)
    scheduler = bench.scheduler()
    ca = bench.plan("ca", can_steps("ecu_a"), version=6)
    cb = bench.plan("cb", can_steps("ecu_b"), version=6)
    cc = bench.plan("cc", can_steps("ecu_a", "unrelated"), version=6)
    key = bench.keys(ca)[0]
    reason = {"error_type": "resource_quarantined", "reason": "scripted standing audit incident"}
    bench.incidents.reasons[key] = reason
    a = submit(scheduler, ca)
    scheduler.tick()
    assert status(scheduler, a)["state"] == "queued"
    assert device_status(scheduler, a, key)["blocked_by_incident"] == reason
    assert not bench.workers.starts
    bench.incidents.reasons.clear()
    scheduler.tick()
    ha = running(scheduler, a)
    b, c = submit(scheduler, cb, "bob"), submit(scheduler, cc, "carol")
    scheduler.tick()
    hb, hc = running(scheduler, b), running(scheduler, c)
    bus = key.rsplit("#", 1)[0]
    cause = {"error_type": "can_bus_incident", "incident_scope": "bus", "bus": bus, "bus_id": "shared", "summary": "scripted bus loss"}
    bench.workers.finish(ha, run_ok=False, **cause)
    scheduler.tick()
    assert hb in bench.workers.stops
    assert hc not in bench.workers.stops
    bench.workers.finish(hb, run_ok=False)
    scheduler.tick()
    for job in (a, b):
        assert status(scheduler, job)["state"] == "finished"
        assert status(scheduler, job)["cause"] == cause
    assert status(scheduler, c)["state"] == "running"
    a2, b2 = submit(scheduler, ca), submit(scheduler, cb, "bob")
    scheduler.tick()
    ha2, hb2 = running(scheduler, a2), running(scheduler, b2)
    stops_before = list(bench.workers.stops)
    bench.workers.finish(ha2, run_ok=False, error_type="can_participant_incident", incident_scope="participant")
    scheduler.tick()
    assert bench.workers.stops == stops_before
    assert hb2 not in bench.workers.stops
    assert status(scheduler, b2)["state"] == "running"


def test_a_real_worker_bus_incident_stops_every_participant_job_on_that_bus(tmp_path, monkeypatch, reaped_brokers, ended_worker_holds):  # noqa: F811
    bench = make_bench(tmp_path, monkeypatch, can_bridge=True)
    # The adapter fails the first read the broker makes, which is a fault of the bus itself.
    monkeypatch.setenv("FAKE_CAN_BRIDGE_FAIL_READ", "1")
    run_worker_code_from_this_tree(monkeypatch)
    workers = RealWorkerAttempts({"origin.yaml"})
    scheduler = bench.scheduler(worker_source=workers)
    peer = bench.plan("peer", can_steps("ecu_b"), version=6)
    other = bench.plan("other", can_steps("ecu_a", "unrelated"), version=6)
    origin = bench.plan("origin", [
        {"action": "can_open", "bus_id": "shared", "participant": "ecu_a", "clear_rx_queue": False},
        {"action": "can_read", "bus_id": "shared", "participant": "ecu_a", "max_frames": 1},
    ], version=6)
    b, c = submit(scheduler, peer, "alice"), submit(scheduler, other, "bob")
    scheduler.tick()
    hb = running(scheduler, b)
    running(scheduler, c)
    a = submit(scheduler, origin, "carol")
    # The originating job is dispatched, and its run goes to its end inside this tick.
    scheduler.tick()
    # Its worker is seen gone and its record is reconciled.
    scheduler.tick()

    # What the real worker wrote: its record and its own report.
    assert status(scheduler, a)["state"] == "finished", status(scheduler, a)
    ha = status(scheduler, a)["attempt_handle"]
    assert ha in workers.real
    record = runlifecycle.read_run_record(bench.config, ha)
    assert record["run"] == ha
    assert record["detached"] is True
    assert record["state"] == "finished"
    assert record["error_type"] == "cleanup_failed", record
    report = run_report(record)
    assert report["run"] == ha
    assert report["error_type"] == "cleanup_failed"
    assert report["step_error_type"] == "can_bus_incident"
    assert report["failed_step"] == 2
    failed = report["steps"][1]["result"]
    assert failed["error_type"] == "can_bus_incident"
    assert failed["bus_id"] == "shared"
    assert failed["participant"] == "ecu_a"
    assert failed["abort"]["scope"] == "bus"
    assert failed["bus_gated"] is True
    # The incident quarantined the participant's lease, so its close cannot give it back.
    cleanup = report["cleanup_errors"][0]
    assert cleanup["action"] == "can_close"
    assert cleanup["result"]["error_type"] == "session_lease_held", cleanup
    assert "can_read_effect_unconfirmed" in cleanup["result"]["cleanup_reasons"]

    bus_key = bus_lock_key(bench.config, "shared")
    assert bus_key == bench.keys(peer)[0].rsplit("#", 1)[0]
    named = {key: report.get(key) for key in ("incident_scope", "bus", "bus_id")}
    if named != {"incident_scope": "bus", "bus": bus_key, "bus_id": "shared"}:
        raise AssertionError("the real worker report names no bus-scoped CAN incident on bus shared")
    assert record.get("step_error_type") == "can_bus_incident"
    assert record.get("incident_scope") == "bus"
    assert record.get("bus") == bus_key
    assert record.get("bus_id") == "shared"

    # The other participant on that bus is stopped, and nothing on another bus is.
    assert workers.stops == [hb]
    assert status(scheduler, b)["state"] == "stopping"
    assert scheduler.store.get(b.job_id)["stop_reason"] == "bus_incident"
    cause = {"error_type": "can_bus_incident", "incident_scope": "bus", "bus": bus_key, "bus_id": "shared", "summary": None}
    assert status(scheduler, a)["cause"] == cause
    assert status(scheduler, b)["cause"] == cause
    assert status(scheduler, a)["error_type"] == "cleanup_failed"
    assert status(scheduler, c)["state"] == "running"
    assert status(scheduler, c)["cause"] is None

    # The stopped participant's worker honours the stop, and its job keeps the cause.
    workers.records[hb] = {**workers.records[hb], "state": "stopped", "run_ok": False, "error_type": "run_stopped"}
    workers.gone.add(hb)
    scheduler.tick()
    assert status(scheduler, b)["state"] == "stopped"
    assert status(scheduler, b)["cause"] == cause
    assert workers.stops == [hb]


def test_a_real_worker_participant_incident_stops_no_other_job(tmp_path, monkeypatch, reaped_brokers):  # noqa: F811
    bench = make_bench(tmp_path, monkeypatch, can_bridge=True)
    run_worker_code_from_this_tree(monkeypatch)
    workers = RealWorkerAttempts({"budget.yaml"})
    scheduler = bench.scheduler(worker_source=workers)
    peer = bench.plan("peer", can_steps("ecu_b"), version=6)
    # ecu_a may put one frame on the bus; the second spends a budget it no longer has.
    budget = bench.plan("budget", [
        {"action": "can_open", "bus_id": "shared", "participant": "ecu_a", "clear_rx_queue": False},
        {"action": "can_send", "bus_id": "shared", "participant": "ecu_a", "frame_id": 257, "data_hex": "01"},
        {"action": "can_send", "bus_id": "shared", "participant": "ecu_a", "frame_id": 257, "data_hex": "02"},
    ], version=6)
    b = submit(scheduler, peer, "alice")
    scheduler.tick()
    running(scheduler, b)
    a = submit(scheduler, budget, "carol")
    scheduler.tick()
    scheduler.tick()

    assert status(scheduler, a)["state"] == "finished", status(scheduler, a)
    record = runlifecycle.read_run_record(bench.config, status(scheduler, a)["attempt_handle"])
    assert record["detached"] is True
    assert record["state"] == "finished"
    assert record["error_type"] == "can_participant_frame_budget_exhausted", record
    report = run_report(record)
    assert report["step_error_type"] == "can_participant_frame_budget_exhausted"
    assert report["failed_step"] == 3
    failed = report["steps"][2]["result"]
    assert failed["error_type"] == "can_participant_frame_budget_exhausted"
    assert failed["bus_id"] == "shared"
    assert failed["abort"]["scope"] == "participant"

    bus_key = bus_lock_key(bench.config, "shared")
    named = {key: report.get(key) for key in ("incident_scope", "bus", "bus_id")}
    if named != {"incident_scope": "participant", "bus": bus_key, "bus_id": "shared"}:
        raise AssertionError("the real worker report names no participant-scoped CAN incident on bus shared")
    assert record.get("incident_scope") == "participant"
    assert record.get("bus") == bus_key
    assert record.get("bus_id") == "shared"
    assert record.get("step_error_type") == "can_participant_frame_budget_exhausted"

    assert workers.stops == []
    assert status(scheduler, b)["state"] == "running"
    assert status(scheduler, b)["cause"] is None
    assert status(scheduler, a)["cause"] is None


def test_submitter_queue_limit(tmp_path, monkeypatch):
    bench = make_bench(tmp_path, monkeypatch)
    scheduler = bench.scheduler()
    plan = bench.plan("quota", [delay()])
    bench.holders.hold(bench.keys(plan))
    first = submit(scheduler, plan)
    first_sequence = status(scheduler, first)["sequence"]
    jobs = [first, *(submit(scheduler, plan) for _ in range(4))]
    refused = submit(scheduler, plan)
    assert status(scheduler, refused)["state"] == "rejected"
    assert status(scheduler, refused)["sequence"] is None
    assert status(scheduler, refused)["error_type"] == "max_queued_jobs_per_user"
    outsider = submit(scheduler, plan, "bob")
    assert status(scheduler, outsider)["sequence"] == status(scheduler, jobs[-1])["sequence"] + 1
    bench.workers.publish_running = False
    bench.holders.release(bench.keys(plan))
    scheduler.tick()
    assert status(scheduler, first)["state"] == "starting"
    also_refused = submit(scheduler, plan)
    assert status(scheduler, also_refused)["state"] == "rejected"
    handle = status(scheduler, first)["attempt_handle"]
    bench.workers.finish(handle, run_ok=False, error_type="device_busy")
    scheduler.tick()
    assert status(scheduler, first)["sequence"] == first_sequence
    assert status(scheduler, submit(scheduler, plan))["state"] == "rejected"
    scheduler.withdraw(jobs[-1].job_id, submitter_label="alice")
    admitted = submit(scheduler, plan)
    assert status(scheduler, admitted)["sequence"] == status(scheduler, outsider)["sequence"] + 1
    flash = bench.plan("missing", [{"action": "flash", "device": "dut", "image_path": "build/missing.bin"}])
    awaiting = submit(scheduler, flash, "carol")
    assert status(scheduler, awaiting)["state"] == "awaiting_artifacts"
    assert status(scheduler, awaiting)["sequence"] is None
    artifact = bench.workspace / "build" / "missing.bin"
    artifact.parent.mkdir(exist_ok=True)
    artifact.write_bytes(b"\x01\x02\x03\x04")
    scheduler.provide_artifacts(awaiting.job_id, artifacts={"build/missing.bin": artifact}, submitter_label="carol")
    assert status(scheduler, awaiting)["state"] == "queued"
    assert status(scheduler, awaiting)["sequence"] == status(scheduler, admitted)["sequence"] + 1
    assert awaiting.plan_path.read_bytes() == flash.read_bytes()
    assert status(scheduler, awaiting)["plan_digest"] == hashlib.sha256(flash.read_bytes()).hexdigest()
    assert awaiting.plan_path.is_relative_to(awaiting.directory / "plan")
    assert set(("plan", "artifacts", "workspace", "report", "logs")) <= {path.name for path in awaiting.directory.iterdir()}
    assert any(path.read_bytes() == artifact.read_bytes() for path in (awaiting.directory / "artifacts").rglob("*.bin"))
    # Default execution uses the unchanged bench configuration and ordinary paths.
    for _, config, stored_plan, wait_s in bench.workers.starts:
        assert config is bench.config
        assert stored_plan.is_relative_to(bench.workspace)
        assert wait_s == 0


def test_plan_lower_bound_admission(tmp_path, monkeypatch):
    bench = make_bench(tmp_path, monkeypatch)
    scheduler = bench.scheduler()

    def repeat(body, **bounds):
        return {"action": "repeat", "steps": body, **bounds}

    rows = [
        ("delay", [delay(seconds=600)], 600, "queued"),
        ("equal", [delay(seconds=450), delay(seconds=450)], 900, "queued"),
        ("sum", [delay(seconds=451), delay(seconds=450)], 901, "rejected"),
        ("count", [repeat([delay(seconds=451)], count=2)], 902, "rejected"),
        ("duration", [repeat([delay(seconds=1)], duration_s=901)], 901, "rejected"),
        ("count_first", [repeat([delay(seconds=1)], count=1, duration_s=1800)], 1, "queued"),
        ("duration_first", [repeat([delay(seconds=1)], count=1000, duration_s=2)], 2, "queued"),
        ("nested", [repeat([repeat([delay(seconds=226)], count=2)], count=2)], 904, "rejected"),
        ("whole_iteration", [repeat([delay(seconds=450), delay(seconds=451)], count=1, duration_s=1)], 901, "rejected"),
    ]
    for name, steps, lower_bound, state in rows:
        plan = bench.plan(name, steps)
        job = submit(scheduler, plan, name)
        loaded = load_test_config(str(plan), str(bench.workspace))
        reactor = TestReactor(bench.config, RecordingService(), service_factory=lambda _: RecordingService())
        assert reactor.preflight(loaded) is None
        view = status(scheduler, job)
        assert view["state"] == state, (name, view)
        assert view["estimate"]["lower_bound_s"] == lower_bound
        if state == "rejected":
            assert view["error_type"] == "plan_runtime_exceeded"
            assert view["sequence"] is None
        else:
            assert isinstance(view["sequence"], int)
    assert not bench.workers.starts
