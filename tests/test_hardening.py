from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from io import StringIO
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
import yaml
from conftest import FAKE_OPENOCD, write_authoritative_config, write_config
from support import scaled_time_bound

from agentic_hil import comports
from agentic_hil.artifacts import ArtifactManager
from agentic_hil.backends.common import spawn_command
from agentic_hil.backends.gdbdebug import GdbDebugSessions
from agentic_hil.backends.openocd import OPENOCD_GDB_SERVER_STEPS
from agentic_hil.bridge import BridgeCleanupError, ProcessBridgeSession
from agentic_hil.can import CAN_DRAIN_TIMEOUT_S, CanBusService, CanBusSession, parse_can_id, payload_frame
from agentic_hil.cli import debugger_probes, doctor, init_config
from agentic_hil.comports import ComPortService, ComPortSession
from agentic_hil.comstdio import run_com_stdio
from agentic_hil.config import (
    _PATH_LOCKS,
    OPENOCD_SCRIPT_SEARCH_NAME,
    ConfigError,
    _close_windows_handles,
    _windows_hold_directory_chain,
    config_schema_text,
    debugger_drives_hardware,
    debugger_is_placeholder,
    debugger_is_starter_entry,
    derived_state_directory,
    executable_is_disabled,
    host_debugger_executable,
    load_authoritative_config,
    load_config,
    openocd_script_kind,
    project_config_path,
    project_state_directory,
    temporary_roots,
)
from agentic_hil.contracts import validate_tool_arguments
from agentic_hil.devices import uart_device
from agentic_hil.gdbmi import GdbMiClient
from agentic_hil.knowledge import CONFIG_WORKED_EXAMPLE
from agentic_hil.mcp import handle_mcp_message
from agentic_hil.report import (
    ContactMarker,
    append_canonical_audit_log,
    append_jsonl,
    append_jsonl_audited,
    attach_canonical_audit_evidence,
    canonical_audit_evidence,
    canonical_audit_log_path,
    canonical_run_report_path,
    classify_failure_report,
    ensure_audit_ready,
    logs_directory,
    overall_success,
    read_last_failure,
    read_last_report,
    report_lock_path,
    report_state_path,
    write_report,
)
from agentic_hil.stdio import run_stdio_server
from agentic_hil.tools import AgenticHILToolService
from agentic_hil.types import CanBusConfig, DebuggerConfig
from tests.test_virtualized_user_paths import virtualize

WAIT_TIMEOUT_S = 5.0
POLL_INTERVAL_S = scaled_time_bound(0.01)

COM_PORT_YAML = 'com_ports:\n  dut:\n    device: "/dev/ttyAGENTIC_HILTEST"\n'
CAN_BUS_YAML = 'can_buses:\n  bench:\n    adapter: "process"\n    channel: "vcan0"\n    executable: "python"\n'


def load_test_config(tmp_path: Path, **kwargs):
    return load_config(str(write_config(tmp_path, **kwargs)))


def wait_bound() -> float:
    """The module's wait ceiling, widened by the runner's one time scale.

    Every wait in this module reads its ceiling through here rather than
    from the constant directly, so the factor reaches all of them and the
    number itself stays written once.
    """
    return scaled_time_bound(WAIT_TIMEOUT_S)


def wait_until(predicate, timeout_s: float | None = None) -> bool:
    # The bound is read here rather than defaulted in the signature, because the
    # scale factor is an environment variable a runner may export after this
    # module is imported, and a default evaluated at import would freeze it.
    deadline = time.monotonic() + scaled_time_bound(WAIT_TIMEOUT_S if timeout_s is None else timeout_s)
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(POLL_INTERVAL_S)
    return predicate()


def test_state_root_is_pinned_and_outside_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path)
    original = project_state_directory(config)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "changed"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "changed"))

    assert project_state_directory(config) == original
    assert not original.is_relative_to(tmp_path)


def test_state_root_inside_workspace_is_rejected(tmp_path: Path) -> None:
    path = write_config(tmp_path, state_root=tmp_path / "state")
    with pytest.raises(ConfigError) as excinfo:
        load_config(str(path))
    assert excinfo.value.details["field"] == "state_root"


def test_relative_state_root_is_rejected(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"^state_root:.*$", "state_root: relative-state", text, flags=re.MULTILINE)
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load_config(str(path))
    assert excinfo.value.details["field"] == "state_root"


# --- What a configured path is still checked for, and what it is not --------
#
# The Windows ACL walk and the POSIX mode/sticky-bit walk are gone:
# they only ever defended against a different account on the same machine, which
# was never a requirement here, and they could not defend against the operator's
# own processes, which own these objects. What survives is structural (a path
# must be what it claims to be) plus detection, which is the digest.


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode semantics")
def test_a_group_writable_state_root_is_no_longer_a_refusal(tmp_path: Path) -> None:
    """The measured cost of the removed rule, from the other side.

    A umask-002 / private-group home produced a `unsafe_configured_path` refusal
    on a directory the operator owns and can rewrite regardless: 509 failures in
    one suite run on one developer machine, and `agentic-hil init` refusing in an
    empty directory. The mode says nothing this project needs, so it is not read.
    """
    path = write_config(tmp_path)
    root = Path(load_config(str(path)).state_root)
    root.chmod(0o777)
    try:
        assert Path(load_config(str(path)).state_root) == root
        assert derived_state_directory(root, "coordination").is_dir()
    finally:
        root.chmod(0o700)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL semantics")
def test_a_broadly_writable_windows_state_root_is_no_longer_a_refusal(tmp_path: Path) -> None:
    """The same on Windows, against a real ACL rather than a synthetic finding.

    Everyone (S-1-1-0) with Modify is the sharpest case the check ever refused,
    and it is now accepted for the reason the check could never answer: the
    operator holds FullControl on this directory either way.
    """
    path = write_config(tmp_path)
    root = Path(load_config(str(path)).state_root)
    grant = subprocess.run(["icacls", str(root), "/grant", "*S-1-1-0:(OI)(CI)M"], capture_output=True, text=True, check=False)
    if grant.returncode != 0:
        pytest.skip(f"could not set temporary test ACL: {grant.stderr}")
    try:
        assert Path(load_config(str(path)).state_root) == root
        assert derived_state_directory(root, "coordination").is_dir()
    finally:
        subprocess.run(["icacls", str(root), "/remove:g", "*S-1-1-0"], capture_output=True, check=False)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics; Windows refuses the same chain by handle")
def test_a_symlinked_state_root_component_is_still_refused(tmp_path: Path) -> None:
    """What the path check is still about: the object, not its ACL.

    A symlinked component means the directory that gets written is not the one
    the configuration names, and that is decidable from the path itself on every
    platform. Removing the trust walk must not take this with it.
    """
    real = tmp_path / "elsewhere"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)

    with pytest.raises(ConfigError) as refused:
        derived_state_directory(link, "coordination")

    assert refused.value.error_type == "unsafe_configured_path"


def test_state_root_validation_leaves_no_probe_entry_behind(tmp_path: Path) -> None:
    """Writability is established by creating and removing a private entry, so
    the directory a normal load leaves behind has to be exactly as clean as
    before. The name is checked too: a probe a killed process left is
    recognisable as this and not as project state."""
    from agentic_hil.config import WRITE_PROBE_PREFIX

    path = write_config(tmp_path)
    root = Path(load_config(str(path)).state_root)

    assert root.is_dir()
    assert [entry.name for entry in root.iterdir() if entry.name.startswith(WRITE_PROBE_PREFIX)] == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode semantics; the Windows case is the deny-ACE test below")
@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root ignores the mode bits this test sets")
def test_an_existing_unwritable_state_root_is_refused_at_load(tmp_path: Path) -> None:
    """The half of `state_root` validation the trust walk's removal left open.

    `safe_directory` opens read-only and suppresses `FileExistsError`, so an
    existing directory that cannot be written loaded clean and failed at the
    first lease, report or log write, somewhere with far less context than
    here. This is function, not trust: it asks whether *this* process can create
    in the directory, not who else could."""
    path = write_config(tmp_path)
    root = Path(load_config(str(path)).state_root)
    root.chmod(0o500)
    try:
        with pytest.raises(ConfigError) as refused:
            load_config(str(path))
        assert refused.value.error_type == "unsafe_configured_path"
        assert refused.value.details["field"] == "state_root"
    finally:
        root.chmod(0o700)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL semantics")
def test_an_existing_undeniably_unwritable_windows_state_root_is_refused_at_load(tmp_path: Path) -> None:
    """The same on Windows, against a real deny ACE rather than a mode.

    A POSIX mode is not what Windows answers with, and neither is the ACL the
    removed walk used to read: what decides this is whether the create succeeds,
    which is what the probe asks."""
    path = write_config(tmp_path)
    root = Path(load_config(str(path)).state_root)
    # Only "add subdirectory". A broad write deny also stops the no-symlink walk
    # from opening the chain at all, which is a different refusal on a different
    # line; this leaves listing and traversal intact so the create is what fails.
    denied = subprocess.run(["icacls", str(root), "/deny", "*S-1-1-0:(OI)(CI)(AD)"], capture_output=True, text=True, check=False)
    if denied.returncode != 0:
        pytest.skip(f"could not set temporary test ACL: {denied.stderr}")
    try:
        try:
            (root / "probe-check").mkdir()
        except OSError:
            pass
        else:
            (root / "probe-check").rmdir()
            pytest.skip("the deny ACE did not take effect on this host")
        with pytest.raises(ConfigError) as refused:
            load_config(str(path))
        assert refused.value.error_type == "unsafe_configured_path"
        assert refused.value.details["field"] == "state_root"
    finally:
        subprocess.run(["icacls", str(root), "/remove:d", "*S-1-1-0"], capture_output=True, check=False)


def test_a_configuration_that_still_carries_the_removed_key_is_refused_by_name(tmp_path: Path) -> None:
    """Silently ignoring it would leave the key looking like it still selects a policy.

    0.8.0 was never released, so no file in the field carries `windows_path_trust`,
    which is why removing it cost no migration. A file that does carry it was
    written against a pre-release, and the refusal has to say what went and what
    took its place rather than report an unknown field.
    """
    path = write_config(tmp_path)
    path.write_text("windows_path_trust: permissive\n" + path.read_text(encoding="utf-8"), encoding="utf-8")

    with pytest.raises(ConfigError) as refused:
        load_config(str(path))

    details = refused.value.to_dict()
    assert details["error_type"] == "config_invalid"
    assert details["field"] == "windows_path_trust"
    assert "removed" in details["migration"]
    assert "config_status" in json.dumps(details["migration"]), "the refusal names what replaced it"


def test_the_loaded_configuration_carries_no_trust_mode(tmp_path: Path) -> None:
    """The key is gone from the object too, not only from the parser.

    A field left on `AgenticHILConfig` with nothing reading it is how a removed
    policy comes back as a default nobody chose.
    """
    config = load_config(str(write_config(tmp_path)))

    assert not hasattr(config, "windows_path_trust")
    assert "windows_path_trust" not in json.loads(config_schema_text())["properties"]


def test_the_suite_does_not_divert_its_own_scaffolding_into_the_real_profile(isolated_config_environment: Path) -> None:
    """Where the suite writes, which is not the operator's own configuration.

    `tests/conftest.py` and `tests/support.py` once diverted into the real Local
    AppData because the removed trust check refused the standard per-user Temp:
    the strongest single argument against that check was that the tool's own tests
    had to evade its rule. The launcher stays under the real home, because the
    MCP executable check still walks its parent chain.

    The sandbox itself sits in the system temp root and not beside `tmp_path`,
    which is the one thing `--basetemp` can move: pointed inside this clone, it
    used to put the isolated HOME under the working directory, and a home inside
    a project is what `agent-install` refuses. Where the suite writes is the
    suite's decision, not the command line's.
    """
    from conftest import ROOT, SANDBOX_ROOT
    from support import LAUNCHER_ROOT, REAL_HOME

    assert isolated_config_environment.parent.parent == SANDBOX_ROOT
    assert ROOT not in isolated_config_environment.parents
    assert LAUNCHER_ROOT.parent == REAL_HOME


def test_each_test_gets_temporary_storage_of_its_own(isolated_config_environment: Path) -> None:
    """The one directory every suite on this machine would otherwise share.

    Redirecting HOME is not isolation while temporary storage stays machine-wide.
    `tempfile` answers out of TMPDIR/TEMP/TMP, so a tool that asks the system for
    scratch space gets a directory two parallel suites both reach: the review
    loop's scratch root is named after the repository and the current second, and
    two runs that started together deleted each other's rounds out of it.

    Both halves are checked, because they fail apart: the variables are what a
    child process reads, and the module attribute is what this process reads,
    since `gettempdir` caches its first answer.
    """
    temporary = isolated_config_environment.parent / "tmp"

    assert [os.environ[name] for name in ("TMPDIR", "TEMP", "TMP")] == [str(temporary)] * 3
    assert Path(tempfile.gettempdir()) == temporary
    assert Path(tempfile.mkdtemp()).parent == temporary


def test_a_sandbox_root_is_swept_only_once_nobody_is_using_it() -> None:
    """The residue nothing else collects, and the suite beside it that must survive.

    A per-test sandbox Windows would not delete, because a detached child still
    held a lock file in it, outlives both finalizers, and the system temp root
    has no garbage collection of its own. Age is what tells residue from a live
    suite: a running session creates and removes a sandbox inside its root on
    every test, so only a root nothing has written to for hours is free.

    The two roots this plants carry the pid, because the directory they are
    planted in is the one place in this suite that is genuinely shared: the sweep
    is about the whole temp root, so it has to be asked about the whole temp
    root, and fixed names would have meant two suites on one machine -- an xdist
    worker and a second clone's run -- planting, ageing and deleting each other's
    fixtures. Every assertion below names one of this process's own entries, so
    what a neighbour leaves in `removed` is none of this test's business.
    """
    from conftest import SANDBOX_PREFIX, SANDBOX_ROOT, STALE_SANDBOX_AGE_S, sweep_stale_sandbox_roots

    stale = SANDBOX_ROOT.parent / f"{SANDBOX_PREFIX}test-stale-{os.getpid()}"
    fresh = SANDBOX_ROOT.parent / f"{SANDBOX_PREFIX}test-fresh-{os.getpid()}"
    for root in (stale, fresh):
        (root / "held").mkdir(parents=True, exist_ok=True)
    os.utime(stale, (time.time() - STALE_SANDBOX_AGE_S - 60,) * 2)
    try:
        removed = sweep_stale_sandbox_roots()

        assert stale in removed and not stale.exists()
        assert fresh not in removed and fresh.is_dir()
        # This session's own root is never a candidate, however long it has run.
        assert SANDBOX_ROOT not in removed
    finally:
        shutil.rmtree(fresh, ignore_errors=True)
        shutil.rmtree(stale, ignore_errors=True)


def test_a_launcher_is_swept_only_once_its_run_is_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The leftover of a killed run, and the three neighbours around it.

    The trusted launcher has to sit in the real home, and the finalizer that
    removes it only runs when a session ends on its own terms. A run that is
    killed or crashes leaves its directory behind under its own pid, so the
    leftovers accumulate one per interrupted run until somebody notices
    eighteen of them.

    What the sweep may take is decided by the pid in the name and nothing else,
    which is the whole of the risk: a suite running beside this one has a
    launcher of its own in the same home, and deleting it mid-run is the one
    injury a sweep of shared space can cause. So the four directories planted
    here are the four answers that question has. The live pid is a child still
    running, held open across the sweep rather than assumed alive. The dead one
    is a child that has already exited, so the liveness this asserts is the real
    one on both platforms, including the Windows handle wait that exists because
    `os.kill(pid, 0)` would answer by terminating the process it was asked
    about.

    The home is this test's own, because the sweep is about a shared directory
    and a fixture planted in the real one would be planting it beside every
    other suite on the machine.
    """
    import support

    home = tmp_path / "home"
    own = home / f"{support.LAUNCHER_PREFIX}{os.getpid()}"
    monkeypatch.setattr(support, "LAUNCHER_ROOT", own)
    alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()
        running = home / f"{support.LAUNCHER_PREFIX}{alive.pid}"
        dead = home / f"{support.LAUNCHER_PREFIX}{ended.pid}"
        unparsed = home / f"{support.LAUNCHER_PREFIX}not-a-pid"
        for root in (own, running, dead, unparsed):
            (root / "bin").mkdir(parents=True)
            (root / "bin" / "agentic-hil").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        removed = support.sweep_stale_launchers()

        assert removed == [dead]
        assert not dead.exists()
        # A parallel suite's launcher, and the reason every uncertain answer
        # counts as alive.
        assert running.is_dir()
        # Somebody else's directory that merely shares the prefix.
        assert unparsed.is_dir()
        # This session's own, which its own sweep must never take.
        assert own.is_dir()
    finally:
        alive.kill()
        alive.wait()


def test_a_launcher_the_sweep_cannot_remove_is_left_where_it_stands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A removal that fails is not this suite's business to report or to fail on.

    The home the launchers share is a real profile, and what sits in it beside
    this run's directory can be another user's leftover or one the platform will
    not let go of while something still holds a file inside it. Neither is a
    reason to end a suite before its first test, and neither may be counted as
    swept. Standing in for both here is the portable spelling of the same
    refusal: an entry with a dead run's name that `rmtree` will not take.
    """
    import support

    home = tmp_path / "home"
    own = home / f"{support.LAUNCHER_PREFIX}{os.getpid()}"
    monkeypatch.setattr(support, "LAUNCHER_ROOT", own)
    own.mkdir(parents=True)
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    refused = home / f"{support.LAUNCHER_PREFIX}{ended.pid}"
    refused.write_text("not a directory, and not this sweep's to remove\n", encoding="utf-8")

    assert support.sweep_stale_launchers() == []
    assert refused.is_file()


def test_a_test_that_undoes_its_own_monkeypatch_keeps_the_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one line that once aimed the whole suite at the operator's profile.

    `monkeypatch.undo()` reverts everything recorded on the test's own instance,
    and the HOME redirect used to be recorded there: a scratch test called it
    mid-run, the three CLI calls that followed resolved their user-level paths
    out of the real environment, and the `uninstall` among them removed all three
    installed agent skills and their MCP registrations from a live machine. The
    fixture keeps an instance of its own now, so a test's undo has nothing here
    to reach.

    That this test is reported as passing rather than as an escape is the other
    half of the proof: the guard wrapped around every test body asks the same
    question after this one returns.
    """
    from conftest import SANDBOX_ROOT
    from support import REAL_HOME

    monkeypatch.undo()

    assert Path.home() != REAL_HOME
    assert SANDBOX_ROOT in Path.home().parents


def test_a_test_pointed_back_at_the_real_home_is_failed_by_name(request: pytest.FixtureRequest) -> None:
    """What the guard says when a redirect is gone, and about which test.

    A suite that quietly writes into the real profile is worse than a suite that
    fails, so the failure has to name the test that arrived there: whoever reads
    it hours later has nothing else to go on. Reverting HOME is enough to reach
    `~/.claude.json` and the two skill directories beside it, and both variables
    are set because `Path.home()` reads USERPROFILE on Windows and HOME
    everywhere else.

    The redirect is put back inside the test body, not at teardown, because the
    guard checks this test too: a `monkeypatch` fixture would restore it after
    the check had already run and this test would report the escape it is here to
    describe.
    """
    from conftest import SandboxEscaped, assert_still_sandboxed, pytest_runtest_call
    from support import REAL_HOME

    with pytest.MonkeyPatch.context() as reverted:
        reverted.setenv("HOME", str(REAL_HOME))
        reverted.setenv("USERPROFILE", str(REAL_HOME))

        with pytest.raises(SandboxEscaped) as refused:
            next(pytest_runtest_call(request.node))

    assert request.node.nodeid in str(refused.value)
    assert str(REAL_HOME) in str(refused.value)
    assert "uninstalls from" in str(refused.value), "the message says what is at stake, not that an assertion failed"
    assert_still_sandboxed("with the redirect back in place")


def test_the_guard_watches_the_configuration_root_and_not_only_the_home() -> None:
    """HOME is not the only variable that decides where user-level files land.

    The authoritative configurations `agentic-hil init` writes, and the state
    root under them, are read out of `%APPDATA%` and `%LOCALAPPDATA%` on Windows
    and out of `$XDG_CONFIG_HOME` and `$XDG_STATE_HOME` on POSIX. A redirect that
    lost one of those while HOME stayed sandboxed would leave every home-shaped
    check looking correct while a project's policy file landed in the operator's
    own configuration directory.

    The value written here is the fallback the tool derives from the real home
    rather than whatever this machine's variable happens to say, because that
    fallback is a real user path on any profile and is therefore the one spelling
    this assertion can make on every machine the suite runs on.
    """
    from conftest import SandboxEscaped, assert_still_sandboxed
    from support import REAL_HOME

    variable, real_root = ("APPDATA", REAL_HOME / "AppData" / "Roaming") if os.name == "nt" else ("XDG_CONFIG_HOME", REAL_HOME / ".config")

    with pytest.MonkeyPatch.context() as reverted:
        reverted.setenv(variable, str(real_root))

        with pytest.raises(SandboxEscaped) as refused:
            assert_still_sandboxed("in this test")

    assert str(real_root / "agentic-hil") in str(refused.value)


def test_stdio_rejects_oversized_message_and_keeps_serving(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    oversized = '{"jsonrpc": "2.0", "id": 1, "method": "ping", "pad": "' + "x" * 5000 + '"}'
    ping = '{"jsonrpc": "2.0", "id": 2, "method": "ping"}'
    output = StringIO()

    exit_code = run_stdio_server(
        config,
        input_stream=StringIO(oversized + "\n" + ping + "\n"),
        output_stream=output,
        max_message_chars=1000,
    )

    assert exit_code == 0
    responses = [json.loads(line) for line in output.getvalue().splitlines()]
    assert len(responses) == 2
    assert responses[0]["error"]["code"] == -32600
    assert responses[1]["id"] == 2
    assert "result" in responses[1]


def test_empty_jsonrpc_batch_returns_invalid_request(tmp_path: Path) -> None:
    service = AgenticHILToolService(load_test_config(tmp_path))

    response = handle_mcp_message([], service)

    assert isinstance(response, dict)
    assert response["error"]["code"] == -32600


class FailingSerialHandle:
    """Serial handle whose reads fail like an unplugged device; is_open stays True (pyserial behavior)."""

    is_open = True
    in_waiting = 0

    def read(self, size: int) -> bytes:
        raise OSError("device disconnected")

    def close(self) -> None:
        pass


class RetryCloseSerialHandle:
    is_open = True
    in_waiting = 0

    def __init__(self) -> None:
        self.close_attempts = 0

    def read(self, size: int) -> bytes:
        return b""

    def close(self) -> None:
        self.close_attempts += 1
        if self.close_attempts == 1:
            raise OSError("port busy during close")
        self.is_open = False


class FailingCancelSerialHandle:
    is_open = True
    in_waiting = 0

    def __init__(self) -> None:
        self.close_attempts = 0

    def read(self, size: int) -> bytes:
        return b""

    def cancel_read(self) -> None:
        raise OSError("cancel failed")

    def close(self) -> None:
        self.close_attempts += 1
        self.is_open = False


def test_com_session_with_dead_reader_reports_not_active(tmp_path: Path) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    session = ComPortSession("dut", config.com_ports["dut"], FailingSerialHandle(), str(log_path))
    service.sessions["dut"] = session

    assert wait_until(lambda: session.reader_error is not None), "reader thread never recorded its error"

    result = service.read_bytes("dut", 16, 0.0)
    assert result["ok"] is False
    assert result["error_type"] == "session_not_active"
    assert result["reader_error"]["error_type"] == "serial_read_failed"
    assert service._session_is_active(session) is False


class ShortThenCompleteSerialHandle:
    """First write() call confirms fewer bytes than requested, pyserial's own
    documented behavior for a short write under a finite write_timeout,
    and the second call, made against exactly the remainder, finishes it."""

    is_open = True
    in_waiting = 0

    def __init__(self, short_by: int = 3) -> None:
        self.short_by = short_by
        self.writes: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.writes.append(bytes(data))
        if len(self.writes) == 1:
            return max(0, len(data) - self.short_by)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False


class ChronicallyShortSerialHandle:
    """Confirms only a few bytes per call, however many are asked for: a link
    that genuinely cannot keep up, as opposed to a one-off short return a
    retry recovers from."""

    is_open = True
    in_waiting = 0

    def __init__(self, chunk: int = 2) -> None:
        self.chunk = chunk
        self.writes: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.writes.append(bytes(data))
        return min(self.chunk, len(data))

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False


def test_com_write_retries_a_short_write_and_completes(tmp_path: Path) -> None:
    """pyserial's return value is read now, not discarded: a first call that
    confirms fewer bytes than asked for is retried against exactly its own
    remainder, and a write that recovers within the retry budget reports the
    honest, complete count.

    This fails before the fix in the one way that matters here: the old code
    called ``write()`` exactly once and never looked at what it returned, so
    ``handle.writes`` would hold a single, full-length entry instead of the
    short first attempt followed by its remainder.
    """
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-short-write-recovers.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = ShortThenCompleteSerialHandle(short_by=3)
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path), start_reader=False)
    service.sessions["dut"] = session

    result = service.write_bytes("dut", b"12345678")

    assert result["ok"] is True, result
    assert result["bytes_written"] == 8
    assert result["data"]["text"] == "12345678"
    # The short first return was retried against exactly its own remainder,
    # not resent from the top.
    assert handle.writes == [b"12345678", b"678"]


def test_com_write_that_stays_short_after_retry_records_event_without_quarantine(tmp_path: Path) -> None:
    """The bug this pins: the write path used to discard pyserial's return
    value and report ``bytes_written = len(data)`` regardless, so a write a
    finite ``write_timeout_s`` cut short still came back ``ok: true`` and
    claiming a whole write. A write that is still short after the bounded
    retry now fails honestly with the confirmed count, and, because the
    count is confirmed rather than unknown, the lease is treated the way
    quarantine narrowing (#216) treats a peripheral failure the next call
    proves nothing more about: the reason is recorded and the device goes
    back, rather than a standing quarantine an operator has to clear.
    """
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-short-write-exhausted.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = ChronicallyShortSerialHandle(chunk=2)
    lease = service.coordinator.acquire(uart_device(config, "dut"))
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path), lease, start_reader=False)
    service.sessions["dut"] = session

    try:
        result = service.write_bytes("dut", b"0123456789")

        assert result["ok"] is False, result
        assert result["error_type"] == "serial_write_incomplete"
        assert result["bytes_written"] == 8
        assert result["bytes_requested"] == 10
        assert result["data"]["text"] == "01234567"
        # Bounded: the initial attempt plus SHORT_WRITE_RETRY_LIMIT retries, and
        # not one call more even though the handle never stops confirming
        # progress.
        assert len(handle.writes) == 4
        # Confirmed, not unknown, so this is recorded rather than quarantined:
        # the lease is not held for it and the bench is not blocked.
        assert session.lease.state == "active"
        assert session.lease.cleanup_reasons() == []
        assert session.lease.reported_cleanup_reasons() == ["serial_write_incomplete"]
        assert service.coordinator.blocked is False
    finally:
        service.coordinator.close()


# A write on Linux is paced by the line's own rate. pyserial's POSIX write
# hands everything to the tty and then waits for room with a select bounded by
# write_timeout; when the select runs out it raises "Write timeout", although
# the tty may already hold every byte, and the count is lost. Over a
# pseudo-terminal whose far end had stopped reading, a 4096-byte write raised
# after one second and all of it reached the far end once it read again.


class TtyOutputQueue:
    """A tty's output queue as a paced write meets it.

    It takes what it has room for at once and makes room only as the line
    drains, ``drained`` bytes per wait; a queue whose line never drains answers
    every wait as a select that ran out. ``clock`` is advanced by what each wait
    is allowed, as a select that ran its time would.
    """

    def __init__(self, room: int, drained: int = 0, clock: FakeMonotonic | None = None) -> None:
        self.room = room
        self.drained = drained
        self.clock = clock
        self.queued = bytearray()
        self.offers: list[int] = []
        self.waits: list[float] = []

    def write_some(self, data: bytes) -> int:
        self.offers.append(len(data))
        taken = bytes(data[: self.room])
        self.room -= len(taken)
        self.queued += taken
        return len(taken)

    def wait_writable(self, timeout_s: float) -> bool:
        self.waits.append(timeout_s)
        if self.drained <= 0:
            if self.clock is not None:
                self.clock.now += timeout_s
            return False
        self.room += self.drained
        return True


class FakeMonotonic:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.parametrize(
    ("baudrate", "bytesize", "parity", "stopbits", "timeout_s", "allowance"),
    [
        pytest.param(9600, 8, "N", 1, 1.0, 960, id="9600-8N1"),
        pytest.param(1200, 8, "N", 1, 1.0, 120, id="1200-8N1"),
        pytest.param(115200, 8, "N", 1, 1.0, 4096, id="115200-8N1-whole-payload"),
        pytest.param(9600, 8, "E", 2, 1.0, 800, id="9600-8E2"),
        pytest.param(9600, 7, "O", 1, 0.5, 480, id="9600-7O1-half-second"),
    ],
)
def test_the_line_is_handed_what_it_carries_within_write_timeout_s_at_its_framing(
    baudrate: int, bytesize: int, parity: str, stopbits: float, timeout_s: float, allowance: int
) -> None:
    """A character is a start bit, its data bits, a parity bit unless parity
    is none, and its stop bits, so a line at ``baudrate`` carries
    ``baudrate / frame`` characters a second, and a write hands it no more than
    ``write_timeout_s`` worth of them, nor more than the payload."""
    handle = SimpleNamespace(baudrate=baudrate, bytesize=bytesize, parity=parity, stopbits=stopbits)

    assert comports._line_allowance(handle, 4096, timeout_s) == allowance


def test_a_handle_that_names_no_framing_is_paced_as_eight_n_one() -> None:
    """The product never sets the framing, so pyserial's 8N1 is what every entry runs at."""
    assert comports._line_allowance(SimpleNamespace(baudrate=9600), 4096, 1.0) == 960


def test_the_paced_write_hands_over_the_allowance_and_not_one_byte_more() -> None:
    """A queue with room for the whole payload still gets only the allowance:
    the rest would not reach the line within write_timeout_s, so it is not
    handed to the kernel at all, and the count returned is exactly what was."""
    data = bytes(range(256)) * 16
    queue = TtyOutputQueue(room=4096)

    sent = comports._paced_write(queue, data, 1.0, 960)

    assert sent == 960
    assert bytes(queue.queued) == data[:960]
    assert queue.offers == [960]
    assert queue.waits == []


def test_the_paced_write_keeps_handing_over_as_the_queue_makes_room() -> None:
    """A queue smaller than the allowance is filled, waited on and filled again
    until the allowance is in, each offer exactly the part not yet taken."""
    data = b"".join(f"{number:06d} {'.' * 55}\r\n".encode("ascii") for number in range(64))
    queue = TtyOutputQueue(room=100, drained=300)

    sent = comports._paced_write(queue, data, 1.0, 960)

    assert sent == 960
    assert bytes(queue.queued) == data[:960]
    assert queue.offers == [960, 860, 560, 260]
    assert len(queue.waits) == 3


def test_the_paced_write_on_a_line_that_stops_draining_returns_what_went_in_at_the_deadline() -> None:
    """A line that never drains (a peer that stopped reading, flow control held)
    takes what its queue had room for; the wait for more room runs the rest of
    write_timeout_s out, and what went in is the count, exact."""
    clock = FakeMonotonic()
    data = b"7" * 4096
    queue = TtyOutputQueue(room=300, clock=clock)

    sent = comports._paced_write(queue, data, 1.0, 4096, clock=clock)

    assert sent == 300
    assert bytes(queue.queued) == data[:300]
    assert queue.waits == [1.0]


def test_the_paced_write_ends_at_the_deadline_whatever_the_wait_answers() -> None:
    """A queue that answers every wait as writable and then takes nothing does
    not hold the write past write_timeout_s."""
    clock = FakeMonotonic()

    class WritableButFull(TtyOutputQueue):
        def wait_writable(self, timeout_s: float) -> bool:
            self.waits.append(timeout_s)
            clock.now += 0.25
            return True

    queue = WritableButFull(room=0)

    sent = comports._paced_write(queue, b"PING\r\n", 1.0, 6, clock=clock)

    assert sent == 0
    assert queue.waits == [1.0, 0.75, 0.5, 0.25]


def test_a_handle_that_is_not_a_posix_serial_port_is_not_paced() -> None:
    assert comports._posix_line(SimpleNamespace(fd=3, baudrate=9600)) is None
    assert comports._posix_line(ChronicallyShortSerialHandle()) is None


class PacedSerialHandle:
    """A pyserial handle on a Linux tty, as far as the write path reads it.

    ``write`` is recorded so a test can see it is not what carried the bytes:
    the paced write puts them on the descriptor itself. ``flush`` is recorded
    because it is what waits until the bytes handed over have left the line.
    """

    is_open = True
    in_waiting = 0
    bytesize = 8
    parity = "N"
    stopbits = 1

    def __init__(self, baudrate: int) -> None:
        self.baudrate = baudrate
        self.writes: list[bytes] = []
        self.flushes = 0

    def write(self, data: bytes) -> int:
        self.writes.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        self.flushes += 1

    def close(self) -> None:
        self.is_open = False


def paced_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, baudrate: int, queue: TtyOutputQueue, write_timeout_s: float = 1.0) -> tuple[ComPortService, ComPortSession, PacedSerialHandle]:
    config = load_test_config(tmp_path, com_ports_yaml=f'com_ports:\n  dut:\n    device: "/dev/ttyAGENTIC_HILTEST"\n    baudrate: {baudrate}\n    write_timeout_s: {write_timeout_s}\n')
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-paced.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = PacedSerialHandle(baudrate)
    monkeypatch.setattr(comports, "_posix_line", lambda serial_handle: queue if serial_handle is handle else None)
    lease = service.coordinator.acquire(uart_device(config, "dut"))
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path), lease, start_reader=False)
    service.sessions["dut"] = session
    return service, session, handle


