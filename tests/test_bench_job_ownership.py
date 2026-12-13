"""Who may read or act on a job, and whose job a verified principal says it is (#1060).

A job belongs to the user whose bearer credential submitted it. That user alone uploads the job's artifacts and
withdraws it. The owner and a user holding the `admin` role read its status, events, report, JUnit, evidence and
logs, and only an admin drains or recovers a device, from any admitted peer. A name the request claims, such as
`From` or a `user` filter, never changes whose job it is, what its quota counts, or who an audit line names.

Each proof runs the real job service behind the real listener over loopback, with FakeWorkerSource as the worker,
so no test reaches hardware. No test passes a timeout of its own: every wait and request bound comes from the
helpers, and those take it from scaled_time_bound (tests/support.py).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from http.server import ThreadingHTTPServer
from typing import Any

import pytest
import yaml
from bench_job_fakes import (
    IMAGE,
    IMAGE_PATH,
    FakeWorkerSource,
    JobBench,
    job_bench,
    open_service,
    plan,
    read_snapshot_text,
    serving,
    stored_jobs,
    wait_for_state,
)
from httpserver_fakes import (
    FixtureUsers,
    Response,
    ScriptedJobService,
    foreign_peer,
    mcp_call,
    mcp_initialize,
    request,
    running_http,
    short_settings,
)

from agentic_hil import serverusers
from agentic_hil.benchview import BenchView, McpBenchView
from agentic_hil.httpapi import JOB_TOKEN_HEADER, Caller
from agentic_hil.types import JsonObject

pytestmark = pytest.mark.usefixtures("no_loopback_name_lookup")

ALICE, BOB, OPS = "alice", "bob", "ops"
# Each user's own credential. The users file keeps only its digest, as `server token add` leaves it (#1058).
TOKENS = {ALICE: "alice-credential-1060", BOB: "bob-credential-1060", OPS: "ops-credential-1060"}
DEVICES = ["dut", "other"]
# Each user's rights as the users file states them, and as the service reads them back (#1059, #1060).
DOCUMENTS: dict[str, dict[str, Any]] = {
    ALICE: {"roles": ["submit"], "devices": DEVICES},
    BOB: {"roles": ["submit"], "devices": DEVICES},
    OPS: {"roles": ["submit", "admin"], "devices": DEVICES},
}
RIGHTS = {
    ALICE: serverusers.UserRights(roles=frozenset({"submit"}), devices=frozenset(DEVICES)),
    BOB: serverusers.UserRights(roles=frozenset({"submit"}), devices=frozenset(DEVICES)),
    OPS: serverusers.UserRights(roles=frozenset({"submit", "admin"}), devices=frozenset(DEVICES)),
}
# The From value a job carried before this change, which the legacy records below keep as their submitter (#1060).
LEGACY_LABEL = "alice-cli"
# What the scheduler writes on a job that waited for its artifacts past max_artifact_wait_s.
ARTIFACTS_EXPIRED = "The artifacts the plan names did not all arrive within max_artifact_wait_s, so the job never entered the queue."
# The summary a pending job without a verified principal gets when the restart expires it (#1115).
PRINCIPAL_UNVERIFIED = (
    "The job had no verified owner: it was queued before this bench recorded who submitted each job, so it "
    "expired before any worker could start it under an assumed identity. Submit it again to run it as your user."
)
RECOVER_BODY = json.dumps({"operator_statement": "The bench operator checked the board.", "accept_config_change": False}).encode("utf-8")


def bearer(user: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKENS[user]}"}


def job_headers(user: str, job: JsonObject) -> dict[str, str]:
    """The headers of a request a user sends about one job: the user's Bearer and the job's own token (#1058)."""
    return {JOB_TOKEN_HEADER: job["job_token"], **bearer(user)}


def write_users(bench: JobBench, documents: Mapping[str, Mapping[str, Any]]) -> None:
    """The bench's users file, each credential as its SHA-256 digest, owner-only, as the bench reads it (#1058, #1059)."""
    users = {
        name: {"token_sha256": hashlib.sha256(TOKENS[name].encode("utf-8")).hexdigest(), **document}
        for name, document in documents.items()
    }
    path = serverusers.users_file_path(bench.config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"users": users}, sort_keys=False), encoding="utf-8")
    path.chmod(0o600)


