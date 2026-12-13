"""Scripted JobService replies and real-socket helpers, without a scheduler."""

from __future__ import annotations

import hashlib
import json
import shutil
import ssl
import subprocess
import sys
from collections import defaultdict, deque
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any

import pytest
import yaml
from support import scaled_time_bound

from agentic_hil import httpserver, serverusers
from agentic_hil.httpapi import (
    ByteRange,
    Caller,
    DeviceActivity,
    JobContent,
    JobEvents,
    JobServiceError,
    JobStatus,
    LogRead,
    QueueSnapshot,
    ServerSettings,
    UserCredentials,
)
from agentic_hil.types import JsonObject

PLAN = b"version: 1\nsteps:\n  - action: flash\n    image_path: build/app.elf\n"
IMAGE = b"\x7fELF\x00fixture firmware\xff\r\n"
TOKEN = "test-job-token"
JOB_ID = "job-example"
JOB_PATH = f"/v1/jobs/{JOB_ID}"
ARTIFACT_PATH = f"{JOB_PATH}/artifacts/build/app.elf"
MCP_PATH = "/mcp"
MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_CLIENT_NAME = "fixture-mcp-host"
MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
# The bench user every fixture request is sent as, and that user's token (#1058). Tests that
# need a different credential name it in their own headers.
USER = "fixture-user"
USER_TOKEN = "fixture-user-token"
UNKNOWN_CREDENTIAL = "fixture-unknown-credential"
# Every device name the bench tests route a plan to (#1059), and the rights a fixture user holds: the submit role on all of them.
GRANTED_DEVICES = ("dut", "other", "console", "shared", "feedback", "dut_can")
GRANTED_RIGHTS = serverusers.UserRights(roles=frozenset({"submit"}), devices=frozenset(GRANTED_DEVICES))
# The same devices with the admin role as well: drain and recover need it, from any admitted peer (#1060).
ADMIN_RIGHTS = serverusers.UserRights(roles=frozenset({"submit", "admin"}), devices=frozenset(GRANTED_DEVICES))
_GRANT_DOCUMENT = {"roles": ["submit"], "devices": list(GRANTED_DEVICES)}


@dataclass(frozen=True)
class Call:
    method: str
    args: tuple[Any, ...]
    kwargs: dict[str, Any]


