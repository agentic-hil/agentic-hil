"""Serve startup boundaries and the server-only cross-account lock warning."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from copy import deepcopy
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import yaml
from bench_job_fakes import job_bench
from conftest import write_authoritative_config
from httpserver_fakes import ScriptedJobService, patch_seam, request, running_http, short_settings, write_users_file
from support import scaled_time_bound

from agentic_hil import bench, cli, httpserver, serverusers
from agentic_hil.config import ConfigError
from agentic_hil.httpapi import JobService, ServerSettings
from agentic_hil.types import AgenticHILConfig, JsonObject


def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    workspace = tmp_path / "workspace"
    path = write_authoritative_config(workspace, monkeypatch, probe_id="TESTPROBE-HTTP", config_version=2)
    monkeypatch.chdir(workspace)
    return path


def observe_no_start(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    factory = Mock(side_effect=AssertionError("Service must not open on a refused start"))
    constructor = Mock(side_effect=AssertionError("Listener must not bind on a refused start"))
    patch_seam(monkeypatch, "open_job_service", factory)
    monkeypatch.setattr(httpserver, "create_http_server", constructor)
    if hasattr(cli, "create_http_server"):
        monkeypatch.setattr(cli, "create_http_server", constructor)
    return factory, constructor


def issued_tokens_in(text: str) -> list[str]:
    """The candidate tokens printed in `text`: every run of token characters long enough to be a token."""
    return sorted(set(re.findall(r"[A-Za-z0-9_-]{32,}", text)))


def test_token_add_saves_only_the_digest_and_prints_the_token_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """#1058: `server token add` prints a new token once and keeps only its SHA-256 digest, owner-only, in the users file."""
    shared = job_bench(tmp_path, monkeypatch)
    monkeypatch.chdir(shared.workspace)
    users_path = Path(shared.config.state_root) / "server" / "users.yaml"

    exit_code = cli.entrypoint(["server", "token", "add", "alice"])

    assert exit_code == 0
    output = capsys.readouterr()
    text = output.out + output.err
    saved = yaml.safe_load(users_path.read_text(encoding="utf-8"))
    assert set(saved["users"]) == {"alice"}
    digest = saved["users"]["alice"]["token_sha256"]
    matches = [candidate for candidate in issued_tokens_in(text) if hashlib.sha256(candidate.encode("utf-8")).hexdigest() == digest]
    assert len(matches) == 1, text
    token = matches[0]
    assert text.count(token) == 1, text
    assert token not in users_path.read_text(encoding="utf-8")
    if os.name != "nt":
        # The owner-only rule is a POSIX mode-bit rule; Windows has no mode bits to check (#1058).
        assert stat.S_IMODE(users_path.stat().st_mode) == 0o600


def test_users_file_lives_under_state_root_outside_every_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """#1058: the users file is under the state root, outside the workspace and the job root, and an unusable file is refused and left as it is."""
    shared = job_bench(tmp_path, monkeypatch)
    monkeypatch.chdir(shared.workspace)
    users_path = serverusers.users_file_path(shared.config)
    assert users_path == Path(shared.config.state_root) / "server" / "users.yaml"
    assert not users_path.is_relative_to(shared.workspace)
    assert not users_path.is_relative_to(shared.job_root)

    # A file other accounts can read is unusable: refused, byte-identical, and no token printed. The rule is
    # a POSIX mode-bit rule, so it is checked on POSIX only; Windows has no mode bits (#1058).
    if os.name != "nt":
        write_users_file(users_path, {"alice": "alice-token"})
        users_path.chmod(0o644)
        before = users_path.read_bytes()
        exit_code = cli.entrypoint(["--json", "server", "token", "add", "bob"])
        assert exit_code != 0
        output = capsys.readouterr()
        result = json.loads(output.out or output.err)
        assert result["ok"] is False
        assert result["error_type"] == "config_invalid"
        assert "chmod 600" in json.dumps(result)
        assert re.search(r"[A-Za-z0-9_-]{43}", output.out + output.err) is None
        assert users_path.read_bytes() == before

        # The server reads the same unusable file as holding no users: a request bearing a token the file
        # names is still answered 401, and nothing reaches the service.
        service = ScriptedJobService()
        with running_http(service, users=serverusers.UsersFile(users_path)) as listener:
            refused_request = request(listener, "GET", "/v1/queue", headers={"Authorization": "Bearer alice-token"})
        assert refused_request.status == 401, refused_request
        assert refused_request.json()["error_type"] == "unauthorized"
        assert service.calls == []

    # A job root that holds the users file is refused by the bench server before its listener is built.
    write_users_file(users_path, {"alice": "alice-token"})
    overlapping = shared.with_server(job_root=str(Path(shared.config.state_root) / "server"))
    try:
        with cli.bench_server(overlapping):
            pass
    except ConfigError as error:
        refusal = error
    else:
        raise AssertionError("the bench server started with its users file inside its job root")
    assert refusal.error_type


