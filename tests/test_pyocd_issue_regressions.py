"""Regression coverage for pyOCD issue reports #601-#603 and #561."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import write_config
from parameter_rows import check_parameter_rows, parameter_rows

from agentic_hil.backends.pyocd import PyOCDBackend
from agentic_hil.config import load_config
from agentic_hil.report import overall_success


@pytest.fixture
def backend(tmp_path: Path) -> PyOCDBackend:
    config_path = write_config(tmp_path, debugger_type="pyocd", probe_id="PYOCD123", target_type="stm32f446re")
    return PyOCDBackend(load_config(str(config_path)))


def test_pyocd_flash_failure_phrases_have_a_flash_remedy(tmp_path: Path) -> None:
    def check_row(tmp_path, _patch, message: str) -> None:
        config_path = write_config(tmp_path, debugger_type="pyocd", probe_id="PYOCD123", target_type="stm32f446re")
        backend = PyOCDBackend(load_config(str(config_path)))
        assert backend._classify_output(message, "flash_firmware") == "flash_failed"

    rows = parameter_rows([
        "attempt to program invalid flash address",
        "flash uninit (result code 0x1)",
        "target was not halted as expected",
        "flash algorithm overflowed stack",
        "program page sequence not available",
        "delegate is not available",
    ])
    check_parameter_rows(tmp_path, rows, check_row)


def test_pyocd_flash_error_shapes_are_classified(tmp_path: Path) -> None:
    def check_row(tmp_path, _patch, message: str, expected: str) -> None:
        config_path = write_config(tmp_path, debugger_type="pyocd", probe_id="PYOCD123", target_type="stm32f446re")
        backend = PyOCDBackend(load_config(str(config_path)))
        assert backend._classify_output(message, "flash_firmware") == expected

    rows = parameter_rows([
        ("flash program page failure (address 0x08000000; result code 0x1)", "flash_failed"),
        ("flash erase sector failure (address 0x08004000; result code 0x1)", "flash_erase_failed"),
        ("SWD/JTAG communication failure (No ACK)", "target_not_detected"),
    ], multiple=True, ids=['flash program page failure (address 0x08000000; result code 0x1)-flash_failed', 'flash erase sector failure (address 0x08004000; result code 0x1)-flash_erase_failed', 'SWD/JTAG communication failure (No ACK)-target_not_detected'])
    check_parameter_rows(tmp_path, rows, check_row)


# pyOCD 0.45.1 warns `flash uninit sequence not available`
# (pyocd/flash/flash_dsq.py:133) on flash runs that succeed, for a target
# whose flash description has no uninit sequence, and raises its real uninit
# failures as `flash uninit` with a result code or `flash uninit timed out`
# (pyocd/flash/flash.py:303-305), logged as a `C` line by pyocd/__main__.py:170
# (#704).
PYOCD_SUCCESSFUL_FLASH_WITH_UNINIT_WARNING = (
    "0000912 I Loading firmware.elf [load_cmd]\n"
    "0001845 W flash uninit sequence not available [flash_dsq]\n"
    "0001846 I Erased 16384 bytes (1 sector), programmed 8192 bytes (32 pages), identical 0 bytes (0 pages) at 12.34 kB/s [loader]\n"
)


def test_pyocd_uninit_sequence_warning_on_a_successful_flash_is_not_a_failure(backend: PyOCDBackend, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from agentic_hil.backends.common import CompletedCommand

    executable = tmp_path / "pyocd.exe"
    monkeypatch.setattr(backend, "_resolve_executable", lambda: {"ok": True, "executable_path": str(executable), "executable": str(executable)})
    monkeypatch.setattr(
        "agentic_hil.backends.pyocd.spawn_command",
        lambda *args, **kwargs: CompletedCommand(stdout="", stderr=PYOCD_SUCCESSFUL_FLASH_WITH_UNINIT_WARNING, returncode=0, timed_out=False, not_found=False),
    )

    result = backend._run_pyocd("flash_firmware", ["flash", "firmware.elf"])

    assert result["ok"] is True
    assert "error_type" not in result
    assert backend._classify_output(PYOCD_SUCCESSFUL_FLASH_WITH_UNINIT_WARNING, "flash_firmware") == "unknown_debugger_error"


def _pyocd_flash_answering(backend: PyOCDBackend, monkeypatch: pytest.MonkeyPatch, image: Path, transcript: str, returncode: int) -> None:
    from agentic_hil.backends.common import CompletedCommand

    def replay(command: list[str], cwd: str, timeout_seconds: float) -> CompletedCommand:
        assert "flash" in command
        assert command[-1] == str(image)
        return CompletedCommand(stdout="", stderr=transcript, returncode=returncode, timed_out=False, not_found=False)

    monkeypatch.setattr(backend, "_resolve_probe_selector", lambda tool: {"ok": True})
    monkeypatch.setattr("agentic_hil.backends.pyocd.spawn_command", replay)


def test_successful_flash_ignores_echoed_image_paths_and_basenames(backend: PyOCDBackend, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    names = ("firmware.elf", "firmware-failure.elf", "firmware-failed.elf", "firmware-error:.elf", "firmware-mismatch.elf")
    images = [tmp_path / "build" / name for name in names]
    echoes = [(image, echo) for image in images for echo in (str(image), image.name)]
    image_in_failure_directory = tmp_path / "FAILURE" / "firmware.elf"
    echoes.append((image_in_failure_directory, str(image_in_failure_directory)))

    verdicts = {}
    for image, echo in echoes:
        transcript = PYOCD_SUCCESSFUL_FLASH_WITH_UNINIT_WARNING.replace("firmware.elf", echo)
        _pyocd_flash_answering(backend, monkeypatch, image, transcript, 0)

        result = backend.flash_firmware({"resolved_path": str(image)})
        verdicts[echo] = (result.get("ok"), result.get("verify"), bool(result.get("backend_warnings")))

    if verdicts != dict.fromkeys((echo for _, echo in echoes), (True, False, False)):
        raise AssertionError(
            "pyOCD must accept the same successful loader transcript for neutral, failure, failed, error: and mismatch image names "
            "and the echoed full path ending in FAILURE/firmware.elf"
        )


def test_flash_preserves_nonzero_exit_and_reports_the_real_program_page_failure_line_naming_the_image(
    backend: PyOCDBackend, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    image = tmp_path / "build" / "firmware-failure.elf"
    diagnostic = f"0001845 C flash program page failure (address 0x08000000; result code 0x1) for {image.name} [__main__]"
    transcript = f"0000912 I Loading {image} [load_cmd]\n{diagnostic}\n"
    verdicts = {}
    for returncode in (0, 1):
        _pyocd_flash_answering(backend, monkeypatch, image, transcript, returncode)

        result = backend.flash_firmware({"resolved_path": str(image)})
        verdicts[returncode] = (result.get("ok"), result.get("error_type"), result.get("backend_error_type"), result.get("backend_error"))

    if verdicts != dict.fromkeys((0, 1), (False, "flash_failed", "flash_failed", diagnostic)):
        raise AssertionError("pyOCD must preserve flash_failed and report the original flash program page failure in backend_error")


def test_zero_exit_flash_reports_original_generic_mismatch_after_image_echo(
    backend: PyOCDBackend, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    image = tmp_path / "build" / "firmware-failure.elf"
    diagnostic = f"0001845 C Data mismatch at 0x08004000 for {image.name} [loader]"
    transcript = f"0000912 I Loading {image} [load_cmd]\n{diagnostic}\n"
    _pyocd_flash_answering(backend, monkeypatch, image, transcript, 0)

    result = backend.flash_firmware({"resolved_path": str(image)})

    assert result["ok"] is False
    assert result["error_type"] == "debugger_error"
    assert result["backend_error_type"] == "unknown_debugger_error"
    assert result["backend_error"] == diagnostic


@pytest.mark.parametrize(
    "line",
    [
        "0001845 C flash uninit (result code 0x1) [__main__]",
        "0001845 C flash uninit timed out [__main__]",
    ],
)
def test_pyocd_real_uninit_failure_is_a_flash_failure(backend: PyOCDBackend, line: str) -> None:
    assert backend._classify_output(line + "\n", "flash_firmware") == "flash_failed"
    assert backend._classify_output(PYOCD_SUCCESSFUL_FLASH_WITH_UNINIT_WARNING + line + "\n", "flash_firmware") == "flash_failed"


def test_failed_post_flash_reset_keeps_the_successful_flash_contact(backend: PyOCDBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    responses = iter(
        [
            {"ok": True, "tool": "flash_firmware", "target_contacted": True, "hardware_state": "changed", "side_effect_status": "complete", "side_effect_committed": True},
            {"ok": False, "tool": "flash_firmware", "error_type": "reset_failed", "target_contacted": False, "hardware_state": "unchanged", "side_effect_status": "not_started", "retry_safe": True},
        ]
    )
    monkeypatch.setattr(backend, "_run_pyocd", lambda *args, **kwargs: next(responses))
    result = backend.flash_firmware({"resolved_path": str(Path(backend.config.workspace_root) / "firmware.elf")}, reset_after_flash=True)

    assert result["ok"] is False
    assert result["target_contacted"] is True
    assert result["hardware_state"] == "changed"
    assert result["side_effect_status"] == "partial"
    assert result["retry_safe"] is False
    assert result["verify"] is False
    assert "verified" not in result["summary"].lower()


def test_pyocd_flash_remedy_does_not_claim_an_unperformed_readback(tmp_path: Path) -> None:
    def check_row(_workspace, _patch, error_type: str) -> None:
        from agentic_hil.knowledge import catalogue_entry

        remedy = catalogue_entry(f"{error_type}:pyocd")
        assert remedy is not None
        wording = " ".join([remedy["meaning"], *remedy["remediation"], *remedy.get("do_not", [])]).lower()

        assert "flash programs and verifies" not in wording

    rows = parameter_rows(["flash_failed", "flash_erase_failed", "verify_failed"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_failed_flash_does_not_claim_readback_verification(backend: PyOCDBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backend, "_resolve_probe_selector", lambda tool: {"ok": True})
    monkeypatch.setattr(backend, "_run_pyocd", lambda *args, **kwargs: {"ok": False, "tool": "flash_firmware", "error_type": "flash_failed", "summary": "programming failed"})

    result = backend.flash_firmware({"resolved_path": str(Path(backend.config.workspace_root) / "firmware.elf")})

    assert result["ok"] is False
    assert result["verify"] is False


@pytest.mark.parametrize(
    ("reset_after_flash", "expected_summary"),
    [(False, "Firmware flashed. Target was not reset."), (True, "Firmware flashed and target reset.")],
)
def test_successful_pyocd_flash_never_claims_readback_verification(backend: PyOCDBackend, monkeypatch: pytest.MonkeyPatch, reset_after_flash: bool, expected_summary: str) -> None:
    monkeypatch.setattr(backend, "_resolve_probe_selector", lambda tool: {"ok": True})
    monkeypatch.setattr(backend, "_run_pyocd", lambda *args, **kwargs: {"ok": True, "tool": "flash_firmware", "target_contacted": True, "hardware_state": "changed", "side_effect_status": "committed", "side_effect_committed": True})

    result = backend.flash_firmware({"resolved_path": str(Path(backend.config.workspace_root) / "firmware.elf")}, reset_after_flash=reset_after_flash)

    assert result["ok"] is True
    assert result["verify"] is False
    assert result["summary"] == expected_summary


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected_diagnostic"),
    [
        ("pyOCD JSON error follows\n{\"status\": 1, \"error\": \"Could not open USB probe\"}\n", "", "Could not open USB probe"),
        ("pyOCD warning\nnot valid JSON\n", "Traceback: USB setup failed\nOSError: cannot open USB probe\n", "OSError: cannot open USB probe"),
    ],
)
def test_probe_enumeration_keeps_final_json_or_stderr_error_in_real_subprocess(tmp_path: Path, stdout: str, stderr: str, expected_diagnostic: str) -> None:
    fake = tmp_path / "fake_pyocd_error.py"
    fake.write_text(
        "import sys\n"
        f"sys.stdout.write({stdout!r})\n"
        f"sys.stderr.write({stderr!r})\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    config_path = write_config(tmp_path, debugger_type="pyocd", debugger_executable=fake, probe_id="PYOCD123", target_type="stm32f446re")
    backend = PyOCDBackend(load_config(str(config_path)))

    result = backend._enumerate_probes("debugger_probes_list")

    assert result["ok"] is False
    assert expected_diagnostic in result["summary"]
    assert result["programmer_output"]["stdout"].replace("\r\n", "\n") == stdout
    assert result["programmer_output"]["stderr"].replace("\r\n", "\n") == stderr
    assert result["programmer_output"]["returncode"] == 1


def test_probe_enumeration_extracts_final_error_line_from_pretty_json_without_stderr(tmp_path: Path) -> None:
    stdout = (
        "pyOCD probe discovery failed:\n"
        "{\n"
        '  "status": 1,\n'
        '  "error": "Traceback (most recent call last):\\n  File \\\"usb.py\\\", line 42\\nOSError: cannot open USB probe"\n'
        "}\n"
    )
    fake = tmp_path / "fake_pyocd_pretty_error.py"
    fake.write_text(
        "import sys\n"
        f"sys.stdout.write({stdout!r})\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    config_path = write_config(tmp_path, debugger_type="pyocd", debugger_executable=fake, probe_id="PYOCD123", target_type="stm32f446re")
    backend = PyOCDBackend(load_config(str(config_path)))

    result = backend._enumerate_probes("debugger_probes_list")

    assert result["ok"] is False
    assert result["summary"] == "pyOCD probe discovery command failed: OSError: cannot open USB probe"
    assert result["programmer_output"]["stdout"].replace("\r\n", "\n") == stdout
    assert result["programmer_output"]["stderr"] == ""
    assert result["programmer_output"]["returncode"] == 1


def test_probe_enumeration_failure_preserves_json_and_stderr_diagnostics(tmp_path: Path) -> None:
    def check_row(tmp_path, monkeypatch, payload: dict, diagnostic: str) -> None:
        config_path = write_config(tmp_path, debugger_type="pyocd", probe_id="PYOCD123", target_type="stm32f446re")
        backend = PyOCDBackend(load_config(str(config_path)))
        from agentic_hil.backends.common import CompletedCommand

        executable = tmp_path / "pyocd.exe"
        monkeypatch.setattr(backend, "_resolve_executable", lambda: {"ok": True, "executable_path": str(executable), "executable": str(executable)})
        raw_json = json.dumps(payload)
        monkeypatch.setattr(
            "agentic_hil.backends.pyocd.spawn_command",
            lambda *args, **kwargs: CompletedCommand(stdout=raw_json, stderr="Traceback: cannot open USB probe", returncode=1, timed_out=False, not_found=False),
        )

        result = backend._enumerate_probes("debugger_probes_list")
        assert result["ok"] is False
        if diagnostic:
            assert result["summary"] == f"pyOCD probe discovery command failed: {diagnostic}"
        else:
            assert result["summary"] == "pyOCD probe discovery command failed: Traceback: cannot open USB probe"
        assert result["programmer_output"]["stdout"] == raw_json
        assert result["programmer_output"]["stderr"].endswith("cannot open USB probe")
        log_path = Path(backend.config.workspace_root) / result["log_path"]
        assert json.loads(log_path.read_text(encoding="utf-8"))["stdout"] == raw_json

    rows = parameter_rows([
        ({"status": 1, "error": "USB probe could not be opened"}, "USB probe could not be opened"),
        ({"status": 1, "error": 12}, ""),
        ({"status": 1, "error": {"detail": "bad USB handle"}}, "bad USB handle"),
    ], multiple=True, ids=['payload0-USB probe could not be opened', 'payload1-', 'payload2-bad USB handle'])
    check_parameter_rows(tmp_path, rows, check_row)


@pytest.mark.parametrize(
    ("stdout", "summary"),
    [
        ("pyOCD JSON warning\nnot-json\n", "pyOCD returned invalid probe-discovery JSON."),
        ('{"status": 0, "boards": "not-a-list"}', "pyOCD reported a probe-discovery failure."),
    ],
)
def test_zero_exit_probe_discovery_parse_refusal_keeps_output_and_action_log(
    backend: PyOCDBackend,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stdout: str,
    summary: str,
) -> None:
    from agentic_hil.backends.common import CompletedCommand

    executable = tmp_path / "pyocd.exe"
    stderr = "warning: probe enumeration returned an unusable response"
    monkeypatch.setattr(backend, "_resolve_executable", lambda: {"ok": True, "executable_path": str(executable), "executable": str(executable)})
    monkeypatch.setattr(
        "agentic_hil.backends.pyocd.spawn_command",
        lambda *args, **kwargs: CompletedCommand(stdout=stdout, stderr=stderr, returncode=0, timed_out=False, not_found=False),
    )

    result = backend._enumerate_probes("debugger_probes_list")

    assert result["ok"] is False
    assert result["error_type"] == "probe_discovery_failed"
    assert result["summary"] == summary
    assert result["target_contacted"] is False
    assert result["side_effect_status"] == "not_started"
    assert result["hardware_state"] == "unchanged"
    assert result["retry_safe"] is True
    assert result["programmer_output"] == {"stdout": stdout, "stderr": stderr, "returncode": 0}
    log_path = Path(backend.config.workspace_root) / result["log_path"]
    action_log = json.loads(log_path.read_text(encoding="utf-8"))
    assert action_log["command"].endswith("json --probes --no-config")
    assert action_log["returncode"] == 0
    assert action_log["timed_out"] is False
    assert action_log["stdout"] == stdout
    assert action_log["stderr"] == stderr


def test_zero_exit_probe_discovery_parse_refusal_still_propagates_log_audit_failure(
    backend: PyOCDBackend,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from agentic_hil.backends.common import CompletedCommand

    executable = tmp_path / "pyocd.exe"
    stdout = "not-json"
    stderr = "diagnostic stderr"
    audit_error = OSError("could not persist pyOCD action log")
    monkeypatch.setattr(backend, "_resolve_executable", lambda: {"ok": True, "executable_path": str(executable), "executable": str(executable)})
    monkeypatch.setattr(
        "agentic_hil.backends.pyocd.spawn_command",
        lambda *args, **kwargs: CompletedCommand(stdout=stdout, stderr=stderr, returncode=0, timed_out=False, not_found=False),
    )
    monkeypatch.setattr(backend, "_write_log", lambda *args, **kwargs: audit_error)

    result = backend._enumerate_probes("debugger_probes_list")

    assert result["ok"] is False
    assert result["error_type"] == "probe_discovery_failed"
    assert result["programmer_output"] == {"stdout": stdout, "stderr": stderr, "returncode": 0}
    assert result["audit_ok"] is False
    assert result["target_contacted"] is False
    assert result["side_effect_status"] == "not_started"
    assert result["retry_safe"] is True
    assert "could not persist pyOCD action log" in result["audit_error"]["backend_error"]
    assert overall_success(result) is False


def test_successful_probe_enumeration_keeps_native_output_and_action_log(
    backend: PyOCDBackend,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from agentic_hil.backends.common import CompletedCommand

    executable = tmp_path / "pyocd.exe"
    stdout = '{"status": 0, "boards": [{"unique_id": "PYOCD123"}]}\n'
    stderr = "probe listing completed\n"
    monkeypatch.setattr(backend, "_resolve_executable", lambda: {"ok": True, "executable_path": str(executable), "executable": str(executable)})
    monkeypatch.setattr(
        "agentic_hil.backends.pyocd.spawn_command",
        lambda *args, **kwargs: CompletedCommand(stdout=stdout, stderr=stderr, returncode=0, timed_out=False, not_found=False),
    )

    result = backend._enumerate_probes("debugger_probes_list")

    assert result["ok"] is True
    assert result["probes"] == [{"probe_id": "PYOCD123"}]
    assert result["programmer_output"] == {"stdout": stdout, "stderr": stderr, "returncode": 0}
    assert result["target_contacted"] is False
    assert result["side_effect_status"] == "not_started"
    assert result["hardware_state"] == "unchanged"
    assert result["retry_safe"] is True
    action_log = json.loads((Path(backend.config.workspace_root) / result["log_path"]).read_text(encoding="utf-8"))
    assert action_log["command"].endswith("json --probes --no-config")
    assert action_log["returncode"] == 0
    assert action_log["timed_out"] is False
    assert action_log["stdout"] == stdout
    assert action_log["stderr"] == stderr


def test_successful_probe_enumeration_does_not_hide_log_audit_failure(
    backend: PyOCDBackend,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from agentic_hil.backends.common import CompletedCommand

    executable = tmp_path / "pyocd.exe"
    stdout = '{"status": 0, "boards": [{"unique_id": "PYOCD123"}]}\n'
    stderr = ""
    audit_error = OSError("could not persist pyOCD action log")
    monkeypatch.setattr(backend, "_resolve_executable", lambda: {"ok": True, "executable_path": str(executable), "executable": str(executable)})
    monkeypatch.setattr(
        "agentic_hil.backends.pyocd.spawn_command",
        lambda *args, **kwargs: CompletedCommand(stdout=stdout, stderr=stderr, returncode=0, timed_out=False, not_found=False),
    )
    monkeypatch.setattr(backend, "_write_log", lambda *args, **kwargs: audit_error)

    result = backend._enumerate_probes("debugger_probes_list")

    assert result["ok"] is True
    assert result["audit_ok"] is False
    assert result["programmer_output"] == {"stdout": stdout, "stderr": stderr, "returncode": 0}
    assert result["audit_error"]["backend_error"] == "could not persist pyOCD action log"
    assert result["target_contacted"] is False
    assert result["side_effect_status"] == "not_started"
    assert result["hardware_state"] == "unchanged"
    assert result["retry_safe"] is True
    assert overall_success(result) is False


@pytest.mark.parametrize(
    ("operation", "tool"),
    [
        ("probe_target", "probe_target"),
        ("flash_firmware", "flash_firmware"),
        ("reset_target", "reset_target"),
        ("symbol_read_prepare", "debug_symbol_value"),
    ],
)
def test_probe_selector_audit_failure_blocks_every_target_command(
    backend: PyOCDBackend,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    operation: str,
    tool: str,
) -> None:
    """The listing that gates the command must not be returned as its result.

    The probe listing runs first, on its own, and every command above it stops
    when that listing is not an overall success. A listing whose action log could
    not be written is exactly that case, and it is still `ok: True` with the
    headline of a successful enumeration, so returning it unchanged handed the
    caller a flash result saying `ok: true`, no `error_type`, and "1 connected
    debugger probe(s) detected." for a flash that never ran. Two readers inside
    the product test `ok` rather than the documented predicate, so that document
    became a proven symbol source and made a capture wait for a boot banner.

    So the gate has to name its own refusal: `ok: false` with `audit_unavailable`
    beside the `target_contacted: false` / `retry_safe: true` markers the
    refusal contract requires, the tool it refused, and the enumeration's own
    evidence (the probes it did read, its log path, the decisive audit error
    line) kept where a reader can still see what happened.
    """
    from agentic_hil.backends.common import CompletedCommand

    executable = tmp_path / "pyocd.exe"
    listing = '{"status": 0, "boards": [{"unique_id": "PYOCD123"}]}\n'
    commands: list[list[str]] = []
    monkeypatch.setattr(backend, "_resolve_executable", lambda: {"ok": True, "executable_path": str(executable), "executable": str(executable)})

    def spawn(command: list[str], *args: object, **kwargs: object) -> CompletedCommand:
        commands.append(command)
        return CompletedCommand(stdout=listing if "json" in command else "", stderr="", returncode=0, timed_out=False, not_found=False)

    monkeypatch.setattr("agentic_hil.backends.pyocd.spawn_command", spawn)
    monkeypatch.setattr(backend, "_write_log", lambda *args, **kwargs: OSError("could not persist pyOCD action log"))

    if operation == "probe_target":
        result = backend.probe_target()
        failure = result
    elif operation == "flash_firmware":
        result = backend.flash_firmware({"resolved_path": str(tmp_path / "firmware.elf")})
        failure = result
    elif operation == "reset_target":
        result = backend.reset_target(mode="halt")
        failure = result
    else:
        monkeypatch.setattr("agentic_hil.backends.pyocd.validate_debug_symbol", lambda *args, **kwargs: {"ok": True})
        monkeypatch.setattr("agentic_hil.backends.pyocd.resolve_symbol_offline", lambda *args, **kwargs: {"ok": True, "size_bytes": 4, "address_value": 0x20000000})
        result = backend._prepare_symbol_read("debug_symbol_value", "counter", None)
        failure = result.get("result", result)

    assert len(commands) == 1
    assert commands[0][-3:] == ["json", "--probes", "--no-config"]
    assert failure["audit_ok"] is False
    assert overall_success(failure) is False
    # A named refusal, not the listing wearing the command's name: the two
    # readers inside the product that test `ok` have to see this one fail too.
    assert failure["ok"] is False, failure
    assert failure["error_type"] == "audit_unavailable", failure
    assert failure["tool"] == tool, failure
    assert tool in failure["summary"], failure["summary"]
    assert "probe listing" in failure["summary"], failure["summary"]
    # The enumeration's success headline must not stand as this command's.
    assert "detected" not in failure["summary"], failure["summary"]
    # The markers the refusal contract requires of a failure that proves no
    # hardware contact, which the listing's own NOT_CONTACTED fields carry.
    assert failure["target_contacted"] is False, failure
    assert failure["side_effect_committed"] is False, failure
    assert failure["side_effect_status"] == "not_started", failure
    assert failure["hardware_state"] == "unchanged", failure
    assert failure["retry_safe"] is True, failure
    # The evidence the enumeration did collect, and the decisive error line.
    assert failure["probes"] == [{"probe_id": "PYOCD123"}], failure
    assert failure["log_path"], failure
    assert failure["audit_error"]["backend_error"] == "could not persist pyOCD action log", failure


def test_recorded_stlink_usb_timeout_replays_as_not_contacted_probe_discovery_failure(
    backend: PyOCDBackend,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Replay the actual pyOCD USB-timeout transcript from the bench capture."""
    from agentic_hil.backends.common import CompletedCommand

    fixture_path = Path(__file__).parent / "fixtures" / "pyocd_probe_discovery_usb_timeout_recording.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    recording = fixture["recording"]
    assert recording["command"].endswith("pyocd json --probes --no-config")
    assert recording["returncode"] == 1
    executable = tmp_path / "pyocd.exe"
    monkeypatch.setattr(backend, "_resolve_executable", lambda: {"ok": True, "executable_path": str(executable), "executable": str(executable)})
    monkeypatch.setattr(
        "agentic_hil.backends.pyocd.spawn_command",
        lambda *args, **kwargs: CompletedCommand(
            stdout=recording["stdout"],
            stderr=recording["stderr"],
            returncode=recording["returncode"],
            timed_out=recording["timed_out"],
            not_found=False,
        ),
    )

    result = backend._enumerate_probes("debugger_probes_list")

    assert result["ok"] is False
    assert result["error_type"] == recording["result"]["error_type"]
    assert result["summary"] == recording["result"]["summary"]
    assert result["target_contacted"] is False
    assert result["side_effect_status"] == "not_started"
    assert result["hardware_state"] == "unchanged"
    assert result["retry_safe"] is True
    assert result["programmer_output"] == {
        "stdout": recording["stdout"],
        "stderr": recording["stderr"],
        "returncode": recording["returncode"],
    }
    action_log = json.loads((Path(backend.config.workspace_root) / result["log_path"]).read_text(encoding="utf-8"))
    assert action_log["command"].endswith("json --probes --no-config")
    assert action_log["returncode"] == recording["returncode"]
    assert action_log["timed_out"] is recording["timed_out"]
    assert action_log["stdout"] == recording["stdout"]
    assert action_log["stderr"] == recording["stderr"]
