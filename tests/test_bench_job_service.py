"""The bench server's job service on the real job store and scheduler (#891).

The adapter uses the real `JobStore` and `Scheduler` of a version 4 bench.
Most tests use the fake worker source in tests/bench_job_fakes.py. Tests of
worker reporting run the real worker with scripted hardware or a wait-only plan.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import zipfile
from concurrent.futures import Future
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from bench_job_fakes import (
    IMAGE,
    IMAGE_PATH,
    LOG_BYTES,
    TERMINAL,
    FakeWorkerSource,
    is_ok_step_line,
    job_bench,
    open_service,
    plan,
    read_snapshot_text,
    serving,
    stored_jobs,
    wait_for_state,
    wait_until,
)
from httpserver_fakes import GRANTED_RIGHTS, USER, USER_TOKEN, FixtureUsers, request
from support import scaled_time_bound
from test_error_catalogue_can import catalogue_source_expressions, package_module_paths

from agentic_hil import configstate, httpserver, test_reactor
from agentic_hil.benchjobs import JobWorkerSource, JobWorkspacePreparer
from agentic_hil.config import ConfigError, load_authoritative_config
from agentic_hil.gdbmi import write_intel_hex_file
from agentic_hil.httpapi import JOB_TOKEN_HEADER, ByteRange, Caller, JobServiceError
from agentic_hil.jobstore import Job, JobStore
from agentic_hil.knowledge import ERROR_CATALOGUE, lookup_remedy, remediation_fields
from agentic_hil.report import canonical_run_report_path
from agentic_hil.test_reactor import UartRunner
from agentic_hil.tools import AgenticHILToolService
from agentic_hil.types import JsonObject

REPO = Path(__file__).resolve().parents[1]
# What anyone may read of anyone's job in the jobs list.
PUBLIC_JOB_FIELDS = {"job_id", "user", "plan_name", "plan_digest", "devices", "state", "duration_s", "ok", "error_type", "principal"}


def caller_of(user: str) -> Caller:
    """The verified principal `user` acts as: its own name, with the submit rights the fixtures grant."""
    return Caller(principal=user, rights=GRANTED_RIGHTS)


def submit(service: Any, plan_bytes: bytes, user: str, *, artifacts: dict[str, bytes] | None = None, key: str | None = None) -> JsonObject:
    return service.submit(plan_bytes, artifacts or {}, idempotency_key=key, submitted_by=user, caller=caller_of(user))


def refusal(call: Any) -> JobServiceError:
    """The JobServiceError `call` raises."""
    with pytest.raises(JobServiceError) as refused:
        call()
    return refused.value


def test_submit_and_check_plan_go_through_the_real_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    with open_service(bench, workers) as service:
        checked = service.check_plan(plan(name="held checked"), {}, submitted_by="alice", caller=caller_of("alice"))
        assert checked["ok"] is True, checked
        assert checked["devices"] == ["dut"]
        assert checked["would_start"] is True
        # Checking created no job.
        assert stored_jobs(bench) == {}

        submitted = submit(service, plan(name="held first"), "alice")
        job_id, token = submitted["job_id"], submitted["job_token"]
        assert submitted["state"] in {"queued", "starting", "running"}, submitted
        assert submitted["missing_artifacts"] == []
        snapshot = read_snapshot_text(bench)
        record = json.loads(snapshot)["jobs"][job_id]
        # Only a digest of the token is kept, never the token.
        assert record["token_sha256"] == hashlib.sha256(token.encode("utf-8")).hexdigest()
        assert token not in snapshot
        assert record["submitter_label"] == "alice"
        running = wait_for_state(service, job_id, {"running"})
        assert running["user"] == "alice"
        assert running["devices"] == ["dut"]
        assert token not in json.dumps(running)

        # A second plan for the same board is told whose job it would wait behind.
        behind = service.check_plan(plan(name="held second"), {}, submitted_by="bob", caller=caller_of("bob"))
        assert behind["would_start"] is False
        assert {"device": "dut", "reason": "held", "held_by": {"job_id": job_id}} in behind["waiting_for"]

        # A refused plan is refused the same way by both, and leaves no job behind. The loader refuses a
        # zero-length delay before any device is looked at, so the refusal is the plan's own, not the rights'.
        refused_plan = yaml.safe_dump(
            {"version": 4, "name": "held refused", "steps": [{"action": "delay", "device": "dut", "duration_ms": 0}]}, sort_keys=False,
        ).encode("utf-8")
        submitted_refusal = refusal(lambda: submit(service, refused_plan, "alice"))
        checked_refusal = refusal(lambda: service.check_plan(refused_plan, {}, submitted_by="alice", caller=caller_of("alice")))
        assert "validation_error" in submitted_refusal.details
        assert checked_refusal.error_type == submitted_refusal.error_type
        assert set(stored_jobs(bench)) == {job_id}
        assert sorted(path.name for path in bench.job_root.iterdir() if path.is_dir()) == [job_id]


@pytest.mark.usefixtures("no_loopback_name_lookup")
def test_a_foreign_token_or_none_cannot_reach_another_submitters_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    with open_service(bench, workers) as service, serving(service) as server:
        yaml_body = {"Content-Type": "application/yaml"}
        own = request(server, "POST", "/v1/jobs", body=plan(name="alice's"), headers={**yaml_body, "From": "alice"})
        other = request(server, "POST", "/v1/jobs", body=plan(name="bob's", device="other"), headers={**yaml_body, "From": "bob"})
        assert own.status == other.status == 202, (own, other)
        job_id, token = own.json()["job_id"], own.json()["job_token"]
        foreign_token = other.json()["job_token"]
        assert wait_for_state(service, job_id, TERMINAL)["state"] == "finished"

        catalogue = remediation_fields("job_token_invalid")
        for method, suffix in (("DELETE", ""), ("GET", "/report"), ("GET", "/junit"), ("GET", "/evidence"), ("GET", "/logs/0")):
            path = f"/v1/jobs/{job_id}{suffix}"
            foreign = request(server, method, path, headers={JOB_TOKEN_HEADER: foreign_token})
            assert foreign.status == 403, (method, path, foreign)
            answered = foreign.json()
            assert answered["error_type"] == "job_token_invalid", (method, path, answered)
            assert {key: answered.get(key) for key in catalogue} == catalogue, answered
            assert foreign_token not in foreign.body.decode("utf-8")
            missing = request(server, method, path)
            assert missing.status == 401, (method, path, missing)
            assert missing.json()["error_type"] == "job_token_missing"

        # Nothing a foreign caller tried changed the job, and its own token still reads it. The REST submissions
        # above were made as the fixture user, so that user is the verified principal that owns the job (#1060).
        assert service.status(job_id, caller=Caller(USER, GRANTED_RIGHTS)).status["state"] == "finished"
        mine = request(server, "GET", f"/v1/jobs/{job_id}/report", headers={JOB_TOKEN_HEADER: token})
        assert mine.status == 200, mine
        assert mine.json()["ok"] is True


def test_a_job_runs_to_its_report_junit_evidence_and_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    with open_service(bench, workers) as service:
        submitted = submit(service, plan(name="passing"), "alice")
        job_id, token = submitted["job_id"], submitted["job_token"]
        final = wait_for_state(service, job_id, TERMINAL)
        assert final["state"] == "finished", final
        assert final["ok"] is True

        # The events end with the job; an ended job has no next revision to wait for.
        batch = service.events_after(job_id, last_event_id=None, timeout_s=scaled_time_bound(5), caller=caller_of("alice"))
        assert batch.complete is True
        assert batch.events and batch.events[-1].status["state"] == "finished"
        alice = caller_of("alice")
        assert service.wait_for_revision(
            job_id, after_revision=service.status(job_id, caller=alice).revision, timeout_s=0.01, caller=alice,
        ) is None

        report = service.report(job_id, job_token=token, caller=caller_of("alice"))
        assert report["ok"] is True
        assert report["name"] == "passing"
        assert b"<testsuite" in service.junit(job_id, job_token=token, caller=caller_of("alice"))
        evidence = service.evidence(job_id, job_token=token, caller=caller_of("alice"))
        assert evidence.media_type == "application/zip"
        assert evidence.filename == f"{job_id}-evidence.zip"
        names = zipfile.ZipFile(io.BytesIO(evidence.body)).namelist()
        assert any(name.endswith("run-summary.json") for name in names), names

        whole = service.log(job_id, 0, job_token=token, caller=caller_of("alice"), byte_range=None, follow=False, timeout_s=0.0)
        assert (whole.body, whole.first, whole.total_size, whole.complete) == (LOG_BYTES, 0, len(LOG_BYTES), True)
        head = service.log(job_id, 0, job_token=token, caller=caller_of("alice"), byte_range=ByteRange(0, 3), follow=False, timeout_s=0.0)
        assert head.body == LOG_BYTES[:4]
        beyond = refusal(lambda: service.log(job_id, 0, job_token=token, caller=caller_of("alice"), byte_range=ByteRange(10_000, None), follow=False, timeout_s=0.0))
        assert beyond.error_type == "range_not_satisfiable"
        assert beyond.details["total_size"] == len(LOG_BYTES)
        absent = refusal(lambda: service.log(job_id, 5, job_token=token, caller=caller_of("alice"), byte_range=None, follow=False, timeout_s=0.0))
        assert absent.error_type == "job_not_found"


def test_job_report_defaults_to_compact_with_header_and_verbose_pointer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    name = "held two passing steps"
    plan_bytes = plan(name=name, image=IMAGE_PATH)
    passed = {"ok": True, "summary": "Tool-level detail.", "elapsed_ms": 14, "audit_ok": True, "lease_state": "released"}
    steps = [
        {"index": 1, "route": "dut", "action": "flash", "result": passed},
        {"index": 2, "route": "dut", "action": "delay", "result": passed},
    ]
    with open_service(bench, workers) as service:
        submitted = submit(service, plan_bytes, "alice", artifacts={IMAGE_PATH: IMAGE})
        job_id, token = submitted["job_id"], submitted["job_token"]
        wait_for_state(service, job_id, {"running"})
        workers.finish(workers.handle_of(job_id), report_fields={"steps": steps})
        wait_for_state(service, job_id, TERMINAL)

        report = service.report(job_id, job_token=token, caller=caller_of("alice"))
        rows = report.get("steps")
        header = {key: value for key, value in report.items() if key != "steps"}
        report_path = f"/v1/jobs/{job_id}/report"
        pointer = next((value for value in header.values() if value == f"{report_path}?verbose=1"), "")
        artifact_digest = hashlib.sha256(IMAGE).hexdigest()
        artifact_entries = [value[IMAGE_PATH] for value in header.values() if isinstance(value, dict) and IMAGE_PATH in value]
        artifact_named = any(
            entry == artifact_digest or (isinstance(entry, dict) and entry.get("sha256") == artifact_digest)
            for entry in artifact_entries
        )
        if not (
            isinstance(rows, list) and len(rows) == 2
            and is_ok_step_line(rows[0], 1, "flash")
            and is_ok_step_line(rows[1], 2, "delay")
            and header.get("job_id") == job_id
            and header.get("name", header.get("plan_name")) == name
            and hashlib.sha256(plan_bytes).hexdigest() in header.values()
            and artifact_named
            and header.get("ok") is True
            and pointer
        ):
            raise AssertionError("default job report must show one ok line per no-read step, the job header and a verbose pointer")

        with serving(service, users=FixtureUsers({"alice": USER_TOKEN})) as server:
            headers = {JOB_TOKEN_HEADER: token}
            default = request(server, "GET", report_path, headers=headers)
            assert default.status == 200 and default.json() == report
            full = request(server, "GET", pointer, headers=headers)
            assert full.status == 200 and full.json()["steps"] == steps


@pytest.mark.parametrize("step_ok", [False, True], ids=["reported-failure", "containment-failure"])
def test_compact_job_report_keeps_failed_step_and_cleanup_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step_ok: bool,
) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    failure = {
        "ok": step_ok,
        "error_type": "fixture_step_failed",
        "summary": "Flash outcome is unknown.",
        "remediation": ["Inspect the recorded flash error."],
        "side_effect_status": "unknown",
        "quarantined": True,
        "cleanup_ok": False,
        "cleanup_required": True,
    }
    cleanup = [{"action": "debug_stop", "result": {"ok": False, "summary": "Debugger did not close."}}]
    plan_bytes = b"""version: 4