class ScriptedJobService:
    """Return only planted replies, recording the exact Protocol calls."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.published: list[str] = []
        self.scripts: dict[str, deque[Any]] = defaultdict(deque)
        self.waiters: list[WaitReply] = []
        self.lock = Lock()

    def script(self, method: str, *replies: Any) -> None:
        with self.lock:
            self.scripts[method].extend(replies)
            self.waiters.extend(reply for reply in replies if isinstance(reply, WaitReply))

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        call = Call(method, args, kwargs)
        with self.lock:
            self.calls.append(call)
            assert self.scripts[method], f"Unexpected JobService call: {call}"
            reply = self.scripts[method].popleft()
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            reply = reply(call)
        if method == "submit":
            self.published.append(reply["job_id"])
        return reply

    def release_waiters(self) -> None:
        for waiter in self.waiters:
            if waiter.entered.is_set():
                waiter.release.set()

    def submit(
        self, plan: bytes, artifacts: Mapping[str, bytes], *,
        idempotency_key: str | None, submitted_by: str | None, caller: Caller,
    ) -> JsonObject:
        return self._call(
            "submit", plan, dict(artifacts), idempotency_key=idempotency_key, submitted_by=submitted_by, caller=caller,
        )

    def check_plan(
        self, plan: bytes, artifacts: Mapping[str, bytes], *, submitted_by: str | None, caller: Caller,
    ) -> JsonObject:
        return self._call("check_plan", plan, dict(artifacts), submitted_by=submitted_by, caller=caller)

    def upload_artifact(
        self, job_id: str, path: str, body: bytes, *, job_token: str, caller: Caller,
    ) -> JsonObject:
        return self._call("upload_artifact", job_id, path, body, job_token=job_token, caller=caller)

    def status(self, job_id: str, *, caller: Caller) -> JobStatus:
        return self._call("status", job_id, caller=caller)

    def wait_for_revision(self, job_id: str, *, after_revision: int, timeout_s: float, caller: Caller) -> JobStatus | None:
        return self._call("wait_for_revision", job_id, after_revision=after_revision, timeout_s=timeout_s, caller=caller)

    def events_after(self, job_id: str, *, last_event_id: str | None, timeout_s: float, caller: Caller) -> JobEvents:
        return self._call("events_after", job_id, last_event_id=last_event_id, timeout_s=timeout_s, caller=caller)

    def withdraw(self, job_id: str, *, job_token: str, caller: Caller) -> JsonObject:
        return self._call("withdraw", job_id, job_token=job_token, caller=caller)

    def report(self, job_id: str, *, job_token: str | None, caller: Caller, verbose: bool = False) -> JsonObject:
        if verbose:
            return self._call("report", job_id, job_token=job_token, verbose=True, caller=caller)
        return self._call("report", job_id, job_token=job_token, caller=caller)

    def junit(self, job_id: str, *, job_token: str | None, caller: Caller) -> bytes:
        return self._call("junit", job_id, job_token=job_token, caller=caller)

    def evidence(self, job_id: str, *, job_token: str | None, caller: Caller) -> JobContent:
        return self._call("evidence", job_id, job_token=job_token, caller=caller)

    def log(
        self, job_id: str, n: int, *, job_token: str | None,
        byte_range: ByteRange | None, follow: bool, timeout_s: float, caller: Caller,
    ) -> LogRead:
        return self._call(
            "log", job_id, n, job_token=job_token, byte_range=byte_range, follow=follow, timeout_s=timeout_s, caller=caller,
        )

    def jobs(
        self, *, state: str | None, device: str | None, user: str | None, since: str | None, caller: Caller,
    ) -> tuple[JsonObject, ...]:
        return self._call("jobs", state=state, device=device, user=user, since=since, caller=caller)

    def queue(self) -> QueueSnapshot:
        return self._call("queue")

    def device_activity(self) -> Mapping[str, DeviceActivity]:
        return self._call("device_activity")

    def metrics(self) -> str:
        return self._call("metrics")

    def drain(self, device: str) -> JsonObject:
        return self._call("drain", device)

    def recover(self, device: str, *, operator_statement: str, accept_config_change: bool) -> JsonObject:
        return self._call("recover", device, operator_statement=operator_statement, accept_config_change=accept_config_change)


class ScriptedBenchReads:
    """The inventory seam's double: planted replies only, every call recorded."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.scripts: dict[str, deque[Any]] = defaultdict(deque)
        self.lock = Lock()

    def script(self, method: str, *replies: Any) -> None:
        with self.lock:
            self.scripts[method].extend(replies)

    def _call(self, method: str, *args: Any) -> Any:
        call = Call(method, args, {})
        with self.lock:
            self.calls.append(call)
            assert self.scripts[method], f"Unexpected BenchReads call: {call}"
            reply = self.scripts[method].popleft()
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def server_info(self) -> JsonObject:
        return self._call("server_info")

    def devices(self) -> JsonObject:
        return self._call("devices")

    def device(self, name: str) -> JsonObject:
        return self._call("device", name)

    def probes(self) -> JsonObject:
        return self._call("probes")

    def ports(self) -> JsonObject:
        return self._call("ports")

    def backends(self) -> JsonObject:
        return self._call("backends")

    def leases(self) -> JsonObject:
        return self._call("leases")

    def ledger(self) -> JsonObject:
        return self._call("ledger")

    def doctor(self) -> JsonObject:
        return self._call("doctor")


