"""`agentic-hil remote`, the thin client of a shared bench (#891).

The client runs where no Agentic HIL configuration exists: every test here
takes the configuration away from the process and makes loading one fail.
Against the real job service only the worker is faked; refusals and transport
failures are answered by the scripted service or by a port nothing listens on.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import socket
import ssl
import stat
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest
from bench_job_fakes import (
    IMAGE,
    IMAGE_PATH,
    TERMINAL,
    FakeWorkerSource,
    is_ok_step_line,
    job_bench,
    open_service,
    plan,
    serving,
    stored_jobs,
    wait_for_state,
)
from httpserver_fakes import GRANTED_RIGHTS, USER, USER_TOKEN, ScriptedJobService, running_http, service_error

from agentic_hil import cli
from agentic_hil.httpapi import Caller, JobStatus, QueueSnapshot
from agentic_hil.types import JsonObject

SCRIPTED_JOB = "job-0123456789abcdef"
SCRIPTED_SECOND_JOB = "job-fedcba9876543210"


def accepted(job_id: str) -> JsonObject:
    return {"job_id": job_id, "job_token": f"scripted-token-{job_id}", "state": "queued", "missing_artifacts": [], "queue_position": 1, "waiting_for": []}


def refuse_configuration(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("the remote client loaded an Agentic HIL configuration")


def client_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, name: str = "client", plan_bytes: bytes, image: bool = True) -> Path:
    """A developer machine's project: a plan, maybe its image, and no Agentic HIL configuration."""
    client = tmp_path / name
    (client / ".agentic-hil").mkdir(parents=True, exist_ok=True)
    (client / ".agentic-hil" / "testconfig.yaml").write_bytes(plan_bytes)
    if image:
        (client / "build").mkdir(exist_ok=True)
        (client / IMAGE_PATH).write_bytes(IMAGE)
    monkeypatch.chdir(client)
    monkeypatch.delenv("AGENTIC_HIL_CONFIG", raising=False)
    monkeypatch.delenv("AGENTIC_HIL_BENCH_URL", raising=False)
    monkeypatch.setenv("AGENTIC_HIL_BENCH_TOKEN", USER_TOKEN)
    monkeypatch.setattr(cli, "load_cli_authoritative_config", refuse_configuration)
    return client


def remote(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, JsonObject, str]:
    """One `agentic-hil --json remote ...`: its exit code, its document and everything it printed."""
    code = cli.entrypoint(["--json", "remote", *argv])
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    assert isinstance(document, dict), captured.out
    return code, document, captured.out + captured.err


def token_file(client: Path, job_id: str) -> JsonObject:
    stored = json.loads((client / ".agentic-hil" / "remote" / f"{job_id}.json").read_text(encoding="utf-8"))
    assert isinstance(stored, dict)
    return stored


@dataclass
class BenchRequest:
    scheme: str
    host: str
    port: int
    method: str
    path: str
    headers: dict[str, str]
    body: bytes | None


@pytest.fixture
def bench_transport(monkeypatch: pytest.MonkeyPatch) -> tuple[list[BenchRequest], list[str | None]]:
    """Capture outgoing HTTP requests before any connection or certificate-file access."""
    requests: list[BenchRequest] = []
    ca_files: list[str | None] = []

    class Connection:
        def __init__(self, scheme: str, host: str, port: int) -> None:
            self.scheme, self.host, self.port = scheme, host, port

        def request(self, method, path, *, headers, body=None):
            normalized = {name.lower(): value for name, value in headers.items()}
            requests.append(BenchRequest(self.scheme, self.host, self.port, method, path, normalized, body))

        def getresponse(self):
            # Withdraw is the positive job-token request. Queue is the positive
            # user-only request. A fetch that reaches the double stops here.
            request = requests[-1]
            if request.method == "DELETE":
                status, body = 204, b""
            elif request.path.endswith("/v1/queue"):
                status, body = 200, b'{"entries":[]}'
            else:
                status, body = 403, b'{"ok":false}'
            return SimpleNamespace(status=status, getheaders=list, read=lambda: body)

        def close(self):
            pass

    def trust_context(*, cafile=None):
        ca_files.append(cafile)
        return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    monkeypatch.setattr(ssl, "create_default_context", trust_context)
    monkeypatch.setattr(http.client, "HTTPConnection", lambda host, port, **kwargs: Connection("http", host, port))
    monkeypatch.setattr(http.client, "HTTPSConnection", lambda host, port, **kwargs: Connection("https", host, port))
    return requests, ca_files