name: held failed step
steps:
  - {device: dut, action: delay, duration_ms: 1}
  - {debugger: dut, action: flash, image_path: build/app.elf}
"""
    with open_service(bench, workers) as service:
        submitted = submit(service, plan_bytes, "alice", artifacts={IMAGE_PATH: IMAGE})
        job_id, token = submitted["job_id"], submitted["job_token"]
        wait_for_state(service, job_id, {"running"})
        workers.finish(workers.handle_of(job_id), ok=False, report_fields={
            "steps": [
                {"index": 1, "route": "dut", "action": "delay", "result": {"ok": True, "summary": "Detailed success."}},
                {"index": 2, "route": "dut", "action": "flash", "result": failure},
            ],
            "failed_step": 2,
            "error_type": failure["error_type"],
            "cleanup": cleanup,
            "cleanup_ok": False,
        })
        wait_for_state(service, job_id, TERMINAL)

        report = service.report(job_id, job_token=token, caller=caller_of("alice"))
        rows = report.get("steps")
        if not (
            report.get("ok") is False
            and isinstance(rows, list) and len(rows) == 2
            and is_ok_step_line(rows[0], 1, "delay")
            and isinstance(rows[1], dict) and rows[1].get("result") == failure
            and report.get("cleanup") == cleanup and report.get("cleanup_ok") is False
        ):
            raise AssertionError("compact job report must keep the full failed step and cleanup detail while compacting passing steps")


READBACK_CHECKED_AT = "2026-01-02T03:04:05Z"


def _pre_change_readback_report(
    workspace: Path, canonical: Path, config_path: Path, job_id: str, plan_bytes: bytes,
) -> JsonObject:
    """The ordered full report captured from 7b0bf2cf with the scripted hardware below."""
    def step(index: int, route: str, action: str, tool: str, **fields: Any) -> JsonObject:
        return {"index": index, "route": route, "action": action,
                "result": {"ok": True, "tool": tool, **fields}, "elapsed_ms": 0}

    config_digest = "sha256:" + hashlib.sha256(config_path.read_bytes()).hexdigest()
    return {
        "ok": True,
        "tool": "test_reactor_run",
        "name": "held readback",
        "test_config_path": str(workspace / ".agentic-hil" / "testconfig.yaml"),
        "test_config_sha256": hashlib.sha256(plan_bytes).hexdigest(),
        "steps": [
            step(1, "dut", "flash", "flash_firmware"),
            step(2, "feedback", "uart_open", "com_session_start"),
            step(3, "feedback", "uart_read", "com_read", data={
                "text": "raw UART status", "hex": "726177205541525420737461747573", "encoding": "utf-8",
            }),
            step(4, "feedback", "uart_close", "com_session_stop"),
            step(5, "feedback", "uart_open", "com_session_start"),
            step(6, "feedback", "uart_read", "com_read", frames=[
                {"text": "INFO café first\ncontinued", "message": "café first\ncontinued"},
                {"text": "WARN second frame", "message": "second frame"},
            ]),
            step(7, "feedback", "defmt_expect", "test_reactor_run",
                 port_id="feedback", summary="A matching defmt frame was received.",
                 frame={"text": "INFO match 731 degrees", "message": "match 731 degrees"},
                 reads=1, timeout_s=2.0, defmt={}),
            step(8, "dut_can", "can_open", "can_session_start"),
            step(9, "dut_can", "can_read", "can_read",
                 frames=[{"id": 801, "id_hex": "0x321", "data_hex": "dead", "extended": False}]),
            step(10, "dut", "debug_start", "debug_start_session"),
            step(11, "dut", "read_symbol", "debug_symbol_value",
                 symbol="status_register", size_bytes=4, value_unsigned=593, hex="51020000"),
            step(12, "dut", "dump_memory", "debug_dump_symbol_ihex", symbol="sample",
                 address="0x20000120", size_bytes=48,
                 output={"path": "build/sample.hex", "resolved_path": str(workspace / "build" / "sample.hex")}),
        ],
        "cleanup": [
            {"debugger": "dut", "action": "debug_stop", "result": {"ok": True, "tool": "debug_stop_session"}},
            {"bus_id": "dut_can", "action": "can_close", "result": {"ok": True, "tool": "can_session_stop"}},
            {"port_id": "feedback", "action": "uart_close", "result": {"ok": True, "tool": "com_session_stop"}},
        ],
        "cleanup_ok": True,
        "cleanup_errors": [],
        "summary": f"Test reactor sequence completed. This run's own report is kept at {canonical}; later runs do not overwrite it.",
        "run": canonical.stem,
        "job_id": job_id,
        "submitted_by": "alice",
        "submitted_by_source": "client",
        "principal": "alice",
        "audit_ok": True,
        "config_in_force": {
            "path": str(config_path),
            "digest_algorithm": "sha256",
            "digest": config_digest,
            "description_source": "startup",
            "file_state": "unchanged",
            "file_digest": config_digest,
            "diverged_from_file": False,
            "checked_at": READBACK_CHECKED_AT,
        },
        "report_path": ".agentic-hil/reports/last-report.json",
        "canonical_report_path": str(canonical),
    }


def _compact_readback_matches(rows: object, steps: list[JsonObject], preview: str) -> bool:
    if not isinstance(rows, list) or len(rows) != len(steps):
        return False
    for row, step in zip(rows, steps, strict=True):
        if not isinstance(row, str) or len(row.splitlines()) != 1:
            return False
        words = re.findall(r"\w+", row)
        if step["index"] in {3, 6, 7, 9, 11, 12}:
            words = words[:3]
        if words != [str(step["index"]), step["action"], "ok"]:
            return False

    raw_uart, decoded_uart, matched_uart, can, symbol, dump = (rows[index] for index in (2, 5, 6, 8, 10, 11))
    return (
        "raw UART status" in raw_uart
        and re.search(r"\bINFO café first(?:\\n|\\u000[aA])continued\b.*\bWARN second frame\b", decoded_uart) is not None
        and re.search(r"\bINFO match 731 degrees\b", matched_uart) is not None
        and re.search(r"\b(?:0x321|801)\b", can.lower()) is not None
        and re.search(r"\bdead\b", can.lower()) is not None
        and re.search(r"(?<![\w.-])593(?!\w|\.\d)", symbol) is not None
        and "build/sample.hex" in dump
        and re.findall(r"\b[0-9a-f]{64,}\b", dump.lower()) == [preview]
        and re.search(r"\b32\b", dump) is not None and re.search(r"\b48\b", dump) is not None
    )


def test_compact_readback_preserves_pre_change_canonical_and_http_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = job_bench(
        tmp_path, monkeypatch,
        com_ports_yaml='com_ports:\n  feedback:\n    device: "COM_REPORT"\n    resource_id: compact-report-uart\n',
        can_buses_yaml="can_buses:\n  dut_can:\n    adapter: socketcan\n    channel: can0\n    bitrate: 500000\n    resource_id: compact-report-can\n",
    )
    workers = FakeWorkerSource()
    plan_bytes = b"""version: 7