class ScriptedMcpBenchReads:
    """A fake of httpapi.McpBenchReads: planted replies only, recording each call."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.scripts: dict[str, deque[Any]] = defaultdict(deque)
        self.lock = Lock()

    def script(self, method: str, *replies: Any) -> None:
        with self.lock:
            self.scripts[method].extend(replies)

    def _call(self, method: str, **kwargs: Any) -> JsonObject:
        call = Call(method, (), kwargs)
        with self.lock:
            self.calls.append(call)
            assert self.scripts[method], f"Unexpected McpBenchReads call: {call}"
            reply = self.scripts[method].popleft()
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def bench_describe(self) -> JsonObject:
        return self._call("bench_describe")

    def bench_queue_status(self) -> JsonObject:
        return self._call("bench_queue_status")

    def bench_jobs_list(
        self, *, state: str | None, device: str | None, user: str | None, since: str | None, caller: Caller,
    ) -> JsonObject:
        return self._call("bench_jobs_list", state=state, device=device, user=user, since=since, caller=caller)

    def debugger_probes_list(self) -> JsonObject:
        return self._call("debugger_probes_list")

    def debugger_info(self) -> JsonObject:
        return self._call("debugger_info")

    def com_ports_list(self) -> JsonObject:
        return self._call("com_ports_list")

    def can_buses_list(self) -> JsonObject:
        return self._call("can_buses_list")

    def hardware_lease_status(self) -> JsonObject:
        return self._call("hardware_lease_status")


class WaitReply:
    """A test publishes a reply only after the request is inside its wait."""

    def __init__(self) -> None:
        self.entered = Event()
        self.release = Event()
        self.reply: Any = None

    def __call__(self, call: Call) -> Any:
        self.entered.set()
        assert self.release.wait(scaled_time_bound(1)), "Test did not publish the scripted change before the wait bound"
        return self.reply

    def publish(self, reply: Any) -> None:
        assert self.entered.wait(scaled_time_bound(10)), "Request never entered the service wait"
        self.reply = reply
        self.release.set()


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> JsonObject:
        value = json.loads(self.body)
        assert isinstance(value, dict)
        return value


class FixtureUsers:
    """The users a test names, in memory: the Bearer of USER_TOKEN is USER, and no other credential is anyone."""

    def __init__(
        self, tokens: Mapping[str, str] | None = None, *, rights: Mapping[str, serverusers.UserRights] | None = None,
    ) -> None:
        self.tokens = dict(tokens or {USER: USER_TOKEN})
        # A user named here holds exactly these rights; any other named user holds the fixture grant (#1060).
        self.granted = dict(rights or {})

    def authenticate(self, authorization_values: list[str]) -> str | None:
        if len(authorization_values) != 1:
            return None
        for name, token in self.tokens.items():
            if authorization_values[0] == f"Bearer {token}":
                return name
        return None

    def rights(self, user: str) -> serverusers.UserRights:
        """The fixture grant for each user the fixture names, and nothing for anyone else (#1059)."""
        if user not in self.tokens:
            return serverusers.UserRights()
        return self.granted.get(user, GRANTED_RIGHTS)


def write_users_file(path: Path, tokens: Mapping[str, str], *, grants: Mapping[str, Mapping[str, Any]] | None = None, **extra: Any) -> Path:
    """Write a users file the way `agentic-hil server token add` leaves it: each token only as its SHA-256 digest (#1058).

    Each user holds the fixture grant (#1059) unless `grants` gives that user its own roles, devices and deny. Keys
    beside `users` are kept as given. The file is owner-only, as the bench writes it."""
    users = {
        name: {"token_sha256": hashlib.sha256(token.encode("utf-8")).hexdigest(), **(grants or {}).get(name, _GRANT_DOCUMENT)}
        for name, token in tokens.items()
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"users": users, **extra}), encoding="utf-8")
    path.chmod(0o600)
    return path


def fixture_users(path: Path) -> serverusers.UsersFile:
    """The users file at `path`, holding USER and its USER_TOKEN, and the object the bench reads it through."""
    write_users_file(path, {USER: USER_TOKEN})
    return serverusers.UsersFile(path)


def _with_credential(headers: Mapping[str, str | None] | None) -> dict[str, str]:
    """The headers to send: the fixture user's Bearer unless the test names another Authorization.

    A header given as None is left out, so a test can send a request with no credential at all."""
    combined: dict[str, str] = {"Authorization": f"Bearer {USER_TOKEN}"}
    for name, value in (headers or {}).items():
        for existing in [key for key in combined if key.lower() == name.lower()]:
            del combined[existing]
        if value is not None:
            combined[name] = value
    return combined


def request(
    server: ThreadingHTTPServer, method: str, path: str, *,
    body: bytes | None = None, headers: Mapping[str, str | None] | None = None,
    withhold_body: bool = False, context: ssl.SSLContext | None = None,
) -> Response:
    """One request on loopback: plain HTTP, or HTTPS verified by `context` when one is given.

    The fixture user's Bearer is sent unless `headers` names another Authorization, or names None for it.
    A handler thread's exception is raised here, in the test, rather than the closed connection it leaves."""
    combined = _with_credential(headers)
    connection: HTTPConnection
    if context is None:
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=scaled_time_bound(10))
    else:
        connection = HTTPSConnection("127.0.0.1", server.server_port, timeout=scaled_time_bound(10), context=context)
    result: Response | None = None
    failure: BaseException | None = None
    try:
        if withhold_body:
            connection.putrequest(method, path, skip_host=True)
            framed = {"Host": f"127.0.0.1:{server.server_port}", **combined}
            framed["Content-Length"] = str(len(body or b""))
            for name, value in framed.items():
                connection.putheader(name, value)
            connection.endheaders()
        else:
            connection.request(method, path, body=body, headers=combined)
        response = connection.getresponse()
        result = Response(response.status, {key.lower(): value for key, value in response.getheaders()}, response.read())
    except (OSError, HTTPException) as error:
        failure = error
    finally:
        connection.close()
    raise_handler_error(server)
    if failure is not None:
        raise failure
    assert result is not None
    return result


