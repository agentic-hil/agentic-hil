"""A bench user's rights decide a plan's admission before anything is queued (#1059).

One policy runs on every admission path: the plan check and the submission, over HTTP and over
MCP, and the recheck when an artifact arrives after an upload. A device the user may not use
gets the same refusal as a device the bench does not have, so a refusal never says whether a
device exists. A user whose `deny` lists flash is refused flash and debug-load steps, while
reset and read still pass on an assigned device. The users file holds each user's `roles`,
`devices` and `deny`, and the bench reads it on every request.

Every test runs the real job service behind the real listener over loopback, on the version 4
bench of tests/bench_job_fakes.py. No test reaches hardware, and no test waits on a timeout of
its own: the requests and the listener already take theirs through scaled_time_bound.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from http.server import ThreadingHTTPServer
from pathlib import Path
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
)
from httpserver_fakes import Response, mcp_call, mcp_initialize, request

from agentic_hil import serverusers
from agentic_hil.httpapi import JOB_TOKEN_HEADER
from agentic_hil.types import JsonObject

pytestmark = pytest.mark.usefixtures("no_loopback_name_lookup")

ALICE, BOB, CAROL = "alice", "bob", "carol"
# Each user's own credential. The users file keeps only its digest, as `server token add` leaves it (#1058).
TOKENS = {ALICE: "alice-credential-1059", BOB: "bob-credential-1059", CAROL: "carol-credential-1059"}
FORBIDDEN = "forbidden_device"
# The configured COM port `console`, which a plan reads over UART (#1059).
CONSOLE_PORT = "com_ports:\n  console:\n    device: COM248\n    serial_number: JOB-HOLD-CONSOLE\n"
# The forms a plan can reach a device by, each resolved before any device error can escape (#1059).
ROUTES = ("device", "debugger-alias", "nested-in-repeat", "unnamed-probe")


def bearer(user: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKENS[user]}"}


def users_path(bench: JobBench) -> Path:
    return serverusers.users_file_path(bench.config)


def write_users(bench: JobBench, rights: Mapping[str, Mapping[str, Any]]) -> None:
    """Write the bench's users file with each named user's rights, owner-only, as the bench reads it (#1058, #1059)."""
    users = {
        name: {"token_sha256": hashlib.sha256(TOKENS[name].encode("utf-8")).hexdigest(), **document}
        for name, document in rights.items()
    }
    path = users_path(bench)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"users": users}, sort_keys=False), encoding="utf-8")
    path.chmod(0o600)


def users_of(bench: JobBench) -> serverusers.UsersFile:
    """The users file the listener reads through on every request (#1058)."""
    return serverusers.UsersFile(users_path(bench))


def steps_plan(steps: list[JsonObject], *, name: str) -> bytes:
    return yaml.safe_dump({"version": 4, "name": name, "steps": steps}, sort_keys=False).encode("utf-8")


def route_steps(route: str, device: str) -> list[JsonObject]:
    """The steps of one route form that reach `device`. The unnamed form names no probe at all."""
    if route == "device":
        return [{"action": "flash", "device": device, "image_path": IMAGE_PATH}]
    if route == "debugger-alias":
        return [{"action": "flash", "debugger": device, "image_path": IMAGE_PATH}]
    if route == "nested-in-repeat":
        return [
            {"action": "delay", "device": "dut", "duration_ms": 1},
            {"action": "repeat", "count": 1, "steps": [{"action": "flash", "device": device, "image_path": IMAGE_PATH}]},
        ]
    return [{"action": "flash", "image_path": IMAGE_PATH}]


def post_plan(server: ThreadingHTTPServer, path: str, user: str, body: bytes) -> Response:
    """One plan sent to `/v1/plans/check` or `/v1/jobs` as `user`."""
    return request(server, "POST", path, body=body, headers={"Content-Type": "application/yaml", **bearer(user)})


def put_artifact(server: ThreadingHTTPServer, user: str, job: JsonObject, body: bytes = IMAGE) -> Response:
    """The artifact upload a job's command makes: the user's Bearer and the job's own token (#1058)."""
    return request(
        server, "PUT", f"/v1/jobs/{job['job_id']}/artifacts/{IMAGE_PATH}", body=body,
        headers={JOB_TOKEN_HEADER: job["job_token"], "Content-Type": "application/octet-stream", **bearer(user)},
    )


def mcp_answer(server: ThreadingHTTPServer, user: str, tool: str, body: bytes) -> JsonObject:
    """The tool result /mcp answers one plan with, in a session the user opened (#1058)."""
    session, _ = mcp_initialize(server, headers=bearer(user))
    return mcp_call(server, session, tool, {"plan": body.decode("utf-8")}, headers=bearer(user))