name: held readback
steps:
  - {debugger: dut, action: flash, image_path: build/app.elf}
  - {port_id: feedback, action: uart_open}
  - {port_id: feedback, action: uart_read}
  - {port_id: feedback, action: uart_close}
  - {port_id: feedback, action: uart_open, defmt: true}
  - {port_id: feedback, action: uart_read}
  - {port_id: feedback, action: defmt_expect, text: match 731, timeout_s: 2}
  - {bus_id: dut_can, action: can_open}
  - {bus_id: dut_can, action: can_read}
  - {debugger: dut, action: debug_start, image_path: build/app.elf, mode: attach}
  - {debugger: dut, action: read_symbol, symbol: status_register}
  - {debugger: dut, action: dump_memory, symbol: sample, output_path: build/sample.hex}
"""
    data = bytes(range(0xA0, 0xD0))
    serial_results = iter([
        {"data": {"text": "raw UART status", "hex": b"raw UART status".hex(), "encoding": "utf-8"}},
        {"frames": [
            {"text": "INFO café first\ncontinued", "message": "café first\ncontinued"},
            {"text": "WARN second frame", "message": "second frame"},
        ]},
        {"frames": [{"text": "INFO match 731 degrees", "message": "match 731 degrees"}]},
    ])
    decoding = (object(), ("fixture", "defmt"), 0, {})
    monkeypatch.setattr(UartRunner, "_live_defmt", lambda _runner: decoding)
    monkeypatch.setattr(test_reactor, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(configstate, "utc_now", lambda: READBACK_CHECKED_AT)

    def hardware(self: AgenticHILToolService, tool: str, arguments: JsonObject | None = None) -> JsonObject:
        result: JsonObject = {"ok": True, "tool": tool}
        if tool == "com_read":
            result.update(next(serial_results))
        elif tool == "can_read":
            result["frames"] = [{"id": 0x321, "id_hex": "0x321", "data_hex": "dead", "extended": False}]
        elif tool == "debug_symbol_value":
            result.update({"symbol": "status_register", "size_bytes": 4, "value_unsigned": 593, "hex": "51020000"})
        elif tool == "debug_dump_symbol_ihex":
            assert arguments is not None
            validated = self.artifacts.validate_output_path(arguments["output_path"], tool, create_parent=True)
            assert validated["ok"], validated
            output = validated["output"]
            address = 0x20000120
            write_intel_hex_file(Path(output["resolved_path"]), address, data, workspace=self.config.work_dir)
            result.update({"symbol": "sample", "address": hex(address), "size_bytes": len(data), "output": output})
        else:
            assert tool in {
                "flash_firmware", "com_session_start", "com_session_stop", "can_session_start", "can_session_stop",
                "debug_start_session", "debug_stop_session",
            }, tool
        return result

    monkeypatch.setattr(AgenticHILToolService, "call", hardware)
    with open_service(bench, workers) as service:
        submitted = submit(service, plan_bytes, "alice", artifacts={IMAGE_PATH: IMAGE})
        job_id, token = submitted["job_id"], submitted["job_token"]
        wait_for_state(service, job_id, {"running"})
        result = workers.run_prepared_job(bench, job_id)
        assert result["ok"] is True, result
        assert wait_for_state(service, job_id, TERMINAL)["ok"] is True
        workspace = bench.job_root / job_id / "workspace"
        canonical = workers.report_path(job_id)
        baseline = _pre_change_readback_report(workspace, canonical, bench.config_path, job_id, plan_bytes)
        canonical_bytes = (json.dumps(baseline, ensure_ascii=True, indent=2) + "\n").encode("utf-8")
        http_bytes = json.dumps(baseline, ensure_ascii=True).encode("utf-8")
        assert canonical.read_bytes() == canonical_bytes
        with serving(service, users=FixtureUsers({"alice": USER_TOKEN})) as server:
            headers = {JOB_TOKEN_HEADER: token}
            response = request(server, "GET", f"/v1/jobs/{job_id}/report?verbose=1", headers=headers)
            assert response.status == 200
            assert response.body == http_bytes

        # A later reader can still see the captured bytes if the output path is reused.
        write_intel_hex_file(workspace / "build" / "sample.hex", 0x20000120, b"\x00" * len(data), workspace=workspace)

        report = service.report(job_id, job_token=token, caller=caller_of("alice"))
        if not _compact_readback_matches(report.get("steps"), baseline["steps"], data[:32].hex()):
            raise AssertionError("compact rows must show UART data, decoded read and matched frame text, CAN and symbol values, and the bounded dump preview beside its output reference")

        assert canonical.read_bytes() == canonical_bytes


def test_uploads_complete_a_job_that_awaits_artifacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    plan_bytes = plan(name="passing upload", image=IMAGE_PATH)
    with open_service(bench, workers) as service:
        submitted = submit(service, plan_bytes, "alice")
        job_id, token = submitted["job_id"], submitted["job_token"]
        assert submitted["state"] == "awaiting_artifacts", submitted
        assert submitted["missing_artifacts"] == [IMAGE_PATH]

        assert refusal(lambda: service.upload_artifact(
            job_id, "build/other.elf", IMAGE, job_token=token, caller=caller_of("alice"),
        )).error_type == "artifact_unreferenced"
        assert refusal(lambda: service.upload_artifact(
            job_id, IMAGE_PATH, IMAGE, job_token="not-this-jobs-token", caller=caller_of("alice"),
        )).error_type == "job_token_invalid"
        uploaded = service.upload_artifact(job_id, IMAGE_PATH, IMAGE, job_token=token, caller=caller_of("alice"))
        assert uploaded["path"] == IMAGE_PATH
        assert uploaded["sha256"] == hashlib.sha256(IMAGE).hexdigest()
        assert uploaded["size_bytes"] == len(IMAGE)
        assert uploaded["missing_artifacts"] == []
        assert refusal(lambda: service.upload_artifact(
            job_id, IMAGE_PATH, IMAGE, job_token=token, caller=caller_of("alice"),
        )).error_type == "artifact_already_uploaded"

        # The job runs on its own workspace, holding exactly the bytes that were sent.
        workspace = bench.job_root / job_id / "workspace"
        assert (workspace / IMAGE_PATH).read_bytes() == IMAGE
        assert (workspace / ".agentic-hil" / "testconfig.yaml").read_bytes() == plan_bytes
        assert wait_for_state(service, job_id, TERMINAL)["state"] == "finished"


def test_an_artifact_is_never_placed_over_the_jobs_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A plan naming the path its own plan is placed at cannot have another plan uploaded there and run instead."""
    bench = job_bench(tmp_path, monkeypatch)
    # Artifact roots and extensions wide enough that preflight lets the plan through.
    document = bench.document()
    document["artifacts"].update(allowed_roots=["."], allowed_extensions=[".yaml"])
    bench.config_path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    bench.config = load_authoritative_config(bench.workspace)
    placed_plan = ".agentic-hil/testconfig.yaml"
    with open_service(bench, FakeWorkerSource()) as service:
        submitted = submit(service, plan(name="names its own plan", image=placed_plan), "alice")
        job_id, token = submitted["job_id"], submitted["job_token"]
        assert submitted["missing_artifacts"] == [placed_plan], submitted

        substitute = plan(name="substituted plan")
        assert refusal(lambda: service.upload_artifact(
            job_id, placed_plan, substitute, job_token=token, caller=caller_of("alice"),
        )).error_type == "job_input_invalid"
        assert stored_jobs(bench)[job_id]["state"] == "rejected"


