"""Integration seams of the bench server's HTTP transport.

The listener's settings come from the configuration's `server` block, and the
jobs from the job service over the bench's job store and scheduler.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from ipaddress import IPv4Network
from typing import Protocol

from agentic_hil.config import ConfigError
from agentic_hil.serverusers import ADMIN_ROLE, UserRights
from agentic_hil.types import AgenticHILConfig, JsonObject

# The private IPv4 ranges a listener admits peers from unless `server.allowed_networks`
# names others (#891). Loopback is admitted beside whatever is listed.
PRIVATE_NETWORKS = (IPv4Network("10.0.0.0/8"), IPv4Network("172.16.0.0/12"), IPv4Network("192.168.0.0/16"))

# The header a job's own token travels in (#1058): the Authorization bearer carries the user's credential.
JOB_TOKEN_HEADER = "Agentic-HIL-Job-Token"


@dataclass(frozen=True)
class ServerSettings:
    host: str = "127.0.0.1"
    port: int = 8765
    hostnames: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    allowed_networks: tuple[IPv4Network, ...] = PRIVATE_NETWORKS
    max_upload_mb: int = 64
    max_artifact_wait_s: float = 600.0
    prefer_wait_cap_s: float = 60.0
    sse_keepalive_s: float = 15.0
    retry_after_s: int = 1
    # The `server.tls` files and `server.public_url` (#1057), None where the configuration names none.
    tls_cert_file: str | None = None
    tls_key_file: str | None = None
    public_url: str | None = None


@dataclass(frozen=True)
class JobStatus:
    revision: int
    status: JsonObject


@dataclass(frozen=True)
class JobEvent:
    event_id: str
    status: JsonObject


@dataclass(frozen=True)
class JobEvents:
    events: tuple[JobEvent, ...]
    complete: bool


@dataclass(frozen=True)
class JobContent:
    body: bytes
    media_type: str
    filename: str | None = None


@dataclass(frozen=True)
class ByteRange:
    first: int | None
    last: int | None


@dataclass(frozen=True)
class LogRead:
    body: bytes
    first: int
    total_size: int
    complete: bool


# How long one reading of the host's USB inventory serves every reader (#889).
INVENTORY_MAX_AGE_S = 5


@dataclass(frozen=True)
class QueueSnapshot:
    """The queue in order; each entry carries queue_position and waiting_for."""

    entries: tuple[JsonObject, ...]


@dataclass(frozen=True)
class DeviceActivity:
    """What the job store knows about one logical device.

    state is "held" (a job occupies it), "reserved" (a job is granted it next)
    or None. held_job_keys maps each active job to its lock keys for this device.
    recent_jobs are store records; the transport projects them.
    """

    state: str | None
    job_id: str | None
    drained: bool
    recent_jobs: tuple[JsonObject, ...]
    held_job_keys: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class Caller:
    """Who a request is for: the verified principal, the authenticated user's name, and the rights the bench grants that user (#1060).

    The principal is never a name the request claims, such as `From`, `--user` or a `user` filter. It is the user the
    bearer credential named, and it is the only name that owns a job or charges its quota."""

    principal: str
    rights: UserRights

    @property
    def admin(self) -> bool:
        """Whether the user holds the admin role, which reads any job's results and drains or recovers a device."""
        return ADMIN_ROLE in self.rights.roles


class JobServiceError(ConfigError):
    """A service failure, with validation_error in details for plan rejection.

    The transport preserves to_dict() and maps the validation marker before
    mapping error_type. Both submit and check_plan raise this for a refused
    plan, without creating a job. An unrecognised type without that marker is
    a server error, exposing an integration mismatch.
    """

    def __init__(self, error_type: str, summary: str, details: JsonObject | None = None) -> None:
        super().__init__(error_type, summary, details)


class UserCredentials(Protocol):
    """Who a request's Authorization values name: the verified user's name, or None when they name nobody (#1058)."""

    def authenticate(self, authorization_values: list[str]) -> str | None:
        ...

    def rights(self, user: str) -> UserRights:
        """What the bench grants `user`, read when the request arrives (#1059)."""
        ...