@contextmanager
def listening(bench: JobBench, workers: FakeWorkerSource) -> Iterator[tuple[Any, ThreadingHTTPServer]]:
    """The real job service of `bench`, its bench view and MCP reads, and the real listener in front of all of them (#1060)."""
    users = serverusers.UsersFile(serverusers.users_file_path(bench.config))
    with open_service(bench, workers) as service, BenchView(bench.config, short_settings(), activity=service.device_activity) as view:
        reads = McpBenchView(view, service)
        with serving(service, users=users, bench=view, bench_reads=reads) as server:
            yield service, server


def submit_as(
    server: ThreadingHTTPServer, user: str, name: str, *, image: bool = False, headers: Mapping[str, str] | None = None,
) -> JsonObject:
    """One plan sent to /v1/jobs as `user`, admitted and answered 202 (#1059)."""
    body = plan(name=name, device="dut", image=IMAGE_PATH if image else None)
    answer = request(
        server, "POST", "/v1/jobs", body=body,
        headers={"Content-Type": "application/yaml", **bearer(user), **(headers or {})},
    )
    assert answer.status == 202, answer.json()
    return answer.json()


def put_artifact(server: ThreadingHTTPServer, user: str, job: JsonObject) -> Response:
    """The artifact upload a job's command makes, as `user` with the job's own token (#1058)."""
    return request(
        server, "PUT", f"/v1/jobs/{job['job_id']}/artifacts/{IMAGE_PATH}", body=IMAGE,
        headers={"Content-Type": "application/octet-stream", **job_headers(user, job)},
    )