def next_sequence(bench: JobBench) -> int:
    """The sequence the store gives the next admitted job. A store that has written no snapshot starts at 1 (#1059)."""
    try:
        document = json.loads(read_snapshot_text(bench))
    except FileNotFoundError:
        return 1
    value = document["next_sequence"]
    assert isinstance(value, int), document
    return value


def assert_one_refusal(body: JsonObject) -> None:
    """A refusal that names no inventory: no validation marker, no configured list, and no device name (#1059)."""
    text = json.dumps(body, sort_keys=True)
    assert body["error_type"] == FORBIDDEN, body
    assert "validation_error" not in body, body
    assert not any(key.startswith("configured_") for key in body), body
    assert re.search(r"\bdut\b", text) is None, text
    assert "JOBBENCH-" not in text, text


@pytest.mark.parametrize("route", ROUTES)
def test_an_unassigned_and_an_unknown_device_get_one_refusal_before_queueing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    """#1059 acceptance 1: a device outside the user's `devices` and a device the bench lacks get one refusal, and queue nothing."""
    bench = job_bench(tmp_path, monkeypatch)
    write_users(bench, {ALICE: {"roles": ["submit"], "devices": ["dut"]}})
    with open_service(bench, FakeWorkerSource()) as service, serving(service, users=users_of(bench)) as server:
        queued_before = next_sequence(bench)
        # The device the bench does not have is the reference every other form has to match.
        reference = post_plan(server, "/v1/jobs", ALICE, steps_plan(route_steps("device", "ghost"), name="ghost"))
        assert reference.status == 403, reference.json()
        assert_one_refusal(reference.json())
        # The unnamed form has no device to vary, so it is judged against the reference alone.
        names = ("ghost",) if route == "unnamed-probe" else ("other", "ghost")
        for name in names:
            answer = post_plan(server, "/v1/jobs", ALICE, steps_plan(route_steps(route, name), name=f"{route} {name}"))
            assert answer.status == 403, answer.json()
            assert answer.json() == reference.json()
            assert "location" not in answer.headers
        assert stored_jobs(bench) == {}
        assert next_sequence(bench) == queued_before


@pytest.mark.parametrize("route", ["http-check", "mcp-check", "mcp-run", "artifact-upload"])
def test_every_admission_path_gives_the_submissions_device_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    """#1059 acceptance 4: the plan check, MCP check and run, and the recheck after an upload all give the submission's refusal."""
    bench = job_bench(tmp_path, monkeypatch)
    write_users(bench, {ALICE: {"roles": ["submit"], "devices": ["dut"]}})
    ghost = plan(name="ghost plan", device="ghost", image=IMAGE_PATH)
    with open_service(bench, FakeWorkerSource()) as service, serving(service, users=users_of(bench)) as server:
        reference = post_plan(server, "/v1/jobs", ALICE, ghost)
        assert reference.status == 403, reference.json()
        expected = reference.json()
        assert_one_refusal(expected)
        if route == "http-check":
            answer = post_plan(server, "/v1/plans/check", ALICE, ghost)
            assert answer.status == 403 and answer.json() == expected, answer.json()
            assert "location" not in answer.headers
            assert stored_jobs(bench) == {}
        elif route in ("mcp-check", "mcp-run"):
            tool = "test_reactor_check" if route == "mcp-check" else "test_reactor_run"
            result = mcp_answer(server, ALICE, tool, ghost)
            assert result["isError"] is True, result
            assert result["structuredContent"] == expected, result
            assert stored_jobs(bench) == {}
        else:
            awaiting = post_plan(server, "/v1/jobs", ALICE, plan(name="awaiting upload", device="dut", image=IMAGE_PATH))
            assert awaiting.status == 202, awaiting.json()
            job = awaiting.json()
            admitted = next_sequence(bench)
            # The user keeps the submit role but loses the device before the artifact arrives.
            write_users(bench, {ALICE: {"roles": ["submit"], "devices": []}})
            upload = put_artifact(server, ALICE, job)
            assert upload.status == 403 and upload.json() == expected, upload.json()
            record = stored_jobs(bench).get(job["job_id"])
            assert record is None or record["sequence"] is None, record
            assert next_sequence(bench) == admitted