SAVED_JOB_TOKEN = "fixture-saved-job-token"


def save_job_token(client: Path, bench: str) -> None:
    path = client / ".agentic-hil" / "remote" / f"{SCRIPTED_JOB}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"bench": bench, "job_id": SCRIPTED_JOB, "job_token": SAVED_JOB_TOKEN}), encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)


def test_selected_https_bench_receives_only_the_intended_user_and_job_headers_without_printing_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bench_transport,
) -> None:
    client = client_workspace(tmp_path, monkeypatch, plan_bytes=plan(name="HTTPS authentication"), image=False)
    ca_file = str(tmp_path / "bench-trust.pem")
    api_key = "fixture-remote-api-key"
    monkeypatch.setenv("AGENTIC_HIL_BENCH_URL", "https://other.example.test/other")
    monkeypatch.setenv("AGENTIC_HIL_BENCH_CA_FILE", ca_file)
    monkeypatch.setenv("OPENAI_API_KEY", api_key)
    save_job_token(client, "https://bench.example.test:443/gateway")
    selected = "https://bench.example.test/gateway"
    requests, ca_files = bench_transport

    queue_code, queue, queue_output = remote(capsys, "queue", "--bench", selected)
    withdraw_code, withdrawn, withdraw_output = remote(capsys, "withdraw", "--bench", selected, "--job", SCRIPTED_JOB)

    assert queue_code == 0, queue
    assert withdraw_code == 0, withdrawn
    assert ca_files == [ca_file, ca_file]
    queued, withdrawn_request = requests
    for request in requests:
        assert (request.scheme, request.host, request.port) == ("https", "bench.example.test", 443)
        assert request.headers["authorization"] == f"Bearer {USER_TOKEN}"
        ordinary_headers = {
            name: value for name, value in request.headers.items() if name not in {"authorization", "agentic-hil-job-token"}
        }
        ordinary_fields = repr((request.path, request.body, ordinary_headers))
        for value in (USER_TOKEN, SAVED_JOB_TOKEN, ca_file, api_key):
            assert value not in ordinary_fields
    assert (queued.method, queued.path) == ("GET", "/gateway/v1/queue")
    assert "agentic-hil-job-token" not in queued.headers
    assert (withdrawn_request.method, withdrawn_request.path) == ("DELETE", f"/gateway/v1/jobs/{SCRIPTED_JOB}")
    assert withdrawn_request.headers["agentic-hil-job-token"] == SAVED_JOB_TOKEN
    for credential in (USER_TOKEN, SAVED_JOB_TOKEN, api_key):
        assert credential not in queue_output + withdraw_output


def test_remote_refuses_user_or_job_credentials_over_nonloopback_http_before_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bench_transport,
) -> None:
    client = client_workspace(tmp_path, monkeypatch, plan_bytes=plan(name="plaintext authentication"), image=False)
    selected = "http://bench.example.test:8765/gateway"
    save_job_token(client, selected)
    requests, _ = bench_transport

    user_refusal = remote(capsys, "queue", "--bench", selected)
    monkeypatch.delenv("AGENTIC_HIL_BENCH_TOKEN")
    job_refusal = remote(capsys, "withdraw", "--bench", selected, "--job", SCRIPTED_JOB)

    if requests:
        raise AssertionError("The remote client sent credentials over plaintext HTTP outside loopback.")
    for code, result, output in (user_refusal, job_refusal):
        assert code != 0 and result["ok"] is False
        assert result["error_type"] == "bench_credentials_require_https"
        assert USER_TOKEN not in output
        assert SAVED_JOB_TOKEN not in output