def test_a_write_longer_than_the_line_carries_in_write_timeout_s_is_short_by_exactly_what_was_not_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The answer for a payload the line cannot carry in time, in the product's
    own words: "COM port write was short: N of M byte(s) reached the line", with
    the first likely cause "configured write_timeout_s is too short for this
    payload size and baudrate". At 9600 baud and the default one second that is
    960 of 4096 bytes: those are handed over and drained, the rest is never sent,
    and because the count is confirmed the lease is recorded, not quarantined."""
    queue = TtyOutputQueue(room=4096)
    service, session, handle = paced_session(tmp_path, monkeypatch, 9600, queue)
    data = b"".join(f"{number:06d} {'.' * 55}\r\n".encode("ascii") for number in range(64))
    try:
        result = service.write_bytes("dut", data)

        assert result["ok"] is False, result
        assert result["error_type"] == "serial_write_incomplete"
        assert result["summary"].startswith("COM port write was short: 960 of 4096 byte(s) reached the line")
        assert result["likely_causes"][0] == "configured write_timeout_s is too short for this payload size and baudrate"
        assert (result["bytes_written"], result["bytes_requested"]) == (960, 4096)
        assert result["data"]["text"] == data[:960].decode("ascii")
        assert (result["side_effect_committed"], result["side_effect_status"], result["retry_safe"]) == (True, "committed", False)
        assert result.get("quarantined") is not True
        assert bytes(queue.queued) == data[:960]
        assert handle.writes == []
        assert handle.flushes == 1
        assert session.lease.state == "active"
        assert session.lease.cleanup_reasons() == []
        assert session.lease.reported_cleanup_reasons() == ["serial_write_incomplete"]
        assert service.coordinator.blocked is False
    finally:
        service.coordinator.close()


def test_a_write_the_line_carries_in_time_is_written_whole_by_the_paced_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = TtyOutputQueue(room=4096)
    service, _session, handle = paced_session(tmp_path, monkeypatch, 9600, queue)
    try:
        result = service.write_bytes("dut", b"PING\r\n")

        assert result["ok"] is True, result
        assert result["bytes_written"] == 6
        assert bytes(queue.queued) == b"PING\r\n"
        assert handle.writes == []
        assert handle.flushes == 1
    finally:
        service.coordinator.close()


def test_a_write_timeout_of_zero_is_left_to_the_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """write_timeout_s 0 means "hand over what the driver takes at once", which
    pyserial's own write already answers with its count, so nothing is paced."""
    queue = TtyOutputQueue(room=4096)
    service, _session, handle = paced_session(tmp_path, monkeypatch, 9600, queue, write_timeout_s=0)
    try:
        result = service.write_bytes("dut", b"PING\r\n")

        assert result["ok"] is True, result
        assert handle.writes == [b"PING\r\n"]
        assert bytes(queue.queued) == b""
    finally:
        service.coordinator.close()


class AnswersDuringTheWriteSerialHandle:
    """A target whose answer is on the line before the write that asked returns.

    This is the ordering a reactor plan produces at every send-then-match step,
    and it is the one the session log used to record backwards. The reader is
    parked on empty reads until `write` puts the answer there; `read` then hands
    it over and records that the reader is now holding an answer that arrived
    while the write is still in flight. `write` waits for that before it returns,
    so the answer is provably in the reader's hands mid-write rather than whenever
    the scheduler got round to it.

    The pause before returning is what leaves the ordering to the fix rather than
    to the machine. The receive is now serialised against the writer, so the
    reader cannot commit that answer to the log until the write has appended its
    `tx` and released the audit lock: the `tx` entry is in the file first however
    the two threads are scheduled, and a build that broke that serialisation would
    let the reader's line reach the file during the pause and land first.
    """

    is_open = True
    in_waiting = 0

    def __init__(self, answer: bytes = b"ready\n") -> None:
        self.answer = answer
        self.answered = False
        self.writes: list[bytes] = []
        self.answer_on_the_line = threading.Event()
        self.reader_took_answer = threading.Event()
        self.reader_arrived = False

    def read(self, size: int) -> bytes:
        if self.answered or not self.answer_on_the_line.wait(POLL_INTERVAL_S):
            return b""
        self.answered = True
        # Announced here, off the line and before the reader reaches the audit
        # lock: the reader is holding an answer that arrived while the write is
        # still in flight, which is exactly the ordering being pinned.
        self.reader_took_answer.set()
        return self.answer

    def write(self, data: bytes) -> int:
        self.writes.append(bytes(data))
        self.answer_on_the_line.set()
        self.reader_arrived = self.reader_took_answer.wait(wait_bound())
        time.sleep(0.05)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False


def log_entries(log_path: Path) -> list[dict]:
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_com_write_logs_the_command_before_the_answer_it_provoked(tmp_path: Path) -> None:
    """The bug this pins: the reader thread and the write path appended to the
    session log independently, so the file's line order was the order two
    threads reached it rather than the order the events happened in. A target
    that answers while the write is still in flight, which is what every
    command a plan sends does, put its `rx` entry in the file ahead of the `tx`
    entry for the command that caused it, and a log read top to bottom showed a
    board replying before it was asked. Those lines are the evidence a plan
    leaves behind, and validation's recovery item is checked against them, so
    an out-of-order log is read wrong or has to be re-sorted before it can be
    read at all.

    Both halves of the invariant are pinned here: the `tx` entry is in the file
    ahead of the `rx` it provoked, and the timestamps the entries carry are in
    the same order as the lines, because the timestamp is now taken inside the
    same section as the append rather than before a canonical mirror another
    thread can append across.
    """
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-log-order.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = AnswersDuringTheWriteSerialHandle()
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path), start_reader=False)
    service.sessions["dut"] = session

    session.start_reader()
    reader = session.reader
    assert reader is not None
    try:
        result = service.write_bytes("dut", b"version\n")

        assert result["ok"] is True, result
        assert handle.reader_arrived, "the answer never reached the reader while the write was in flight"
        assert wait_until(lambda: len(log_entries(log_path)) == 2), log_entries(log_path)
    finally:
        session.active = False
        reader.join(wait_bound())
    assert not reader.is_alive(), "reader thread never finished"

    entries = log_entries(log_path)
    assert [entry.get("direction") for entry in entries] == ["tx", "rx"], entries
    assert entries[0]["text"] == "version\n"
    assert entries[1]["text"] == "ready\n"
    # The line order is the timestamp order, so a reader who follows the lines
    # and one who sorts by `time` read the same session.
    assert [entry["time"] for entry in entries] == sorted(entry["time"] for entry in entries), entries


class SpontaneousBootSerialHandle:
    """A target that puts one line on the wire on its own, then goes quiet.

    No write provoked it: the message is unsolicited feedback (a board that
    reset and printed its banner), which the reader picks up before any command
    is sent. It is the input this session's write path must not be logged ahead
    of."""

    is_open = True
    in_waiting = 0

    def __init__(self, message: bytes = b"boot\n") -> None:
        self.message = message
        self.sent = False
        self.writes: list[bytes] = []

    def read(self, size: int) -> bytes:
        if self.sent:
            return b""
        self.sent = True
        return self.message

    def write(self, data: bytes) -> int:
        self.writes.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False


def test_com_input_read_before_a_concurrent_write_is_logged_before_it(tmp_path: Path) -> None:
    """Review round 0, finding 3: the inverse of the case above. Input the reader
    has already pulled off the line and buffered must be on the log ahead of a
    command sent afterwards, not behind it.

    The reader used to buffer received bytes under `io_lock`, drop that lock, and
    only then reach for `audit_lock` at its append. A `write` starting in that gap
    could take `audit_lock`, transmit a later command and append its `tx` first,
    so the log showed the command ahead of input that had already arrived. Here a
    spontaneous `boot` is read and, while the reader is at the log with it, a
    later `version` command is sent: the reader now holds `audit_lock` from before
    it buffers until after its `rx` entry, so the write waits and `boot` is logged
    first however the two threads are scheduled."""
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-log-inverse.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = SpontaneousBootSerialHandle()
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path), start_reader=False)
    service.sessions["dut"] = session

    reader_at_rx = threading.Event()
    write_done = threading.Event()
    session_append = session.append_audit

    def announce_rx(event, event_config=None):
        if event.get("direction") == "rx":
            # The reader has `boot` off the line and is at the log with it. Release
            # the later command and give it a moment to reach the audit lock: on a
            # build that does not serialise the reader's receive against the writer,
            # the command takes the lock here and its `tx` lands ahead of this `rx`.
            # On the serialised build the reader already holds the lock, so the
            # write waits and this bounded pause simply expires.
            reader_at_rx.set()
            write_done.wait(scaled_time_bound(0.2))
        return session_append(event, event_config)

    session.append_audit = announce_rx  # type: ignore[method-assign]

    def send_later_command() -> None:
        reader_at_rx.wait(wait_bound())
        service.write_bytes("dut", b"version\n")
        write_done.set()

    writer = threading.Thread(target=send_later_command)
    writer.start()
    session.start_reader()
    reader = session.reader
    assert reader is not None
    try:
        assert wait_until(lambda: log_path.exists() and len(log_entries(log_path)) == 2), log_path.exists() and log_entries(log_path)
    finally:
        write_done.set()
        session.active = False
        reader.join(wait_bound())
        writer.join(wait_bound())
    assert not reader.is_alive(), "reader thread never finished"

    entries = log_entries(log_path)
    # The input that was already received is first, the later command second.
    assert [entry.get("direction") for entry in entries] == ["rx", "tx"], entries
    assert entries[0]["text"] == "boot\n"
    assert entries[1]["text"] == "version\n"
    # And the line order is the timestamp order, as for the provoked case above.
    assert [entry["time"] for entry in entries] == sorted(entry["time"] for entry in entries), entries


class TtyInputSerialHandle:
    """A line that keeps delivering whether or not anyone reads it, into a
    receive buffer of fixed size, as a tty's is: what arrives while that buffer
    is full is lost before the session ever sees it, and nothing on the session
    side counts it."""

    is_open = True

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self.waiting = bytearray()
        self.lost = 0
        self.guard = threading.Lock()
        self.writes: list[bytes] = []

    def deliver(self, data: bytes) -> None:
        with self.guard:
            room = self.capacity - len(self.waiting)
            self.waiting.extend(data[:room])
            self.lost += max(0, len(data) - room)

    @property
    def in_waiting(self) -> int:
        with self.guard:
            return len(self.waiting)

    def read(self, size: int) -> bytes:
        with self.guard:
            data = bytes(self.waiting[:size])
            del self.waiting[:size]
        return data

    def write(self, data: bytes) -> int:
        self.writes.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False


def test_com_reader_keeps_draining_the_port_while_its_log_entry_is_written(tmp_path: Path) -> None:
    """#578: the reader stopped draining the port for as long as it took to
    write each log line. Every append ends in an fsync, which on a loaded host
    takes long enough for a board that transmits without pause to fill the
    port's receive buffer, and what arrived then was lost before it reached the
    session, where `overflow_bytes` never counted it.

    Here the log entry for the first input is held while the line delivers
    several receive buffers' worth more. The port has to keep being drained
    meanwhile, and once the entry goes through, the log holds every byte in the
    order it arrived and nothing was dropped anywhere."""
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-drain-while-logging.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = TtyInputSerialHandle(capacity=64)
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path), start_reader=False)

    at_log = threading.Event()
    released = threading.Event()
    session_append = session.append_audit

    def held_rx(event, event_config=None):
        if event.get("direction") == "rx":
            at_log.set()
            released.wait(wait_bound())
        return session_append(event, event_config)

    session.append_audit = held_rx  # type: ignore[method-assign]

    stream = bytes(range(256)) * 2
    session.start_reader()
    reader = session.reader
    assert reader is not None
    try:
        handle.deliver(stream[:16])
        assert at_log.wait(wait_bound()), "reader never reached the log with the first input"
        for start in range(16, len(stream), handle.capacity):
            handle.deliver(stream[start : start + handle.capacity])
            assert wait_until(lambda: handle.in_waiting == 0), "the port stopped being drained while a log entry was written"
    finally:
        released.set()
        session.active = False
        reader.join(wait_bound())
    assert not reader.is_alive(), "reader thread never finished"

    assert handle.lost == 0
    assert session.overflow_bytes == 0
    assert bytes(session.buffer) == stream
    logged = b"".join(bytes.fromhex(entry["hex"]) for entry in log_entries(log_path) if entry.get("direction") == "rx")
    assert logged == stream


def test_com_input_the_log_has_not_reached_is_logged_before_a_later_write(tmp_path: Path) -> None:
    """#578, the order half. With the port drained apart from the log, input
    can be received and buffered before its entry is written, and a write can
    reach the log in that window. The input arrived first, so it is logged
    first: the write path records what is still waiting before its own
    stimulus, rather than leaving it to land behind the `tx` entry.

    Only the drain runs here, so nothing but the write path can log the boot
    line, and the order below is the write path's alone."""
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-pending-before-write.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = SpontaneousBootSerialHandle()
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path), start_reader=False)
    service.sessions["dut"] = session

    drain = threading.Thread(target=session._drain_loop)
    drain.start()
    try:
        assert wait_until(lambda: bytes(session.buffer) == b"boot\n"), "drain never buffered the boot line"
        assert not log_path.exists() or not log_entries(log_path), "only the write path may log in this test"
        result = service.write_bytes("dut", b"version\n")
    finally:
        session.active = False
        drain.join(wait_bound())
    assert not drain.is_alive(), "drain thread never finished"

    assert result["ok"] is True, result
    entries = log_entries(log_path)
    assert [(entry.get("direction"), entry.get("text")) for entry in entries] == [("rx", "boot\n"), ("tx", "version\n")], entries


class AcceptingSerialHandle:
    """Takes every write whole and never answers."""

    is_open = True
    in_waiting = 0

    def __init__(self) -> None:
        self.writes: list[bytes] = []

    def read(self, size: int) -> bytes:
        return b""

    def write(self, data: bytes) -> int:
        self.writes.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.is_open = False


def test_com_write_whose_tx_entry_cannot_be_written_still_quarantines(tmp_path: Path) -> None:
    """Serialising the log changed when a line is written, never whether, and
    an unwritable log still means what it always did. The bytes went out and
    the entry recording them did not, which is a committed effect with no audit
    behind it: the result carries the audit failure, the session is
    audit-broken, and the port is held for cleanup instead of being handed to
    the next call."""
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    # A directory, so the append cannot be written.
    log_path = tmp_path / ".agentic-hil" / "logs"
    log_path.mkdir(parents=True, exist_ok=True)
    handle = AcceptingSerialHandle()
    lease = service.coordinator.acquire(uart_device(config, "dut"))
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path), lease, start_reader=False)
    service.sessions["dut"] = session

    try:
        result = service.write_bytes("dut", b"version\n")

        assert handle.writes == [b"version\n"]
        assert result["audit_ok"] is False, result
        assert overall_success(result) is False
        assert result["audit_error"]["backend_error"]
        assert session.audit_broken is True
        assert session.lease.state == "cleanup_required"
        assert service._active_session("dut", "com_write")["error_type"] == "resource_quarantined"
    finally:
        service.coordinator.close()


class DyingMidReadSerialHandle:
    """Answers a few empty reads, proving the session was genuinely alive
    when the wait started, then fails like a device unplugged while
    `com_read` was still waiting on it."""

    is_open = True
    in_waiting = 0

    def __init__(self, healthy_reads: int = 5) -> None:
        self.healthy_reads = healthy_reads
        self.calls = 0

    def read(self, size: int) -> bytes:
        self.calls += 1
        if self.calls > self.healthy_reads:
            raise OSError("device disconnected mid-read")
        return b""

    def close(self) -> None:
        self.is_open = False


class DataThenDiesSerialHandle:
    """Delivers one chunk of real data, then fails like a device that was
    unplugged right after: used to prove a read that got real bytes stays a
    success even though the session goes on to record a reader_error."""

    is_open = True
    in_waiting = 0

    def __init__(self) -> None:
        self.calls = 0

    def read(self, size: int) -> bytes:
        self.calls += 1
        if self.calls == 1:
            return b"ok\n"
        raise OSError("device disconnected after delivering data")

    def close(self) -> None:
        self.is_open = False


class DataThenDiesOnCueSerialHandle:
    """Delivers one chunk of real data and then holds the reader still until
    the test releases it, so a read can be made while the bytes are buffered
    and the reader is provably alive rather than in a race with it.

    ``buffered`` is set from inside the second read, which the reader reaches
    only after the first chunk has been put in the session buffer and audited.
    """

    is_open = True
    in_waiting = 0

    def __init__(self) -> None:
        self.calls = 0
        self.buffered = threading.Event()
        self.may_die = threading.Event()

    def read(self, size: int) -> bytes:
        self.calls += 1
        if self.calls == 1:
            return b"ok\n"
        self.buffered.set()
        self.may_die.wait(wait_bound())
        raise OSError("device disconnected after delivering data")

    def close(self) -> None:
        self.is_open = False


def test_com_read_reports_failure_when_reader_dies_mid_wait(tmp_path: Path) -> None:
    """The bug this pins: a reader that dies while `com_read` is inside its
    wait loop used to exit that loop into the same result as no feedback at
    all, ``{"ok": true, ..., "summary": "No COM port feedback was
    available."}``, with the reader's own error present only as a nested
    ``reader_error`` that ``overall_success`` never inspects. A reader that
    died partway through the wait is a failed read, not an empty successful
    one, and it now refuses the same way a read against an already-dead
    session does.
    """
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-mid-wait-death.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = DyingMidReadSerialHandle(healthy_reads=5)
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path))
    service.sessions["dut"] = session

    # The reader must still be alive when the call is made, or this would
    # only exercise the pre-existing pre-check in `_active_session` (see
    # test_com_session_with_dead_reader_reports_not_active above) instead of
    # the wait loop this test targets.
    assert session.reader_error is None

    result = service.read_bytes("dut", 16, 2.0)

    assert result["ok"] is False, result
    assert overall_success(result) is False
    assert result["error_type"] == "session_not_active"
    assert result["reader_error"]["error_type"] == "serial_read_failed"
    assert result["summary"] != "No COM port feedback was available."
    assert wait_until(lambda: session.reader_error is not None)


def test_com_read_keeps_real_data_a_success_even_if_the_reader_later_dies(tmp_path: Path) -> None:
    """The fix is scoped to an empty read: a call that did retrieve real
    bytes before the reader went on to fail stays a success, with the
    reader's error still there for the next call to see.

    The ordering is now forced instead of raced for. The handle delivers its
    chunk and then holds the reader inside its next read until this test lets
    go, so the reader is provably alive when the read is made and provably
    dead when the follow-up read asks again. The other ordering, where the
    reader is already dead when the call arrives, is pinned by
    test_com_read_hands_out_bytes_the_reader_buffered_before_it_died.
    """
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-data-then-dies.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = DataThenDiesOnCueSerialHandle()
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path))
    service.sessions["dut"] = session
    reader = session.reader
    assert reader is not None

    assert handle.buffered.wait(wait_bound()), "reader never came back for a second read"
    assert session.reader_error is None

    result = service.read_bytes("dut", 16, 2.0)

    assert result["ok"] is True, result
    assert overall_success(result) is True
    assert result["bytes_read"] == 3
    assert result["data"]["text"] == "ok\n"
    # Handed over rather than copied: the session buffer no longer holds them.
    assert result["buffer_remaining_bytes"] == 0

    handle.may_die.set()
    reader.join(wait_bound())
    assert not reader.is_alive(), "reader thread never finished"

    later = service.read_bytes("dut", 16, 0.0)

    assert later["ok"] is False, later
    assert later["error_type"] == "session_not_active"
    assert later["reader_error"]["error_type"] == "serial_read_failed"


def test_com_read_hands_out_bytes_the_reader_buffered_before_it_died(tmp_path: Path) -> None:
    """The bug this pins: which side of the read the reader's death landed on
    decided whether real bytes were handed over at all. A death observed
    before the call looked, which a slow runner or a fast reader produces,
    made `com_read` answer `session_not_active`, and the bytes the reader had
    already pulled off the line went with the refusal. That refusal was right
    about the reader and wrong about the bytes: a read that finds the reader
    dead now drains what it buffered and answers with those bytes, the
    reader's error nested beside them, in the shape the call already used when
    the death arrived after the read instead of before it.

    The reader is run to completion in this thread before the read, so the
    ordering is the state of the session rather than a race for it.
    """
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-dead-reader-buffered.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    session = ComPortSession("dut", config.com_ports["dut"], DataThenDiesSerialHandle(), str(log_path), start_reader=False)
    service.sessions["dut"] = session

    session._reader_loop()

    assert bytes(session.buffer) == b"ok\n"
    assert session.reader_error is not None
    assert service._session_is_active(session) is False

    result = service.read_bytes("dut", 16, 0.0)

    assert result["ok"] is True, result
    assert overall_success(result) is True
    assert result["bytes_read"] == 3
    assert result["data"]["text"] == "ok\n"
    assert result["reader_error"]["error_type"] == "serial_read_failed"
    assert result["buffer_remaining_bytes"] == 0
    # Handed over once, not served again: with the buffer empty, the dead
    # reader is the whole answer.
    again = service.read_bytes("dut", 16, 0.0)
    assert again["ok"] is False, again
    assert again["error_type"] == "session_not_active"