def test_a_user_denied_flash_resets_and_reads_but_cannot_flash_or_debug_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1059 acceptance 2 and 3: with `deny: [flash]`, reset and read pass on an assigned device, and flash and debug-load are refused."""
    bench = job_bench(tmp_path, monkeypatch, com_ports_yaml=CONSOLE_PORT)
    write_users(bench, {BOB: {"roles": ["submit"], "devices": ["dut", "console"], "deny": ["flash"]}})
    reset_and_read = steps_plan(
        [
            {"action": "reset", "device": "dut"},
            {"action": "uart_open", "device": "console"},
            {"action": "uart_read", "device": "console"},
        ],
        name="reset and read",
    )
    flash = steps_plan([{"action": "flash", "device": "dut", "image_path": IMAGE_PATH}], name="flash")
    debug_load = steps_plan(
        [{"action": "debug_start", "device": "dut", "image_path": IMAGE_PATH, "mode": "load"}], name="debug load",
    )
    with open_service(bench, FakeWorkerSource()) as service, serving(service, users=users_of(bench)) as server:
        allowed = post_plan(server, "/v1/plans/check", BOB, reset_and_read)
        assert allowed.status == 200, allowed.json()
        assert allowed.json()["ok"] is True, allowed.json()
        for refused in (flash, debug_load):
            answer = post_plan(server, "/v1/plans/check", BOB, refused)
            assert answer.status == 403, answer.json()
            assert answer.json()["error_type"] == FORBIDDEN, answer.json()
        assert stored_jobs(bench) == {}


@pytest.mark.parametrize("route", ["http-check", "http-submit", "mcp-check", "mcp-run", "artifact-upload"])
def test_a_user_without_the_submit_role_is_refused_on_every_admission_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    """#1059 acceptance 5: a user without the submit role is refused on every admission path, and queues nothing."""
    bench = job_bench(tmp_path, monkeypatch)
    write_users(bench, {CAROL: {"roles": ["viewer"], "devices": ["dut"]}})
    with open_service(bench, FakeWorkerSource()) as service, serving(service, users=users_of(bench)) as server:
        if route == "artifact-upload":
            # Carol may submit while she holds the role; the role goes before the artifact arrives.
            write_users(bench, {CAROL: {"roles": ["submit"], "devices": ["dut"]}})
            awaiting = post_plan(server, "/v1/jobs", CAROL, plan(name="carol awaiting upload", device="dut", image=IMAGE_PATH))
            assert awaiting.status == 202, awaiting.json()
            job = awaiting.json()
            admitted = next_sequence(bench)
            write_users(bench, {CAROL: {"roles": ["viewer"], "devices": ["dut"]}})
            upload = put_artifact(server, CAROL, job)
            assert upload.status == 403 and upload.json()["error_type"] == FORBIDDEN, upload.json()
            record = stored_jobs(bench).get(job["job_id"])
            assert record is None or record["sequence"] is None, record
            assert next_sequence(bench) == admitted
        elif route in ("http-check", "http-submit"):
            path = "/v1/plans/check" if route == "http-check" else "/v1/jobs"
            answer = post_plan(server, path, CAROL, plan(name="carol plan", device="dut"))
            assert answer.status == 403 and answer.json()["error_type"] == FORBIDDEN, answer.json()
            assert "location" not in answer.headers
            assert stored_jobs(bench) == {}
        else:
            tool = "test_reactor_check" if route == "mcp-check" else "test_reactor_run"
            result = mcp_answer(server, CAROL, tool, plan(name="carol plan", device="dut"))
            assert result["isError"] is True, result
            assert result["structuredContent"]["error_type"] == FORBIDDEN, result
            assert stored_jobs(bench) == {}


@pytest.mark.parametrize(
    "case", ["second-key-unassigned", "second-key-unknown", "granted-unconfigured-flash", "granted-unconfigured-delay"],
)
def test_a_second_route_key_and_a_granted_name_the_bench_lacks_get_the_same_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """Review findings on #1059: every route key a step sets is judged, and a granted name the bench does not configure is refused as a ghost device is."""
    bench = job_bench(tmp_path, monkeypatch)
    write_users(bench, {ALICE: {"roles": ["submit"], "devices": ["dut", "board2"]}})
    steps_by_case = {
        # The second key names `other`, a probe the bench has and Alice is not granted.
        "second-key-unassigned": [{"action": "flash", "debugger": "dut", "device": "other", "image_path": IMAGE_PATH}],
        # The second key names a device the bench does not have.
        "second-key-unknown": [{"action": "flash", "debugger": "dut", "device": "ghost", "image_path": IMAGE_PATH}],
        # Alice is granted `board2`, which the bench does not configure.
        "granted-unconfigured-flash": route_steps("device", "board2"),
        "granted-unconfigured-delay": [{"action": "delay", "device": "board2", "duration_ms": 1}],
    }
    with open_service(bench, FakeWorkerSource()) as service, serving(service, users=users_of(bench)) as server:
        queued_before = next_sequence(bench)
        reference = post_plan(server, "/v1/jobs", ALICE, steps_plan(route_steps("device", "ghost"), name="ghost"))
        assert reference.status == 403, reference.json()
        assert_one_refusal(reference.json())
        answer = post_plan(server, "/v1/jobs", ALICE, steps_plan(steps_by_case[case], name=case))
        assert answer.status == 403, answer.json()
        assert answer.json() == reference.json()
        assert "location" not in answer.headers
        assert stored_jobs(bench) == {}
        assert next_sequence(bench) == queued_before