@contextmanager
def background_request(
    server: ThreadingHTTPServer, service: ScriptedJobService, method: str, path: str, **kwargs: Any,
) -> Iterator[Future[Response]]:
    future: Future[Response] = Future()

    def work() -> None:
        try:
            future.set_result(request(server, method, path, **kwargs))
        except BaseException as error:
            future.set_exception(error)

    worker = Thread(target=work, daemon=True)
    worker.start()
    try:
        yield future
    finally:
        service.release_waiters()
        worker.join(scaled_time_bound(15))
        assert not worker.is_alive(), "HTTP client thread did not finish"


def short_settings(**overrides: Any) -> ServerSettings:
    return ServerSettings(**{
        "port": 0,
        "prefer_wait_cap_s": scaled_time_bound(1),
        "sse_keepalive_s": scaled_time_bound(1),
        **overrides,
    })


def record_handler_errors(server: ThreadingHTTPServer) -> None:
    """Keep what a handler thread raised, so a request helper raises it in the test.

    The server still reports it the way it did; to the client such an exception
    is only a closed connection, which names nothing."""
    errors: list[BaseException] = []
    report = server.handle_error

    def handle_error(request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        if error is not None:
            errors.append(error)
        report(request, client_address)

    server.handle_error = handle_error
    server.handler_errors = errors


def raise_handler_error(server: ThreadingHTTPServer) -> None:
    """Raise the first exception a handler thread of `server` let out, if any."""
    errors = getattr(server, "handler_errors", [])
    if errors:
        raise errors[0]


@contextmanager
def running_http(
    service: ScriptedJobService, settings: ServerSettings | None = None, *,
    bench_reads: ScriptedMcpBenchReads | None = None, bench: Any = None, tls: ssl.SSLContext | None = None,
    users: UserCredentials | None = None,
) -> Iterator[ThreadingHTTPServer]:
    # Deliberately called here, when a test enters the context, never in setup.
    extra: dict[str, Any] = {} if bench_reads is None else {"bench_reads": bench_reads}
    credentials = FixtureUsers() if users is None else users
    server = httpserver.create_http_server(settings or short_settings(), service, bench=bench, tls=tls, users=credentials, **extra)
    record_handler_errors(server)
    worker = Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    worker.start()
    try:
        yield server
    finally:
        service.release_waiters()
        stopper = Thread(target=server.shutdown, daemon=True)
        stopper.start()
        stopper.join(scaled_time_bound(15))
        server.server_close()
        worker.join(scaled_time_bound(15))
        assert not stopper.is_alive(), "HTTP shutdown did not finish"
        assert not worker.is_alive(), "HTTP server thread did not finish"


# A peer outside loopback: what a request from another machine on the LAN looks
# like once the listener reports its address. It sits in an RFC 1918 range the
# listener admits by default (#891), so it is answered and refused only where an
# endpoint answers loopback alone.
FOREIGN_PEER = "192.168.0.10"


@contextmanager
def running_reads(
    service: ScriptedJobService, bench: Any = None, settings: ServerSettings | None = None, *,
    users: UserCredentials | None = None,
) -> Iterator[ThreadingHTTPServer]:
    """`running_http` whose handler failures reach the test that sent the request.

    socketserver reports an exception escaping a handler on stderr and closes
    the connection, so the client sees only a dropped connection. Recorded here
    and raised again by `answer`, the failure is the test's own, with the frames
    of the server thread that raised it."""
    with running_http(service, settings, bench=bench, users=users) as server:
        failures: list[BaseException] = []

        def record(request: object, client_address: object) -> None:
            failure = sys.exc_info()[1]
            if failure is not None:
                failures.append(failure)

        server.handle_error = record  # type: ignore[method-assign]
        server.handler_failures = failures  # type: ignore[attr-defined]
        yield server


def answer(server: ThreadingHTTPServer, method: str, path: str, **kwargs: Any) -> Response:
    """`request` against a `running_reads` server, raising what its handler raised."""
    failures: list[BaseException] = server.handler_failures  # type: ignore[attr-defined]
    try:
        response = request(server, method, path, **kwargs)
    except (HTTPException, OSError):
        if failures:
            raise failures[0] from None
        raise
    if failures:
        raise failures[0] from None
    return response


@contextmanager
def foreign_peer(server: ThreadingHTTPServer, host: str = FOREIGN_PEER) -> Iterator[None]:
    """Have the listener report every connection it accepts as coming from `host`.

    The socket stays on loopback; only the address the handler is told changes,
    which is the address any admin check can see."""
    accepted = server.get_request

    def rewritten() -> tuple[Any, Any]:
        connection, address = accepted()
        return connection, (host, address[1])

    server.get_request = rewritten  # type: ignore[method-assign]
    try:
        yield
    finally:
        server.get_request = accepted  # type: ignore[method-assign]


def multipart() -> tuple[bytes, str]:
    boundary = "fixture-submission-boundary"
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="plan"; filename="testconfig.yaml"\r\n'
        "Content-Type: application/yaml\r\n\r\n"
    ).encode() + PLAN + (
        f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="build/app.elf"; filename="app.elf"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + IMAGE + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def rpc(method: str, params: JsonObject | None = None, request_id: int = 1) -> JsonObject:
    message: JsonObject = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def mcp_request(
    server: ThreadingHTTPServer, method: str, *,
    message: Any = None, session: str | None = None, headers: Mapping[str, str | None] | None = None,
    context: ssl.SSLContext | None = None,
) -> Response:
    """One request to /mcp, with the session and protocol headers once there is a session.

    A header given as None is passed to `request`, which leaves it out: the
    fixture user's Bearer goes unless a test names None for Authorization."""
    combined: dict[str, str | None] = dict(MCP_HEADERS) if message is not None else {"Accept": MCP_HEADERS["Accept"]}
    if session is not None:
        combined["Mcp-Session-Id"] = session
        combined["MCP-Protocol-Version"] = MCP_PROTOCOL_VERSION
    combined.update(headers or {})
    body = None if message is None else json.dumps(message).encode("utf-8")
    return request(server, method, MCP_PATH, body=body, headers=combined, context=context)


def mcp_initialize(
    server: ThreadingHTTPServer, *, client_name: str = MCP_CLIENT_NAME, headers: Mapping[str, str | None] | None = None,
    context: ssl.SSLContext | None = None,
) -> tuple[str, Response]:
    """The 2025-06-18 handshake: initialize, then notifications/initialized. Returns the session id."""
    params = {"protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": client_name, "version": "1.0"}}
    response = mcp_request(server, "POST", message=rpc("initialize", params), headers=headers, context=context)
    assert response.status == 200, response
    session = response.headers.get("mcp-session-id")
    assert session, response.headers
    notified = mcp_request(
        server, "POST", message={"jsonrpc": "2.0", "method": "notifications/initialized"}, session=session, headers=headers, context=context,
    )
    assert notified.status == 202, notified
    return session, response