def test_com_read_refuses_a_dead_reader_that_buffered_nothing(tmp_path: Path) -> None:
    """The other half of that ordering: draining what a dead reader left is
    no licence to call an empty read a success. A session whose reader died
    without buffering anything still answers `session_not_active` with the
    reader's error nested, and carries no data field to mistake for
    feedback."""
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-dead-reader-empty.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    session = ComPortSession("dut", config.com_ports["dut"], FailingSerialHandle(), str(log_path), start_reader=False)
    service.sessions["dut"] = session

    session._reader_loop()

    assert not session.buffer
    assert session.reader_error is not None

    result = service.read_bytes("dut", 16, 0.0)

    assert result["ok"] is False, result
    assert overall_success(result) is False
    assert result["error_type"] == "session_not_active"
    assert result["reader_error"]["error_type"] == "serial_read_failed"
    assert "data" not in result


def test_com_read_does_not_drain_a_quarantined_session(tmp_path: Path) -> None:
    """The drain reaches past a dead reader and no further: a session that
    needs cleanup keeps its quarantine, and its buffer with it. The reader
    here could not write its audit line, which is a broken audit as well as a
    stopped reader, and an audit nobody could write is the last thing a
    hand-over of the same bytes may talk past."""
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    # A directory, so the reader's audit append cannot be written.
    log_path = tmp_path / ".agentic-hil" / "logs"
    log_path.mkdir(parents=True, exist_ok=True)
    session = ComPortSession("dut", config.com_ports["dut"], DataThenDiesSerialHandle(), str(log_path), start_reader=False)
    service.sessions["dut"] = session

    session._reader_loop()

    assert bytes(session.buffer) == b"ok\n"
    assert session.audit_broken is True

    result = service.read_bytes("dut", 16, 0.0)

    assert result["ok"] is False, result
    assert result["error_type"] == "resource_quarantined"
    assert result["cleanup_required"] is True
    # What was refused was not also consumed.
    assert bytes(session.buffer) == b"ok\n"


def test_com_read_does_not_drain_a_session_whose_reader_never_failed(tmp_path: Path) -> None:
    """The drain answers for a reader that died and for nothing else. A
    session that is inactive for some other reason, here a handle reporting
    itself closed while no reader ever recorded an error, is refused exactly
    as it always was, and whatever it still holds stays held."""
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-closed-handle.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = FailingSerialHandle()
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path), start_reader=False)
    # What a reader leaves behind, without the reader ever having failed.
    session.buffer.extend(b"ok\n")
    handle.is_open = False
    service.sessions["dut"] = session

    result = service.read_bytes("dut", 16, 0.0)

    assert result["ok"] is False, result
    assert result["error_type"] == "session_not_active"
    assert session.reader_error is None
    assert bytes(session.buffer) == b"ok\n"


def test_com_session_stop_retains_session_when_close_fails_for_retry(tmp_path: Path) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-close.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = RetryCloseSerialHandle()
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path))
    service.sessions["dut"] = session

    first = service.session_stop("dut")
    second = service.session_stop("dut")

    assert first["ok"] is False
    assert first["error_type"] == "com_port_close_failed"
    assert second["ok"] is True
    assert handle.close_attempts == 2
    assert "dut" not in service.sessions


def test_com_session_stop_attempts_close_after_cancel_failure(tmp_path: Path) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    log_path = tmp_path / ".agentic-hil" / "logs" / "test-com-cancel.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = FailingCancelSerialHandle()
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(log_path), start_reader=False)
    service.sessions["dut"] = session

    result = service.session_stop("dut")

    assert result["error_type"] == "com_port_close_failed"
    # The stop failed and the failure is the answer. It records the reason,
    # gives the port back, and holds nothing: a handle that is really stuck is
    # refused by the operating system at the next open, and one that is not
    # simply opens, which is the proof this reason was waiting for.
    assert service.sessions["dut"].lease.state == "active"
    assert handle.close_attempts == 1


def test_com_session_stop_lets_disconnecting_read_consume_cancel_before_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class DisconnectingHandle:
        is_open = True
        in_waiting = 0
        cancel_pending = False

        def __init__(self) -> None:
            self.reading = threading.Event()
            self.resume_read = threading.Event()
            self.release_stuck_read = threading.Event()

        def read(self, size: int) -> bytes:
            self.reading.set()
            self.resume_read.wait()
            if self.cancel_pending:
                return b""
            self.release_stuck_read.wait()
            return b""

        def cancel_read(self) -> None:
            self.cancel_pending = True

        def close(self) -> None:
            # Closing the cancellation pipe discards a wakeup the read has yet to consume.
            self.cancel_pending = False
            self.is_open = False

    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    handle = DisconnectingHandle()
    session = ComPortSession("dut", config.com_ports["dut"], handle, str(tmp_path / "com.jsonl"))
    service.sessions["dut"] = session
    reader = session.reader
    assert reader is not None
    join = reader.join

    def join_after_resuming_read(timeout: float | None = None) -> None:
        # Schedule the pending read when the stop first waits for the reader.
        handle.resume_read.set()
        join(timeout)

    monkeypatch.setattr(reader, "join", join_after_resuming_read)
    try:
        assert handle.reading.wait(wait_bound())
        result = service.session_stop("dut")

        assert result["ok"] is True, result
        assert handle.is_open is False
        assert not reader.is_alive()
        assert "dut" not in service.sessions
    finally:
        handle.release_stuck_read.set()
        handle.resume_read.set()
        join(wait_bound())
        service.close()


def test_com_open_failure_without_cleanup_confirmation_quarantines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An open that got far enough to leave something behind still quarantines.

    The stub says so the way the backend does: it marks contact as unproven,
    which is what an open that may have left a handle on the device records. A
    stub that touched the marker not at all would be describing an open that
    never happened, and would rightly be refused instead."""
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)

    def partial_open(port_id, port_config, log_path, lease, contact):
        contact.record_unproven("test_partial_open")
        return {"ok": False, "tool": "com_session_start", "port_id": "dut", "error_type": "com_port_open_failed", "summary": "partial open unknown"}

    monkeypatch.setattr(service, "_open_serial", partial_open)
    try:
        result = service.session_start("dut")

        # Recorded and released rather than held: the open failed and its own
        # teardown could not be confirmed, which the next open settles either
        # way. The reason and its remediation still travel with the refusal.
        assert result["cleanup_reasons"] == ["com_open_cleanup_unconfirmed"]
        assert result["lease_state"] == "released"
        assert service.coordinator.blocked is False
    finally:
        service.close()


def test_com_open_failure_with_confirmed_cleanup_releases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    monkeypatch.setattr(service, "_open_serial", lambda *args: {"ok": False, "tool": "com_session_start", "port_id": "dut", "error_type": "com_port_open_failed", "summary": "open rolled back", "cleanup_confirmed": True})

    result = service.session_start("dut")

    assert result["cleanup_confirmed"] is True
    assert result["lease_state"] == "released"
    assert result.get("cleanup_required") is not True


def test_com_reader_start_failure_reports_before_lease_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    handle = SimpleNamespace(is_open=True, in_waiting=0, close=lambda: setattr(handle, "is_open", False))

    def opened(port_id, port_config, log_path, lease, contact):
        session = ComPortSession(port_id, port_config, handle, log_path, lease, start_reader=False, contact=contact)
        session.start_reader = lambda: (_ for _ in ()).throw(RuntimeError("thread failed"))
        return {"ok": True, "session": session}

    monkeypatch.setattr(service, "_open_serial", opened)
    result = service.session_start("dut")

    assert result["error_type"] == "com_reader_start_failed"
    assert result["lease_state"] == "released"
    # The persisted report must prove the SAME terminal lease_state it returned;
    # the action-time snapshot is no longer left behind under report_path.
    assert read_last_report(config)["lease_state"] == "released"
    assert result["report_path"] == read_last_report(config)["report_path"]
    assert service.sessions == {}


def test_com_reader_started_then_start_raises_is_joined_before_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)

    class BlockingHandle:
        is_open = True
        in_waiting = 0

        def __init__(self) -> None:
            self.closed = threading.Event()

        def read(self, size: int) -> bytes:
            self.closed.wait()
            return b""

        def close(self) -> None:
            self.is_open = False
            self.closed.set()

    handle = BlockingHandle()
    captured: list[ComPortSession] = []

    def opened(port_id, port_config, log_path, lease, contact):
        session = ComPortSession(port_id, port_config, handle, log_path, lease, start_reader=False, contact=contact)
        captured.append(session)
        return {"ok": True, "session": session}

    original_start = threading.Thread.start

    def start_then_raise(thread: threading.Thread) -> None:
        original_start(thread)
        raise RuntimeError("start failed after launch")

    monkeypatch.setattr(service, "_open_serial", opened)
    monkeypatch.setattr(threading.Thread, "start", start_then_raise)

    result = service.session_start("dut")

    assert result["error_type"] == "com_reader_start_failed"
    assert result["lease_state"] == "released"
    assert captured[0].reader is not None
    assert not captured[0].reader.is_alive()
    assert handle.is_open is False


def test_new_com_session_clears_os_and_memory_buffers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    reset_calls = 0

    class BufferedHandle:
        is_open = True

        def reset_input_buffer(self) -> None:
            nonlocal reset_calls
            reset_calls += 1

        def close(self) -> None:
            self.is_open = False

    def opened(port_id, port_config, log_path, lease, contact):
        session = ComPortSession(port_id, port_config, BufferedHandle(), log_path, lease, start_reader=False, contact=contact)
        session.buffer.extend(b"stale")
        session.overflow_bytes = 3
        session.start_reader = lambda: None
        return {"ok": True, "session": session}

    monkeypatch.setattr(service, "_open_serial", opened)
    try:
        result = service.session_start("dut", clear_buffer=True)

        assert result["ok"] is True
        assert reset_calls == 1
        assert service.sessions["dut"].buffer == b""
        assert service.sessions["dut"].overflow_bytes == 0
    finally:
        service.close()


def test_com_session_constructor_failure_closes_raw_handle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    # open() is a no-op here: the port is now configured before it is opened,
    # so the modem lines are decided rather than left to pyserial's defaults.
    handle = SimpleNamespace(closed=False, close=lambda: setattr(handle, "closed", True), open=lambda: None)
    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=lambda *args, **kwargs: handle))
    monkeypatch.setattr("agentic_hil.comports.ComPortSession", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("construct failed")))

    result = service._open_serial("dut", config.com_ports["dut"], str(tmp_path / "com.jsonl"), SimpleNamespace(), ContactMarker())

    assert result["ok"] is False
    assert handle.closed is True


def test_can_session_constructor_failure_shuts_down_raw_bus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agentic_hil.can import open_python_can_adapter

    config = load_test_config(tmp_path, can_buses_yaml='can_buses:\n  bench:\n    adapter: "socketcan"\n    channel: "vcan0"\n')
    bus = SimpleNamespace(closed=False, shutdown=lambda: setattr(bus, "closed", True))
    monkeypatch.setitem(sys.modules, "can", SimpleNamespace(Bus=lambda **kwargs: bus))
    monkeypatch.setattr("agentic_hil.can.PythonCanAdapterSession", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("construct failed")))

    result = open_python_can_adapter(config, "bench", config.can_buses["bench"], False)

    assert result["ok"] is False
    assert bus.closed is True


def test_com_double_failure_keeps_raw_handle_reachable_for_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agentic_hil.provisional import provisional_handle_count

    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    service = ComPortService(config)
    close_calls = {"count": 0}

    def flaky_close() -> None:
        close_calls["count"] += 1
        if close_calls["count"] == 1:
            raise OSError("first close failed")

    handle = SimpleNamespace(close=flaky_close, open=lambda: None)
    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=lambda *args, **kwargs: handle))
    monkeypatch.setattr("agentic_hil.comports.ComPortSession", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("construct failed")))

    result = service._open_serial("dut", config.com_ports["dut"], str(tmp_path / "com.jsonl"), SimpleNamespace(), ContactMarker())

    assert result["ok"] is False
    assert provisional_handle_count(service.coordinator.owner_marker) == 1
    service.close()
    assert close_calls["count"] == 2
    assert provisional_handle_count(service.coordinator.owner_marker) == 0


def test_can_inner_double_failure_keeps_raw_bus_reachable_for_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agentic_hil.can import open_python_can_adapter
    from agentic_hil.process import managed_process_owner
    from agentic_hil.provisional import cleanup_provisional_handles, provisional_handle_count

    config = load_test_config(tmp_path, can_buses_yaml='can_buses:\n  bench:\n    adapter: "socketcan"\n    channel: "vcan0"\n')
    shutdown_calls = {"count": 0}

    def flaky_shutdown() -> None:
        shutdown_calls["count"] += 1
        if shutdown_calls["count"] == 1:
            raise OSError("first shutdown failed")

    bus = SimpleNamespace(shutdown=flaky_shutdown)
    monkeypatch.setitem(sys.modules, "can", SimpleNamespace(Bus=lambda **kwargs: bus))
    monkeypatch.setattr("agentic_hil.can.PythonCanAdapterSession", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("construct failed")))

    owner = "owner-token-under-test"
    with managed_process_owner(owner):
        result = open_python_can_adapter(config, "bench", config.can_buses["bench"], False)
    assert result["ok"] is False
    assert provisional_handle_count(owner) == 1

    assert cleanup_provisional_handles(owner) == []
    assert shutdown_calls["count"] == 2
    assert provisional_handle_count(owner) == 0


def test_can_outer_session_constructor_failure_closes_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agentic_hil.provisional import provisional_handle_count

    config = load_test_config(tmp_path, can_buses_yaml='can_buses:\n  bench:\n    adapter: "socketcan"\n    channel: "vcan0"\n')
    service = CanBusService(config)
    adapter = SimpleNamespace(closed=False, adapter_name="fake", status=lambda: {"active": True})
    adapter.close = lambda: setattr(adapter, "closed", True)
    monkeypatch.setattr("agentic_hil.can.open_adapter", lambda *args, **kwargs: {"ok": True, "session": adapter})
    monkeypatch.setattr("agentic_hil.can.CanBusSession", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("outer construct failed")))

    with pytest.raises(RuntimeError, match="outer construct failed"):
        service.session_start("bench", clear_rx_queue=False)

    assert adapter.closed is True
    assert provisional_handle_count(service.coordinator.owner_marker) == 0
    assert service.coordinator.blocked is False
    service.close()


def test_active_can_session_drains_more_than_one_buffer_batch(tmp_path: Path) -> None:
    config = load_test_config(tmp_path, can_buses_yaml='can_buses:\n  bench:\n    adapter: "socketcan"\n    channel: "vcan0"\n    max_buffer_frames: 2\n')
    service = CanBusService(config)

    class QueuedAdapter:
        adapter_name = "fake"

        def __init__(self) -> None:
            self.frames = [1, 2, 3, 4, 5]
            self.reads = 0

        def read(self, max_frames: int, wait_timeout_s: float) -> dict:
            self.reads += 1
            batch = self.frames[:max_frames]
            del self.frames[:max_frames]
            return {"ok": True, "frames": [{"id": item} for item in batch]}

        def status(self) -> dict:
            return {"active": True}

        def close(self) -> dict:
            return {"safe_state_confirmed": True, "process_reaped": True}

    adapter = QueuedAdapter()
    session = CanBusSession("bench", config.can_buses["bench"], adapter, str(tmp_path / "can.jsonl"))
    service.sessions[("bench", None)] = session

    result = service.session_start("bench", clear_rx_queue=True)

    assert result["ok"] is True
    assert result["already_active"] is True
    assert adapter.frames == []
    assert adapter.reads == 4


def test_active_can_session_quarantines_when_queue_never_drains(tmp_path: Path) -> None:
    config = load_test_config(tmp_path, can_buses_yaml='can_buses:\n  bench:\n    adapter: "socketcan"\n    channel: "vcan0"\n    max_buffer_frames: 2\n')
    service = CanBusService(config)

    class BusyAdapter:
        adapter_name = "fake"

        def read(self, max_frames: int, wait_timeout_s: float) -> dict:
            return {"ok": True, "frames": [{"id": 1}, {"id": 2}]}

        def status(self) -> dict:
            return {"active": True}

    session = CanBusSession("bench", config.can_buses["bench"], BusyAdapter(), str(tmp_path / "can-limit.jsonl"))
    service.sessions[("bench", None)] = session

    result = service.session_start("bench", clear_rx_queue=True)

    assert result["error_type"] == "can_queue_clear_limit"
    assert result["frames_drained"] > config.can_buses["bench"].max_buffer_frames
    assert result["side_effect_committed"] is True
    assert result["side_effect_status"] == "partial"
    assert result["lease_state"] == "cleanup_required"


def test_can_queue_drain_budget_excludes_the_pre_drain_audit_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path, can_buses_yaml='can_buses:\n  bench:\n    adapter: "socketcan"\n    channel: "vcan0"\n    max_buffer_frames: 2\n')
    service = CanBusService(config)
    clock = {"now": 1000.0}

    def slow_append(config_arg, log_path, record):
        if record.get("event") == "queue_clear_start":
            clock["now"] += CAN_DRAIN_TIMEOUT_S * 5
        return append_jsonl_audited(config_arg, log_path, record)

    monkeypatch.setattr("agentic_hil.can.append_jsonl_audited", slow_append)
    monkeypatch.setattr("agentic_hil.can.time", SimpleNamespace(monotonic=lambda: clock["now"]))

    class QueuedAdapter:
        adapter_name = "fake"

        def __init__(self) -> None:
            self.frames = [1, 2, 3, 4, 5]
            self.reads = 0

        def read(self, max_frames: int, wait_timeout_s: float) -> dict:
            self.reads += 1
            batch = self.frames[:max_frames]
            del self.frames[:max_frames]
            return {"ok": True, "frames": [{"id": item} for item in batch]}

        def status(self) -> dict:
            return {"active": True}

        def close(self) -> dict:
            return {"safe_state_confirmed": True, "process_reaped": True}

    adapter = QueuedAdapter()
    session = CanBusSession("bench", config.can_buses["bench"], adapter, str(tmp_path / "can-slow-audit.jsonl"))
    service.sessions[("bench", None)] = session

    result = service.session_start("bench", clear_rx_queue=True)

    assert result["ok"] is True
    assert adapter.frames == []
    assert adapter.reads == 4


def test_can_queue_drain_budget_still_bounds_adapter_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path, can_buses_yaml='can_buses:\n  bench:\n    adapter: "socketcan"\n    channel: "vcan0"\n    max_buffer_frames: 2\n')
    service = CanBusService(config)
    clock = {"now": 1000.0}
    monkeypatch.setattr("agentic_hil.can.time", SimpleNamespace(monotonic=lambda: clock["now"]))

    class SlowBusyAdapter:
        adapter_name = "fake"

        def __init__(self) -> None:
            self.reads = 0

        def read(self, max_frames: int, wait_timeout_s: float) -> dict:
            self.reads += 1
            clock["now"] += CAN_DRAIN_TIMEOUT_S * 0.6
            return {"ok": True, "frames": [{"id": 1}, {"id": 2}]}

        def status(self) -> dict:
            return {"active": True}

    adapter = SlowBusyAdapter()
    session = CanBusSession("bench", config.can_buses["bench"], adapter, str(tmp_path / "can-slow-adapter.jsonl"))
    service.sessions[("bench", None)] = session

    result = service.session_start("bench", clear_rx_queue=True)

    assert result["error_type"] == "can_queue_clear_limit"
    assert adapter.reads == 2
    assert result["lease_state"] == "cleanup_required"


class BlockingStdin:
    """Stdin stub that blocks like a cooked-mode TTY until released, then reports EOF."""

    def __init__(self) -> None:
        self.release = threading.Event()

    def read1(self, size: int) -> bytes:
        self.release.wait()
        return b""


class StubComPortService:
    """ComPortService substitute: one banner chunk is available immediately, then silence."""

    def __init__(self, config) -> None:
        self.banner_sent = False

    def session_start(self, port_id: str, clear_buffer: bool) -> dict:
        return {"ok": True}

    def write_bytes(self, port_id: str, data: bytes, tool: str) -> dict:
        return {"ok": True, "bytes_written": len(data)}

    def read_bytes(self, port_id: str, max_bytes: int, wait_timeout_s: float, tool: str) -> dict:
        if not self.banner_sent:
            self.banner_sent = True
            return {"ok": True, "bytes_read": 6, "data": {"text": "banner"}}
        return {"ok": True, "bytes_read": 0, "data": {"text": ""}}

    def session_stop(self, port_id: str) -> dict:
        return {"ok": True}

    def close(self) -> None:
        pass


def test_com_stdio_relays_device_output_while_stdin_is_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    monkeypatch.setattr("agentic_hil.comstdio.ComPortService", StubComPortService)
    stdin = BlockingStdin()
    output = StringIO()
    worker = threading.Thread(
        target=run_com_stdio,
        kwargs={"config": config, "port_id": "dut", "input_stream": stdin, "output_stream": output, "error_stream": StringIO()},
        daemon=True,
    )

    worker.start()
    # The claim is that the banner arrives while stdin is still blocked, not
    # that it arrives inside any particular number of seconds, so this waits
    # with the module's own bound rather than a tighter one of its own. The
    # tighter one cost a green run on a loaded runner: the thread had not been
    # scheduled inside two seconds and the test read that as output that never
    # came.
    relayed = wait_until(lambda: "banner" in output.getvalue())
    stdin.release.set()
    worker.join(timeout=wait_bound())

    assert relayed, "device output was not relayed while stdin was still blocked"
    assert not worker.is_alive(), "com-stdio loop did not exit after stdin EOF"


@pytest.mark.skipif(os.name == "nt", reason="POSIX select-based reader poll")
def test_stdin_reader_stops_without_external_input_on_posix(tmp_path: Path) -> None:
    from agentic_hil.comstdio import start_stdin_reader, stop_stdin_reader

    read_fd, write_fd = os.pipe()

    class PipeStream:
        def fileno(self) -> int:
            return read_fd

        def read(self, size: int) -> bytes:  # pragma: no cover - fallback path only
            return os.read(read_fd, size)

    reader = start_stdin_reader(PipeStream())
    try:
        # No byte is ever written to the pipe; the reader must still observe the
        # stop event via its poll timeout rather than staying parked in read().
        errors = stop_stdin_reader(reader, 0.5)
        assert errors == []
        assert not reader.thread.is_alive()
    finally:
        os.close(write_fd)
        with suppress(OSError):
            os.close(read_fd)


@pytest.mark.skipif(os.name == "nt", reason="POSIX select-based reader poll")
def test_stdin_reader_stop_accepts_a_reader_that_closed_its_own_fd_on_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentic_hil import comstdio

    read_fd, write_fd = os.pipe()
    at_teardown = threading.Event()
    real_close = comstdio.close_owned_stdin_fd

    class PipeStream:
        def fileno(self) -> int:
            return read_fd

        def read(self, size: int) -> bytes:  # pragma: no cover - fallback path only
            return os.read(read_fd, size)

    def close_then_linger(owned_fd: list[int | None], lock: threading.Lock) -> None:
        real_close(owned_fd, lock)
        if threading.current_thread() is not threading.main_thread():
            # Hold the reader thread alive past the short first join with its
            # descriptor already closed and its slot already emptied, which is
            # the shutdown window a loaded runner lands in.
            at_teardown.set()
            time.sleep(0.5)

    monkeypatch.setattr(comstdio, "close_owned_stdin_fd", close_then_linger)
    reader = comstdio.start_stdin_reader(PipeStream())
    try:
        reader.stop.set()
        assert at_teardown.wait(wait_bound()), "the reader thread never reached its own descriptor teardown"
        # A reader still winding down from its own teardown is not a borrowed
        # stream, so shutdown must report nothing about a cancellable interface.
        errors = comstdio.stop_stdin_reader(reader, wait_bound())
        assert errors == []
        assert not reader.thread.is_alive()
    finally:
        reader.thread.join(timeout=wait_bound())
        os.close(write_fd)
        with suppress(OSError):
            os.close(read_fd)


def test_stdin_reader_stop_reports_a_stream_it_cannot_cancel() -> None:
    from agentic_hil import comstdio

    class UncancellableStdin:
        """Borrowed stream with neither a descriptor to close nor a cancel hook."""

        def __init__(self) -> None:
            self.release = threading.Event()

        def read(self, size: int) -> bytes:
            self.release.wait(wait_bound())
            return b""

    stdin = UncancellableStdin()
    reader = comstdio.start_stdin_reader(stdin)
    try:
        errors = comstdio.stop_stdin_reader(reader, 0.2)
        assert [str(error) for error in errors] == [
            "Borrowed stdin stream has no cancellable read interface.",
            "COM stdio stdin reader remained blocked during shutdown.",
        ]
        assert all(isinstance(error, RuntimeError) for error in errors)
    finally:
        stdin.release.set()
        reader.thread.join(timeout=wait_bound())


def test_stdin_reader_start_failure_closes_dup_fd(monkeypatch: pytest.MonkeyPatch) -> None:
    from agentic_hil import comstdio

    closed: list[int] = []
    real_close = os.close
    monkeypatch.setattr(comstdio.os, "dup", lambda fd: 4242)
    monkeypatch.setattr(comstdio.os, "close", lambda fd: closed.append(fd))

    def failing_start(self) -> None:
        raise RuntimeError("thread start failed")

    monkeypatch.setattr(comstdio.threading.Thread, "start", failing_start)

    class FdStream:
        def fileno(self) -> int:
            return 0

    with pytest.raises(RuntimeError, match="thread start failed"):
        comstdio.start_stdin_reader(FdStream())

    assert 4242 in closed, "the dup'd stdin fd must be closed when the reader thread fails to start"
    real_close  # noqa: B018 - keep reference so monkeypatch teardown restores cleanly


def test_com_stdio_completes_cleanup_when_reader_teardown_interrupts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    events: list[str] = []

    class TrackingService(StubComPortService):
        def read_bytes(self, port_id: str, max_bytes: int, wait_timeout_s: float, tool: str) -> dict:
            # Break the relay loop immediately so the cleanup path is reached.
            return {"ok": False, "error_type": "serial_read_failed"}

        def session_stop(self, port_id: str) -> dict:
            events.append("session_stop")
            return {"ok": True}

        def close(self) -> None:
            events.append("close")

    monkeypatch.setattr("agentic_hil.comstdio.ComPortService", TrackingService)

    def interrupting_stop(reader, timeout_s):
        raise KeyboardInterrupt("reader teardown interrupted")

    monkeypatch.setattr("agentic_hil.comstdio.stop_stdin_reader", interrupting_stop)

    with pytest.raises(KeyboardInterrupt):
        run_com_stdio(config, "dut", input_stream=BlockingStdin(), output_stream=StringIO(), error_stream=StringIO())

    assert events == ["session_stop", "close"], "session/service cleanup must still run after an interrupt in reader teardown"


def test_com_stdio_propagates_stdin_reader_error_after_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    monkeypatch.setattr("agentic_hil.comstdio.ComPortService", StubComPortService)

    class ErrorStdin:
        def read(self, size: int) -> bytes:
            raise OSError("stdin failed")

    with pytest.raises(OSError, match="stdin failed"):
        run_com_stdio(config, "dut", input_stream=ErrorStdin(), output_stream=StringIO(), error_stream=StringIO())


def test_com_stdio_cancels_and_joins_blocked_stdin_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)

    class FailingReadService(StubComPortService):
        def read_bytes(self, port_id: str, max_bytes: int, wait_timeout_s: float, tool: str) -> dict:
            return {"ok": False, "error_type": "serial_read_failed"}

    class CancelStdin:
        def __init__(self) -> None:
            self.cancelled = threading.Event()
            self.finished = threading.Event()

        def read(self, size: int) -> bytes:
            self.cancelled.wait()
            self.finished.set()
            return b""

        def cancel_read(self) -> None:
            self.cancelled.set()

    stdin = CancelStdin()
    monkeypatch.setattr("agentic_hil.comstdio.ComPortService", FailingReadService)

    result = run_com_stdio(config, "dut", input_stream=stdin, output_stream=StringIO(), error_stream=StringIO())

    assert result == 1
    assert stdin.cancelled.is_set()
    assert stdin.finished.is_set()


def test_spawn_command_preserves_interrupt_when_cleanup_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    child = SimpleNamespace(communicate=lambda timeout: (_ for _ in ()).throw(KeyboardInterrupt("stop")))
    monkeypatch.setattr("agentic_hil.backends.common.spawn_managed_process", lambda *args, **kwargs: child)
    monkeypatch.setattr("agentic_hil.backends.common.terminate_process_tree", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("reap failed")))

    with pytest.raises(KeyboardInterrupt, match="stop") as excinfo:
        spawn_command(["tool"], str(Path.cwd()), 1)

    assert "Cleanup error: reap failed" in str(excinfo.value.args)


def test_artifact_upload_rejects_oversized_local_file(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    build_dir = tmp_path / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    oversized = build_dir / "big.bin"
    oversized.write_bytes(b"\0" * (config.artifacts.max_upload_size_mb * 1024 * 1024 + 1))
    service = AgenticHILToolService(config)

    result = service.call("artifact_upload", {"image_path": "build/big.bin"})

    assert result["ok"] is False
    assert result["error_type"] == "artifact_too_large"
    assert result["side_effect_committed"] is False


def test_com_ports_list_hides_host_ports_without_read_permission(tmp_path: Path) -> None:
    config = load_test_config(
        tmp_path,
        com_ports_yaml=COM_PORT_YAML,
        permissions={"allow_com_read": False},
    )
    service = ComPortService(config)

    result = service.list_ports()

    assert result["ok"] is True
    assert "dut" in result["ports"]
    assert result["available_com_ports"]["ok"] is False
    assert result["available_com_ports"]["error_type"] == "permission_denied"


def test_parse_can_id_rejects_booleans() -> None:
    assert parse_can_id(True) is None
    assert parse_can_id(False) is None
    assert parse_can_id(1) == 1


def test_payload_frame_rejects_boolean_frame_id() -> None:
    bus_config = CanBusConfig(
        adapter="process", channel="vcan0", bitrate=500000, fd=False, data_bitrate=None,
        pcanbasic_dll=None, executable=None, args=[], timeout_s=1.0, poll_interval_ms=10,
        receive_own_messages=False, listen_only=False, max_buffer_frames=16, max_frame_data_bytes=8,
    )

    result = payload_frame(bus_config, {"frame_id": True, "data_hex": "00"})

    assert result["ok"] is False
    assert result["error_type"] == "invalid_argument"


def test_bridge_stderr_is_capped_and_surfaced_in_errors() -> None:
    noisy_lines = ["x" * 1024 + "\n"] * 256
    child = SimpleNamespace(stdout=[], stderr=noisy_lines, stdin=None, poll=lambda: None)
    session = ProcessBridgeSession(child)

    assert wait_until(lambda: len(session.stderr) > 0)
    assert wait_until(lambda: session.stderr.endswith("x" * 1024 + "\n"))
    assert len(session.stderr) <= 65536

    error = session._bridge_error("timeout", "Bridge request timed out.")
    assert error["stderr_tail"]
    assert len(error["stderr_tail"]) <= 2000


def test_bridge_close_propagates_reap_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    child = SimpleNamespace(stdout=[], stderr=[], poll=lambda: 0)
    session = ProcessBridgeSession(child)
    monkeypatch.setattr(
        "agentic_hil.bridge.terminate_process_tree",
        lambda process, timeout: (_ for _ in ()).throw(subprocess.TimeoutExpired("bridge", timeout)),
    )

    with pytest.raises(BridgeCleanupError) as excinfo:
        session.close()

    assert session.closed is False
    assert excinfo.value.result["process_reaped"] is False


def test_debug_set_breakpoint_requires_location(tmp_path: Path) -> None:
    service = AgenticHILToolService(load_test_config(tmp_path))

    result = service.call("debug_set_breakpoint", {})

    assert result["ok"] is False
    assert result["error_type"] == "invalid_argument"


def test_flash_rejects_non_boolean_reset_after_flash(tmp_path: Path) -> None:
    service = AgenticHILToolService(load_test_config(tmp_path))

    result = service.call("flash_firmware", {"image_path": "build/app.elf", "reset_after_flash": "false"})

    assert result["ok"] is False
    assert result["error_type"] == "invalid_argument"


def test_flash_requires_reset_permission_only_when_requested(tmp_path: Path) -> None:
    service = AgenticHILToolService(
        load_test_config(tmp_path, permissions={"allow_flash": True, "allow_reset": False})
    )

    without_reset = service.call("flash_firmware", {"image_path": "build/app.elf", "reset_after_flash": False})
    with_reset = service.call("flash_firmware", {"image_path": "build/app.elf", "reset_after_flash": True})

    assert without_reset["error_type"] != "permission_denied"
    assert with_reset["error_type"] == "permission_denied"


PERMISSION_GATE_CASES = [
    ("allow_probe", "probe_target", {}),
    ("allow_probe", "debugger_info", {}),
    ("allow_flash", "flash_firmware", {"image_path": "build/app.elf"}),
    ("allow_reset", "reset_target", {"mode": "run"}),
    ("allow_com_read", "com_session_start", {"port_id": "dut"}),
    ("allow_com_write", "com_write", {"port_id": "dut", "text": "hi"}),
    ("allow_can_read", "can_read", {"bus_id": "bench"}),
    ("allow_can_write", "can_send", {"bus_id": "bench", "frame_id": 1, "data_hex": "00"}),
]


@pytest.mark.parametrize(("flag", "tool", "arguments"), PERMISSION_GATE_CASES)
def test_disabled_permission_blocks_tool(tmp_path: Path, flag: str, tool: str, arguments: dict) -> None:
    config = load_test_config(
        tmp_path,
        com_ports_yaml=COM_PORT_YAML,
        can_buses_yaml=CAN_BUS_YAML,
        permissions={flag: False},
    )
    service = AgenticHILToolService(config)

    result = service.call(tool, arguments)

    assert result["ok"] is False, f"{tool} must be blocked when {flag} is false"
    assert result["error_type"] == "permission_denied"


def test_startup_config_is_frozen_when_file_permissions_change(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, permissions={"allow_probe": False})
    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        config_text = config_path.read_text(encoding="utf-8")
        config_path.write_text(config_text.replace("allow_probe: false", "allow_probe: true"), encoding="utf-8")

        result = service.call("probe_target")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "permission_denied"


def test_startup_config_is_frozen_when_file_resources_change(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)
    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        config_text = config_path.read_text(encoding="utf-8")
        config_path.write_text(config_text.replace("com_ports: {}", COM_PORT_YAML.rstrip()), encoding="utf-8")

        result = service.call("com_ports_list")
    finally:
        service.close()

    assert result["ok"] is True
    assert "dut" not in result["ports"]


def test_authoritative_config_falls_back_to_canonical_project_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(workspace, monkeypatch, permissions={})
    monkeypatch.delenv("AGENTIC_HIL_CONFIG")

    config = load_authoritative_config(workspace)

    assert config.config_path == str(config_path)


def test_authoritative_config_env_must_be_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTIC_HIL_CONFIG", "relative/config.yaml")

    with pytest.raises(ConfigError) as rejected:
        load_authoritative_config(tmp_path)

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["environment_variable"] == "AGENTIC_HIL_CONFIG"


def test_authoritative_config_accepts_absolute_external_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    config_path = write_config(
        workspace,
        config_path=tmp_path / "managed" / "bench.yaml",
        permissions={},
    )
    monkeypatch.setenv("AGENTIC_HIL_CONFIG", str(config_path.resolve()))

    config = load_authoritative_config(workspace)

    assert config.config_path == str(config_path.resolve())


def test_authoritative_config_must_be_outside_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_root = tmp_path / "user-config"
    monkeypatch.setenv("APPDATA", str(config_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_root))
    workspace = config_root / "agentic-hil" / "projects" / "inside" / "workspace"
    config_path = write_config(workspace, config_path=workspace / "config.yaml")
    monkeypatch.setenv("AGENTIC_HIL_CONFIG", str(config_path.resolve()))

    with pytest.raises(ConfigError) as rejected:
        load_authoritative_config(workspace)

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["workspace_root"] == str(workspace.resolve())


def test_authoritative_config_requires_exact_workspace_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    other = tmp_path / "other"
    other.mkdir()
    write_authoritative_config(workspace, monkeypatch, permissions={})

    with pytest.raises(ConfigError) as rejected:
        load_authoritative_config(other)

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["workspace_root"] == str(workspace.resolve())
    assert rejected.value.details["expected_workspace"] == str(other.resolve())


def test_authoritative_config_override_need_not_use_canonical_workspace_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    canonical = write_authoritative_config(workspace, monkeypatch, permissions={})
    alternate = canonical.parent.parent / "alternate" / "config.yaml"
    alternate.parent.mkdir()
    alternate.write_text(canonical.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("AGENTIC_HIL_CONFIG", str(alternate))

    config = load_authoritative_config(workspace)

    assert config.config_path == str(alternate.resolve())


def test_raw_config_requires_workspace_root(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("target: {}\n", encoding="utf-8")

    with pytest.raises(ConfigError) as rejected:
        load_config(str(config_path))

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["validator"] == "required"


def test_raw_config_rejects_duplicate_keys(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"workspace_root: {str(tmp_path.resolve())!r}\npermissions: {{}}\npermissions: {{}}\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as rejected:
        load_config(str(config_path))

    assert rejected.value.error_type == "config_invalid"
    assert "valid YAML" in rejected.value.summary


@pytest.mark.parametrize("section", ["com_ports", "can_buses"])
@pytest.mark.parametrize("non_string_key", ["1", "true", "2026-07-18"])
def test_raw_config_rejects_non_string_mapping_keys(tmp_path: Path, section: str, non_string_key: str) -> None:
    config_path = write_config(tmp_path)
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(text.replace(f"{section}: {{}}", f"{section}:\n  {non_string_key}: {{}}"), encoding="utf-8")

    with pytest.raises(ConfigError) as rejected:
        load_config(str(config_path))

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["path"] == str(config_path.resolve())
    assert rejected.value.details["line"] > 0
    assert rejected.value.details["column"] > 0
    assert "backend_error" not in rejected.value.details


def test_authoritative_config_pins_external_can_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        can_buses_yaml=(
            'can_buses:\n  bench:\n    adapter: "process"\n    channel: "test"\n'
            f'    executable: "{FAKE_OPENOCD.as_posix()}"\n'
        ),
        permissions={},
    )

    config = load_authoritative_config(workspace)

    assert config.can_buses["bench"].executable == str(FAKE_OPENOCD.resolve())


def test_authoritative_config_rejects_workspace_can_bridge_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    bridge = workspace / "bridge.py"
    bridge.parent.mkdir(parents=True)
    bridge.write_text("print('untrusted')\n", encoding="utf-8")
    write_authoritative_config(
        workspace,
        monkeypatch,
        can_buses_yaml=f'can_buses:\n  injected:\n    adapter: "process"\n    channel: "test"\n    executable: "{bridge.as_posix()}"\n',
        permissions={},
    )

    with pytest.raises(ConfigError) as rejected:
        load_authoritative_config(workspace)

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["field"] == "can_buses.injected.executable"


def test_authoritative_config_rejects_process_bridge_arguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    bridge = workspace / "bridge.py"
    bridge.parent.mkdir(parents=True)
    bridge.write_text("print('untrusted')\n", encoding="utf-8")
    write_authoritative_config(
        workspace,
        monkeypatch,
        can_buses_yaml=(
            'can_buses:\n  injected:\n    adapter: "process"\n    channel: "test"\n'
            f'    executable: "{FAKE_OPENOCD.as_posix()}"\n    args: ["{bridge.as_posix()}"]\n'
        ),
        permissions={},
    )

    with pytest.raises(ConfigError) as rejected:
        load_authoritative_config(workspace)

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["field"] == "can_buses.injected.args"


def test_authoritative_config_pins_debugger_and_openocd_scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    host = tmp_path / "tools"
    interface_cfg = host / "trusted-interface.cfg"
    target_cfg = host / "trusted-target.cfg"
    interface_cfg.parent.mkdir(parents=True)
    interface_cfg.write_text("# trusted interface\n", encoding="utf-8")
    target_cfg.write_text("# trusted target\n", encoding="utf-8")
    config_path = write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_executable=FAKE_OPENOCD,
        permissions={"allow_probe": True},
    )
    config_text = config_path.read_text(encoding="utf-8")
    config_path.write_text(
        config_text.replace((config_path.parent / "interface.cfg").as_posix(), interface_cfg.as_posix()).replace(
            (config_path.parent / "target.cfg").as_posix(), target_cfg.as_posix()
        ),
        encoding="utf-8",
    )

    config = load_authoritative_config(workspace)

    assert config.debugger.executable == str(FAKE_OPENOCD.resolve())
    assert config.debugger.interface_cfg == str(interface_cfg.resolve())
    assert config.debugger.target_cfg == str(target_cfg.resolve())


def test_authoritative_config_rejects_debuggers_that_pin_onto_one_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two pyocd entries reached through different spellings of one binary (an
    # absolute path and a bare PATH name), both naming the same probe serial.
    # Distinct executables never made these distinct boards, and pinning
    # collapses them onto one file, so the config is refused.
    toolchain = tmp_path / "toolchain"
    toolchain.mkdir()
    shim = toolchain / "pyocd-shim.bat"
    shim.write_text("@echo off\n", encoding="utf-8")
    os.chmod(shim, 0o755)
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_type="pyocd",
        debugger_executable=shim,
        debugger_name="dut_a",
        probe_id="PROBE-A",
        auto_probe_ids=False,
        debuggers_yaml='debuggers:\n  probe_b:\n    type: pyocd\n    probe_id: "PROBE-A"\n    executable: "pyocd-shim.bat"\n',
        permissions={"allow_probe": True},
    )
    monkeypatch.setenv("PATH", str(toolchain) + os.pathsep + os.environ.get("PATH", ""))

    with pytest.raises(ConfigError) as rejected:
        load_authoritative_config(workspace)

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["field"] == "debuggers.probe_b.probe_id"
    assert rejected.value.details["other_debugger"] == "dut_a"


def test_authoritative_config_rejects_a_relative_openocd_script_path_when_debugger_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A value that navigates is a path, and a path has to say where it is.

    `./interface/stlink.cfg` is not what OpenOCD resolves out of its script
    tree; it is this configuration claiming a file, relative to a working
    directory nothing here names. The search-name spelling is the one exempted
    from the file rule, and it is exempt by being a name, not by being short."""
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_executable=FAKE_OPENOCD,
        permissions={"allow_probe": True},
    )
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(
        text.replace((config_path.parent / "interface.cfg").as_posix(), "./interface/stlink.cfg"), encoding="utf-8"
    )

    with pytest.raises(ConfigError) as rejected:
        load_authoritative_config(workspace)

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["field"] == "debuggers.dut.interface_cfg"
    assert "absolute" in rejected.value.summary