def test_fetch_and_withdraw_refuse_a_different_saved_bench_scheme_host_effective_port_or_base_path_before_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bench_transport,
) -> None:
    client = client_workspace(tmp_path, monkeypatch, plan_bytes=plan(name="job token destination"), image=False)
    monkeypatch.delenv("AGENTIC_HIL_BENCH_TOKEN")
    selected = "https://bench.example.test/gateway"
    requests, _ = bench_transport
    outcomes = []
    # Keep the selected destination on HTTPS in every case so a plaintext
    # guard cannot hide a missing scheme comparison.
    for saved in (
        "http://bench.example.test:443/gateway",
        "https://other.example.test/gateway",
        "https://bench.example.test:8443/gateway",
        "https://bench.example.test/other",
    ):
        save_job_token(client, saved)
        outcomes.extend((
            remote(capsys, "fetch", "--bench", selected, "--job", SCRIPTED_JOB, "--into", "reports"),
            remote(capsys, "withdraw", "--bench", selected, "--job", SCRIPTED_JOB),
        ))

    if requests:
        raise AssertionError("The remote client sent a saved job token to a different bench endpoint.")
    for code, result, output in outcomes:
        assert code != 0 and result["ok"] is False
        assert result["error_type"] == "job_token_bench_mismatch"
        assert SAVED_JOB_TOKEN not in output


def test_remote_sends_the_bench_token_on_every_request_and_never_shows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """#1058: `agentic-hil remote` sends AGENTIC_HIL_BENCH_TOKEN as the Bearer of each request, and no output shows that token."""
    client_workspace(tmp_path, monkeypatch, plan_bytes=plan(name="remote token"), image=False)
    service = ScriptedJobService()
    service.script("status", JobStatus(1, {"job_id": SCRIPTED_JOB, "state": "queued"}))
    service.script("queue", QueueSnapshot(()))
    service.script("submit", accepted(SCRIPTED_JOB))
    shown: list[str] = []
    with running_http(service) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        code, status, text = remote(capsys, "status", "--bench", url, "--job", SCRIPTED_JOB)
        assert code == 0, status
        shown.append(text)
        code, queue, text = remote(capsys, "queue", "--bench", url)
        assert code == 0, queue
        shown.append(text)
        code, submitted, text = remote(capsys, "submit", "--bench", url)
        assert code == 0, submitted
        shown.append(text)
        assert [call.method for call in service.calls] == ["status", "queue", "submit"]

        # A token the bench does not hold is refused before any job call, and the refusal shows no token either.
        monkeypatch.setenv("AGENTIC_HIL_BENCH_TOKEN", "fixture-wrong-token")
        code, refusal, text = remote(capsys, "status", "--bench", url, "--job", SCRIPTED_JOB)
        assert code != 0, refusal
        shown.append(text)
        assert [call.method for call in service.calls] == ["status", "queue", "submit"]
    for output in shown:
        assert USER_TOKEN not in output
        assert "fixture-wrong-token" not in output


def test_submit_waits_for_the_run_and_exits_with_its_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    with open_service(bench, workers) as service, serving(service) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr("getpass.getuser", lambda: "ci-runner")
        for name, verdict in (("passing", 0), ("failing", 1)):
            client = client_workspace(tmp_path, monkeypatch, name=f"client-{name}", plan_bytes=plan(name=name, image=IMAGE_PATH))
            junit = client / "out" / f"{name}.xml"
            code, result, printed = remote(capsys, "submit", "--bench", url, "--wait", "--junit-xml", str(junit))
            # The exit code is the run's own verdict, as a local test-reactor gives it.
            assert code == verdict, result
            assert result["ok"] is (verdict == 0)

            (kept,) = sorted((client / ".agentic-hil" / "remote").glob("job-*.json"))
            stored = token_file(client, kept.stem)
            job_id, token = stored["job_id"], stored["job_token"]
            assert kept.name == f"{job_id}.json"
            assert stored["bench"] == url
            assert token and token not in printed
            if os.name != "nt":
                assert stat.S_IMODE(kept.stat().st_mode) == 0o600
            assert service.status(job_id, caller=Caller(USER, GRANTED_RIGHTS)).status["state"] in TERMINAL
            assert junit.read_bytes() == service.junit(job_id, job_token=token, caller=Caller(USER, GRANTED_RIGHTS))
            # The plan and its image went in one submission, under the login name, and the verified principal owns it (#1060).
            record = stored_jobs(bench)[job_id]
            assert record["client_label"] == "ci-runner"
            assert record["principal"] == USER
            assert (bench.job_root / job_id / "workspace" / IMAGE_PATH).read_bytes() == IMAGE