def mcp_call(
    server: ThreadingHTTPServer, session: str, name: str, arguments: JsonObject | None = None, *,
    request_id: int = 1, headers: Mapping[str, str | None] | None = None, context: ssl.SSLContext | None = None,
) -> JsonObject:
    """The `result` of one tools/call answered as plain JSON."""
    message = rpc("tools/call", {"name": name, "arguments": arguments or {}}, request_id)
    response = mcp_request(server, "POST", message=message, session=session, headers=headers, context=context)
    assert response.status == 200, response
    assert response.headers["content-type"].split(";", 1)[0] == "application/json", response.headers
    body = response.json()
    assert body.get("id") == request_id and "error" not in body, body
    result = body["result"]
    assert isinstance(result, dict) and isinstance(result.get("structuredContent"), dict), result
    return result


@contextmanager
def background_mcp(
    server: ThreadingHTTPServer, service: ScriptedJobService, message: Any, *, session: str,
) -> Iterator[Future[Response]]:
    future: Future[Response] = Future()

    def work() -> None:
        try:
            future.set_result(mcp_request(server, "POST", message=message, session=session))
        except BaseException as error:
            future.set_exception(error)

    worker = Thread(target=work, daemon=True)
    worker.start()
    try:
        yield future
    finally:
        service.release_waiters()
        worker.join(scaled_time_bound(15))
        assert not worker.is_alive(), "MCP client thread did not finish"