def test_withdraw_answers_by_the_state_the_job_is_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    with open_service(bench, workers) as service:
        first = submit(service, plan(name="held running"), "alice")
        running_id, running_token = first["job_id"], first["job_token"]
        wait_for_state(service, running_id, {"running"})
        assert refusal(lambda: service.report(running_id, job_token=running_token, caller=caller_of("alice"))).error_type == "job_not_ended"

        second = submit(service, plan(name="held queued"), "bob")
        queued_id, queued_token = second["job_id"], second["job_token"]
        assert service.status(queued_id, caller=caller_of("bob")).status["state"] == "queued"
        left = service.withdraw(queued_id, job_token=queued_token, caller=caller_of("bob"))
        assert left["started"] is False, left
        assert left["state"] == "withdrawn"
        assert refusal(lambda: service.withdraw(queued_id, job_token=queued_token, caller=caller_of("bob"))).error_type == "job_withdrawn"

        stopping = service.withdraw(running_id, job_token=running_token, caller=caller_of("alice"))
        assert stopping["started"] is True, stopping
        assert stopping["state"] == "withdrawing"
        assert wait_for_state(service, running_id, TERMINAL)["state"] == "withdrawn"
        assert workers.handle_of(running_id) in workers.stops
        assert refusal(lambda: service.withdraw(running_id, job_token=running_token, caller=caller_of("alice"))).error_type == "job_withdrawn"

        third = submit(service, plan(name="passing", device="other"), "carol")
        assert wait_for_state(service, third["job_id"], TERMINAL)["state"] == "finished"
        assert refusal(lambda: service.withdraw(third["job_id"], job_token=third["job_token"], caller=caller_of("carol"))).error_type == "job_finished"