def test_remote_job_reports_offer_both_levels_and_document_pull_request_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    with open_service(bench, workers) as service, serving(service) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        client = client_workspace(tmp_path, monkeypatch, plan_bytes=plan(name="passing CLI report"), image=False)
        code, normal, _ = remote(capsys, "submit", "--bench", url, "--wait")
        rows = normal.get("steps")
        if not (code == 0 and isinstance(rows, list) and len(rows) == 1 and is_ok_step_line(rows[0], 1, "delay")):
            raise AssertionError("remote submit --wait must show a compact report by default")
        job_id = normal["job_id"]

        for flags, directory in (((), "compact"), (("--verbose",), "verbose")):
            code, fetched, _ = remote(capsys, "fetch", "--bench", url, "--job", job_id, "--into", directory, *flags)
            assert code == 0, fetched
            assert {"report.json", "junit.xml", f"{job_id}-evidence.zip"} <= set(fetched["files"])
        assert json.loads((client / "compact" / "report.json").read_bytes()) == normal
        full = json.loads(workers.report_path(job_id).read_bytes())
        assert (client / "verbose" / "report.json").read_bytes() == (json.dumps(full, indent=2, ensure_ascii=False) + "\n").encode()

        # A failing result keeps its exit verdict through verbose retrieval.
        plan_file = client / ".agentic-hil" / "testconfig.yaml"
        plan_file.write_bytes(plan(name="failing résumé"))
        code, detailed, printed = remote(capsys, "submit", "--bench", url, "--wait", "--verbose")
        assert code == 1
        token_files = (client / ".agentic-hil" / "remote").glob("job-*.json")
        (verbose_id,) = [path.stem for path in token_files if path.stem != job_id]
        full = json.loads(workers.report_path(verbose_id).read_bytes())
        assert detailed == full
        assert printed == json.dumps(full, indent=2) + "\n"

        plan_file.write_bytes(plan(name="passing terminal report"))
        assert cli.entrypoint(["remote", "submit", "--bench", url, "--wait"]) == 0
        assert sum(is_ok_step_line(line, 1, "delay") for line in capsys.readouterr().out.splitlines()) == 1

    docs_path = Path(__file__).resolve().parents[1] / "docs" / "shared-bench.md"
    docs = docs_path.read_text(encoding="utf-8").lower()
    assert all(term in docs for term in ("test_reactor_report", "verbose=1", "--verbose"))
    paragraphs = [" ".join(paragraph.split()) for paragraph in docs.replace("`", "").split("\n\n")]
    sentences = [sentence for paragraph in paragraphs for sentence in re.split(r"(?<=[.!?])\s+", paragraph)]
    assert any("compact" in sentence and "default" in sentence for sentence in sentences)
    assert "attach the compact report to a pull request." in sentences