def sse_messages(body: bytes) -> list[Any]:
    """The JSON messages of an event stream in order; comments and keep-alives carry none."""
    messages = []
    for frame in body.decode("utf-8").replace("\r\n", "\n").split("\n\n"):
        data = [line[len("data:"):].lstrip() for line in frame.splitlines() if line.startswith("data:")]
        if data:
            messages.append(json.loads("\n".join(data)))
    return messages


def submission(state: str = "queued") -> JsonObject:
    return {
        "job_id": JOB_ID, "job_token": TOKEN, "state": state,
        "missing_artifacts": ["build/app.elf"] if state == "awaiting_artifacts" else [],
        "queue_position": None if state == "awaiting_artifacts" else 1, "waiting_for": [],
    }


def service_error(error_type: str, details: JsonObject | None = None) -> JobServiceError:
    return JobServiceError(error_type, f"Scripted {error_type}.", {"likely_causes": ["Recorded service refusal."], **(details or {})})


def no_cors(response: Response) -> None:
    assert not any(name.startswith("access-control-") for name in response.headers), response.headers


def patch_seam(monkeypatch: Any, name: str, replacement: Callable[..., Any]) -> None:
    """Patch the owning seam and any existing frontend import of that seam."""
    from agentic_hil import cli, httpapi

    monkeypatch.setattr(httpapi, name, replacement)
    for module in (cli, httpserver):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, replacement)


@dataclass(frozen=True)
class TlsFiles:
    """The PEM files `tls_files` makes: one CA, a certificate for 127.0.0.1 and one for bench.example alone, and their keys."""

    ca: Path
    cert: Path
    key: Path
    dns_cert: Path
    dns_key: Path
    other_key: Path


# Extensions that pass the strict X.509 checks of the default TLS context (RFC 5280): a critical
# basicConstraints, key identifiers on both certificates, and serverAuth with an authority key on the leaves.
_TLS_EXTENSIONS = """\
[ req ]
distinguished_name = req_distinguished_name

[ req_distinguished_name ]

[ ca_extensions ]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash

[ leaf_for_ip ]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = IP:127.0.0.1

[ leaf_for_name ]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = DNS:bench.example
"""


def tls_files(directory: Path) -> TlsFiles:
    """Throwaway CA and server certificates made by the openssl binary in `directory`.

    Skipped, with the reason, where openssl is not installed. The keys are
    unencrypted and exist only for the test that asks for them."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("the openssl binary is not installed, so the test certificates cannot be made")
    config = directory / "openssl.cnf"
    config.write_text(_TLS_EXTENSIONS, encoding="utf-8")

    def run(*arguments: object) -> None:
        subprocess.run(
            [openssl, *(str(argument) for argument in arguments)], cwd=directory, check=True,
            capture_output=True, text=True, timeout=scaled_time_bound(60),
        )

    ca_key, ca = directory / "ca.key", directory / "ca.pem"
    run("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", ca_key)
    run(
        "req", "-x509", "-new", "-key", ca_key, "-sha256", "-days", 2, "-subj", "/CN=agentic-hil test CA",
        "-config", config, "-extensions", "ca_extensions", "-out", ca,
    )

    def leaf(stem: str, extension: str, subject: str, serial: int) -> tuple[Path, Path]:
        key, signing_request, certificate = directory / f"{stem}.key", directory / f"{stem}.csr", directory / f"{stem}.pem"
        run("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", key)
        run("req", "-new", "-key", key, "-subj", subject, "-config", config, "-out", signing_request)
        run(
            "x509", "-req", "-in", signing_request, "-CA", ca, "-CAkey", ca_key, "-set_serial", serial,
            "-days", 2, "-sha256", "-extfile", config, "-extensions", extension, "-out", certificate,
        )
        return certificate, key

    cert, key = leaf("loopback", "leaf_for_ip", "/CN=127.0.0.1", 2)
    dns_cert, dns_key = leaf("named", "leaf_for_name", "/CN=bench.example", 3)
    other_key = directory / "other.key"
    run("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", other_key)
    return TlsFiles(ca=ca, cert=cert, key=key, dns_cert=dns_cert, dns_key=dns_key, other_key=other_key)


def trusting(ca: Path) -> ssl.SSLContext:
    """A client context that verifies the chain and the hostname against `ca` alone."""
    return ssl.create_default_context(cafile=str(ca))