def test_reissue_keeps_existing_policy_and_a_failed_write_keeps_the_old_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """#1058: a re-issued token replaces the user's old one; the user's roles, devices and deny, the other users and the file's other keys stay; a failed write leaves the file as it was."""
    shared = job_bench(tmp_path, monkeypatch)
    monkeypatch.chdir(shared.workspace)
    users_path = Path(shared.config.state_root) / "server" / "users.yaml"
    users_path.parent.mkdir(parents=True, exist_ok=True)
    users_path.write_text(
        yaml.safe_dump(
            {
                "users": {
                    "alice": {
                        "token_sha256": hashlib.sha256(b"alice-old-token").hexdigest(),
                        "roles": ["operator"], "devices": ["dut"], "deny": ["other"],
                    },
                    "bob": {"token_sha256": hashlib.sha256(b"bob-token").hexdigest(), "roles": ["viewer"]},
                },
                "policy": {"max_queued_jobs": 2},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    users_path.chmod(0o600)

    issued: list[str] = []
    draw = secrets.token_urlsafe

    def spy(nbytes: int | None = None) -> str:
        token = draw(nbytes)
        issued.append(token)
        return token

    monkeypatch.setattr(secrets, "token_urlsafe", spy)
    exit_code = cli.entrypoint(["server", "token", "add", "alice"])

    assert exit_code == 0
    assert issued, "the token was not drawn from secrets.token_urlsafe"
    output = capsys.readouterr()
    assert issued[-1] in output.out + output.err
    saved = yaml.safe_load(users_path.read_text(encoding="utf-8"))
    assert saved["policy"] == {"max_queued_jobs": 2}
    assert saved["users"]["bob"] == {"token_sha256": hashlib.sha256(b"bob-token").hexdigest(), "roles": ["viewer"]}
    assert saved["users"]["alice"]["token_sha256"] == hashlib.sha256(issued[-1].encode("utf-8")).hexdigest()
    assert saved["users"]["alice"]["token_sha256"] != hashlib.sha256(b"alice-old-token").hexdigest()
    assert {key: saved["users"]["alice"][key] for key in ("roles", "devices", "deny")} == {
        "roles": ["operator"], "devices": ["dut"], "deny": ["other"],
    }

    # A write that fails leaves the file as the last successful issue wrote it.
    before = users_path.read_bytes()

    def refuse(*args: object, **kwargs: object) -> None:
        raise ConfigError("config_invalid", "Recorded write failure.", {})

    monkeypatch.setattr("agentic_hil.config.atomic_write_bytes", refuse)
    monkeypatch.setattr(serverusers, "atomic_write_bytes", refuse, raising=False)
    drawn = len(issued)
    exit_code = cli.entrypoint(["--json", "server", "token", "add", "alice"])
    assert exit_code != 0
    assert users_path.read_bytes() == before
    # The token the failed write generated is in neither the output nor the file.
    failed_draws = issued[drawn:]
    assert failed_draws, "the failed write was not reached with a generated token"
    failed_output = capsys.readouterr()
    for failed in failed_draws:
        assert failed not in failed_output.out + failed_output.err
        assert failed not in users_path.read_text(encoding="utf-8")


# The second issue of the overlap test, run in a process of its own so that what it
# waits on is the lock held across processes, not one inside the test's process.
SECOND_ISSUER = """
import sys
from agentic_hil import cli
print("issuing", file=sys.stderr, flush=True)
sys.exit(cli.entrypoint(["server", "token", "add", sys.argv[1]]))
"""


def test_two_overlapping_issues_for_different_users_keep_both_digests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#1058: two issues for different users that overlap between one's read and its write both stay in the users file.

    The first issue, in this process, is held right after it has read the users
    file. The second, in another process, starts while it is held. Under the users
    file's lock the second waits until the first has written and builds on what the
    first saved; without the lock both would read the same file, and the later
    write would drop the other user's digest."""
    shared = job_bench(tmp_path, monkeypatch)
    monkeypatch.chdir(shared.workspace)
    users_path = serverusers.users_file_path(shared.config)
    read_done = threading.Event()
    release = threading.Event()
    real_load = serverusers._load
    issued: list[tuple[str, bool]] = []
    failures: list[BaseException] = []

    def held_load(path: Path) -> dict[str, Any]:
        document = real_load(path)
        if threading.current_thread() is holder and not read_done.is_set():
            read_done.set()
            release.wait(scaled_time_bound(60))
        return document

    def first_issue() -> None:
        try:
            issued.append(serverusers.add_token(shared.config, "alice"))
        except BaseException as error:  # reported by the assertions below
            failures.append(error)

    monkeypatch.setattr(serverusers, "_load", held_load)
    holder = threading.Thread(target=first_issue, daemon=True)
    holder.start()
    second: subprocess.Popen[str] | None = None
    try:
        assert read_done.wait(scaled_time_bound(60)), "the first issue never read the users file"
        second = subprocess.Popen(
            [sys.executable, "-c", SECOND_ISSUER, "bob"], cwd=shared.workspace,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        assert second.stderr is not None
        assert second.stderr.readline().strip() == "issuing"
        # Time for the second issue to reach the users file. Under the lock it waits
        # there for the first; without it, it reads and writes now.
        with suppress(subprocess.TimeoutExpired):
            second.wait(timeout=scaled_time_bound(2))
    finally:
        release.set()
        holder.join(scaled_time_bound(60))
    out, err = second.communicate(timeout=scaled_time_bound(120))

    assert not holder.is_alive()
    assert not failures, failures
    assert second.returncode == 0, out + err
    saved = yaml.safe_load(users_path.read_text(encoding="utf-8"))
    assert set(saved["users"]) == {"alice", "bob"}, saved
    alice_token, replaced = issued[0]
    assert not replaced
    assert saved["users"]["alice"]["token_sha256"] == hashlib.sha256(alice_token.encode("utf-8")).hexdigest()
    bob_digest = saved["users"]["bob"]["token_sha256"]
    assert [
        candidate for candidate in issued_tokens_in(out + err) if hashlib.sha256(candidate.encode("utf-8")).hexdigest() == bob_digest
    ], out + err

def test_serve_refuses_without_server_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    path = isolated_config(tmp_path, monkeypatch)
    factory, constructor = observe_no_start(monkeypatch)
    before = sorted(str(item.relative_to(tmp_path)) for item in tmp_path.rglob("*"))

    exit_code = cli.entrypoint(["--json", "serve"])

    assert exit_code != 0
    output = capsys.readouterr()
    result = json.loads(output.out or output.err)
    assert result["ok"] is False
    assert result["error_type"] == "server_not_configured"
    assert result.get("remediation")
    assert str(path) in result["summary"] or result.get("config_path") == str(path)
    summary = result["summary"].lower()
    assert "server" in summary and "block" in summary and "job" in summary
    factory.assert_not_called()
    constructor.assert_not_called()
    assert sorted(str(item.relative_to(tmp_path)) for item in tmp_path.rglob("*")) == before


def test_serve_refuses_a_listen_address_that_is_not_an_ipv4_literal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # A listen address is an address (#891): a name is refused before anything opens.
    isolated_config(tmp_path, monkeypatch)
    settings = ServerSettings(host="bench.example")
    patch_seam(monkeypatch, "load_server_settings", lambda config: settings)
    factory, constructor = observe_no_start(monkeypatch)

    exit_code = cli.entrypoint(["--json", "serve"])

    assert exit_code != 0
    output = capsys.readouterr()
    result = json.loads(output.out or output.err)
    assert result["ok"] is False
    assert result["error_type"] == "server_listen_refused"
    assert result.get("remediation")
    factory.assert_not_called()
    constructor.assert_not_called()


def recorded_doctor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unrelated doctor observations deterministic and contact no device."""
    monkeypatch.setattr(cli, "_doctor_state_root", lambda config: {"ok": True, "summary": "Recorded state root."})
    monkeypatch.setattr(cli, "_doctor_report_state", lambda config: {"ok": True, "summary": "Recorded report state."})
    monkeypatch.setattr(cli, "_doctor_bench_binding", lambda config: {"ok": True, "summary": "Recorded binding."})
    monkeypatch.setattr(cli, "_doctor_probe_check", lambda config, name: (
        {"ok": True, "summary": "Recorded probe ready."}, {"ok": True, "status": "supported"},
    ))
    monkeypatch.setattr(cli, "probe_access", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "port_access", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "standing_foreign_incidents", lambda *args: [])
    monkeypatch.setattr(cli, "config_status", lambda config: {"state": "unchanged", "summary": "Recorded configuration unchanged."})
    monkeypatch.setattr(cli, "config_devices", lambda config: SimpleNamespace(warnings=lambda: []))
    monkeypatch.setattr(cli, "missing_configured_extras", lambda config: None)
    monkeypatch.setattr(cli, "_doctor_installation_report", lambda: {"recorded": True})
    monkeypatch.setattr(cli, "_doctor_mcp_report", lambda: {"recorded": True})
    monkeypatch.setattr(cli, "_doctor_debugger_scripts", lambda entry: {"ok": True, "summary": "Recorded scripts."})


def normalize_doctor(value: object, config_path: Path, home_lock_root: Path) -> object:
    """Replace only the fixture's config and home-lock paths, including in text."""
    if isinstance(value, str):
        return value.replace(str(config_path), "<config>").replace(str(home_lock_root), "<home-locks>")
    if isinstance(value, dict):
        return {key: normalize_doctor(item, config_path, home_lock_root) for key, item in value.items()}
    if isinstance(value, list):
        return [normalize_doctor(item, config_path, home_lock_root) for item in value]
    return value


# On Windows every device-lock hold is also a machine-wide named pipe (#885),
# and doctor says so; elsewhere the home directory is seen by this account alone.
HOME_DEVICE_LOCK_SUMMARY = (
    "Device locks are taken in this account's <home-locks> and, from this version on, also held through a "
    "machine-wide named pipe, so every account and session on this machine sees a hold."
    if os.name == "nt"
    else "Device locks are taken in this account's <home-locks>; another account on this machine does not see them."
)


# Frozen from doctor's current return structure for recorded_doctor's observations.
# Only the two explicitly normalized fixture paths vary across hosts, and the
# device-lock summary, which differs between Windows and other systems (#885).
DOCTOR_WITHOUT_SERVER: JsonObject = {
    "ok": True,
    "tool": "agentic_hil_doctor",
    "summary": "Agentic HIL configuration loaded and 1 debugger(s) checked.",
    "config_status": {
        "state": "unchanged", "summary": "Recorded configuration unchanged.",
        "compare_with_running_server": cli.RUNNING_SERVER_COMPARISON,
    },
    "config_path": "<config>",
    "state_root": {"ok": True, "summary": "Recorded state root."},
    "report_state": {"ok": True, "summary": "Recorded report state."},
    "bench_binding": {"ok": True, "summary": "Recorded binding."},
    "device_locks": {
        "ok": True, "root": "home", "path": "<home-locks>",
        "summary": HOME_DEVICE_LOCK_SUMMARY,
    },
    "unhealthy": [], "standing_incidents": [],
    "installation": {"recorded": True}, "mcp": {"recorded": True},
    "target": {"name": "example-target", "controller": "stm32f4"},
    "debuggers": {
        "dut": {
            "type": "openocd", "probe_id": "TESTPROBE-HTTP", "resource_id": None, "bound": True,
            "permissions": {
                "allow_flash": True, "allow_reset": True, "allow_debug_execution": True,
                "allow_raw_debugger_commands": False, "allow_mass_erase": False,
            },
            "scripts": {"ok": True, "summary": "Recorded scripts."},
            "check": {"ok": True, "summary": "Recorded probe ready."},
            "target_support": {"ok": True, "status": "supported"},
        },
    },
    "com_ports": {}, "can_buses": {},
    "debugger": {"ok": True, "summary": "Recorded probe ready."},
}


def warning_text(value: object) -> str:
    return value.lower() if isinstance(value, str) else json.dumps(value, ensure_ascii=False).lower()


def assert_mutual_lock_warning(text: str) -> None:
    """Assert the warning's meaning without prescribing its prose or placement."""
    assert "other account" in text and "server" in text and "lock" in text
    assert "does not see" in text or "do not see" in text or "not visible" in text
    assert "server's" in text or "server’s" in text
    assert "theirs" in text or "their locks" in text or "other accounts' locks" in text or "other accounts’ locks" in text
    assert bench.MACHINE_DEVICE_LOCK_SETUP.lower() in text


def test_server_lock_warning_at_startup_and_in_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = isolated_config(tmp_path, monkeypatch)
    settings = short_settings()
    service = ScriptedJobService()
    original_constructor = httpserver.create_http_server
    original_serve_forever = ThreadingHTTPServer.serve_forever
    opened: list[ThreadingHTTPServer] = []
    lifecycle: list[str] = []

    @contextmanager
    def factory(config: AgenticHILConfig, received: ServerSettings) -> Iterator[JobService]:
        assert received == settings
        lifecycle.append("entered")
        try:
            yield service
        finally:
            lifecycle.append("exited")

    # The bench view and the /mcp reads arrive as keywords once serve wires them (#891).
    def construct(received: ServerSettings, backend: JobService, **wired: object) -> ThreadingHTTPServer:
        assert received == settings and backend is service
        server = original_constructor(received, backend, **wired)
        opened.append(server)
        return server

    def interrupt(server: ThreadingHTTPServer, poll_interval: float = 0.5) -> None:
        assert server.server_address[0] == "127.0.0.1"
        assert server.server_port != 0
        # Enter the real loop once so its shutdown event has the same state as
        # after a real Ctrl+C. No client or timed sleep decides the interruption.
        server.service_actions = Mock(side_effect=KeyboardInterrupt)
        original_serve_forever(server, poll_interval=0)

    patch_seam(monkeypatch, "load_server_settings", lambda config: settings)
    patch_seam(monkeypatch, "open_job_service", factory)
    monkeypatch.setattr(httpserver, "create_http_server", construct)
    if hasattr(cli, "create_http_server"):
        monkeypatch.setattr(cli, "create_http_server", construct)
    monkeypatch.setattr(ThreadingHTTPServer, "serve_forever", interrupt)
    monkeypatch.setattr(bench, "machine_lock_root_applies", lambda: True)
    monkeypatch.setattr(bench, "machine_device_lock_root", lambda: None)
    monkeypatch.setattr(cli, "machine_device_lock_root", lambda: None)

    try:
        exit_code = cli.entrypoint(["--json", "serve"])
        assert exit_code == 0
        output = capsys.readouterr()
        assert_mutual_lock_warning((output.out + output.err).lower())
        assert lifecycle == ["entered", "exited"]
        assert len(opened) == 1 and opened[0].socket.fileno() == -1
        assert service.calls == []

        recorded_doctor(monkeypatch)
        report = cli.doctor()
        assert_mutual_lock_warning(warning_text(report))

        machine = tmp_path / "shared-device-locks"
        monkeypatch.setattr(bench, "machine_device_lock_root", lambda: machine)
        monkeypatch.setattr(cli, "machine_device_lock_root", lambda: machine)
        exit_code = cli.entrypoint(["--json", "serve"])
        assert exit_code == 0
        output = capsys.readouterr()
        assert bench.MACHINE_DEVICE_LOCK_SETUP not in output.out + output.err
        assert lifecycle == ["entered", "exited", "entered", "exited"]
        assert len(opened) == 2 and all(server.socket.fileno() == -1 for server in opened)
        report = cli.doctor()
        assert bench.MACHINE_DEVICE_LOCK_SETUP not in json.dumps(report)
        assert report.get("warnings", []) == []

        patch_seam(monkeypatch, "load_server_settings", lambda config: None)
        monkeypatch.setattr(bench, "machine_device_lock_root", lambda: None)
        monkeypatch.setattr(cli, "machine_device_lock_root", lambda: None)
        home_locks = Path.home() / bench.BENCH_ROOT_NAME / bench.DEVICE_LOCK_DIRECTORY_NAME
        assert normalize_doctor(cli.doctor(), config_path, home_locks) == deepcopy(DOCTOR_WITHOUT_SERVER)
    finally:
        for server in opened:
            server.server_close()