def test_status_queue_withdraw_and_fetch_use_the_stored_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    bench = job_bench(tmp_path, monkeypatch)
    workers = FakeWorkerSource()
    with open_service(bench, workers) as service, serving(service) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        client = client_workspace(tmp_path, monkeypatch, plan_bytes=plan(name="held first"), image=False)
        code, first, _ = remote(capsys, "submit", "--bench", url)
        assert code == 0, first
        first_id = first["job_id"]
        wait_for_state(service, first_id, {"running"})
        (client / ".agentic-hil" / "testconfig.yaml").write_bytes(plan(name="held second"))
        code, second, _ = remote(capsys, "submit", "--bench", url)
        assert code == 0, second
        second_id = second["job_id"]

        code, status, _ = remote(capsys, "status", "--bench", url, "--job", second_id)
        assert code == 0, status
        assert status["state"] == "queued"
        code, queue, _ = remote(capsys, "queue", "--bench", url)
        assert code == 0, queue
        assert [entry["job_id"] for entry in queue["entries"]] == [second_id]
        code, withdrawn, _ = remote(capsys, "withdraw", "--bench", url, "--job", second_id)
        assert code == 0, withdrawn
        assert service.status(second_id, caller=Caller(USER, GRANTED_RIGHTS)).status["state"] == "withdrawn"

        # Another machine has no token for the first job, so it neither withdraws nor fetches it.
        client_workspace(tmp_path, monkeypatch, name="other-client", plan_bytes=plan(name="unused"), image=False)
        for argv in (("withdraw", "--bench", url, "--job", first_id), ("fetch", "--bench", url, "--job", first_id, "--into", "reports")):
            code, refused, _ = remote(capsys, *argv)
            assert code == 1, refused
            assert refused["error_type"] == "job_token_missing"
        assert service.status(first_id, caller=Caller(USER, GRANTED_RIGHTS)).status["state"] == "running"

        workers.finish(workers.handle_of(first_id))
        assert wait_for_state(service, first_id, TERMINAL)["state"] == "finished"
        monkeypatch.chdir(client)
        code, fetched, _ = remote(capsys, "fetch", "--bench", url, "--job", first_id, "--into", "reports")
        assert code == 0, fetched
        reports = client / "reports"
        assert json.loads((reports / "report.json").read_text(encoding="utf-8"))["ok"] is True
        assert b"<testsuite" in (reports / "junit.xml").read_bytes()
        assert (reports / f"{first_id}-evidence.zip").is_file()


@pytest.mark.usefixtures("no_loopback_name_lookup")
def test_refusals_and_transport_errors_exit_1_and_usage_errors_exit_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    service = ScriptedJobService()
    over_quota = service_error("max_queued_jobs_per_user", {"retry_after_s": 1})
    invalid = service_error("test_config_invalid", {"validation_error": {"error_type": "test_config_invalid", "field": "steps"}})
    service.script("submit", over_quota, invalid)
    with running_http(service) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        client = client_workspace(tmp_path, monkeypatch, plan_bytes=plan(name="refused", image=IMAGE_PATH))
        # A refusal is the server's document, passed on with its own type.
        for expected in (over_quota, invalid):
            code, result, _ = remote(capsys, "submit", "--bench", url)
            assert code == 1, result
            assert (result["error_type"], result["summary"]) == (expected.error_type, expected.summary)
        assert [call.method for call in service.calls] == ["submit", "submit"]

        # A bench nothing answers on. The port is bound and never listened on, so it stays this test's.
        silent = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        silent.bind(("127.0.0.1", 0))
        try:
            code, result, _ = remote(capsys, "status", "--bench", f"http://127.0.0.1:{silent.getsockname()[1]}", "--job", SCRIPTED_JOB)
        finally:
            silent.close()
        assert code == 1, result
        assert result["error_type"] == "bench_unreachable"

        # An image the plan names and the machine does not have is refused before any request.
        (client / IMAGE_PATH).unlink()
        code, result, _ = remote(capsys, "submit", "--bench", url)
        assert code == 1, result
        assert result["error_type"] == "remote_artifact_missing"
        assert IMAGE_PATH in json.dumps(result)
        # A job this machine holds no token for is refused before any request too.
        code, result, _ = remote(capsys, "withdraw", "--bench", url, "--job", SCRIPTED_JOB)
        assert code == 1, result
        assert result["error_type"] == "job_token_missing"
        assert len(service.calls) == 2

        # The bench may come from the environment instead of --bench.
        service.script("status", JobStatus(1, {"job_id": SCRIPTED_JOB, "state": "queued"}))
        monkeypatch.setenv("AGENTIC_HIL_BENCH_URL", url)
        code, result, _ = remote(capsys, "status", "--job", SCRIPTED_JOB)
        assert code == 0, result
        assert result["state"] == "queued"
        monkeypatch.delenv("AGENTIC_HIL_BENCH_URL")

    # A usage error is argparse's own: no bench, a scheme other than http, a JUnit file without --wait.
    for argv in (("submit",), ("submit", "--bench", "ftp://127.0.0.1:1"), ("submit", "--bench", "http://127.0.0.1:1", "--junit-xml", "out.xml")):
        with pytest.raises(SystemExit) as usage:
            cli.entrypoint(["--json", "remote", *argv])
        assert usage.value.code == 2, argv
    capsys.readouterr()