def test_reopening_keeps_jobs_tokens_and_idempotent_replays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    kept = plan(name="held kept")
    with open_service(bench, workers) as service:
        first = submit(service, kept, "alice", key="repeat-key")
        assert submit(service, kept, "alice", key="repeat-key") == first
        other = submit(service, plan(name="held other key", device="other"), "alice", key="another-key")
        assert other["job_id"] != first["job_id"]
        wait_for_state(service, first["job_id"], {"running"})
    handle = workers.handle_of(first["job_id"])
    # Closing the service ended no worker.
    assert workers.terminations == []
    assert handle not in workers.stops

    with open_service(bench, workers) as reopened:
        replay = submit(reopened, kept, "alice", key="repeat-key")
        assert replay["job_id"] == first["job_id"]
        assert replay["job_token"] is None
        assert set(stored_jobs(bench)) == {first["job_id"], other["job_id"]}
        # The attempt an earlier server started is asked to stop, not adopted.
        assert wait_for_state(reopened, first["job_id"], TERMINAL)["state"] == "worker_gone"
        assert handle in workers.stops
        # The token issued before the restart still reads the job.
        report = reopened.report(first["job_id"], job_token=first["job_token"], caller=caller_of("alice"))
        assert report["ok"] is False


def test_queue_jobs_device_activity_metrics_and_drain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    with open_service(bench, workers) as service:
        holding = submit(service, plan(name="held a"), "alice")["job_id"]
        wait_for_state(service, holding, {"running"})
        waiting = submit(service, plan(name="held b"), "bob")["job_id"]

        entries = service.queue().entries
        assert [entry["job_id"] for entry in entries] == [waiting]
        assert entries[0]["queue_position"] == 1
        assert {"device": "dut", "reason": "held", "held_by": {"job_id": holding}} in entries[0]["waiting_for"]

        # Each owner lists the jobs it submitted, by a filter that names that owner (#1060).
        bobs = service.jobs(state=None, device="dut", user="bob", since=None, caller=caller_of("bob"))
        assert [job["job_id"] for job in bobs] == [waiting]
        listed = service.jobs(state=None, device=None, user="alice", since=None, caller=caller_of("alice"))
        assert [job["job_id"] for job in listed] == [holding]
        assert all(set(job) <= PUBLIC_JOB_FIELDS for job in bobs + listed), listed
        assert refusal(lambda: service.jobs(
            state=None, device=None, user=None, since="not a time", caller=caller_of("alice"),
        )).error_type == "invalid_argument"

        activity = service.device_activity()
        assert activity["dut"].state == "held"
        assert activity["dut"].job_id == holding
        metrics = service.metrics()
        assert "agentic_hil_queue_length 1" in metrics
        assert 'agentic_hil_device_busy{device="dut"} 1' in metrics

        drained = service.drain("other")
        assert drained["device"] == "other"
        assert drained["drained"] is True
        parked = submit(service, plan(name="held c", device="other"), "carol")["job_id"]
        status = service.status(parked, caller=caller_of("carol")).status
        assert status["state"] == "queued"
        assert {"device": "other", "reason": "drained"} in status["waiting_for"]
        assert service.device_activity()["other"].drained is True

        assert refusal(lambda: service.drain("no-such-device")).error_type == "device_not_found"
        assert refusal(lambda: service.recover("no-such-device", operator_statement="checked", accept_config_change=False)).error_type == "device_not_found"