def test_an_openocd_search_name_loads_on_a_host_with_no_script_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The generated value, on the machine the install eval actually ran on.

    `interface/stlink.cfg` is what OpenOCD resolves against its own script path,
    and which tree that is belongs to the OpenOCD that runs. Held to the file
    rule it was refused on every host without a script tree, and the first
    answer an install found for that was to write `/tmp/openocd-scripts/...` and
    point the authoritative configuration there. It is accepted as what it is,
    and kept exactly as written: resolving it here would put this process's
    guess about OpenOCD's script path into the config."""
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_executable=FAKE_OPENOCD,
        permissions={"allow_probe": True, "allow_flash": True, "allow_reset": True},
        interface_cfg="interface/stlink.cfg",
        target_cfg="target/stm32f4x.cfg",
    )

    config = load_authoritative_config(workspace)

    entry = config.debuggers["dut"]
    assert debugger_drives_hardware(config, entry), "the entry has a toolchain, so it is the checked kind"
    assert entry.interface_cfg == "interface/stlink.cfg"
    assert entry.target_cfg == "target/stm32f4x.cfg"
    assert openocd_script_kind(entry.interface_cfg) == OPENOCD_SCRIPT_SEARCH_NAME


def test_connect_mode_defaults_to_hot_plug_and_stlink_accepts_under_reset(tmp_path: Path) -> None:
    """The key is optional, and its default is what every older file already did.

    Both halves matter here. A configuration that never heard of `connect_mode`
    has to keep flashing exactly as it did, which is what the default states, and
    a configuration that asks for the fix has to come out of the loader carrying
    it rather than being normalised away."""
    unset = load_config(str(write_config(tmp_path / "unset", debugger_type="stlink", probe_id="STLINK123")))
    asked = load_config(str(write_config(tmp_path / "asked", debugger_type="stlink", probe_id="STLINK123", connect_mode="under_reset")))
    spelled_out = load_config(str(write_config(tmp_path / "spelled", debugger_type="stlink", probe_id="STLINK123", connect_mode="hotplug")))

    assert unset.debuggers["dut"].connect_mode == "hotplug"
    assert asked.debuggers["dut"].connect_mode == "under_reset"
    assert spelled_out.debuggers["dut"].connect_mode == "hotplug"


@pytest.mark.parametrize("debugger_type", ["openocd", "pyocd"])
def test_connect_mode_under_reset_is_refused_by_the_backends_that_would_ignore_it(tmp_path: Path, debugger_type: str) -> None:
    """A value a backend cannot carry out is a refusal, not a silent no-op.

    `target_type` on OpenOCD is read and ignored, and that is tolerable: it is a
    field belonging to another backend, sitting in an entry that names its own.
    An ignored `under_reset` is a different thing. It is a bench saying its first
    flash keeps failing at the erase under a running core, and accepting the word
    while changing nothing would leave that bench believing it had been fixed.
    The refusal names the field, what this backend accepts, and where the same
    effect lives for it."""
    with pytest.raises(ConfigError) as refused:
        load_config(str(write_config(tmp_path, debugger_type=debugger_type, target_type="stm32f446retx", connect_mode="under_reset")))

    assert refused.value.error_type == "config_invalid"
    assert refused.value.details["field"] == "debuggers.dut.connect_mode"
    assert refused.value.details["value"] == "under_reset"
    assert refused.value.details["allowed_values"] == ["hotplug"]
    assert "stlink" in refused.value.summary
    assert "interface_cfg" in refused.value.summary, "OpenOCD's own way to the same effect is named"

    # And the value every backend does have still loads, so the refusal is about
    # the one mode rather than about the key.
    accepted = load_config(str(write_config(tmp_path / "hotplug", debugger_type=debugger_type, target_type="stm32f446retx", connect_mode="hotplug")))
    assert accepted.debuggers["dut"].connect_mode == "hotplug"


def test_a_connect_mode_the_schema_does_not_spell_is_refused_with_both_values(tmp_path: Path) -> None:
    """`mode=UR` is the programmer's spelling, not this configuration's.

    A person who read the STM32CubeProgrammer documentation will try `UR` here,
    and the answer has to be the enum rather than a backend message, because the
    fix is to write the other word rather than to change backend."""
    with pytest.raises(ConfigError) as refused:
        load_config(str(write_config(tmp_path, debugger_type="stlink", probe_id="STLINK123", connect_mode="UR")))

    assert refused.value.error_type == "config_invalid"
    assert refused.value.details["field"] == "debuggers.dut.connect_mode"
    assert refused.value.details["allowed_values"] == ["hotplug", "under_reset"]
    assert refused.value.details["value"] == "UR"


def test_the_generated_configuration_adopts_a_probe_on_a_host_with_no_script_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole sequence the install eval ran, through the real writer and parser.

    `agentic-hil init` writes the skeleton with the two search names in it, and
    that file loads because the entry names no toolchain. Adoption then fills in
    the executable and the probe serial, which is all `setup` and
    `project_config_adopt_hardware` do to it, and the entry starts driving
    hardware. That transition is where `doctor` used to turn red on a bench
    nothing was wrong with, on any machine without an OpenOCD script tree, and
    this host is one: neither script exists here."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    written = init_config()
    assert written["ok"] is True, written
    config_file = Path(written["path"])
    document = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert document["debuggers"]["dut"]["interface_cfg"] == "interface/stlink.cfg"
    document["debuggers"]["dut"]["executable"] = FAKE_OPENOCD.as_posix()
    document["debuggers"]["dut"]["probe_id"] = "066AFF495451885087171450"
    config_file.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    config = load_authoritative_config(workspace.resolve())

    entry = config.debuggers["dut"]
    assert debugger_drives_hardware(config, entry)
    assert entry.interface_cfg == "interface/stlink.cfg"
    assert entry.target_cfg == "target/stm32f4x.cfg"
    assert not Path(entry.interface_cfg).exists(), "this host has no OpenOCD script tree, which is the point"
    report = doctor(str(config_file))
    assert report["ok"] is True, report
    assert report["debuggers"]["dut"]["scripts"]["interface_cfg"]["kind"] == OPENOCD_SCRIPT_SEARCH_NAME


def test_doctor_labels_a_search_name_rather_than_calling_it_a_missing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What `doctor` says about the two spellings, which is the whole difference.

    A search name reported as an absent file reads as a broken bench and invites
    somebody to manufacture the file; the report names the kind instead, and
    asks whether the file is there only of a value that claims to be one."""
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_executable=FAKE_OPENOCD,
        permissions={"allow_probe": True},
        interface_cfg="interface/stlink.cfg",
    )
    monkeypatch.chdir(workspace)

    report = doctor(str(config_path))

    assert report.get("debuggers") is not None, report
    scripts = report["debuggers"]["dut"]["scripts"]
    assert scripts["interface_cfg"] == {
        "value": "interface/stlink.cfg",
        "kind": OPENOCD_SCRIPT_SEARCH_NAME,
        "resolved_by": "openocd",
        "note": scripts["interface_cfg"]["note"],
    }
    assert "does not have to exist here" in scripts["interface_cfg"]["note"]
    # The other field kept the conftest's absolute path, and a path is answered
    # about as a path: it is one, and it is there.
    assert scripts["target_cfg"]["kind"] == "path"
    assert scripts["target_cfg"]["exists"] is True


def test_an_openocd_script_under_temporary_storage_is_refused_by_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The answer the install eval invented, refused with its own sentence.

    A fabricated `/tmp/openocd-scripts/interface/stlink.cfg` passes every check
    the file rule makes (it exists, it is a single-link regular file, it is
    outside the workspace) and describes the bench until the next reboot. So it
    is refused for where it is, and the refusal says that rather than talking
    about a missing file.

    The temporary root is injected because the suite's own `tmp_path` is under
    the real one; `test_temporary_roots_name_this_platforms_temporary_storage`
    is what holds the real set."""
    temporary_root = tmp_path / "system-temp"
    fabricated = temporary_root / "openocd-scripts" / "interface" / "stlink.cfg"
    fabricated.parent.mkdir(parents=True)
    fabricated.write_text("# fabricated\n", encoding="utf-8")
    monkeypatch.setattr("agentic_hil.config.temporary_roots", lambda: (temporary_root,))
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_executable=FAKE_OPENOCD,
        permissions={"allow_probe": True},
        interface_cfg=fabricated.as_posix(),
    )

    with pytest.raises(ConfigError) as rejected:
        load_authoritative_config(workspace)

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["field"] == "debuggers.dut.interface_cfg"
    assert rejected.value.details["temporary_root"] == str(temporary_root)
    assert "temporary storage" in rejected.value.summary
    assert "single-link regular file" not in rejected.value.summary


def test_a_configuration_in_temporary_storage_is_not_refused_for_its_own_scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The one case the temporary refusal has nothing true to say about.

    The rule is about a configuration that outlives what it points at. A
    configuration that lives in temporary storage itself is already exactly as
    ephemeral as this field could make it, so refusing the field would name the
    wrong thing about that bench. It is also the shape every test in this suite
    has, since `tmp_path` is under the platform's temporary root, so it is
    written down rather than left to be discovered."""
    temporary_root = tmp_path / "system-temp"
    config_root = temporary_root / "user-config"
    monkeypatch.setattr("agentic_hil.config.temporary_roots", lambda: (temporary_root,))
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(
        workspace,
        monkeypatch,
        config_root=config_root,
        debugger_executable=FAKE_OPENOCD,
        permissions={"allow_probe": True},
    )
    assert config_path.is_relative_to(temporary_root)

    config = load_authoritative_config(workspace)

    assert Path(config.debuggers["dut"].interface_cfg).is_relative_to(temporary_root)


def test_a_windows_style_temporary_script_is_refused_in_either_spelling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Backslashes and forward slashes name one file, and one is not a way past this.

    Windows accepts both separators for the same path, so a check that read the
    string rather than the path would refuse `C:\\...\\Temp\\x.cfg` and let
    `C:/.../Temp/x.cfg` through."""
    if os.name != "nt":
        pytest.skip("both separators name one path only on Windows")
    temporary_root = tmp_path / "system-temp"
    fabricated = temporary_root / "openocd-scripts" / "stlink.cfg"
    fabricated.parent.mkdir(parents=True)
    fabricated.write_text("# fabricated\n", encoding="utf-8")
    monkeypatch.setattr("agentic_hil.config.temporary_roots", lambda: (temporary_root,))
    for spelling in (fabricated.as_posix(), str(fabricated)):
        workspace = tmp_path / f"workspace-{spelling.count(chr(92))}"
        write_authoritative_config(
            workspace,
            monkeypatch,
            debugger_executable=FAKE_OPENOCD,
            permissions={"allow_probe": True},
            interface_cfg=spelling,
        )

        with pytest.raises(ConfigError) as rejected:
            load_authoritative_config(workspace)

        assert "temporary storage" in rejected.value.summary, spelling


def test_temporary_roots_name_this_platforms_temporary_storage() -> None:
    """The set the refusal is measured against, per platform.

    `tempfile.gettempdir()` alone is the process's inherited answer from
    TMPDIR, TEMP or TMP, so a bench whose config was loaded under one
    environment and written under another would be measured against a root it
    never used. The
    platform's own fixed locations are named beside it."""
    roots = {Path(root) for root in temporary_roots()}

    assert Path(tempfile.gettempdir()) in roots
    if os.name == "nt":
        assert Path(os.environ["LOCALAPPDATA"]) / "Temp" in roots
        assert Path(os.environ.get("SYSTEMROOT") or "C:/Windows") / "Temp" in roots
    else:
        assert Path("/tmp") in roots
        assert Path("/var/tmp") in roots