def remote_action_help(parser: argparse.ArgumentParser, action_name: str) -> str:
    """Render a remote action's help with the CLI's own parser."""
    commands = next((action for action in parser._actions if isinstance(action, argparse._SubParsersAction)), None)
    remote_parser = commands.choices.get("remote") if commands is not None else None
    if remote_parser is None:
        return ""
    actions = next((action for action in remote_parser._actions if isinstance(action, argparse._SubParsersAction)), None)
    action = actions.choices.get(action_name) if actions is not None else None
    return action.format_help() if action is not None else ""


def is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def nonloopback_bench_example_schemes(help_text: str) -> set[str]:
    flat = " ".join(help_text.lower().split())
    examples = re.findall(r"""\bhttps?://[^\s`"'()]+""", flat)
    schemes = set()
    for example in examples:
        address = urlsplit(example.rstrip(".,;:"))
        if not is_loopback_host(address.hostname or ""):
            schemes.add(address.scheme)
    return schemes


@pytest.mark.parametrize("action_name", ("submit", "status", "withdraw", "queue", "fetch"))
def test_remote_bench_help_shows_https_and_limits_http_examples_to_loopback(action_name: str) -> None:
    help_text = remote_action_help(cli.build_parser(), action_name)
    if nonloopback_bench_example_schemes(help_text) != {"https"}:
        raise AssertionError(f"remote {action_name} --help must show an HTTPS bench example and limit HTTP examples to loopback")
    assert "AGENTIC_HIL_BENCH_URL" in help_text


def test_submit_help_says_the_login_name_is_sent_and_seen() -> None:
    help_text = " ".join(remote_action_help(cli.build_parser(), "submit").split()).lower()
    if not all(words in help_text for words in ("--user", "login name", "self-declared", "everyone", "queue", "report")):
        raise AssertionError("remote submit --help does not say that the login name is sent by default and seen by everyone who reaches the bench")


def test_from_is_the_login_name_unless_user_names_another(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    service = ScriptedJobService()
    service.script("submit", accepted(SCRIPTED_JOB), accepted(SCRIPTED_SECOND_JOB))
    plan_bytes = plan(name="named", image=IMAGE_PATH)
    with running_http(service) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        client = client_workspace(tmp_path, monkeypatch, plan_bytes=plan_bytes)
        monkeypatch.setattr("getpass.getuser", lambda: "ci-runner")
        code, result, printed = remote(capsys, "submit", "--bench", url)
        assert code == 0, result
        assert accepted(SCRIPTED_JOB)["job_token"] not in printed
        code, result, _ = remote(capsys, "submit", "--bench", url, "--user", "alice")
        assert code == 0, result
    submitted = [call for call in service.calls if call.method == "submit"]
    assert [call.kwargs["submitted_by"] for call in submitted] == ["ci-runner", "alice"]
    # One submission each: the plan and every image it names.
    assert all(call.args == (plan_bytes, {IMAGE_PATH: IMAGE}) for call in submitted), submitted
    assert token_file(client, SCRIPTED_JOB)["job_token"] == accepted(SCRIPTED_JOB)["job_token"]


def test_remote_refuses_credentials_when_localhost_connects_to_a_nonloopback_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    client_workspace(tmp_path, monkeypatch, plan_bytes=plan(name="localhost peer check"), image=False)
    sent: list[str] = []

    class Connection:
        """A localhost connection whose name resolved to an address outside loopback."""

        def __init__(self, host: str, port: int, **kwargs: object) -> None:
            self.sock: SimpleNamespace | None = None

        def connect(self) -> None:
            self.sock = SimpleNamespace(getpeername=lambda: ("192.0.2.10", 8765))

        def request(self, method, path, *, headers, body=None):
            sent.append(method)

        def getresponse(self):
            raise AssertionError("The remote client read an answer from a nonloopback peer.")

        def close(self) -> None:
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", Connection)

    code, result, output = remote(capsys, "queue", "--bench", "http://localhost:8765/gateway")

    assert sent == [], "The remote client sent credentials to a nonloopback peer of localhost."
    assert code != 0 and result["ok"] is False
    assert result["error_type"] == "bench_credentials_require_https"
    assert USER_TOKEN not in output