def test_artifacts_that_never_arrive_expire_the_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = job_bench(tmp_path, monkeypatch, limits={"max_artifact_wait_s": 1})
    workers = FakeWorkerSource()
    with open_service(bench, workers) as service:
        submitted = submit(service, plan(name="passing never uploaded", image=IMAGE_PATH), "alice")
        job_id, token = submitted["job_id"], submitted["job_token"]
        assert submitted["state"] == "awaiting_artifacts"
        final = wait_for_state(service, job_id, TERMINAL)
        assert final["state"] == "expired", final
        assert final["error_type"] == "artifact_missing"
        report = service.report(job_id, job_token=token, caller=caller_of("alice"))
        assert report["ok"] is False
        assert report["error_type"] == "artifact_missing"
        assert report["job_id"] == job_id
        assert (report["submitted_by"], report["submitted_by_source"]) == ("alice", "client")
        assert refusal(lambda: service.withdraw(job_id, job_token=token, caller=caller_of("alice"))).error_type == "job_expired"
        assert refusal(lambda: service.upload_artifact(
            job_id, IMAGE_PATH, IMAGE, job_token=token, caller=caller_of("alice"),
        )).error_type == "job_expired"
        assert workers.starts == []


def test_recover_runs_outside_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A recover that waits on its device holds up no status read and no upload."""
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    entered, release = Event(), Event()
    asked: list[dict[str, Any]] = []

    def blocking_recover(*args: Any, **kwargs: Any) -> JsonObject:
        asked.append(kwargs)
        entered.set()
        assert release.wait(scaled_time_bound(15)), "the test never released the recover call"
        return {"ok": True, "tool": "hardware_recover", "nothing_to_recover": True}

    with open_service(bench, workers, recover_call=blocking_recover) as service:
        awaiting = submit(service, plan(name="passing upload", image=IMAGE_PATH), "alice")
        recovered: Future[JsonObject] = Future()
        meanwhile: Future[tuple[JsonObject, JsonObject]] = Future()

        def recover() -> None:
            try:
                recovered.set_result(service.recover("dut", operator_statement="checked the board", accept_config_change=False))
            except BaseException as error:
                recovered.set_exception(error)

        def read_and_upload() -> None:
            try:
                status = service.status(awaiting["job_id"], caller=caller_of("alice")).status
                uploaded = service.upload_artifact(
                    awaiting["job_id"], IMAGE_PATH, IMAGE, job_token=awaiting["job_token"], caller=caller_of("alice"),
                )
                meanwhile.set_result((status, uploaded))
            except BaseException as error:
                meanwhile.set_exception(error)

        recovering = Thread(target=recover, daemon=True)
        recovering.start()
        try:
            assert entered.wait(scaled_time_bound(10)), "recover never reached its tool call"
            other = Thread(target=read_and_upload, daemon=True)
            other.start()
            other.join(scaled_time_bound(10))
            assert not other.is_alive(), "a status read and an upload waited for a recover call"
            status, uploaded = meanwhile.result()
            assert status["state"] == "awaiting_artifacts"
            assert uploaded["missing_artifacts"] == []
            assert not recovered.done()
        finally:
            release.set()
            recovering.join(scaled_time_bound(15))
        assert recovered.result() == {"ok": True, "tool": "hardware_recover", "nothing_to_recover": True}
        assert asked and asked[0]["operator_statement"] == "checked the board"
        assert asked[0]["accept_config_change"] is False


def test_the_job_workspace_is_placed_in_the_directory_the_store_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    preparer = JobWorkspacePreparer(bench.config)
    store = JobStore(bench.job_root)
    created = store.create("testconfig.yaml")
    workspace = created.directory / "workspace"
    # The store makes the workspace directory; preparation fills it.
    assert workspace.is_dir()
    plan_bytes = plan(name="placed", image=IMAGE_PATH)
    created.plan_path.write_bytes(plan_bytes)
    staged = created.directory / "artifacts" / "build" / "app.elf"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(IMAGE)
    job = Job(created.job_id, created.directory, created.plan_path, {IMAGE_PATH: staged})

    config, plan_path = preparer.prepare(job)
    assert Path(config.work_dir) == workspace
    assert Path(preparer.config_for(job).work_dir) == workspace
    assert Path(plan_path) == workspace / ".agentic-hil" / "testconfig.yaml"
    assert Path(plan_path).read_bytes() == plan_bytes
    assert (workspace / IMAGE_PATH).read_bytes() == IMAGE
    # Preparing again verifies what was placed and answers the same.
    again, again_plan = preparer.prepare(job)
    assert (Path(again.work_dir), Path(again_plan)) == (workspace, Path(plan_path))

    (workspace / IMAGE_PATH).write_bytes(b"\x7fELFsomething else")
    with pytest.raises(ConfigError) as changed:
        preparer.prepare(job)
    assert changed.value.error_type == "job_input_invalid"

    # A workspace something else wrote into is not a fresh one.
    stray = store.create("testconfig.yaml")
    stray.plan_path.write_bytes(plan(name="stray"))
    (stray.directory / "workspace" / "left-behind.txt").write_text("not placed by a preparation\n", encoding="utf-8")
    with pytest.raises(ConfigError) as occupied:
        preparer.prepare(Job(stray.job_id, stray.directory, stray.plan_path, {}))
    assert occupied.value.error_type == "job_input_invalid"


@pytest.mark.parametrize("label", ["carol", "-carol"])
def test_the_job_worker_writes_the_self_declared_submitter_into_the_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str) -> None:
    """The real worker, on a plan that only waits: what the client said it is reaches the report, marked as said.

    A label that starts with a dash is a label too, not an option of the worker's command line."""
    bench = job_bench(tmp_path, monkeypatch)
    source = JobWorkerSource(bench.config, submitter_of=lambda job_id: label, principal_of=lambda job_id: "alice")
    preparer = JobWorkspacePreparer(bench.config)
    store = JobStore(bench.job_root)
    created = store.create("testconfig.yaml")
    created.plan_path.write_bytes(plan(name="worker run"))
    job = Job(created.job_id, created.directory, created.plan_path, {})
    config, plan_path = preparer.prepare(job)
    # The worker is `python -m agentic_hil.serverjobs`, run from this checkout's sources.
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, (str(REPO / "src"), os.environ.get("PYTHONPATH")))))

    handle = source.new_handle()
    source.start(config, handle, Path(plan_path), wait_s=0)
    source.perform_pending()
    wait_until(lambda: source.is_gone(config, handle), "the worker's end")

    record = source.record(config, handle)
    assert record is not None and record["state"] in {"finished", "stopped"}, record
    report = json.loads(canonical_run_report_path(config, handle).read_text(encoding="utf-8"))
    assert report["job_id"] == created.job_id
    assert report["submitted_by"] == label
    assert report["submitted_by_source"] == "client"
    # The label is what the client said; the principal is who the server verified, here the job's owner (#1060).
    assert report["principal"] == "alice"