def test_another_user_cannot_read_results_or_act_on_a_job_over_rest_and_mcp(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Done-when A (#1060): another user cannot obtain a job's results or perform its owner's actions, over REST or MCP.

    Bob holds alice's job tokens and still gets `job_not_found`, the answer a missing job gets. The admin reads alice's
    results with no token, and the admin's own upload or withdrawal of her job is refused as bob's is."""
    bench = job_bench(tmp_path, monkeypatch)
    write_users(bench, DOCUMENTS)
    with listening(bench, FakeWorkerSource()) as (service, server):
        ended = submit_as(server, ALICE, "alice finished")
        wait_for_state(service, ended["job_id"], {"finished"})
        awaiting = submit_as(server, ALICE, "alice awaiting", image=True)
        wait_for_state(service, awaiting["job_id"], {"awaiting_artifacts"})
        ended_id, awaiting_id = ended["job_id"], awaiting["job_id"]
        before = stored_jobs(bench)[awaiting_id]

        # Bob, with alice's job token: every result and every status read answers job_not_found.
        for suffix in ("", "/events", "/report", "/report?verbose=1", "/junit", "/evidence", "/logs/0"):
            answer = request(server, "GET", f"/v1/jobs/{ended_id}{suffix}", headers=job_headers(BOB, ended))
            assert answer.status == 404 and answer.json()["error_type"] == "job_not_found", (suffix, answer.status, answer.body[:200])

        # Bob's owner actions on alice's awaiting job are refused and change nothing.
        for method, path, body in (
            ("PUT", f"/v1/jobs/{awaiting_id}/artifacts/{IMAGE_PATH}", IMAGE),
            ("DELETE", f"/v1/jobs/{awaiting_id}", None),
        ):
            answer = request(server, method, path, body=body, headers={"Content-Type": "application/octet-stream", **job_headers(BOB, awaiting)})
            assert answer.status == 404 and answer.json()["error_type"] == "job_not_found", (method, answer.status, answer.body[:200])
        after = stored_jobs(bench)[awaiting_id]
        assert (after["state"], after.get("artifacts")) == (before["state"], before.get("artifacts")), (before, after)

        # The job list, scoped by a `user` filter that names alice, lists none of her jobs to bob.
        listed = request(server, "GET", "/v1/jobs?user=alice", headers=bearer(BOB)).json()["jobs"]
        assert {ended_id, awaiting_id}.isdisjoint(job["job_id"] for job in listed), listed
        everyones = request(server, "GET", "/v1/jobs", headers=bearer(BOB)).json()["jobs"]
        assert {ended_id, awaiting_id}.isdisjoint(job["job_id"] for job in everyones), everyones

        # The device's recent jobs give bob alice's job without its verdict.
        device = request(server, "GET", "/v1/devices/dut", headers=bearer(BOB)).json()
        recent = {job["job_id"]: job for job in device["recent_jobs"]}
        assert ended_id in recent, device
        assert "ok" not in recent[ended_id] and "error_type" not in recent[ended_id], recent[ended_id]

        # Over MCP, bob's session answers the same refusals, and its job list names none of alice's jobs.
        session, _ = mcp_initialize(server, headers=bearer(BOB))
        for tool, arguments in (
            ("test_reactor_status", {"run": ended_id}),
            ("test_reactor_report", {"run": ended_id, "job_token": ended["job_token"]}),
            ("test_reactor_withdraw", {"run": awaiting_id, "job_token": awaiting["job_token"]}),
        ):
            result = mcp_call(server, session, tool, arguments, headers=bearer(BOB))
            assert result["structuredContent"]["error_type"] == "job_not_found", (tool, result)
        listed_mcp = mcp_call(server, session, "bench_jobs_list", {"user": ALICE}, headers=bearer(BOB))
        assert {ended_id, awaiting_id}.isdisjoint(job["job_id"] for job in listed_mcp["structuredContent"]["jobs"]), listed_mcp
        unfiltered_mcp = mcp_call(server, session, "bench_jobs_list", {}, headers=bearer(BOB))
        assert {ended_id, awaiting_id}.isdisjoint(job["job_id"] for job in unfiltered_mcp["structuredContent"]["jobs"]), unfiltered_mcp

        # The admin reads alice's results with no job token, over REST and over MCP.
        status = request(server, "GET", f"/v1/jobs/{ended_id}", headers=bearer(OPS))
        assert status.status == 200, status.body[:200]
        report = request(server, "GET", f"/v1/jobs/{ended_id}/report", headers=bearer(OPS))
        assert report.status == 200, report.body[:200]
        admin_session, _ = mcp_initialize(server, headers=bearer(OPS))
        admin_report = mcp_call(server, admin_session, "test_reactor_report", {"run": ended_id}, headers=bearer(OPS))
        assert admin_report["structuredContent"]["ok"] is True, admin_report

        # The admin is no owner: alice's job is not hers to upload to or withdraw for her.
        for method, path, body in (
            ("PUT", f"/v1/jobs/{awaiting_id}/artifacts/{IMAGE_PATH}", IMAGE),
            ("DELETE", f"/v1/jobs/{awaiting_id}", None),
        ):
            answer = request(server, method, path, body=body, headers={"Content-Type": "application/octet-stream", **job_headers(OPS, awaiting)})
            assert answer.status == 404 and answer.json()["error_type"] == "job_not_found", (method, answer.status, answer.body[:200])

        # Alice's own upload to her own job is accepted, which shows the refusals above were about the owner.
        uploaded = put_artifact(server, ALICE, awaiting)
        assert uploaded.status == 201, uploaded.body[:200]

        # Bob replays alice's Idempotency-Key with the same From: his own job, and not alice's token.
        keyed = {"Idempotency-Key": "shared-key-1060", "From": "shared-client-name"}
        first = submit_as(server, ALICE, "alice keyed", headers=keyed)
        second = submit_as(server, BOB, "bob keyed", headers=keyed)
        assert second["job_id"] != first["job_id"], (first, second)
        assert first["job_token"] not in json.dumps(second), second


def test_drain_and_recover_follow_the_admin_role_from_loopback_and_remote_peers() -> None:
    """Done-when B (#1060): drain and recover follow the admin role, from loopback and from a remote admitted peer alike.

    A user without the role is refused `forbidden_device` from both peers, before the service runs and before the
    body is read. An admin is answered from both peers."""
    service = ScriptedJobService()
    users = FixtureUsers({ALICE: TOKENS[ALICE], OPS: TOKENS[OPS]}, rights={ALICE: RIGHTS[ALICE], OPS: RIGHTS[OPS]})
    reply = {"ok": True}
    service.script("drain", {"device": "dut", "drained": True, "running_job": None}, {"device": "dut", "drained": True, "running_job": None})
    service.script("recover", reply, reply)
    with running_http(service, users=users) as server:
        for peer in (nullcontext(), foreign_peer(server)):
            with peer:
                before = len(service.calls)
                drained = request(server, "POST", "/v1/devices/dut/drain", headers=bearer(ALICE))
                assert drained.status == 403 and drained.json()["error_type"] == "forbidden_device", drained.body[:200]
                recovered = request(
                    server, "POST", "/v1/devices/dut/recover", body=RECOVER_BODY, headers=bearer(ALICE), withhold_body=True,
                )
                assert recovered.status == 403 and recovered.json()["error_type"] == "forbidden_device", recovered.body[:200]
                assert service.calls[before:] == [], service.calls[before:]

                admin_drain = request(server, "POST", "/v1/devices/dut/drain", headers=bearer(OPS))
                assert admin_drain.status == 200, admin_drain.body[:200]
                admin_recover = request(server, "POST", "/v1/devices/dut/recover", body=RECOVER_BODY, headers=bearer(OPS))
                assert admin_recover.status == 200, admin_recover.body[:200]
                assert [call.method for call in service.calls[before:]] == ["drain", "recover"], service.calls[before:]


def test_a_caller_supplied_name_cannot_change_who_owns_or_is_charged_for_a_job(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Done-when C, server side (#1060): a From header, a clientInfo name or a user filter cannot change a job's owner or its quota.

    Alice's open jobs are counted under her verified name, so two open jobs fill her quota whatever From she sends,
    and bob is still admitted. The owner, the job list and the queue all name alice."""
    bench = job_bench(tmp_path, monkeypatch, limits={"max_queued_jobs_per_user": 2})
    write_users(bench, DOCUMENTS)
    with listening(bench, FakeWorkerSource()) as (_, server):
        # Alice names bob in From. Bob's read of her job is refused, so the name gives him nothing.
        held = request(
            server, "POST", "/v1/jobs", body=plan(name="held alice", device="dut"),
            headers={"Content-Type": "application/yaml", "From": BOB, **bearer(ALICE)},
        )
        assert held.status == 202, held.body[:200]
        held_job = held.json()
        denied = request(server, "GET", f"/v1/jobs/{held_job['job_id']}", headers=bearer(BOB))
        assert denied.status == 404 and denied.json()["error_type"] == "job_not_found", denied.body[:200]
        status = request(server, "GET", f"/v1/jobs/{held_job['job_id']}", headers=bearer(ALICE)).json()
        assert status["principal"] == ALICE and status["user"] == ALICE, status

        # Her later submissions name mallory, over REST and over MCP, and her quota still counts them under her own name.
        queued = submit_as(server, ALICE, "alice queued", headers={"From": "mallory"})
        refused = request(
            server, "POST", "/v1/jobs", body=plan(name="alice third", device="dut"),
            headers={"Content-Type": "application/yaml", "From": "bob", **bearer(ALICE)},
        )
        assert refused.status == 429 and refused.json()["error_type"] == "max_queued_jobs_per_user", refused.body[:200]

        session, _ = mcp_initialize(server, client_name="mallory", headers=bearer(ALICE))
        result = mcp_call(
            server, session, "test_reactor_run", {"plan": plan(name="alice fourth", device="dut").decode("utf-8")}, headers=bearer(ALICE),
        )
        assert result["isError"] is True and result["structuredContent"]["error_type"] == "max_queued_jobs_per_user", result

        # Bob's own quota is empty, so his job is admitted under the name alice claimed, and waits behind alice's held job.
        bobs = submit_as(server, BOB, "bob queued", headers={"From": ALICE})
        assert bobs["state"] == "queued", bobs

        assert stored_jobs(bench)[held_job["job_id"]]["principal"] == ALICE
        listed = {job["job_id"]: job for job in request(server, "GET", "/v1/jobs", headers=bearer(ALICE)).json()["jobs"]}
        assert listed[held_job["job_id"]]["principal"] == ALICE and listed[queued["job_id"]]["principal"] == ALICE, listed
        assert bobs["job_id"] not in listed, listed
        waiting = request(server, "GET", "/v1/queue", headers=bearer(ALICE)).json()["entries"]
        assert [entry["principal"] for entry in waiting if entry["job_id"] == queued["job_id"]] == [ALICE], waiting


def test_an_admin_reads_a_completed_legacy_result_with_unchanged_bytes(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Done-when D (#1060): an admin reads a result a pre-change server wrote, and its canonical and verbose bytes do not change.

    The records are rewritten the way the old server wrote them: no principal, and the From value as the submitter. The
    finished job's verbose report is the canonical file's own content; the expired job's is its refusal document."""
    bench = job_bench(tmp_path, monkeypatch, limits={"max_artifact_wait_s": 1})
    write_users(bench, DOCUMENTS)
    first_workers = FakeWorkerSource()
    with listening(bench, first_workers) as (service, server):
        finished = submit_as(server, ALICE, "legacy finished", headers={"From": LEGACY_LABEL})
        expired = submit_as(server, ALICE, "legacy awaiting", image=True, headers={"From": LEGACY_LABEL})
        wait_for_state(service, finished["job_id"], {"finished"})
        wait_for_state(service, expired["job_id"], {"expired"})

    snapshot = json.loads(read_snapshot_text(bench))
    for record in snapshot["jobs"].values():
        record.pop("principal", None)
        record.pop("client_label", None)
        record["submitter_label"] = LEGACY_LABEL
    (bench.job_root / "queue.json").write_text(json.dumps(snapshot), encoding="utf-8")

    canonical = first_workers.report_path(finished["job_id"])
    canonical_digest = hashlib.sha256(canonical.read_bytes()).hexdigest()
    with listening(bench, FakeWorkerSource()) as (_, server):
        # Alice reads first: a record with no verified principal has no owner, so she is refused both jobs.
        for job in (finished, expired):
            denied = request(server, "GET", f"/v1/jobs/{job['job_id']}/report?verbose=1", headers=job_headers(ALICE, job))
            assert denied.status == 404 and denied.json()["error_type"] == "job_not_found", denied.body[:200]
        report = request(server, "GET", f"/v1/jobs/{finished['job_id']}/report?verbose=1", headers=bearer(OPS))
        assert report.status == 200, report.body[:200]
        assert report.body == json.dumps(json.loads(canonical.read_text(encoding="utf-8")), ensure_ascii=True).encode("utf-8")
        assert hashlib.sha256(canonical.read_bytes()).hexdigest() == canonical_digest

        refusal = request(server, "GET", f"/v1/jobs/{expired['job_id']}/report?verbose=1", headers=bearer(OPS))
        assert refusal.status == 200, refusal.body[:200]
        assert refusal.json() == {
            "ok": False,
            "tool": "test_reactor_run",
            "job_id": expired["job_id"],
            "state": "expired",
            "summary": ARTIFACTS_EXPIRED,
            "submitted_by": LEGACY_LABEL,
            "submitted_by_source": "client",
            "error_type": "artifact_missing",
        }, refusal.json()


def test_a_pending_job_without_a_verified_principal_never_dispatches(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Done-when E (#1060): a pending job that carries no verified principal is expired at start and never dispatched.

    The two legacy records are a queued job and a job awaiting its artifacts. After the restart the drain is gone, so a
    fresh job from alice does dispatch: the only start the worker sees is that job's."""
    bench = job_bench(tmp_path, monkeypatch)
    write_users(bench, DOCUMENTS)
    alice = Caller(ALICE, RIGHTS[ALICE])
    with open_service(bench, FakeWorkerSource()) as service:
        service.drain("dut")
        queued = service.submit(plan(name="legacy queued", device="dut"), {}, idempotency_key=None, submitted_by=ALICE, caller=alice)
        awaiting = service.submit(
            plan(name="legacy awaiting", device="dut", image=IMAGE_PATH), {}, idempotency_key=None, submitted_by=ALICE, caller=alice,
        )
        states = {job_id: record["state"] for job_id, record in stored_jobs(bench).items()}
        assert states == {queued["job_id"]: "queued", awaiting["job_id"]: "awaiting_artifacts"}, states

    snapshot = json.loads(read_snapshot_text(bench))
    for record in snapshot["jobs"].values():
        record.pop("principal", None)
        record.pop("client_label", None)
    (bench.job_root / "queue.json").write_text(json.dumps(snapshot), encoding="utf-8")

    restarted = FakeWorkerSource()
    with open_service(bench, restarted) as service:
        records = stored_jobs(bench)
        for job_id in (queued["job_id"], awaiting["job_id"]):
            assert records[job_id]["state"] == "expired", records[job_id]
            assert records[job_id]["error_type"] == "principal_unverified", records[job_id]
            assert records[job_id]["finished_at"] is not None, records[job_id]
        assert restarted.starts == [], restarted.starts

        # Status and report name the missing verified owner, not the generic queue-deadline expiry (#1115).
        ops = Caller(OPS, RIGHTS[OPS])
        for job_id in (queued["job_id"], awaiting["job_id"]):
            status = service.status(job_id, caller=ops).status
            assert status["state"] == "expired" and status["summary"] == PRINCIPAL_UNVERIFIED, status
            report = service.report(job_id, job_token=None, caller=ops)
            assert report["error_type"] == "principal_unverified" and report["summary"] == PRINCIPAL_UNVERIFIED, report

        fresh = service.submit(plan(name="alice fresh", device="dut"), {}, idempotency_key=None, submitted_by=ALICE, caller=alice)
        wait_for_state(service, fresh["job_id"], {"finished"})
        assert restarted.starts == [restarted.handle_of(fresh["job_id"])], restarted.starts