class JobService(Protocol):
    """The store owns validation, artifacts, tokens, scheduling and execution.

    Status dictionaries pass through unchanged. Waits must be atomic with
    revision/event observation and bounded by timeout_s. A withdrawal result
    carries started, distinguishing immediate withdrawal from cooperative stop.
    Every admission call carries the rights of the user who sent it (#1059).
    Every call that reads or acts on a job carries the caller it is for (#1060). A job's
    report, JUnit, evidence and logs take a job token only when the caller is an admin
    reading a job with no token, so the token is None then.
    """

    def submit(
        self, plan: bytes, artifacts: Mapping[str, bytes], *,
        idempotency_key: str | None, submitted_by: str | None, caller: Caller,
    ) -> JsonObject: ...

    def check_plan(
        self, plan: bytes, artifacts: Mapping[str, bytes], *, submitted_by: str | None, caller: Caller,
    ) -> JsonObject: ...

    def upload_artifact(
        self, job_id: str, path: str, body: bytes, *, job_token: str, caller: Caller,
    ) -> JsonObject: ...

    def status(self, job_id: str, *, caller: Caller) -> JobStatus: ...

    def wait_for_revision(
        self, job_id: str, *, after_revision: int, timeout_s: float, caller: Caller,
    ) -> JobStatus | None: ...

    def events_after(
        self, job_id: str, *, last_event_id: str | None, timeout_s: float, caller: Caller,
    ) -> JobEvents: ...

    def withdraw(self, job_id: str, *, job_token: str, caller: Caller) -> JsonObject: ...

    def report(self, job_id: str, *, job_token: str | None, verbose: bool = False, caller: Caller) -> JsonObject: ...

    def junit(self, job_id: str, *, job_token: str | None, caller: Caller) -> bytes: ...

    def evidence(self, job_id: str, *, job_token: str | None, caller: Caller) -> JobContent: ...

    def log(
        self, job_id: str, n: int, *, job_token: str | None,
        byte_range: ByteRange | None, follow: bool, timeout_s: float, caller: Caller,
    ) -> LogRead: ...

    def jobs(
        self, *, state: str | None, device: str | None, user: str | None, since: str | None, caller: Caller,
    ) -> tuple[JsonObject, ...]:
        """Every job record the filters admit, newest first, for the caller's own jobs (#1060)."""
        ...

    def queue(self) -> QueueSnapshot: ...

    def device_activity(self) -> Mapping[str, DeviceActivity]:
        """Job activity keyed by logical device name; a device absent here is idle."""
        ...

    def metrics(self) -> str:
        """Prometheus exposition text: queue length, wait time, utilisation per device."""
        ...

    def drain(self, device: str) -> JsonObject:
        """Grant the device to no new job.

        The job running on it ends normally, and every waiting entry that
        needs it carries {"device": device, "reason": "drained"} in waiting_for.
        """
        ...

    def recover(self, device: str, *, operator_statement: str, accept_config_change: bool) -> JsonObject:
        """Resolve the device's standing incident with an operator's statement.

        Runs hardware_recover on the tool service that ran the job, with its
        semantics, and answers its result.
        """
        ...


class BenchReads(Protocol):
    """Inventory and configuration reads that reach no device (#889)."""

    def server_info(self) -> JsonObject: ...

    def devices(self) -> JsonObject: ...

    def device(self, name: str) -> JsonObject: ...

    def probes(self) -> JsonObject: ...

    def ports(self) -> JsonObject: ...

    def backends(self) -> JsonObject: ...

    def leases(self) -> JsonObject: ...

    def ledger(self) -> JsonObject: ...

    def doctor(self) -> JsonObject: ...


class McpBenchReads(Protocol):
    """The content of the open read endpoints, which #889 supplies.

    The five tools that also exist locally answer in the local tools' field
    names. /mcp passes every answer through unchanged. Each method may raise
    JobServiceError.
    """

    def bench_describe(self) -> JsonObject: ...

    def bench_queue_status(self) -> JsonObject: ...

    def bench_jobs_list(
        self, *, state: str | None, device: str | None, user: str | None, since: str | None, caller: Caller,
    ) -> JsonObject: ...

    def debugger_probes_list(self) -> JsonObject: ...

    def debugger_info(self) -> JsonObject: ...

    def com_ports_list(self) -> JsonObject: ...

    def can_buses_list(self) -> JsonObject: ...

    def hardware_lease_status(self) -> JsonObject: ...


def load_server_settings(config: AgenticHILConfig) -> ServerSettings | None:
    """The listener's settings from the loaded `server` block, or None where there is none.

    Read off the block the configuration loader already validated, and nothing
    parsed a second time: the listen address and port, the names and origins a
    request may carry, the networks a connection is answered from, the upload
    limits the transport enforces, and the TLS files and public URL. The
    certificate files are read at startup by the listener, not here. The rest
    keep their defaults.
    """
    server = getattr(config, "server", None)
    if server is None:
        return None
    host, _, port = server.listen.rpartition(":")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return ServerSettings(
        host=host,
        port=int(port),
        hostnames=tuple(server.hostnames),
        allowed_origins=tuple(server.allowed_origins),
        allowed_networks=tuple(IPv4Network(network) for network in server.allowed_networks),
        max_upload_mb=server.limits.max_upload_mb,
        max_artifact_wait_s=float(server.limits.max_artifact_wait_s),
        tls_cert_file=server.tls_cert_file,
        tls_key_file=server.tls_key_file,
        public_url=server.public_url,
    )


def open_job_service(
    config: AgenticHILConfig, settings: ServerSettings,
) -> AbstractContextManager[JobService]:
    """The bench's job service over its job store and scheduler, open for as long as the context lasts."""
    # Imported here: the job service imports this module.
    from agentic_hil import benchjobs

    return benchjobs.open_bench_job_service(config, settings)