def test_a_search_name_is_never_read_as_temporary_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The temporary check is asked of both spellings and answers no to this one.

    A search name is resolved by OpenOCD against its script path and never
    against a working directory, so it names nothing under the temporary root
    even when the process that loads the config is running there. Reading it as
    a relative path would have refused the shipped default on any bench started
    from a temporary directory."""
    temporary_root = tmp_path / "system-temp"
    temporary_root.mkdir()
    monkeypatch.setattr("agentic_hil.config.temporary_roots", lambda: (temporary_root,))
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_executable=FAKE_OPENOCD,
        permissions={"allow_probe": True},
        interface_cfg="interface/stlink.cfg",
        target_cfg="target/stm32f4x.cfg",
    )
    # Started inside the temporary root: a check that resolved the name against
    # the process working directory would land squarely under it.
    monkeypatch.chdir(temporary_root)

    config = load_authoritative_config(workspace)

    assert config.debuggers["dut"].interface_cfg == "interface/stlink.cfg"


def test_an_openocd_entry_with_a_real_toolchain_is_validated_whatever_its_scripts_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both skeleton script names plus a real executable is a driving entry.

    The placeholder exemption used to key on exactly this shape (an OpenOCD
    entry still holding `interface/stlink.cfg` and `target/stm32f4x.cfg`) and so
    let an entry with a real program behind it and every permission granted skip
    script validation and `doctor` alike. What the entry can drive is what
    decides now, and this one can: the two search names are fine, and the script
    field that claims a path is held to the path rule in the same entry."""
    workspace = tmp_path / "workspace"
    config_path = write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_executable=FAKE_OPENOCD,
        permissions={"allow_flash": True},
        interface_cfg="interface/stlink.cfg",
        target_cfg=(tmp_path / "no-such-script-tree" / "stm32f4x.cfg").as_posix(),
    )
    assert "interface/stlink.cfg" in config_path.read_text(encoding="utf-8")

    with pytest.raises(ConfigError) as rejected:
        load_authoritative_config(workspace)

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["field"] == "debuggers.dut.target_cfg"


def test_the_starter_entry_does_not_pick_up_a_toolchain_from_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An entry nobody configured stays inert, on a host that has OpenOCD.

    This is the other half of the rule above. Autodetection used to resolve
    `openocd` off PATH for the starter entry too, so on such a host `agentic-hil
    init` left behind an entry that granted everything, had a real
    program behind it, and drove a board with the skeleton's two relative script
    names, exempt from validation and skipped by `doctor`, because both keyed on
    it being the starter entry. It names no toolchain and nothing finds it one."""
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_executable=None,
        permissions={"allow_flash": True, "allow_reset": True},
        interface_cfg="interface/stlink.cfg",
        target_cfg="target/stm32f4x.cfg",
    )
    # The shipped skeleton names no executable; the conftest writer always does.
    config_file = project_config_path(workspace)
    document = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    document["debuggers"]["dut"]["executable"] = None
    document["debuggers"]["dut"]["probe_id"] = None
    config_file.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name, *args, **kwargs: str(FAKE_OPENOCD) if "openocd" in str(name).lower() else None)
    monkeypatch.setattr("agentic_hil.config.host_debugger_executable", host_debugger_executable)

    config = load_authoritative_config(workspace)

    entry = config.debuggers["dut"]
    assert debugger_is_placeholder(entry), "an entry nobody configured must not acquire a toolchain at load"
    assert not debugger_drives_hardware(config, entry)
    assert entry.executable is not None and executable_is_disabled(entry.executable)
    # And the relative script names it still carries reach no program: the entry
    # is inert, which is the only reason it may keep them.
    assert entry.interface_cfg == "interface/stlink.cfg"


def test_an_openocd_entry_with_no_mutation_grant_is_still_validated_under_version_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reading is a way in, so script validation may not key on the write grants.

    `allow_probe`, `allow_flash` and `allow_reset` all false, and under version 2
    that stops nothing: reading needs no grant, so `probe_target` on this entry
    starts the real OpenOCD behind it. Validation used to be conditional on those
    three, so this exact configuration loaded with two unchecked script paths in
    it and `doctor` skipped the entry: a debugger run on files no part of this
    configuration had looked at."""
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        config_version=2,
        debugger_executable=FAKE_OPENOCD,
        permissions={"allow_probe": False, "allow_flash": False, "allow_reset": False, "allow_raw_debugger_commands": False, "allow_mass_erase": False},
        interface_cfg=(tmp_path / "no-such-script-tree" / "stlink.cfg").as_posix(),
    )

    with pytest.raises(ConfigError) as rejected:
        load_authoritative_config(workspace)

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["field"] == "debuggers.dut.interface_cfg"


def test_a_read_free_entry_without_mutation_grants_is_checked_by_doctor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The set `doctor` checks is the set config load validated, read model included.

    Same entry as above with its scripts made absolute: it loads, and it must not
    then be skipped. An entry nothing validated and nothing checks, that a probe
    read still reaches, is the pair of holes this predicate closes at once."""
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        config_version=2,
        debugger_executable=FAKE_OPENOCD,
        permissions={"allow_probe": False, "allow_flash": False, "allow_reset": False, "allow_raw_debugger_commands": False, "allow_mass_erase": False},
    )

    config = load_authoritative_config(workspace)

    entry = config.debuggers["dut"]
    assert not debugger_is_placeholder(entry)
    assert debugger_drives_hardware(config, entry), "a read-free entry with a toolchain is reachable and must be checked"


def test_a_configured_openocd_entry_resolves_from_path_and_is_validated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`executable: null` on an identified bench is a PATH lookup, not a starter.

    The starter exemption used to ask only about the type, the two skeleton
    script names and the absent executable, so a bench somebody had identified
    with a probe serial (the shape the served worked example shows) was called
    untouched on a host that has OpenOCD: no PATH candidate was tried, the entry
    took the disabled marker, and `doctor` skipped a fully configured bench. An
    entry that names a board is not the shipped skeleton."""
    skeleton = DebuggerConfig(
        type="openocd",
        executable=None,
        probe_id=None,
        target_type=None,
        interface="SWD",
        interface_cfg="interface/stlink.cfg",
        target_cfg="target/stm32f4x.cfg",
        flash_address=None,
        timeout_s=60,
    )
    assert debugger_is_starter_entry(skeleton), "the untouched skeleton entry is the one exemption"
    for named in (
        replace(skeleton, probe_id="066AFF495451885087171450"),
        replace(skeleton, resource_id="bench-a"),
        replace(skeleton, target_type="stm32f4x"),
        replace(skeleton, flash_address="0x08000000"),
    ):
        assert not debugger_is_starter_entry(named), "an entry that names a board is not untouched"

    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        config_version=2,
        debugger_executable=None,
        probe_id="066AFF495451885087171450",
    )
    config_file = project_config_path(workspace)
    document = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    document["debuggers"]["dut"]["executable"] = None
    config_file.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name, *args, **kwargs: str(FAKE_OPENOCD) if "openocd" in str(name).lower() else None)
    monkeypatch.setattr("agentic_hil.config.host_debugger_executable", host_debugger_executable)

    config = load_authoritative_config(workspace)

    entry = config.debuggers["dut"]
    assert entry.executable == str(FAKE_OPENOCD.resolve())
    assert not debugger_is_placeholder(entry)
    assert debugger_drives_hardware(config, entry)


def test_a_configured_openocd_entry_from_path_keeps_no_unchecked_script_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The other half of the same rule: resolved from PATH means validated too.

    The identified entry above with a script path that is nowhere on this host.
    It is not the starter entry, so it acquires the toolchain, and having one,
    every path it states is checked."""
    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        config_version=2,
        debugger_executable=None,
        probe_id="066AFF495451885087171450",
        interface_cfg=(tmp_path / "no-such-script-tree" / "stlink.cfg").as_posix(),
    )
    config_file = project_config_path(workspace)
    document = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    document["debuggers"]["dut"]["executable"] = None
    config_file.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name, *args, **kwargs: str(FAKE_OPENOCD) if "openocd" in str(name).lower() else None)
    monkeypatch.setattr("agentic_hil.config.host_debugger_executable", host_debugger_executable)

    with pytest.raises(ConfigError) as rejected:
        load_authoritative_config(workspace)

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["field"] == "debuggers.dut.interface_cfg"


def test_the_served_worked_example_is_not_an_inert_starter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The example a caller copies has to satisfy the rules a caller is held to.

    It shows an identified OpenOCD bench with `executable: null`, so under the
    corrected starter predicate it resolves from PATH and its scripts are
    validated, which means the example's own scripts must be absolute paths
    outside the workspace, or the file it teaches people to write is one config
    load refuses."""
    example = yaml.safe_load(CONFIG_WORKED_EXAMPLE)
    entry = example["debuggers"]["dut"]

    assert entry["executable"] is None
    assert entry["probe_id"]
    for field in ("interface_cfg", "target_cfg"):
        script = PurePosixPath(entry[field])
        assert script.is_absolute() or entry[field][1:3] == ":/", f"{field} must be absolute"
        assert not entry[field].startswith(example["workspace_root"]), f"{field} must be outside the workspace"

    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        config_version=2,
        debugger_executable=None,
        probe_id=entry["probe_id"],
        interface_cfg=entry["interface_cfg"],
        target_cfg=entry["target_cfg"],
    )
    config_file = project_config_path(workspace)
    document = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    document["debuggers"]["dut"]["executable"] = None
    config_file.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name, *args, **kwargs: str(FAKE_OPENOCD) if "openocd" in str(name).lower() else None)
    monkeypatch.setattr("agentic_hil.config.host_debugger_executable", host_debugger_executable)

    # The example's own scripts do not exist on this host, so the failure it must
    # not produce is the starter one: a disabled marker and a skipped bench.
    # Whatever load says, it says it about a resolved toolchain.
    try:
        config = load_authoritative_config(workspace)
    except ConfigError as error:
        assert error.error_type == "config_invalid"
        assert error.details["field"].startswith("debuggers.dut.")
    else:
        assert not debugger_is_placeholder(config.debuggers["dut"])