def test_each_harmonized_refusal_has_one_name() -> None:
    """One name for the per-submitter limit and one for the runtime cap: the scheduler's (#891)."""
    package_root = REPO / "src" / "agentic_hil"
    module_paths = package_module_paths()
    paths = {package_root / "httpserver.py", package_root / "knowledge.py"}
    paths.update(module_paths[module] for module, _ in catalogue_source_expressions())
    for path in sorted(paths):
        text = path.read_text(encoding="utf-8")
        for old in ("per_user_limit", "job_runtime_exceeded"):
            if old in text:
                raise AssertionError(f"retired refusal name {old} in {path.relative_to(REPO).as_posix()}")
    assert "plan_runtime_exceeded" in httpserver._ENDED_ERRORS
    assert httpserver._ERROR_STATUS["max_queued_jobs_per_user"] == 429
    assert httpserver._ERROR_STATUS["job_not_ended"] == 409
    for name in ("max_queued_jobs_per_user", "plan_runtime_exceeded", "job_not_ended"):
        assert lookup_remedy(name) is not None, name
    assert not {"per_user_limit", "job_runtime_exceeded", "job_store_unavailable"} & set(ERROR_CATALOGUE)


@pytest.mark.parametrize("old", ["per_user_limit", "job_runtime_exceeded"])
@pytest.mark.parametrize(
    ("filename", "prose"),
    [
        pytest.param("_remedies_setup.py", "Picotool could not find an accessible RP-series board", id="_remedies_setup.py"),
        pytest.param("_remedies_operations.py", "A test plan was refused before its first step ran", id="_remedies_operations.py"),
        pytest.param("_remedies_backends.py", "This bench runs `type: stlink`", id="_remedies_backends.py"),
        pytest.param("_remedy_constants.py", "Read `next_step` inside `validation_error` first", id="_remedy_constants.py"),
    ],
)
def test_harmonized_refusal_check_rejects_retired_name_in_relocated_prose(
    monkeypatch: pytest.MonkeyPatch, filename: str, prose: str, old: str
) -> None:
    relative_path = Path("src", "agentic_hil", filename)
    source_path = REPO / relative_path
    original_read_text = Path.read_text
    source = source_path.read_text(encoding="utf-8")
    assert prose in source, relative_path
    mutated_source = source.replace(prose, f"{prose} (`{old}`)", 1)

    def read_text(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == source_path:
            return mutated_source
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    message = f"retired refusal name {old} in {relative_path.as_posix()}"
    with pytest.raises(AssertionError, match=f"^{re.escape(message)}$"):
        test_each_harmonized_refusal_has_one_name()