def test_artifact_root_symlink_cannot_pivot_after_startup(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    service = AgenticHILToolService(config)
    outside = tmp_path / "outside-artifacts"
    outside.mkdir()
    (outside / "firmware.elf").write_bytes(b"\x7fELFfake")
    try:
        (tmp_path / "build").symlink_to(outside, target_is_directory=True)
    except OSError as error:
        service.close()
        pytest.skip(f"directory symlinks unavailable: {error}")

    try:
        result = service.call("flash_firmware", {"image_path": "build/firmware.elf"})
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "artifact_validation_failed"
    assert result["validation"]["allowed_root"] is True
    assert result["validation"]["regular_file"] is False


def test_report_directory_symlink_is_rejected(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    service = AgenticHILToolService(config)
    outside = tmp_path / "outside-reports"
    outside.mkdir()
    try:
        (tmp_path / ".agentic-hil" / "reports").symlink_to(outside, target_is_directory=True)
    except OSError as error:
        service.close()
        pytest.skip(f"directory symlinks unavailable: {error}")

    try:
        result = service.call("get_last_report")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "report_not_found"


def test_last_report_file_symlink_is_rejected_without_reading_target(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    reports = tmp_path / ".agentic-hil" / "reports"
    reports.mkdir(parents=True)
    outside = tmp_path / "outside-report.json"
    outside.write_text('{"secret": "must-not-be-read"}\n', encoding="utf-8")
    report_path = reports / "last-report.json"
    try:
        report_path.symlink_to(outside)
    except OSError as error:
        pytest.skip(f"file symlinks unavailable: {error}")
    service = AgenticHILToolService(config)
    try:
        result = service.call("get_last_report")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "report_not_found"
    assert "must-not-be-read" not in json.dumps(result)


def test_parallel_jsonl_appends_keep_every_event_exactly_once(tmp_path: Path) -> None:
    log_path = tmp_path / "events.jsonl"

    with ThreadPoolExecutor(max_workers=32) as executor:
        list(executor.map(lambda event_id: append_jsonl(str(log_path), {"event_id": event_id}), range(1000)))

    events = [json.loads(line)["event_id"] for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(events) == 1000
    assert sorted(events) == list(range(1000))


def test_report_path_is_not_claimed_when_canonical_state_write_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path)
    monkeypatch.setattr("agentic_hil.report.write_report_state", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("state denied")))

    result = write_report(config, {"ok": True, "tool": "probe_target"})

    assert result["audit_ok"] is False
    assert "report_path" not in result


def test_report_path_is_not_claimed_when_workspace_snapshot_write_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agentic_hil import report as report_module

    config = load_test_config(tmp_path)
    original_write = report_module.safe_write_text

    def fail_snapshot(config, path, text, **kwargs):
        if Path(path).name == "last-report.json":
            raise OSError("snapshot denied")
        return original_write(config, path, text, **kwargs)

    monkeypatch.setattr("agentic_hil.report.safe_write_text", fail_snapshot)

    result = write_report(config, {"ok": True, "tool": "probe_target"})

    assert result["audit_ok"] is False
    assert "report_path" not in result


def test_canonical_report_is_not_left_green_when_the_workspace_mirror_write_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The trusted per-run copy is written before the mirror; a mirror write that
    fails afterwards must not leave that copy asserting a success the returned
    result rejects. The archive is what an auditor enumerates, so it inspects the
    file itself rather than only the stripped path field."""
    from agentic_hil import report as report_module

    config = load_test_config(tmp_path)
    canonical = canonical_run_report_path(config, "run-mirror-fault")
    original_write = report_module.safe_write_text

    def fail_snapshot(config, path, text, **kwargs):
        if Path(path).name == "last-report.json":
            raise OSError("snapshot denied")
        return original_write(config, path, text, **kwargs)

    monkeypatch.setattr("agentic_hil.report.safe_write_text", fail_snapshot)

    result = write_report(config, {"ok": True, "tool": "probe_target", "run": "run-mirror-fault"})

    assert result["audit_ok"] is False
    assert "report_path" not in result
    assert "canonical_report_path" not in result
    # The per-run file is either gone or the audit-failed document, never the
    # green record the failed call would otherwise have left standing.
    if canonical.exists():
        recorded = json.loads(canonical.read_text(encoding="utf-8"))
        # Reconciled to the audit-failed result the call returned, so the trusted
        # archive never carries the `audit_ok: true` the original green document
        # had. `ok` tracks the returned result, which `mark_audit_failure` leaves
        # untouched; `audit_ok` is the field the stale-green defect turned on.
        assert recorded.get("audit_ok") is False
        assert recorded.get("audit_ok") == result.get("audit_ok")


def test_canonical_report_is_not_left_green_when_the_state_write_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same stale-green hole from the other required write: the per-run copy
    and the mirror have both landed green by the time ``write_report_state``
    fails, and the returned result is audit-failed, so the trusted copy must be
    reconciled to it rather than left claiming success."""
    config = load_test_config(tmp_path)
    canonical = canonical_run_report_path(config, "run-state-fault")
    monkeypatch.setattr("agentic_hil.report.write_report_state", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("state denied")))

    result = write_report(config, {"ok": True, "tool": "probe_target", "run": "run-state-fault"})

    assert result["audit_ok"] is False
    assert "report_path" not in result
    assert "canonical_report_path" not in result
    if canonical.exists():
        recorded = json.loads(canonical.read_text(encoding="utf-8"))
        # Reconciled to the audit-failed result the call returned, so the trusted
        # archive never carries the `audit_ok: true` the original green document
        # had. `ok` tracks the returned result, which `mark_audit_failure` leaves
        # untouched; `audit_ok` is the field the stale-green defect turned on.
        assert recorded.get("audit_ok") is False
        assert recorded.get("audit_ok") == result.get("audit_ok")


def test_canonical_report_stays_non_green_when_both_cleanup_attempts_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Round-1 finding 1: even when BOTH the corrective rewrite and the removal
    of the per-run copy fail after a required write faults, the trusted archive
    must never be left standing as a success the returned result rejected.

    The copy is staged as a non-green placeholder and promoted to the green
    document only after every other required write commits, so a mirror-write
    fault leaves the placeholder in place with no promotion. With both cleanup
    attempts denied, that non-green placeholder is what remains -- never a green
    attestation, which is what makes the guarantee independent of best-effort
    cleanup succeeding."""
    from agentic_hil import report as report_module

    config = load_test_config(tmp_path)
    canonical = canonical_run_report_path(config, "run-both-cleanups-fail")

    original_atomic = report_module.atomic_write_text
    canonical_writes = {"count": 0}

    def flaky_atomic(path, text, **kwargs):
        # The first write to the per-run path is the staged placeholder and must
        # land so the file is genuinely on disk; every later write to it (the
        # corrective rewrite) fails, standing in for a disk gone read-only.
        if Path(path) == canonical:
            canonical_writes["count"] += 1
            if canonical_writes["count"] > 1:
                raise OSError("canonical rewrite denied")
        return original_atomic(path, text, **kwargs)

    original_safe = report_module.safe_write_text

    def fail_mirror(config, path, text, **kwargs):
        if Path(path).name == "last-report.json":
            raise OSError("mirror denied")
        return original_safe(config, path, text, **kwargs)

    original_unlink = Path.unlink

    def fail_canonical_unlink(self, *args, **kwargs):
        if self == canonical:
            raise OSError("unlink denied")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(report_module, "atomic_write_text", flaky_atomic)
    monkeypatch.setattr(report_module, "safe_write_text", fail_mirror)
    monkeypatch.setattr(Path, "unlink", fail_canonical_unlink)

    result = write_report(config, {"ok": True, "tool": "probe_target", "run": "run-both-cleanups-fail"})

    assert result["audit_ok"] is False
    assert "report_path" not in result
    assert "canonical_report_path" not in result
    # Both cleanup attempts were denied, so the staged file is still on disk...
    assert canonical.exists()
    recorded = json.loads(canonical.read_text(encoding="utf-8"))
    # ...but it is the non-green placeholder, never the green success the original
    # green document would have been. The staged form is what protects the
    # invariant when cleanup cannot run at all.
    assert recorded.get("audit_ok") is False
    assert not (recorded.get("ok") is True and recorded.get("audit_ok") is not False)


def test_canonical_report_promotion_after_replace_is_reported_as_the_committed_green(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Round-2 finding 1: the promotion's ``os.replace`` commits the green
    document before ``atomic_write_bytes`` fsyncs the parent directory, so an
    error raised there can leave the green document already on disk. The returned
    result must not then claim an audit failure while that green record stands. It
    is reconciled to what actually committed, so the result reports the success
    the trusted copy now records rather than a failure the file would contradict.

    The promotion write is modelled as a rename that landed followed by a
    durability fsync that did not: the green document is written through, then an
    error is raised. Both reconciliation attempts (the corrective rewrite and the
    removal) are denied as well, to show the consistency does not depend on
    best-effort cleanup running: the committed green document is itself the honest
    answer, and the returned result matches it."""
    from agentic_hil import report as report_module

    config = load_test_config(tmp_path)
    canonical = canonical_run_report_path(config, "run-promote-after-replace")

    original_atomic = report_module.atomic_write_text
    canonical_writes = {"count": 0}

    def flaky_atomic(path, text, **kwargs):
        if Path(path) == canonical:
            canonical_writes["count"] += 1
            if canonical_writes["count"] == 2:
                # The promotion: let the rename land the green document, then
                # raise as a parent-directory fsync failing after os.replace.
                original_atomic(path, text, **kwargs)
                raise OSError("directory fsync failed after replace")
            if canonical_writes["count"] > 2:
                # Any corrective rewrite is denied, standing in for a disk that
                # can no longer be written.
                raise OSError("canonical rewrite denied")
        return original_atomic(path, text, **kwargs)

    original_unlink = Path.unlink

    def fail_canonical_unlink(self, *args, **kwargs):
        if self == canonical:
            raise OSError("unlink denied")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(report_module, "atomic_write_text", flaky_atomic)
    monkeypatch.setattr(Path, "unlink", fail_canonical_unlink)

    result = write_report(config, {"ok": True, "tool": "probe_target", "run": "run-promote-after-replace"})

    # The green document committed, so the result reports the success it records
    # rather than an audit failure the standing green file would contradict.
    assert result["audit_ok"] is not False
    assert result["ok"] is True
    assert canonical.exists()
    recorded = json.loads(canonical.read_text(encoding="utf-8"))
    # The committed file is the green document, and the returned result agrees
    # with it: no returned audit failure coexists with a green trusted record.
    assert recorded.get("audit_ok") is True
    assert "canonical_write_pending" not in recorded
    assert recorded.get("audit_ok") == result.get("audit_ok")
    # Exactly two writes reached the per-run path: the staged placeholder and the
    # promotion whose rename landed. No corrective rewrite was needed, because the
    # result was reconciled to the committed green document, not the other way.
    assert canonical_writes["count"] == 2


def test_canonical_report_promotion_failing_before_its_replace_stays_non_green(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The other half of round-2 finding 1: when the promotion fails before its
    rename, the green document never committed and the staged placeholder is
    still on disk. Reading the copy back shows it is not the green document, so
    the result is marked audit-failed as before, and with both reconciliation
    attempts denied the non-green placeholder is what remains, never a green
    record the returned failure rejects."""
    from agentic_hil import report as report_module

    config = load_test_config(tmp_path)
    canonical = canonical_run_report_path(config, "run-promote-before-replace")

    original_atomic = report_module.atomic_write_text
    canonical_writes = {"count": 0}

    def flaky_atomic(path, text, **kwargs):
        if Path(path) == canonical:
            canonical_writes["count"] += 1
            if canonical_writes["count"] >= 2:
                # The promotion and any corrective rewrite raise before touching
                # the file, standing in for an atomic write that failed ahead of
                # its os.replace, so the staged placeholder is left untouched.
                raise OSError("canonical write denied")
        return original_atomic(path, text, **kwargs)

    original_unlink = Path.unlink

    def fail_canonical_unlink(self, *args, **kwargs):
        if self == canonical:
            raise OSError("unlink denied")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(report_module, "atomic_write_text", flaky_atomic)
    monkeypatch.setattr(Path, "unlink", fail_canonical_unlink)

    result = write_report(config, {"ok": True, "tool": "probe_target", "run": "run-promote-before-replace"})

    assert result["audit_ok"] is False
    assert "report_path" not in result
    assert "canonical_report_path" not in result
    # The staged placeholder never got promoted and both cleanups were denied, so
    # it is still on disk: non-green, never the green success the failed call
    # would otherwise have left standing.
    assert canonical.exists()
    recorded = json.loads(canonical.read_text(encoding="utf-8"))
    assert recorded.get("audit_ok") is False
    assert recorded.get("canonical_write_pending") is True


def test_the_readback_is_never_green_when_promotion_and_its_corrective_state_write_both_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review round 0, finding 1: the trusted readback must never be green for a
    call that returned ``audit_ok: false``.

    The hole was a state write that persisted the green snapshot *before* the
    per-run copy was promoted: if the promotion then failed before its replace and
    the corrective state rewrite failed too, the returned result was audit-failed
    while ``read_last_report`` still answered green from that first write. The fix
    stages the readback non-green in lockstep with the per-run copy, turning it
    green only once the green document is promoted. Here the promotion fails before
    its replace and every state write after the first is denied, so the returned
    result is audit-failed and the readback still on disk is the staged,
    non-green one -- never the green success the call rejected."""
    from agentic_hil import report as report_module

    config = load_test_config(tmp_path)
    canonical = canonical_run_report_path(config, "run-both-writes-fail")

    original_atomic = report_module.atomic_write_text
    canonical_writes = {"count": 0}

    def flaky_atomic(path, text, **kwargs):
        # The staged per-run copy lands; the promotion (its second write) and any
        # corrective rewrite fail before their replace, so the placeholder stands.
        if Path(path) == canonical:
            canonical_writes["count"] += 1
            if canonical_writes["count"] >= 2:
                raise OSError("canonical write denied")
        return original_atomic(path, text, **kwargs)

    original_state = report_module.write_report_state

    def flaky_state(cfg, state):
        # The staged, non-green readback (its `last_report` carries the pending
        # marker) lands, as does the initial state file. Only the corrective
        # rewrite -- the audit-failed record with no pending marker, written after
        # the promotion fails -- is denied, standing in for a disk that has gone
        # read-only mid-transaction.
        last = state.get("last_report")
        if isinstance(last, dict) and last.get("audit_ok") is False and not last.get("canonical_write_pending"):
            raise OSError("state denied")
        return original_state(cfg, state)

    monkeypatch.setattr(report_module, "atomic_write_text", flaky_atomic)
    monkeypatch.setattr(report_module, "write_report_state", flaky_state)

    result = write_report(config, {"ok": True, "tool": "probe_target", "run": "run-both-writes-fail"})

    # The returned result is audit-failed...
    assert result["audit_ok"] is False
    assert "report_path" not in result

    # ...and the trusted readback is not green. It is the staged, non-green record
    # the first write left, so a caller that reads it back can never mistake this
    # rejected call for a success.
    monkeypatch.setattr(report_module, "write_report_state", original_state)
    monkeypatch.setattr(report_module, "atomic_write_text", original_atomic)
    readback = read_last_report(config)
    assert readback.get("audit_ok") is False
    assert not (readback.get("ok") is True and readback.get("audit_ok") is not False)
    assert readback.get("canonical_write_pending") is True


def test_a_promoted_success_leaves_the_previous_real_failure_in_last_failure(tmp_path: Path) -> None:
    """A run that succeeded is not the last failure, and does not erase the one that was.

    The trusted readback is staged non-green while a successful run waits for its
    per-run copy to be promoted, and the failure record used to be decided from
    that readback. Since the placeholder is non-green by construction, every
    promoted success filed itself as the last failure: `classify_last_error`
    answered `audit_failed` for a run that worked, and the real previous failure,
    the one an operator or an agent looks up after a red run, was gone (#411).
    A failure record advances on the run's own verdict; a marker that exists only
    between two writes was never a verdict."""
    config = load_test_config(tmp_path)

    red = write_report(config, {"ok": False, "tool": "flash_firmware", "run": "run-red", "error_type": "flash_failed", "summary": "Flashing failed."})
    assert red["audit_ok"] is True
    assert read_last_failure(config)["error_type"] == "flash_failed"

    green = write_report(config, {"ok": True, "tool": "probe_target", "run": "run-green"})
    assert green["audit_ok"] is True

    # The red run is still the last failure, and the record is its own document,
    # not the staging placeholder of the run that came after it.
    recorded = read_last_failure(config)
    assert recorded.get("run") == "run-red"
    assert recorded.get("error_type") == "flash_failed"
    assert "canonical_write_pending" not in recorded
    # The tool an operator actually calls says the same thing.
    classified = classify_failure_report(config, lambda _error_type: [])
    assert classified["error_type"] == "flash_failed"

    # ...while the readback the promotion story rests on is untouched: the
    # successful run is the last report, green, with no pending marker left on it.
    last = read_last_report(config)
    assert last.get("run") == "run-green"
    assert last.get("audit_ok") is True
    assert "canonical_write_pending" not in last


def test_a_failing_run_after_a_success_records_its_own_error_as_last_failure(tmp_path: Path) -> None:
    """The mirror case: a success records no failure at all, and the next real
    failure is what the record advances to.

    Pinning only that a success leaves the record alone would also be satisfied by
    a record that never moves, which is the same operator reading the wrong error,
    so both halves are asserted here: nothing to classify after the green run, the
    red run's own error type after it, and the staging marker in neither."""
    config = load_test_config(tmp_path)

    write_report(config, {"ok": True, "tool": "probe_target", "run": "run-green"})

    assert read_last_failure(config).get("error_type") == "report_not_found"

    write_report(config, {"ok": False, "tool": "reset_target", "run": "run-red", "error_type": "reset_failed", "summary": "Reset failed."})

    recorded = read_last_failure(config)
    assert recorded.get("run") == "run-red"
    assert recorded.get("error_type") == "reset_failed"
    assert "canonical_write_pending" not in recorded
    assert classify_failure_report(config, lambda _error_type: [])["error_type"] == "reset_failed"


def test_a_run_whose_audit_genuinely_failed_is_recorded_as_the_last_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading the failure record off the run's verdict must still record a real
    audit failure, including one that only happens after the readback was staged.

    The promotion here fails before its rename, so a run that asked to be a
    success is returned audit-failed. That verdict is a failure with nothing else
    to name it, and it is what the record has to carry: this run's handle, the
    write error that produced the verdict, and the audit-failed document rather
    than the placeholder that stood in the same slot moments earlier."""
    from agentic_hil import report as report_module

    config = load_test_config(tmp_path)
    canonical = canonical_run_report_path(config, "run-audit-failed")

    original_atomic = report_module.atomic_write_text
    canonical_writes = {"count": 0}

    def flaky_atomic(path, text, **kwargs):
        # The staged per-run copy lands; the promotion and any corrective rewrite
        # raise before their replace, standing in for a disk that stopped taking
        # writes mid-transaction.
        if Path(path) == canonical:
            canonical_writes["count"] += 1
            if canonical_writes["count"] >= 2:
                raise OSError("canonical write denied")
        return original_atomic(path, text, **kwargs)

    monkeypatch.setattr(report_module, "atomic_write_text", flaky_atomic)

    result = write_report(config, {"ok": True, "tool": "probe_target", "run": "run-audit-failed"})

    monkeypatch.setattr(report_module, "atomic_write_text", original_atomic)
    assert result["audit_ok"] is False

    recorded = read_last_failure(config)
    assert recorded.get("run") == "run-audit-failed"
    assert recorded.get("audit_ok") is False
    assert recorded.get("audit_error", {}).get("backend_error") == "canonical write denied"
    assert "canonical_write_pending" not in recorded
    assert classify_failure_report(config, lambda _error_type: [])["error_type"] == "audit_failed"


def test_a_success_state_write_that_lands_after_a_failed_replace_stays_a_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review round 1, finding 1: the first state write can raise after its
    ``os.replace`` has already committed the document, the same post-replace
    ambiguity the promotion path resolves by reading disk. When the requested state
    is on disk only the durability fsync failed, so the run is reconciled to what
    committed rather than turned into an audit failure whose error nothing records.
    The earlier code returned ``audit_ok: false`` while ``read_last_report`` still
    held the staged, non-green placeholder and ``read_last_failure`` answered
    ``report_not_found``: a failed call no operator could look up.

    No failure precedes the run here. The staged state write lands and then raises;
    the run is reconciled to the success it committed and the trusted records agree
    with it."""
    from agentic_hil import report as report_module

    config = load_test_config(tmp_path)

    original_state = report_module.write_report_state
    staged_writes = {"count": 0}

    def flaky_state(cfg, state):
        last = state.get("last_report")
        if isinstance(last, dict) and last.get("canonical_write_pending") is True:
            # The first (staged, non-green) state write of the promoting run: let
            # the rename land it, then raise as a parent-directory fsync failing
            # after os.replace.
            staged_writes["count"] += 1
            original_state(cfg, state)
            raise OSError("state directory fsync failed after replace")
        return original_state(cfg, state)

    monkeypatch.setattr(report_module, "write_report_state", flaky_state)

    result = write_report(config, {"ok": True, "tool": "probe_target", "run": "run-after-replace"})

    monkeypatch.setattr(report_module, "write_report_state", original_state)

    # The staged write raised after committing, exactly once.
    assert staged_writes["count"] == 1
    # The committed state stands, so the run is the success it recorded rather than
    # an audit failure the trusted records would contradict.
    assert result["audit_ok"] is not False
    assert result["ok"] is True
    # read_last_report is the green run, never the staged placeholder a failed call
    # would have left behind, and a run that worked records no failure.
    last = read_last_report(config)
    assert last.get("run") == "run-after-replace"
    assert last.get("audit_ok") is True
    assert "canonical_write_pending" not in last
    assert read_last_failure(config).get("error_type") == "report_not_found"
    assert classify_failure_report(config, lambda _error_type: [])["error_type"] == "report_not_found"


def test_a_success_state_write_that_lands_after_a_failed_replace_leaves_a_previous_failure_intact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The other half of review round 1, finding 1: with an older failure present,
    the earlier code returned an audit failure while ``read_last_failure`` still
    answered the *stale* previous failure, so an operator reading it after the
    failed call was pointed at the wrong error.

    The staged state write lands and then raises. Because the requested state is on
    disk the run is reconciled to the success it committed, so it is no failure at
    all: the previous failure legitimately stands, and no failed call coexists with
    a failure record that does not name it."""
    from agentic_hil import report as report_module

    config = load_test_config(tmp_path)

    red = write_report(config, {"ok": False, "tool": "flash_firmware", "run": "run-red", "error_type": "flash_failed", "summary": "Flashing failed."})
    assert red["audit_ok"] is True
    assert read_last_failure(config)["error_type"] == "flash_failed"

    original_state = report_module.write_report_state
    staged_writes = {"count": 0}

    def flaky_state(cfg, state):
        last = state.get("last_report")
        if isinstance(last, dict) and last.get("canonical_write_pending") is True:
            staged_writes["count"] += 1
            original_state(cfg, state)
            raise OSError("state directory fsync failed after replace")
        return original_state(cfg, state)

    monkeypatch.setattr(report_module, "write_report_state", flaky_state)

    result = write_report(config, {"ok": True, "tool": "probe_target", "run": "run-green"})

    monkeypatch.setattr(report_module, "write_report_state", original_state)

    assert staged_writes["count"] == 1
    # The run is the success it committed, so it is not the last failure and does
    # not erase the one that was.
    assert result["audit_ok"] is not False
    assert result["ok"] is True
    recorded = read_last_failure(config)
    assert recorded.get("run") == "run-red"
    assert recorded.get("error_type") == "flash_failed"
    assert "canonical_write_pending" not in recorded
    assert classify_failure_report(config, lambda _error_type: [])["error_type"] == "flash_failed"
    # And the readback is the green run, not the staged placeholder.
    last = read_last_report(config)
    assert last.get("run") == "run-green"
    assert last.get("audit_ok") is True
    assert "canonical_write_pending" not in last


def test_a_state_write_that_never_lands_records_the_run_as_the_last_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The reconciliation's other branch: when the first state write fails before
    its replace, the requested state never lands, so a run that asked to be a
    success is a genuinely failed run. It must be recorded as both the last report
    and the last failure with its own error, never leaving an operator's failure
    lookup stale for a call that returned ``audit_ok: false`` (review round 1,
    finding 1)."""
    from agentic_hil import report as report_module

    config = load_test_config(tmp_path)

    original_state = report_module.write_report_state
    staged_writes = {"count": 0}

    def flaky_state(cfg, state):
        last = state.get("last_report")
        if isinstance(last, dict) and last.get("canonical_write_pending") is True:
            # The first (staged) state write fails before its replace, so the
            # requested state never reaches disk.
            staged_writes["count"] += 1
            raise OSError("state write denied")
        return original_state(cfg, state)

    monkeypatch.setattr(report_module, "write_report_state", flaky_state)

    result = write_report(config, {"ok": True, "tool": "probe_target", "run": "run-state-lost"})

    monkeypatch.setattr(report_module, "write_report_state", original_state)

    assert staged_writes["count"] == 1
    assert result["audit_ok"] is False
    assert "report_path" not in result
    assert "canonical_report_path" not in result
    # The failed run is recorded with its own error, not lost behind a stale record.
    recorded = read_last_failure(config)
    assert recorded.get("run") == "run-state-lost"
    assert recorded.get("audit_ok") is False
    assert recorded.get("audit_error", {}).get("backend_error") == "state write denied"
    assert "canonical_write_pending" not in recorded
    assert classify_failure_report(config, lambda _error_type: [])["error_type"] == "audit_failed"
    # The trusted readback names the same audit-failed run.
    last = read_last_report(config)
    assert last.get("run") == "run-state-lost"
    assert last.get("audit_ok") is False


def test_path_lock_registry_does_not_keep_short_lived_paths(tmp_path: Path) -> None:
    """A path leaves the registry with its last holder, and these are the paths.

    The claim is about the hundred keys written here and not about the registry
    being empty. `_PATH_LOCKS` is one dictionary for the whole process, other
    threads in this worker take their own paths in it, and a run that asserted
    emptiness read one of theirs, a held device-lock holder with a live
    reference, as a leak of this test's (#537).

    The same reason rules out clearing it first, which is the more dangerous
    half: a cleared entry is taken out from under the thread holding it, and the
    next acquirer of that key builds a second lock object for the same path, so
    two threads stand inside the section the registry exists to serialise.
    """
    written = [tmp_path / f"event-{index}.jsonl" for index in range(100)]
    keys = {os.path.normcase(str(path)) for path in written}

    for index, path in enumerate(written):
        assert append_jsonl(str(path), {"event_id": index}) is None

    left_behind = sorted(keys & set(_PATH_LOCKS))
    assert not left_behind, left_behind


@pytest.mark.skipif(os.name != "nt", reason="Windows directory-handle behavior")
def test_windows_secure_io_handles_block_parent_rename(tmp_path: Path) -> None:
    parent = tmp_path / "audit"
    parent.mkdir()
    handles = _windows_hold_directory_chain(parent)
    try:
        with pytest.raises(OSError):
            os.replace(parent, tmp_path / "replacement")
    finally:
        _close_windows_handles(handles)


def test_can_close_failure_retains_session_for_retry(tmp_path: Path) -> None:
    config = load_test_config(tmp_path, can_buses_yaml=CAN_BUS_YAML)

    class RetryAdapter:
        adapter_name = "process"

        def __init__(self) -> None:
            self.active = True
            self.attempts = 0

        def close(self) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("bridge busy")
            self.active = False

        def status(self) -> dict:
            return {"active": self.active}

    adapter = RetryAdapter()
    log_path = tmp_path / ".agentic-hil" / "logs" / "can.jsonl"
    log_path.parent.mkdir(parents=True)
    session = CanBusSession("bench", config.can_buses["bench"], adapter, str(log_path))  # type: ignore[arg-type]
    service = CanBusService(config)
    service.sessions[("bench", None)] = session

    first = service.session_stop("bench")
    second = service.session_stop("bench")

    assert first["error_type"] == "can_adapter_close_failed"
    assert second["ok"] is True
    assert adapter.attempts == 2
    assert ("bench", None) not in service.sessions


def test_unavailable_audit_prevents_hardware_action(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    backend = SimpleNamespace(
        probe_target=lambda: calls.append("probe") or {"ok": True, "tool": "probe_target"},
        close=lambda: None,
    )
    service = AgenticHILToolService(load_test_config(tmp_path), backend=backend)
    monkeypatch.setattr("agentic_hil.report.safe_write_text", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")))
    try:
        result = service.call("probe_target")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "audit_unavailable"
    assert result["side_effect_committed"] is False
    assert calls == []


def test_com_log_path_failure_does_not_open_serial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []

    def serial_open(*args, **kwargs):
        opened.append("serial")
        return SimpleNamespace(is_open=True, close=lambda: None)

    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=serial_open))
    monkeypatch.setattr("agentic_hil.comports.logs_directory", lambda config: (_ for _ in ()).throw(ConfigError("unsafe_configured_path", "bad log path")))
    service = ComPortService(load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML))

    result = service.session_start("dut")

    assert result["error_type"] == "audit_unavailable"
    assert opened == []
    assert service.sessions == {}


def test_can_log_path_failure_does_not_open_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []

    monkeypatch.setattr("agentic_hil.can.logs_directory", lambda config: (_ for _ in ()).throw(ConfigError("unsafe_configured_path", "bad log path")))
    monkeypatch.setattr("agentic_hil.can.open_adapter", lambda *args, **kwargs: opened.append("adapter") or {"ok": True})
    service = CanBusService(load_test_config(tmp_path, can_buses_yaml=CAN_BUS_YAML))

    result = service.session_start("bench")

    assert result["error_type"] == "audit_unavailable"
    assert opened == []
    assert service.sessions == {}


def test_post_action_report_failure_preserves_committed_flash_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    firmware = tmp_path / "build" / "firmware.elf"
    firmware.parent.mkdir()
    firmware.write_bytes(b"\x7fELFfake")
    config = load_test_config(tmp_path, debugger_type="stlink")
    service = AgenticHILToolService(config)
    from agentic_hil import report as report_module

    original_write = report_module.safe_write_text

    def fail_last_report(config, path, text, **kwargs):
        if Path(path).name == "last-report.json":
            raise OSError("disk full")
        return original_write(config, path, text, **kwargs)

    monkeypatch.setattr(report_module, "safe_write_text", fail_last_report)
    try:
        result = service.call("flash_firmware", {"image_path": "build/firmware.elf"})
    finally:
        service.close()

    assert result["ok"] is True
    assert result["side_effect_committed"] is True
    assert result["audit_ok"] is False
    assert result["retry_safe"] is False
    assert result["audit_error"]["backend_error"] == "disk full"


def test_gdbmi_close_always_runs_process_tree_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    child = SimpleNamespace(poll=lambda: 0, wait=lambda timeout: 0)
    client = object.__new__(GdbMiClient)
    client.child = child
    client.exited = threading.Event()
    client.exited.set()
    calls: list[object] = []
    monkeypatch.setattr("agentic_hil.gdbmi.terminate_process_tree", lambda process, timeout: calls.append(process))

    client.close(0.1)

    assert calls == [child]


def test_debug_server_cleanup_runs_after_leader_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    child = SimpleNamespace(poll=lambda: 0)
    sessions = object.__new__(GdbDebugSessions)
    sessions._audit_broken = None
    sessions._server_steps = OPENOCD_GDB_SERVER_STEPS
    sessions._write_session_log = lambda session: None
    session = SimpleNamespace(gdb=None, server=child, companion=None)
    calls: list[object] = []
    monkeypatch.setattr("agentic_hil.backends.gdbdebug.terminate_process_tree", lambda process, timeout: calls.append(process))

    result = sessions._cleanup_session(session, 0.1)

    assert result is None
    assert calls == [child]


def test_audit_ready_rejects_last_failure_symlink(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    reports = tmp_path / ".agentic-hil" / "reports"
    reports.mkdir(parents=True)
    outside = tmp_path / "outside-last-failure.json"
    outside.write_text("{}\n", encoding="utf-8")
    target = reports / "last-failure.json"
    try:
        target.symlink_to(outside)
    except OSError as error:
        pytest.skip(f"file symlinks unavailable: {error}")

    with pytest.raises(ConfigError) as rejected:
        ensure_audit_ready(config)

    assert rejected.value.error_type == "unsafe_configured_path"


def test_audit_ready_rejects_last_failure_hardlink(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    reports = tmp_path / ".agentic-hil" / "reports"
    reports.mkdir(parents=True)
    outside = tmp_path / "outside-last-failure.json"
    outside.write_text("{}\n", encoding="utf-8")
    target = reports / "last-failure.json"
    try:
        os.link(outside, target)
    except OSError as error:
        pytest.skip(f"hard links unavailable: {error}")

    with pytest.raises(ConfigError) as rejected:
        ensure_audit_ready(config)

    assert rejected.value.error_type == "unsafe_configured_path"


@pytest.mark.skipif(os.name == "nt", reason="POSIX FIFO regression")
def test_audit_ready_rejects_fifo_before_hardware_runs(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    reports = tmp_path / ".agentic-hil" / "reports"
    reports.mkdir(parents=True)
    os.mkfifo(reports / "last-failure.json")
    calls: list[str] = []
    backend = SimpleNamespace(probe_target=lambda: calls.append("hardware") or {"ok": True}, close=lambda: None)
    service = AgenticHILToolService(config, backend=backend)
    try:
        result = service.call("probe_target")
    finally:
        service.close()

    assert result["error_type"] == "audit_unavailable"
    assert result["audit_ok"] is False
    assert calls == []


def test_report_pair_lock_keeps_last_files_on_same_operation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path)
    from agentic_hil import report as report_module

    original_write = report_module.safe_write_text
    first_failure_started = threading.Event()
    release_first = threading.Event()
    second_write_started = threading.Event()

    def controlled_write(config, path, text, **kwargs):
        payload = json.loads(text)
        if payload["operation"] == "A" and Path(path).name == "last-failure.json":
            first_failure_started.set()
            assert release_first.wait(scaled_time_bound(5))
        if payload["operation"] == "B":
            second_write_started.set()
        return original_write(config, path, text, **kwargs)

    monkeypatch.setattr(report_module, "safe_write_text", controlled_write)
    failures: list[Exception] = []

    def write(operation: str) -> None:
        try:
            write_report(config, {"ok": False, "operation": operation, "error_type": "test_failure"})
        except Exception as error:
            failures.append(error)

    first = threading.Thread(target=write, args=("A",))
    second = threading.Thread(target=write, args=("B",))
    first.start()
    assert first_failure_started.wait(scaled_time_bound(5))
    second.start()
    assert not second_write_started.wait(scaled_time_bound(0.1))
    release_first.set()
    first.join(5)
    second.join(5)

    assert failures == []
    assert not first.is_alive() and not second.is_alive()
    reports = tmp_path / ".agentic-hil" / "reports"
    assert json.loads((reports / "last-report.json").read_text(encoding="utf-8"))["operation"] == "B"
    assert json.loads((reports / "last-failure.json").read_text(encoding="utf-8"))["operation"] == "B"


def test_canonical_report_state_and_lock_are_outside_workspace(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)

    result = write_report(config, {"ok": False, "operation": "A", "error_type": "test_failure"})

    assert result["audit_ok"] is True
    assert not Path(report_state_path(config)).is_relative_to(tmp_path)
    assert not Path(report_lock_path(config)).is_relative_to(tmp_path)


def test_canonical_report_state_ignores_mismatched_compatibility_snapshots(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    write_report(config, {"ok": False, "operation": "A", "error_type": "test_failure"})
    reports = tmp_path / ".agentic-hil" / "reports"
    reports.joinpath("last-report.json").write_text('{"ok": false, "operation": "B"}\n', encoding="utf-8")
    reports.joinpath("last-failure.json").write_text('{"ok": false, "operation": "B"}\n', encoding="utf-8")

    assert read_last_report(config)["operation"] == "A"
    assert read_last_failure(config)["operation"] == "A"


def test_second_snapshot_failure_is_recorded_atomically_in_canonical_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path)
    from agentic_hil import report as report_module

    original_write = report_module.safe_write_text

    def fail_last_report(config, path, text, **kwargs):
        if Path(path).name == "last-report.json":
            raise OSError("disk full")
        return original_write(config, path, text, **kwargs)

    monkeypatch.setattr(report_module, "safe_write_text", fail_last_report)

    result = write_report(config, {"ok": False, "operation": "B", "error_type": "test_failure"})

    assert result["audit_ok"] is False
    assert read_last_report(config)["operation"] == "B"
    assert read_last_report(config)["audit_ok"] is False
    assert read_last_failure(config)["operation"] == "B"
    assert read_last_failure(config)["audit_ok"] is False


def test_last_failure_write_failure_does_not_persist_successful_last_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path)
    from agentic_hil import report as report_module

    original_write = report_module.safe_write_text

    def fail_last_failure(config, path, text, **kwargs):
        if Path(path).name == "last-failure.json":
            raise OSError("fsync failed")
        return original_write(config, path, text, **kwargs)

    monkeypatch.setattr(report_module, "safe_write_text", fail_last_failure)

    result = write_report(config, {"ok": False, "tool": "probe_target", "error_type": "probe_failed"})

    assert result["audit_ok"] is False
    assert not (tmp_path / ".agentic-hil" / "reports" / "last-report.json").exists()


def test_hardlinked_artifact_is_rejected(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    outside = tmp_path / "outside" / "firmware.elf"
    outside.parent.mkdir()
    outside.write_bytes(b"\x7fELFoutside")
    linked = tmp_path / "build" / "firmware.elf"
    linked.parent.mkdir()
    try:
        os.link(outside, linked)
    except OSError as error:
        pytest.skip(f"hard links unavailable: {error}")

    manager = ArtifactManager(config)
    try:
        result = manager.validate_local_path("build/firmware.elf")
    finally:
        manager.close()

    assert result["ok"] is False
    assert result["error_type"] == "artifact_validation_failed"
    assert result["validation"]["single_link"] is False


def test_artifact_is_rechecked_and_staged_before_backend_use(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    firmware = tmp_path / "build" / "firmware.elf"
    firmware.parent.mkdir()
    firmware.write_bytes(b"\x7fELForiginal")
    manager = ArtifactManager(config)
    try:
        validation = manager.validate_local_path("build/firmware.elf")
        assert validation["ok"] is True
        firmware.write_bytes(b"\x7fELFchanged")

        changed = manager.stage_for_backend(validation["artifact"], "flash_firmware")

        assert changed["ok"] is False
        assert changed["error_type"] == "artifact_changed"
        assert list(Path(manager._staging.name).iterdir()) == []

        validation = manager.validate_local_path("build/firmware.elf")
        staged = manager.stage_for_backend(validation["artifact"], "flash_firmware")
        assert staged["ok"] is True
        staged_path = Path(staged["artifact"]["resolved_path"])
        assert not staged_path.is_relative_to(tmp_path)
        assert staged_path.read_bytes() == firmware.read_bytes()
    finally:
        manager.close()


def test_backend_staging_rejects_artifact_above_limit(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    firmware = tmp_path / "build" / "firmware.bin"
    firmware.parent.mkdir()
    firmware.write_bytes(b"x" * (1024 * 1024 + 1))
    manager = ArtifactManager(config)
    try:
        validation = manager.validate_local_path("build/firmware.bin")
    finally:
        manager.close()

    assert validation["ok"] is False
    assert validation["tool"] == "flash_firmware"
    assert validation["error_type"] == "artifact_too_large"


def test_backend_staging_io_error_is_structured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path)
    firmware = tmp_path / "build" / "firmware.bin"
    firmware.parent.mkdir()
    firmware.write_bytes(b"approved")
    manager = ArtifactManager(config)
    validation = manager.validate_local_path("build/firmware.bin")
    monkeypatch.setattr("agentic_hil.artifacts.tempfile.mkdtemp", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")))
    try:
        result = manager.stage_for_backend(validation["artifact"], "debug_start_session")
    finally:
        manager.close()

    assert result["ok"] is False
    assert result["tool"] == "debug_start_session"
    assert result["error_type"] == "artifact_staging_failed"
    assert result["backend_error"] == "disk full"


def test_local_artifact_upload_rechecks_source_before_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_test_config(tmp_path)
    firmware = tmp_path / "build" / "firmware.bin"
    firmware.parent.mkdir()
    firmware.write_bytes(b"approved")
    manager = ArtifactManager(config)
    validate = manager.validate_local_path

    def replace_after_validation(path: str):
        result = validate(path)
        firmware.write_bytes(b"replacement")
        return result

    monkeypatch.setattr(manager, "validate_local_path", replace_after_validation)
    try:
        result = manager._upload_local_path("build/firmware.bin")
    finally:
        manager.close()

    assert result["ok"] is False
    assert result["error_type"] == "artifact_changed"


def test_upload_does_not_remove_existing_backend_stage(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    firmware = tmp_path / "build" / "firmware.bin"
    firmware.parent.mkdir()
    firmware.write_bytes(b"approved")
    manager = ArtifactManager(config)
    try:
        validation = manager.validate_local_path("build/firmware.bin")
        staged = manager.stage_for_backend(validation["artifact"], "debug_start_session")
        staged_path = Path(staged["artifact"]["resolved_path"])

        uploaded = manager._upload_local_path("build/firmware.bin")

        assert uploaded["ok"] is True
        assert staged_path.read_bytes() == b"approved"
    finally:
        manager.close()


def test_artifact_stage_rejects_ancestor_symlink_pivot(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    firmware = tmp_path / "build" / "firmware.elf"
    firmware.parent.mkdir()
    firmware.write_bytes(b"\x7fELFsame-content")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / firmware.name).write_bytes(firmware.read_bytes())
    manager = ArtifactManager(config)
    try:
        validation = manager.validate_local_path("build/firmware.elf")
        original_build = tmp_path / "original-build"
        firmware.parent.rename(original_build)
        try:
            (tmp_path / "build").symlink_to(outside, target_is_directory=True)
        except OSError as error:
            pytest.skip(f"directory symlinks unavailable: {error}")

        staged = manager.stage_for_backend(validation["artifact"], "flash_firmware")

        assert staged["ok"] is False
        # The pivoted ancestor resolves elsewhere, so the guarded read answers
        # with the same sentence a redirected workspace gets. This one is still
        # the mid-swap the retryable answer was written for: the workspace the
        # configuration names resolves to itself, and what moved was a directory
        # under it, so re-validating really is the way out.
        assert staged["error_type"] == "artifact_changed"
        assert staged["retry_safe"] is True
    finally:
        manager.close()


def test_artifact_stage_carries_a_redirected_workspace_refusal_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A refusal no retry can lift must not be dressed up as one that can.

    The profile is the packaged agent host: the project's own tree names one
    place and resolves into the package's private cache, so the guarded read
    refuses every artifact under it for as long as the configuration names that
    spelling. Answered as `artifact_changed` with `retry_safe: true`, that sends
    a caller around a loop with no way out, because there is nothing about the
    file to rebuild or re-validate.

    Validated first and redirected afterwards, because validation goes through
    the same guarded read and turns a workspace that is already redirected down
    on its own. What reaches staging is therefore a redirection that begins after
    validation, or an artifact a caller staged without validating it under this
    configuration, and both of those are as permanent as the static case.
    """
    config = load_test_config(tmp_path)
    workspace = Path(config.work_dir)
    firmware = workspace / "build" / "firmware.elf"
    firmware.parent.mkdir()
    firmware.write_bytes(b"\x7fELFapproved")
    backing = workspace.parent / "package-local-cache"
    manager = ArtifactManager(config)
    try:
        validation = manager.validate_local_path("build/firmware.elf")
        assert validation["ok"] is True
        virtualize(monkeypatch, workspace, backing)

        staged = manager.stage_for_backend(validation["artifact"], "flash_firmware")
    finally:
        manager.close()

    assert staged["ok"] is False
    assert staged["tool"] == "flash_firmware"
    assert staged["error_type"] == "unsafe_configured_path"
    assert staged["retry_safe"] is False
    # Both spellings, because either one alone leaves the reader walking a chain
    # that shows nothing: no reparse point, no symlink, link count one. The
    # configured path is what the file names and the resolved one is the answer.
    assert staged["path"] == str(firmware)
    assert staged["resolved_parent"] == str(backing / "build")
    # Carried as the refusal itself rather than restated here, so the fix the
    # error catalogue serves for this type comes with it and cannot drift from
    # what the refusal says.
    assert staged["remediation"] == ConfigError("unsafe_configured_path", staged["summary"]).to_dict()["remediation"]
    # Still a refusal that happened before the backend ran, so it must not be
    # recorded as an unconfirmed hardware effect over a file that never reached
    # the board.
    assert staged["side_effect_committed"] is False
    assert staged["side_effect_status"] == "not_started"


def test_artifact_stage_still_answers_a_swapped_file_as_retryable(tmp_path: Path) -> None:
    """The case the retryable answer was written for keeps it.

    Holds both ways. A file replaced between validation and staging is refused by
    the same guarded read and by the same error type the redirected workspace
    raises, and here the artifact really did change: build it again, validate it
    again, and the next attempt goes through. Narrowing the permanent answer to
    the configured workspace is what keeps these two apart.
    """
    config = load_test_config(tmp_path)
    workspace = Path(config.work_dir)
    firmware = workspace / "build" / "firmware.elf"
    firmware.parent.mkdir()
    firmware.write_bytes(b"\x7fELFapproved")
    manager = ArtifactManager(config)
    try:
        validation = manager.validate_local_path("build/firmware.elf")
        assert validation["ok"] is True
        firmware.unlink()
        firmware.mkdir()

        staged = manager.stage_for_backend(validation["artifact"], "flash_firmware")
    finally:
        manager.close()

    assert staged["ok"] is False
    assert staged["error_type"] == "artifact_changed"
    assert staged["retry_safe"] is True
    assert staged["side_effect_committed"] is False
    assert Path(config.work_dir).resolve() == Path(config.work_dir), "the workspace is the healthy one"


def test_flash_releases_private_backend_stage(tmp_path: Path) -> None:
    config = load_test_config(tmp_path)
    firmware = tmp_path / "build" / "firmware.elf"
    firmware.parent.mkdir()
    firmware.write_bytes(b"\x7fELFfake")
    service = AgenticHILToolService(config)
    staging_root = Path(service.artifacts._staging.name)
    try:
        result = service.call("flash_firmware", {"image_path": "build/firmware.elf"})

        assert result["ok"] is True
        assert list(staging_root.iterdir()) == []
    finally:
        service.close()


def test_canonical_audit_log_written_under_state_root(tmp_path: Path) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    workspace_log = str(Path(logs_directory(config)) / "com-effect.jsonl")

    assert append_jsonl(workspace_log, {"direction": "tx", "hex": "01"}, config) is None

    canonical = canonical_audit_log_path(config, workspace_log)
    assert canonical.exists()
    workspace_root = Path(config.workspace_root).resolve()
    assert workspace_root not in canonical.resolve().parents
    evidence = canonical_audit_evidence(config, workspace_log)
    assert evidence["canonical_log_present"] is True
    assert evidence["log_sequence"] == 1
    assert evidence["workspace_log_verified"] is True


def test_workspace_audit_log_tampering_is_detected(tmp_path: Path) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    workspace_log = str(Path(logs_directory(config)) / "com-effect.jsonl")
    assert append_jsonl(workspace_log, {"direction": "tx", "hex": "0a0b"}, config) is None
    canonical = canonical_audit_log_path(config, workspace_log)
    canonical_before = canonical.read_bytes()

    # The agent is assumed able to edit any workspace file; rewrite the log.
    Path(workspace_log).write_text('{"direction": "tx", "hex": "ffff"}\n', encoding="utf-8")
    tampered = canonical_audit_evidence(config, workspace_log)
    assert tampered["canonical_log_present"] is True
    assert tampered["workspace_log_verified"] is False
    assert canonical.read_bytes() == canonical_before

    # Deletion is likewise detected, canonical evidence still intact.
    Path(workspace_log).unlink()
    deleted = canonical_audit_evidence(config, workspace_log)
    assert deleted["canonical_log_present"] is True
    assert deleted["workspace_log_verified"] is False
    assert canonical.read_bytes() == canonical_before


def test_canonical_evidence_tolerates_extra_passive_workspace_lines(tmp_path: Path) -> None:
    # Effect events are mirrored canonically; passive COM RX feedback is written
    # to the workspace log only. Verification must treat the canonical log as an
    # ordered subset of the workspace log, not require byte equality.
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    workspace_log = str(Path(logs_directory(config)) / "com-mixed.jsonl")
    assert append_jsonl(workspace_log, {"event": "start"}, config) is None  # mirrored
    assert append_jsonl(workspace_log, {"direction": "rx", "hex": "aa"}) is None  # workspace only
    assert append_jsonl(workspace_log, {"direction": "tx", "hex": "bb"}, config) is None  # mirrored
    assert append_jsonl(workspace_log, {"direction": "rx", "hex": "cc"}) is None  # workspace only

    evidence = canonical_audit_evidence(config, workspace_log)
    assert evidence["canonical_log_present"] is True
    assert evidence["workspace_log_verified"] is True

    # Deleting a mirrored effect line is still detected despite the RX lines.
    lines = [line for line in Path(workspace_log).read_text(encoding="utf-8").splitlines() if '"tx"' not in line]
    Path(workspace_log).write_text("\n".join(lines) + "\n", encoding="utf-8")
    tampered = canonical_audit_evidence(config, workspace_log)
    assert tampered["workspace_log_verified"] is False


def test_canonical_evidence_detects_reordered_effect_lines(tmp_path: Path) -> None:
    # Reordering effect records breaks the ordered-subsequence check, so an
    # attacker cannot hide an effect by shuffling the workspace log.
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    workspace_log = str(Path(logs_directory(config)) / "com-reorder.jsonl")
    assert append_jsonl(workspace_log, {"event": "start", "seq": 1}, config) is None
    assert append_jsonl(workspace_log, {"direction": "tx", "seq": 2}, config) is None
    assert append_jsonl(workspace_log, {"event": "stop", "seq": 3}, config) is None

    original = [line for line in Path(workspace_log).read_text(encoding="utf-8").splitlines() if line]
    reordered = [original[2], original[0], original[1]]
    Path(workspace_log).write_text("\n".join(reordered) + "\n", encoding="utf-8")

    assert canonical_audit_evidence(config, workspace_log)["workspace_log_verified"] is False


def test_canonical_audit_sequence_is_monotonic_under_parallel_appends(tmp_path: Path) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    workspace_log = str(Path(logs_directory(config)) / "com-parallel.jsonl")
    total = 40

    def append(index: int) -> Exception | None:
        return append_canonical_audit_log(config, workspace_log, json.dumps({"seq": index}) + "\n")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(append, range(total)))

    assert all(result is None for result in results)
    evidence = canonical_audit_evidence(config, workspace_log)
    assert evidence["log_sequence"] == total
    canonical = canonical_audit_log_path(config, workspace_log)
    lines = [line for line in canonical.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == total


def test_report_api_surfaces_canonical_audit_evidence(tmp_path: Path) -> None:
    config = load_test_config(tmp_path, com_ports_yaml=COM_PORT_YAML)
    workspace_log = str(Path(logs_directory(config)) / "com-report.jsonl")
    assert append_jsonl(workspace_log, {"direction": "tx", "hex": "01"}, config) is None
    from agentic_hil.config import display_path

    result = {"ok": True, "tool": "com_write", "log_path": display_path(config, workspace_log)}
    enriched = attach_canonical_audit_evidence(config, result)
    assert enriched["canonical_audit"]["workspace_log_verified"] is True

    Path(workspace_log).write_text("tampered\n", encoding="utf-8")
    retampered = attach_canonical_audit_evidence(config, result)
    assert retampered["canonical_audit"]["workspace_log_verified"] is False


def test_unbound_debugger_refusal_does_not_demand_an_impossible_argument(tmp_path: Path) -> None:
    # No MCP tool schema carries a probe name, so a refusal telling the caller to
    # "name the debugger" would ask for something the protocol cannot express:
    # the shape of refusal this codebase records as having driven a model to
    # reach for st-flash instead.
    config = load_test_config(
        tmp_path,
        probe_id="PROBE-A",
        debuggers_yaml='debuggers:\n  probe_b:\n    type: openocd\n    probe_id: "PROBE-B"\n',
    )
    assert config.debugger is None
    service = AgenticHILToolService(config)
    try:
        result = service.call("probe_target")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "not_supported"
    assert result["retry_safe"] is False
    assert result["side_effect_committed"] is False
    assert "test-reactor" in result["summary"]
    assert sorted(result["configured_debuggers"]) == ["dut", "probe_b"]
    assert validate_tool_arguments("probe_target", {"debugger": "dut"}) is not None


def test_zero_debugger_refusal_does_not_claim_several_are_configured(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(re.sub(r"(?ms)^debuggers:\n(?:  .*\n)+", "debuggers: {}\n", text), encoding="utf-8")
    config = load_config(str(config_path))
    assert config.debuggers == {}
    service = AgenticHILToolService(config)
    try:
        result = service.call("debugger_info")
    finally:
        service.close()

    assert result["error_type"] == "not_supported"
    assert result["configured_debuggers"] == []
    assert "several" not in result["summary"]
    assert result["retry_safe"] is False


def _no_debugger_config(tmp_path: Path, *, description_write: bool, config_write: bool):
    config_path = write_config(tmp_path)
    text = re.sub(r"(?ms)^debuggers:\n(?:  .*\n)+", "debuggers: {}\n", config_path.read_text(encoding="utf-8"))
    assert not re.search(r"(?m)^permissions:", text)
    text += f"permissions:\n  allow_config_write: {str(config_write).lower()}\n  allow_config_description_write: {str(description_write).lower()}\n"
    config_path.write_text(text, encoding="utf-8")
    config = load_config(str(config_path))
    assert config.debuggers == {}
    return config


@pytest.mark.parametrize(("description_write", "config_write"), [(True, True), (True, False), (False, True)])
def test_zero_debugger_refusal_names_the_config_tools_that_can_add_one(tmp_path: Path, description_write: bool, config_write: bool) -> None:
    # #691: the configuration tools this server holds can add and bind a
    # debugger, so the summary must not hand the caller to the operator.
    service = AgenticHILToolService(_no_debugger_config(tmp_path, description_write=description_write, config_write=config_write))
    try:
        result = service.call("debugger_info")
    finally:
        service.close()

    summary = result["summary"]
    assert "only the operator" not in summary.lower(), summary
    assert ("project_config_set" in summary and "project_config_reload_description" in summary) is description_write, summary
    assert ("project_config_create" in summary) is config_write, summary
    assert any("project_config_set" in step and "project_config_reload_description" in step for step in result["remediation"]), result["remediation"]


def test_zero_debugger_refusal_names_the_operator_only_without_config_rights(tmp_path: Path) -> None:
    service = AgenticHILToolService(_no_debugger_config(tmp_path, description_write=False, config_write=False))
    try:
        result = service.call("debugger_info")
    finally:
        service.close()

    assert "operator" in result["summary"], result["summary"]
    assert "project_config_set" not in result["summary"], result["summary"]


def test_several_debugger_refusal_names_the_mcp_tool_for_a_multi_board_run(tmp_path: Path) -> None:
    config = load_config(str(write_config(tmp_path, debuggers_yaml='debuggers:\n  spare:\n    type: "openocd"\n')))
    assert config.debugger is None
    service = AgenticHILToolService(config)
    try:
        result = service.call("debugger_info")
    finally:
        service.close()

    assert "test_reactor_run" in result["summary"], result["summary"]


def test_staging_refusal_before_any_backend_call_does_not_quarantine_the_lease(tmp_path: Path) -> None:
    # require_existing_file: false lets validation pass on a file that is not
    # there yet, so nothing about those bytes was checked. Staging must refuse,
    # but the refusal happened before the backend ran, so it must not be
    # recorded as an unconfirmed hardware effect and poison the bench.
    config_path = write_config(tmp_path)
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(text.replace("logs:\n", "validation:\n  require_existing_file: false\nlogs:\n", 1), encoding="utf-8")
    config = load_config(str(config_path))
    service = AgenticHILToolService(config)
    try:
        (tmp_path / "build").mkdir(parents=True, exist_ok=True)
        validated = service.artifacts.validate_local_path("build/app.elf")
        assert validated["ok"] is True
        assert validated["artifact"]["integrity_sha256"] is None

        (tmp_path / "build" / "app.elf").write_bytes(b"\x7fELF" + b"\x00" * 12)
        staged = service.artifacts.stage_for_backend(validated["artifact"], "flash_firmware")

        assert staged["ok"] is False
        assert staged["error_type"] == "artifact_changed"
        assert staged["side_effect_committed"] is False
        assert service._result_requires_quarantine(staged) is False
    finally:
        service.close()


def test_dump_output_path_outside_the_workspace_is_refused_up_front(tmp_path: Path) -> None:
    # The mirror of the artifact read check: without it a symlinked directory
    # inside the workspace only failed after the plan had already flashed and
    # halted the board.
    config = load_test_config(tmp_path)
    service = AgenticHILToolService(config)
    try:
        outside = tmp_path.parent / "escaped.hex"
        result = service.artifacts.validate_output_path(str(outside), "debug_dump_symbol_ihex")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "output_validation_failed"
    assert result["validation"]["within_workspace"] is False
    assert "workspace_root" in result["summary"]


def test_two_debuggers_naming_one_probe_id_are_rejected_despite_distinct_resource_ids(tmp_path: Path) -> None:
    # resource_id only renames the coordination lease. probe_id is what the
    # backends turn into `adapter serial` / `sn=` / `--uid`, so two entries on
    # one serial are one board however their leases are named.
    with pytest.raises(ConfigError) as rejected:
        load_config(
            str(
                write_config(
                    tmp_path,
                    debugger_name="board_a",
                    probe_id="SN-001",
                    debuggers_yaml='debuggers:\n  board_b:\n    type: openocd\n    probe_id: "SN-001"\n    resource_id: "bench-b"\n',
                )
            )
        )

    assert rejected.value.error_type == "config_invalid"
    assert rejected.value.details["field"] == "debuggers.board_b.probe_id"
    assert rejected.value.details["other_debugger"] == "board_a"


def test_classify_last_error_works_without_any_debugger(tmp_path: Path) -> None:
    # The failure record is written by whichever tool failed, so a project with
    # no probe must still be able to ask what went wrong.
    config_path = write_config(tmp_path, com_ports_yaml='com_ports:\n  dut_uart:\n    device: "COM_TEST"\n')
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(re.sub(r"(?ms)^debuggers:\n(?:  .*\n)+", "debuggers: {}\n", text), encoding="utf-8")
    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        service.call("com_session_start", {"port_id": "dut_uart"})
        result = service.call("classify_last_error")
    finally:
        service.close()

    assert result["error_type"] != "not_supported"
    assert result["tool"] == "classify_last_error"


def test_write_only_com_port_can_actually_be_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # allow_write without allow_read used to be a grant that could never be
    # used: the session is the only way to reach the port, and opening it was
    # gated on allow_read alone.
    config = load_test_config(
        tmp_path,
        com_ports_yaml='com_ports:\n  reset_line:\n    device: "COM_TEST"\n    permissions:\n      allow_read: false\n      allow_write: true\n',
    )
    service = ComPortService(config)
    written: list[bytes] = []
    monkeypatch.setattr(
        service,
        "_open_serial",
        lambda port_id, port_config, log_path, lease, contact: {
            "ok": True,
            "session": ComPortSession(port_id, port_config, _RecordingSerial(written), log_path, lease, start_reader=False, contact=contact),
        },
    )
    try:
        started = service.session_start("reset_line")
        assert started["ok"] is True, started
        assert service.sessions["reset_line"].reader is None

        result = service.write("reset_line", {"text": "reset\n"})
        assert result["ok"] is True, result
        assert written == [b"reset\n"]

        denied = service.read("reset_line")
        assert denied["error_type"] == "permission_denied"
    finally:
        service.close()


class _RecordingSerial:
    is_open = True
    in_waiting = 0

    def __init__(self, sink: list[bytes]) -> None:
        self._sink = sink

    def write(self, data: bytes) -> int:
        self._sink.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        return None

    def read(self, size: int) -> bytes:
        return b""

    def close(self) -> None:
        self.is_open = False


def test_artifact_that_never_existed_is_reported_as_not_found(tmp_path: Path) -> None:
    # With require_existing_file: false the file may be absent at validation.
    # Reporting that as "changed after validation" sends the caller back to
    # re-validate, which keeps succeeding; the artifact has to be built.
    config_path = write_config(tmp_path)
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(text.replace("logs:\n", "validation:\n  require_existing_file: false\nlogs:\n", 1), encoding="utf-8")
    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        (tmp_path / "build").mkdir(parents=True, exist_ok=True)
        validated = service.artifacts.validate_local_path("build/app.elf")
        assert validated["ok"] is True

        staged = service.artifacts.stage_for_backend(validated["artifact"], "flash_firmware")
    finally:
        service.close()

    assert staged["error_type"] == "artifact_not_found"
    assert "Build it first" in staged["summary"]
    assert staged["side_effect_committed"] is False


def test_probe_discovery_without_any_debugger_does_not_blame_a_permission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Nothing is switched off when nothing is configured, and the CLI must not
    # contradict the MCP surface for the same config.
    workspace = tmp_path / "workspace"
    write_authoritative_config(workspace, monkeypatch)
    config_path = Path(os.environ["AGENTIC_HIL_CONFIG"])
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(re.sub(r"(?ms)^debuggers:\n(?:  .*\n)+", "debuggers: {}\n", text), encoding="utf-8")
    monkeypatch.chdir(workspace)

    result = debugger_probes()

    assert result["ok"] is False
    assert result["error_type"] == "not_supported"
    assert result["configured_debuggers"] == []
    assert "permission" not in result["summary"].lower()


def test_multi_probe_discovery_fails_when_any_probe_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # One probe answering must not report the run as healthy while another
    # failed: the CLI exit code is derived from this verdict alone, and a
    # containment marker on any probe has to reach the top level.
    from agentic_hil import cli as cli_module

    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_name="probe_a",
        probe_id="PROBE-A",
        debuggers_yaml=(
            'debuggers:\n  probe_b:\n    type: openocd\n    probe_id: "PROBE-B"\n'
            f'    executable: "{FAKE_OPENOCD.as_posix()}"\n'
        ),
    )
    monkeypatch.chdir(workspace)

    answers = {
        "probe_a": {"ok": True, "tool": "debugger_probes_list", "probes": []},
        "probe_b": {"ok": False, "tool": "debugger_probes_list", "error_type": "debugger_not_found", "cleanup_required": True, "quarantined": True, "quarantine_id": "q-1"},
    }

    class FakeService:
        def __init__(self, config, *args, **kwargs) -> None:
            self._name = config.debugger_id

        def call(self, name: str, arguments: dict | None = None) -> dict:
            return answers[self._name]

        def close(self) -> None:
            return None

    monkeypatch.setattr(cli_module, "AgenticHILToolService", FakeService)

    result = cli_module.debugger_probes()

    assert result["ok"] is False
    assert "probe_b" in result["summary"]
    assert result["cleanup_required"] is True
    assert result["quarantined"] is True
    assert result["quarantine_id"] == "q-1"
    assert overall_success(result) is False


def _incomplete_probe_answer(probe: str) -> dict:
    return {
        "ok": True,
        "tool": "debugger_probes_list",
        "backend": "openocd",
        "discovered_by": "usb_serial_inventory",
        "probes": [{"probe_id": probe}],
        "stlink_ports": [{"device": "/dev/ttyACM0"}],
        "complete": False,
    }


def test_incomplete_single_probe_listing_exits_zero_and_keeps_saying_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An OpenOCD listing that answered exits 0, carrying its own scope (#445).

    OpenOCD has no probe listing, so this enumeration can never report itself
    complete: on a bound OpenOCD bench `complete: false` is what a working
    discovery looks like, and it was the one field the exit status scored, which
    made every healthy run exit 1. That broke any `set -e` script and read as a
    fault to an agent, over a bench where the probe was found. The field stays on
    the result and in the summary, because how far the enumeration reaches is
    what a caller counting probes has to know; it just is not a verdict.
    """
    from agentic_hil import cli as cli_module
    from agentic_hil.cli import result_succeeded
    from agentic_hil.report import conclusive_success

    workspace = tmp_path / "workspace"
    write_authoritative_config(workspace, monkeypatch)
    monkeypatch.chdir(workspace)

    class FakeService:
        def __init__(self, config, *args, **kwargs) -> None:
            pass

        def call(self, name: str, arguments: dict | None = None) -> dict:
            return _incomplete_probe_answer("066BFF505050505050505050")

        def close(self) -> None:
            return None

    monkeypatch.setattr(cli_module, "AgenticHILToolService", FakeService)

    result = cli_module.debugger_probes()

    # The partial listing is retained exactly as the backend returned it...
    assert result["complete"] is False
    assert result["probes"] == [{"probe_id": "066BFF505050505050505050"}]
    # ...and it is a success everywhere a success is read: no failure is filed,
    # the MCP call is no error, and the shell gets 0.
    assert result["ok"] is True
    assert overall_success(result) is True
    assert conclusive_success(result) is True
    assert result_succeeded(result) is True
    assert cli_module.entrypoint(["debugger-probes", "--json"]) == 0


def test_a_probe_listing_that_failed_still_exits_nonzero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The neighbouring verdict, unchanged: the nonzero exit is for a failure.

    Reserving it for a discovery that failed is the whole of the change above, so
    the discovery that failed has to keep it. `ok: false` is scored exactly as it
    was, `complete: false` beside it changes nothing either way.
    """
    from agentic_hil import cli as cli_module
    from agentic_hil.cli import result_succeeded

    workspace = tmp_path / "workspace"
    write_authoritative_config(workspace, monkeypatch)
    monkeypatch.chdir(workspace)

    failed = {**_incomplete_probe_answer("066BFF505050505050505050"), "ok": False, "error_type": "probe_discovery_failed"}

    class FakeService:
        def __init__(self, config, *args, **kwargs) -> None:
            pass

        def call(self, name: str, arguments: dict | None = None) -> dict:
            return failed

        def close(self) -> None:
            return None

    monkeypatch.setattr(cli_module, "AgenticHILToolService", FakeService)

    result = cli_module.debugger_probes()

    assert result["ok"] is False
    assert result_succeeded(result) is False
    assert cli_module.entrypoint(["debugger-probes", "--json"]) == 1


def test_a_quarantine_under_an_incomplete_listing_still_exits_nonzero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The other neighbouring verdict: `complete` is not what was protecting this.

    A containment marker on a result that says `ok` exits nonzero on its own, and
    it did before `complete` was scored. Dropping `complete` from the verdict must
    not take the marker with it.
    """
    from agentic_hil.cli import result_succeeded

    quarantined = {**_incomplete_probe_answer("066BFF505050505050505050"), "quarantined": True, "quarantine_id": "q-7f3a"}

    assert quarantined["ok"] is True
    assert result_succeeded(quarantined) is False


def test_multi_probe_discovery_propagates_incompleteness_without_failing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The aggregate carries `complete: false` up, and exits 0 over it (#445).

    Two OpenOCD probes each answer with a partial listing. Neither errored, so
    `ok` stays true and no child is in `failed`; a VCP-less probe could sit beside
    either, so the aggregate must not read as a finished count and says so in the
    field and in the summary. That is information for whoever reads the listing,
    and the run itself did what it was asked, so the shell gets 0.
    """
    from agentic_hil import cli as cli_module
    from agentic_hil.cli import result_succeeded
    from agentic_hil.report import conclusive_success

    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_name="probe_a",
        probe_id="PROBE-A",
        debuggers_yaml=(
            'debuggers:\n  probe_b:\n    type: openocd\n    probe_id: "PROBE-B"\n'
            f'    executable: "{FAKE_OPENOCD.as_posix()}"\n'
        ),
    )
    monkeypatch.chdir(workspace)

    answers = {"probe_a": _incomplete_probe_answer("A1"), "probe_b": _incomplete_probe_answer("B1")}

    class FakeService:
        def __init__(self, config, *args, **kwargs) -> None:
            self._name = config.debugger_id

        def call(self, name: str, arguments: dict | None = None) -> dict:
            return answers[self._name]

        def close(self) -> None:
            return None

    monkeypatch.setattr(cli_module, "AgenticHILToolService", FakeService)

    result = cli_module.debugger_probes()

    # No child errored, so the aggregate says ok and files as no failure...
    assert result["ok"] is True
    assert overall_success(result) is True
    assert result["debuggers"]["probe_a"]["probes"] == [{"probe_id": "A1"}]
    # ...but every child disclaimed completeness, so the aggregate carries it up
    # and names which listings were not authoritative...
    assert result["complete"] is False
    assert "complete: false" in result["summary"]
    assert "probe_a" in result["summary"] and "probe_b" in result["summary"]
    # ...as information beside a verdict that says the discovery succeeded.
    assert conclusive_success(result) is True
    assert result_succeeded(result) is True
    assert cli_module.entrypoint(["debugger-probes", "--json"]) == 0


def test_multi_probe_discovery_is_only_as_complete_as_its_least_complete_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One authoritative child does not make the aggregate authoritative.

    A caller looking only at the aggregate must not accept the visible subset as a
    finished discovery when a sibling listing could not see every probe. `probe_a`
    enumerates exhaustively (no `complete` field) while `probe_b` is an OpenOCD
    USB-serial listing that cannot; the aggregate is incomplete either way.
    """
    from agentic_hil import cli as cli_module
    from agentic_hil.cli import result_succeeded

    workspace = tmp_path / "workspace"
    write_authoritative_config(
        workspace,
        monkeypatch,
        debugger_name="probe_a",
        probe_id="PROBE-A",
        debuggers_yaml=(
            'debuggers:\n  probe_b:\n    type: openocd\n    probe_id: "PROBE-B"\n'
            f'    executable: "{FAKE_OPENOCD.as_posix()}"\n'
        ),
    )
    monkeypatch.chdir(workspace)

    answers = {
        # An authoritative listing carries no `complete` field at all.
        "probe_a": {"ok": True, "tool": "debugger_probes_list", "probes": [{"probe_id": "A1"}]},
        "probe_b": _incomplete_probe_answer("B1"),
    }

    class FakeService:
        def __init__(self, config, *args, **kwargs) -> None:
            self._name = config.debugger_id

        def call(self, name: str, arguments: dict | None = None) -> dict:
            return answers[self._name]

        def close(self) -> None:
            return None

    monkeypatch.setattr(cli_module, "AgenticHILToolService", FakeService)

    result = cli_module.debugger_probes()

    assert result["ok"] is True
    assert result["complete"] is False
    # Only the child that disclaimed completeness is named as incomplete.
    assert "probe_b" in result["summary"]
    # The propagation is what this test is about, and it happens whatever the
    # verdict beside it says: nothing failed here, so the shell gets 0.
    assert result_succeeded(result) is True


def test_debug_load_refusal_names_the_permission_that_fired(tmp_path: Path) -> None:
    # Preflight is the only diagnosis on this path (the backend's per-flag
    # messages are never reached), so it must not point at a flag the operator
    # can see is false.
    from agentic_hil.test_reactor import TestConfig, TestReactor, TestStep

    config = load_test_config(tmp_path, permissions={"allow_probe": True, "allow_reset": True, "allow_flash": True, "allow_mass_erase": True})
    firmware = tmp_path / "build" / "app.elf"
    firmware.parent.mkdir(parents=True, exist_ok=True)
    firmware.write_bytes(b"\x7fELF" + b"\x00" * 12)
    service = AgenticHILToolService(config)
    try:
        plan = TestConfig(path=str(tmp_path / "plan.yaml"), name="load", steps=[TestStep("debug_start", {"image_path": "build/app.elf", "mode": "load"}, debugger="dut")])
        result = TestReactor(config, service).run(plan)
    finally:
        service.close()

    assert result["ok"] is False
    # The whole key, in the spelling the file uses and `agentic-hil revoke`
    # takes, and the direction it has to move: this flag is true and closing it
    # is the fix, so the refusal must not read as a missing grant (#443).
    assert result["validation_error"]["permission"] == "debuggers.dut.permissions.allow_mass_erase"
    assert result["validation_error"]["permission_granted"] is True
    assert "mass erase" in result["validation_error"]["summary"]
    assert "`debuggers.dut.permissions.allow_mass_erase` and it is true" in result["validation_error"]["summary"]
    assert "agentic-hil revoke debuggers.dut.permissions.allow_mass_erase" in result["validation_error"]["next_step"]


def test_artifact_outside_the_workspace_is_refused_with_the_real_reason(tmp_path: Path) -> None:
    # With require_allowed_root off, the allowed-roots refusal no longer fires
    # first and this is the path that used to answer "must be a single-link
    # regular file" with a backend_error about an *output* file. No permission
    # relaxes workspace containment, so a caller told "regular file" keeps
    # retrying a path that can never work.
    config_path = write_config(tmp_path)
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(text.replace("logs:\n", "validation:\n  require_allowed_root: false\nlogs:\n", 1), encoding="utf-8")
    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        outside = tmp_path.parent / "elsewhere.elf"
        outside.write_bytes(b"\x7fELF" + b"\x00" * 12)
        result = service.artifacts.validate_local_path(str(outside))
    finally:
        service.close()

    assert result["ok"] is False
    assert result["validation"]["within_workspace"] is False
    assert "workspace_root" in result["summary"]
    assert "single-link regular file" not in result["summary"]


def test_artifact_validation_names_a_redirected_workspace_rather_than_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A refusal a caller can act on, instead of one about the wrong thing.

    The profile is the packaged agent host: the project's own tree names one
    place and resolves into the package's private cache, so the guarded read
    refuses every artifact under it for as long as the configuration names that
    spelling. Folded into "must be a single-link regular file that can be opened
    safely", that sends an operator to inspect a file whose type is perfectly
    fine, while the sentence naming the tree sits in `backend_error` where the
    summary contradicts it. There is nothing about the file to fix, and no
    permission and no rebuild lifts it.
    """
    config = load_test_config(tmp_path)
    workspace = Path(config.work_dir)
    firmware = workspace / "build" / "firmware.elf"
    firmware.parent.mkdir()
    firmware.write_bytes(b"\x7fELFapproved")
    backing = workspace.parent / "package-local-cache"
    manager = ArtifactManager(config)
    try:
        virtualize(monkeypatch, workspace, backing)
        result = manager.validate_local_path("build/firmware.elf")
    finally:
        manager.close()

    assert result["ok"] is False
    assert result["tool"] == "flash_firmware"
    assert result["error_type"] == "unsafe_configured_path"
    assert "single-link regular file" not in result["summary"]
    assert result["retry_safe"] is False
    # Both spellings, because either one alone leaves the reader walking a chain
    # that shows nothing: no reparse point, no symlink, link count one. The
    # configured path is what the file is named by and the resolved one is the
    # answer, being the spelling that works.
    assert result["path"] == str(firmware)
    assert result["resolved_parent"] == str(backing / "build")
    # Carried as the refusal itself rather than restated here, so the fix the
    # error catalogue serves for this type comes with it and cannot drift from
    # what the refusal says.
    assert result["remediation"] == ConfigError("unsafe_configured_path", result["summary"]).to_dict()["remediation"]
    # The read was refused before it reached the object, so nothing was learned
    # about the file and nothing is claimed about it.
    assert "regular_file" not in result["validation"]
    assert "single_link" not in result["validation"]
    # Nothing was started, which is what keeps this out of quarantine now that
    # the type is no longer one of the exempt ones.
    assert result["side_effect_committed"] is False
    assert result["side_effect_status"] == "not_started"


def test_artifact_validation_still_answers_a_file_that_is_not_one_as_before(tmp_path: Path) -> None:
    """The case the folded summary was written for keeps it.

    Holds both ways. Under a workspace that resolves to itself, a directory
    standing where the firmware should be is refused by the same guarded read
    with the same error type a redirected workspace raises, and here the summary
    is right: the object at that path is not the object it has to be, and that is
    what a caller has to go and change. Narrowing the permanent answer to the
    configured workspace is what keeps these two apart.
    """
    config = load_test_config(tmp_path)
    workspace = Path(config.work_dir)
    (workspace / "build" / "firmware.elf").mkdir(parents=True)
    assert Path(config.work_dir).resolve() == Path(config.work_dir), "the workspace is the healthy one"
    service = AgenticHILToolService(config)
    try:
        result = service.artifacts.validate_local_path("build/firmware.elf")

        assert result["ok"] is False
        assert result["error_type"] == "artifact_validation_failed"
        assert "single-link regular file" in result["summary"]
        assert result["validation"]["regular_file"] is False
        assert result["validation"]["single_link"] is False
        assert result["validation"]["backend_error"]
        # The exemption this type has always had, and the reason it stays: this
        # refusal carries no side-effect markers of its own.
        assert "side_effect_committed" not in result
        assert service._result_requires_quarantine(result) is False
    finally:
        service.close()


def test_a_redirected_workspace_refusal_does_not_quarantine_the_bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The entanglement the changed error type walks into, settled.

    `artifact_validation_failed` is in `_result_requires_quarantine`'s exempt
    set, so every refusal validation gave used to be spared by name.
    `unsafe_configured_path` is not in that set, and must not be added to it: the
    set outranks even `side_effect_status: unknown`, and that type is raised by
    output writes and ledger appends too, where a side effect may well be in
    flight. So this refusal earns its exemption the narrow way, by saying what is
    true of it: it happens before the backend is invoked and nothing was started.
    Without that, a firmware path under a virtualized `%LOCALAPPDATA%` would put
    the bench into recovery over an image that never reached the board.
    """
    config = load_test_config(tmp_path)
    workspace = Path(config.work_dir)
    firmware = workspace / "build" / "firmware.elf"
    firmware.parent.mkdir()
    firmware.write_bytes(b"\x7fELFapproved")
    service = AgenticHILToolService(config)
    try:
        virtualize(monkeypatch, workspace, workspace.parent / "package-local-cache")
        result = service.artifacts.validate_local_path("build/firmware.elf")
        monkeypatch.undo()

        assert result["error_type"] == "unsafe_configured_path"
        assert service._result_requires_quarantine(result) is False
        # The markers are what does it, and this is the shape the exempt set
        # would have had to cover instead: the same refusal with nothing said
        # about what was started quarantines on its type alone.
        assert service._result_requires_quarantine({key: value for key, value in result.items() if not key.startswith("side_effect")}) is True
    finally:
        service.close()


def test_the_validation_quarantine_exemption_stayed_with_the_marker(tmp_path: Path) -> None:
    """Why the exempt set did not move, stated as the two answers it gives.

    Holds both ways, and pins the choice. Exempting `unsafe_configured_path` by
    name would have been the smaller diff and the wrong claim: membership of that
    set is asserted of every result that ever carries the type, and it is checked
    before `side_effect_status`, so an unknown hardware effect answered with that
    type would stop quarantining. The type is general, raised wherever a
    configured path is refused, including writes that happen after a target has
    been contacted. `artifact_validation_failed` keeps its place because nothing
    but artifact validation produces it and validation runs before any backend
    call.
    """
    service = AgenticHILToolService(load_test_config(tmp_path))
    try:
        assert service._result_requires_quarantine({"error_type": "unsafe_configured_path"}) is True
        assert service._result_requires_quarantine({"error_type": "unsafe_configured_path", "side_effect_status": "unknown"}) is True
        assert (
            service._result_requires_quarantine(
                {"error_type": "unsafe_configured_path", "side_effect_committed": False, "side_effect_status": "not_started"}
            )
            is False
        )
        assert service._result_requires_quarantine({"error_type": "artifact_validation_failed", "side_effect_status": "unknown"}) is False
    finally:
        service.close()


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows construct")
def test_artifact_behind_a_link_that_leaves_the_workspace_is_named_too(tmp_path: Path) -> None:
    # A lexical containment check reports this path as contained, so the
    # refusal fell back to the misleading "single-link regular file" wording on
    # exactly the case where naming the reason matters most.
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    outside.mkdir(parents=True)
    (outside / "app.elf").write_bytes(b"\x7fELF" + b"\x00" * 12)
    config_path = write_config(workspace)
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(text.replace("logs:\n", "validation:\n  require_allowed_root: false\nlogs:\n", 1), encoding="utf-8")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(workspace / "build"), str(outside)], check=True, capture_output=True)

    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        result = service.artifacts.validate_local_path("build/app.elf")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["validation"]["within_workspace"] is False
    assert "workspace_root" in result["summary"]


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows construct")
def test_dump_into_an_allowed_root_that_is_a_link_is_not_falsely_refused(tmp_path: Path) -> None:
    # validate_output_path resolves symlinks while the allowed roots are built
    # lexically, so an allowed root that is itself a link inside the workspace
    # refused every legitimate dump into it.
    workspace = tmp_path / "ws"
    config_path = write_config(workspace)
    (workspace / "real").mkdir(parents=True, exist_ok=True)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(workspace / "build"), str(workspace / "real")], check=True, capture_output=True)

    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        result = service.artifacts.validate_output_path("build/dump.hex", "debug_dump_symbol_ihex")
    finally:
        service.close()

    assert result["ok"] is True, result
    assert result["validation"]["allowed_root"] is True
    assert result["validation"]["within_workspace"] is True


def _without_the_root_check(config_path: Path) -> Path:
    """Switch `validation.require_allowed_root` off in a written config.

    The widest a configuration can be. What still refuses after this is what was
    never the root list's job in the first place."""
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(text.replace("logs:\n", "validation:\n  require_allowed_root: false\nlogs:\n", 1), encoding="utf-8")
    return config_path


def _link_directory(link: Path, target: Path) -> None:
    """A directory link at `link` pointing at `target`, on either platform."""
    if os.name == "nt":
        # A junction needs no privilege; a Windows symlink does.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_an_artifact_anywhere_in_the_workspace_is_accepted(tmp_path: Path) -> None:
    # The case the whole change is for: CLion builds into cmake-build-debug,
    # PlatformIO into .pio/build/<env>. Neither is "build", and with "." neither
    # has to be named before the first flash.
    config_path = write_config(tmp_path, allowed_roots=["."])
    firmware = tmp_path / "cmake-build-debug" / "nested" / "app.elf"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x7fELF" + b"\x00" * 12)
    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        result = service.artifacts.validate_local_path("cmake-build-debug/nested/app.elf")
    finally:
        service.close()

    assert result["ok"] is True, result
    assert result["validation"]["allowed_root"] is True
    assert result["validation"]["within_workspace"] is True
    # Nothing else was skipped on the way: the content was still read and hashed.
    assert result["validation"]["sha256_computed"] is True
    assert result["validation"]["elf_header"] is True


def test_the_whole_workspace_is_still_only_the_workspace(tmp_path: Path) -> None:
    # With the root list at its widest *and* switched off, containment is the
    # only thing left holding, which is the claim this change rests on.
    workspace = tmp_path / "ws"
    config_path = _without_the_root_check(write_config(workspace, allowed_roots=["."]))
    outside = tmp_path / "elsewhere.elf"
    outside.write_bytes(b"\x7fELF" + b"\x00" * 12)
    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        result = service.artifacts.validate_local_path(str(outside))
        traversed = service.artifacts.validate_local_path("../elsewhere.elf")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["validation"]["within_workspace"] is False
    assert "workspace_root" in result["summary"]
    assert traversed["ok"] is False
    assert traversed["validation"]["path_traversal_safe"] is False


def test_a_link_out_of_the_whole_workspace_is_still_refused(tmp_path: Path) -> None:
    # A build directory that is a link to somewhere else is contained lexically
    # and not in fact. Widening the roots must not make that the accepted case.
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    outside.mkdir(parents=True)
    (outside / "app.elf").write_bytes(b"\x7fELF" + b"\x00" * 12)
    config_path = _without_the_root_check(write_config(workspace, allowed_roots=["."]))
    _link_directory(workspace / "cmake-build-debug", outside)

    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        result = service.artifacts.validate_local_path("cmake-build-debug/app.elf")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["validation"]["within_workspace"] is False
    assert "workspace_root" in result["summary"]


def test_the_whole_workspace_still_refuses_a_foreign_extension(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, allowed_roots=["."])
    artifact = tmp_path / "cmake-build-debug" / "notes.txt"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"\x7fELF" + b"\x00" * 12)
    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        result = service.artifacts.validate_local_path("cmake-build-debug/notes.txt")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["validation"]["allowed_extension"] is False
    assert "extension" in result["summary"]


def test_the_whole_workspace_still_inspects_the_format(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, allowed_roots=["."])
    artifact = tmp_path / "cmake-build-debug" / "app.elf"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"this is not an ELF file")
    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        result = service.artifacts.validate_local_path("cmake-build-debug/app.elf")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["validation"]["elf_header"] is False
    assert "plausibility" in result["summary"]


def test_a_configuration_that_names_its_roots_keeps_exactly_those(tmp_path: Path) -> None:
    # The anti-widening rule, from the operator's side: a file saying "build"
    # still means build, and a build directory of another shape is still refused.
    config_path = write_config(tmp_path, allowed_roots=["build"])
    config = load_config(str(config_path))
    assert config.artifacts.allowed_roots == ["build"]

    for name in ("build", "cmake-build-debug"):
        artifact = tmp_path / name / "app.elf"
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(b"\x7fELF" + b"\x00" * 12)
    service = AgenticHILToolService(config)
    try:
        named = service.artifacts.validate_local_path("build/app.elf")
        unnamed = service.artifacts.validate_local_path("cmake-build-debug/app.elf")
    finally:
        service.close()

    assert named["ok"] is True, named
    assert unnamed["ok"] is False
    assert unnamed["validation"]["allowed_root"] is False


def test_a_configuration_that_never_named_the_roots_still_means_build(tmp_path: Path) -> None:
    # The other half of the same rule: what the *absence* of the key means may
    # not change either, or every file written before this release widens on
    # update without anyone editing it.
    config = load_config(str(write_config(tmp_path, omit_allowed_roots=True)))
    assert config.artifacts.allowed_roots == ["build"]


def test_an_empty_allowed_roots_list_is_refused_by_name(tmp_path: Path) -> None:
    # An empty list is the other plausible spelling for "the whole project", and
    # here it has always meant the opposite. It is refused rather than left to
    # mean whichever of the two the reader assumed.
    config_path = write_config(tmp_path, allowed_roots=[])

    with pytest.raises(ConfigError) as excinfo:
        load_config(str(config_path))

    assert excinfo.value.error_type == "config_invalid"
    assert excinfo.value.details["field"] == "artifacts.allowed_roots"
    assert '["."]' in excinfo.value.details["migration"]["whole_workspace"]


def test_widening_the_roots_does_not_move_where_uploads_are_stored(tmp_path: Path) -> None:
    # allowed_roots also governs the upload path. Widening it must not relocate
    # the store: that is artifacts.upload_directory and nothing else.
    config_path = write_config(tmp_path, allowed_roots=["."])
    firmware = tmp_path / "cmake-build-debug" / "app.bin"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x01\x02\x03\x04")
    config = load_config(str(config_path))
    service = AgenticHILToolService(config)
    try:
        result = service.artifacts.upload({"image_path": "cmake-build-debug/app.bin"})
    finally:
        service.close()

    assert result["ok"] is True, result
    assert Path(result["artifact"]["resolved_path"]).parent == Path(config.work_dir) / ".agentic-hil" / "artifacts"


def test_a_dump_into_the_whole_workspace_still_obeys_the_extension(tmp_path: Path) -> None:
    # The same list decides where a debug dump may land. It moves with the
    # artifact roots by design; the extension check on that path does not.
    config_path = write_config(tmp_path, allowed_roots=["."])
    service = AgenticHILToolService(load_config(str(config_path)))
    try:
        accepted = service.artifacts.validate_output_path("cmake-build-debug/memory.hex", "debug_dump_symbol_ihex")
        refused = service.artifacts.validate_output_path("cmake-build-debug/memory.elf", "debug_dump_symbol_ihex")
    finally:
        service.close()

    assert accepted["ok"] is True, accepted
    assert accepted["validation"]["allowed_root"] is True
    assert refused["ok"] is False
    assert refused["validation"]["allowed_extension"] is False


def _pyocd_service(tmp_path: Path, probe_id: str | None):
    config = load_test_config(tmp_path, debugger_type="pyocd", probe_id=probe_id)
    return AgenticHILToolService(config)


def test_pyocd_probe_selector_is_canonicalized_to_a_full_uid(tmp_path: Path) -> None:
    # pyOCD matches --uid as a case-insensitive SUBSTRING, so a partial value
    # must be resolved against the enumerated probes and the full UID passed on,
    # or the configured name does not mean one board.
    service = _pyocd_service(tmp_path, "pyocd123")
    try:
        result = service.call("probe_target")
        assert result["ok"] is True, result
        assert service.backend._resolved_probe_uid == "PYOCD123"
        assert service.backend._connection_args()[:2] == ["--uid", "PYOCD123"]
    finally:
        service.close()


def test_pyocd_ambiguous_probe_selector_is_refused_before_touching_a_board(tmp_path: Path) -> None:
    # "PYOCD" is a substring of both connected probes, so pyOCD would silently
    # take the first one.
    service = _pyocd_service(tmp_path, "PYOCD")
    try:
        result = service.call("probe_target")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "adapter_not_found"
    assert result["side_effect_committed"] is False
    assert sorted(result["candidate_probe_ids"]) == ["PYOCD123", "PYOCD456"]


def test_pyocd_probe_selector_that_matches_nothing_is_refused(tmp_path: Path) -> None:
    service = _pyocd_service(tmp_path, "NOT-CONNECTED")
    try:
        result = service.call("probe_target")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "adapter_not_found"
    assert result["side_effect_committed"] is False
    assert result["configured_probe_id"] == "NOT-CONNECTED"


def test_pyocd_without_a_probe_id_passes_no_uid(tmp_path: Path) -> None:
    service = _pyocd_service(tmp_path, None)
    try:
        assert service.call("probe_target")["ok"] is True
        assert "--uid" not in service.backend._connection_args()
    finally:
        service.close()


def test_pyocd_refuses_two_debuggers_that_resolve_to_one_physical_probe(tmp_path: Path) -> None:
    # "OCD1" and "123" share no substring relationship with each other, so
    # config.validate_debuggers accepts both at load time (it only rejects a
    # selector contained in another). Enumerated against the fake's two
    # boards they both land on PYOCD123 alone and nothing else, which only
    # the hardware boundary can see (#278).
    from agentic_hil.config import bind_debugger

    config = bind_debugger(
        load_test_config(
            tmp_path,
            debugger_type="pyocd",
            debugger_name="probe_x",
            probe_id="OCD1",
            auto_probe_ids=False,
            debuggers_yaml='debuggers:\n  probe_y:\n    type: pyocd\n    probe_id: "123"\n',
        ),
        "probe_x",
    )
    service = AgenticHILToolService(config)
    try:
        result = service.call("probe_target")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "adapter_not_found"
    assert result["side_effect_committed"] is False
    assert result["other_debugger"] == "probe_y"
    assert result["other_probe_id"] == "123"
    assert "probe_x" in result["summary"]
    assert "probe_y" in result["summary"]
    # Not cached as if the resolution had succeeded: a later call must repeat
    # the same refusal rather than silently reuse a collided identity.
    assert service.backend._resolved_probe_uid is None


def test_pyocd_probe_naming_no_other_debugger_is_unaffected_by_the_collision_check(tmp_path: Path) -> None:
    # A control alongside the collision test above: two debuggers configured,
    # each resolving to its own distinct probe, must still both work.
    from agentic_hil.config import bind_debugger

    config = bind_debugger(
        load_test_config(
            tmp_path,
            debugger_type="pyocd",
            debugger_name="probe_x",
            probe_id="PYOCD123",
            auto_probe_ids=False,
            debuggers_yaml='debuggers:\n  probe_y:\n    type: pyocd\n    probe_id: "PYOCD456"\n',
        ),
        "probe_x",
    )
    service = AgenticHILToolService(config)
    try:
        result = service.call("probe_target")
    finally:
        service.close()

    assert result["ok"] is True, result
    assert service.backend._resolved_probe_uid == "PYOCD123"


def test_pyocd_collision_check_does_not_apply_pyocds_substring_rule_to_an_openocd_peer(tmp_path: Path) -> None:
    # An OpenOCD entry passes its configured probe_id straight to OpenOCD as an
    # exact serial ("adapter serial 123"), never as a pyOCD-style substring.
    # "123" is a substring of "PYOCD123" but is not an OpenOCD serial that
    # resolves to it, so this must not be reported as a collision -- unlike
    # test_pyocd_refuses_two_debuggers_that_resolve_to_one_physical_probe,
    # where the peer is itself type pyocd and the same "123" genuinely does
    # collide (#review finding 7).
    from agentic_hil.config import bind_debugger

    config = bind_debugger(
        load_test_config(
            tmp_path,
            debugger_type="pyocd",
            debugger_name="probe_x",
            probe_id="OCD1",
            auto_probe_ids=False,
            debuggers_yaml='debuggers:\n  probe_y:\n    type: openocd\n    probe_id: "123"\n',
        ),
        "probe_x",
    )
    service = AgenticHILToolService(config)
    try:
        result = service.call("probe_target")
    finally:
        service.close()

    assert result["ok"] is True, result
    assert service.backend._resolved_probe_uid == "PYOCD123"


def test_pyocd_collision_check_still_catches_an_openocd_peer_with_the_exact_same_serial(tmp_path: Path) -> None:
    # The other half: an OpenOCD (or ST-Link) peer configured with the *exact*
    # resolved UID as its own serial would still resolve to the same physical
    # probe under its own backend's exact-match semantics, so this must still
    # be refused as a collision.
    #
    # Built by replacing the loaded config's debuggers directly rather than
    # through YAML: any peer whose exact probe_id equals what a pyocd entry
    # resolves to necessarily contains that entry's own (substring-matched)
    # needle, so config-load's own static guard (validate_debuggers) already
    # refuses that combination as text before any hardware is enumerated --
    # correctly, since it cannot yet know the peer's type-based matching rule
    # differs at the hardware boundary. This is the runtime check
    # (`_cross_debugger_identity_collision`) in isolation, on the exact-match
    # rule this fix adds for a non-pyocd peer.
    import dataclasses

    from agentic_hil.config import bind_debugger

    config = bind_debugger(
        load_test_config(tmp_path, debugger_type="pyocd", debugger_name="probe_x", probe_id="OCD1", auto_probe_ids=False),
        "probe_x",
    )
    peer = dataclasses.replace(config.debuggers["probe_x"], type="openocd", probe_id="PYOCD123", executable=None, resource_id=None)
    config = dataclasses.replace(config, debuggers={**config.debuggers, "probe_y": peer})
    service = AgenticHILToolService(config)
    try:
        result = service.call("probe_target")
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "adapter_not_found"
    assert result["other_debugger"] == "probe_y"
    assert result["other_probe_id"] == "PYOCD123"
    assert service.backend._resolved_probe_uid is None


def test_pyocd_reconfigure_re_checks_collisions_after_only_a_peers_selector_changes(tmp_path: Path) -> None:
    # Review finding 6: the cache used to be invalidated only when the *bound*
    # debugger's own probe_id changed. A project config reload that changes
    # only the *other* debugger's selector into one that now collides has to
    # invalidate it too, or a resolution cached before the reload keeps being
    # reused as if the collision check had already cleared it against the new
    # configuration.
    from agentic_hil.config import bind_debugger

    first = bind_debugger(
        load_test_config(
            tmp_path,
            debugger_type="pyocd",
            debugger_name="probe_x",
            probe_id="OCD1",
            auto_probe_ids=False,
            debuggers_yaml='debuggers:\n  probe_y:\n    type: pyocd\n    probe_id: "NOT-CONNECTED"\n',
        ),
        "probe_x",
    )
    service = AgenticHILToolService(first)
    try:
        clean = service.call("probe_target")
        assert clean["ok"] is True, clean
        assert service.backend._resolved_probe_uid == "PYOCD123"

        second = bind_debugger(
            load_test_config(
                tmp_path,
                debugger_type="pyocd",
                debugger_name="probe_x",
                probe_id="OCD1",
                auto_probe_ids=False,
                debuggers_yaml='debuggers:\n  probe_y:\n    type: pyocd\n    probe_id: "123"\n',
            ),
            "probe_x",
        )
        service.backend.reconfigure(second)
        assert service.backend._resolved_probe_uid is None

        collided = service.call("probe_target")
    finally:
        service.close()

    assert collided["ok"] is False
    assert collided["error_type"] == "adapter_not_found"
    assert collided["other_debugger"] == "probe_y"
    assert service.backend._resolved_probe_uid is None


def test_pyocd_reconfigure_re_checks_collisions_after_a_peers_type_changes(tmp_path: Path) -> None:
    # Review round 1, finding 2: `_probe_selector_map` used to record only
    # `probe_selector_key(debugger)`, and that key carries no trace of `type`
    # once computed -- an OpenOCD peer with probe_id "123" and a pyOCD peer
    # with the same probe_id both fold to the key "123". So reconfiguring only
    # a peer's *type*, keeping its probe_id byte-for-byte the same, produced an
    # identical selector map and never invalidated the cache, even though
    # `_cross_debugger_identity_collision` matches an OpenOCD peer by exact
    # serial and a pyOCD peer by substring -- two different rules over the same
    # key. Here "123" is not an OpenOCD serial that resolves to PYOCD123 (no
    # collision, exact-match rule) but is a substring that does (collision,
    # pyOCD's own rule), so retyping probe_y from openocd to pyocd must flip
    # the outcome, and the cached resolution from before the reload must not
    # paper over that.
    from agentic_hil.config import bind_debugger

    first = bind_debugger(
        load_test_config(
            tmp_path,
            debugger_type="pyocd",
            debugger_name="probe_x",
            probe_id="OCD1",
            auto_probe_ids=False,
            debuggers_yaml='debuggers:\n  probe_y:\n    type: openocd\n    probe_id: "123"\n',
        ),
        "probe_x",
    )
    service = AgenticHILToolService(first)
    try:
        clean = service.call("probe_target")
        assert clean["ok"] is True, clean
        assert service.backend._resolved_probe_uid == "PYOCD123"

        second = bind_debugger(
            load_test_config(
                tmp_path,
                debugger_type="pyocd",
                debugger_name="probe_x",
                probe_id="OCD1",
                auto_probe_ids=False,
                debuggers_yaml='debuggers:\n  probe_y:\n    type: pyocd\n    probe_id: "123"\n',
            ),
            "probe_x",
        )
        service.backend.reconfigure(second)
        assert service.backend._resolved_probe_uid is None

        collided = service.call("probe_target")
    finally:
        service.close()

    assert collided["ok"] is False
    assert collided["error_type"] == "adapter_not_found"
    assert collided["other_debugger"] == "probe_y"
    assert service.backend._resolved_probe_uid is None


def test_unnamed_probe_refusal_no_longer_reasons_from_a_debugger_count(tmp_path: Path) -> None:
    # The refusal exists because this call cannot tell the bound, unnamed
    # debugger apart from another configured one - not because some number of
    # debuggers happen to be configured. The old text recited that count as
    # its own justification ("...and the project configures 2 debuggers...");
    # this asserts that reasoning is gone from what a caller reads (#278).
    from agentic_hil.config import bind_debugger

    config = bind_debugger(
        load_test_config(
            tmp_path,
            debugger_name="probe_x",
            auto_probe_ids=False,
            debuggers_yaml="debuggers:\n  probe_y:\n    type: openocd\n",
        ),
        "probe_x",
    )
    service = AgenticHILToolService(config)
    try:
        result = service.call("reset_target", {"mode": "run"})
    finally:
        service.close()

    assert result["ok"] is False
    assert result["error_type"] == "not_supported"
    assert "the project configures" not in result["summary"]
    assert f"{len(config.debuggers)} debuggers" not in result["summary"]
    assert "debugger-probes" in result["summary"]
    assert result["configured_debuggers"] == ["probe_x", "probe_y"]


def test_single_debugger_stays_exempt_from_naming_its_probe(tmp_path: Path) -> None:
    # The other half of the same decision: with nothing else configured, a
    # bound debugger cannot be confused with another entry, so it is not
    # forced to pin a probe_id it may have no self-service way to discover
    # (OpenOCD cannot enumerate probes) or that may not exist at all (#278).
    config = load_test_config(tmp_path, debugger_name="dut")
    assert config.debugger.probe_id is None
    service = AgenticHILToolService(config)
    try:
        result = service.call("reset_target", {"mode": "run"})
    finally:
        service.close()

    assert result["ok"] is True, result
