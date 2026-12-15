"""The debugger failures the suite had never produced, pinned from #506.

Each test here was written from the issue text before any implementation was
touched, against a process that says the tool's own words. Where the words are
OpenOCD's or pyOCD's they are the recording in
``fixtures/debugger_refusal_recordings.json``, taken in the container test
image with nothing on USB (the file names the versions and the date), played
back byte for byte by ``fixtures/fake_debugger_transcript.py``. The genuine
STM32CubeProgrammer 2.23.0 USB-free records live in
``fixtures/stm32cubeprogrammer_2_23_0_recordings.json`` and are replayed here;
the optional Docker target reruns them against the installed binary. What a
tool prints only with a probe attached remains an issue phrase until captured
from hardware.

What the issue found unpinned, in its order:

* ``debugger_info`` (and ``doctor`` through it) on a version check that
  fails: the configured tool gone, a classified failure instead of ``ok``
  with an empty version. The timeout half already lives in
  ``test_debugger_processes`` and the container tier.
* OpenOCD's missing target script named as ``target_config_not_found`` and as
  the field, a generic missing script as ``config_file_not_found``, and a
  flash that failed without reaching its marker as ``flash_failed``.
* STM32CubeProgrammer's recorded exit-1 silent-target refusals, plus version
  and USB-free probe refusals recorded from its licensed optional image.
* every ST-Link and pyOCD phrase the classifier has a bucket for, driven
  through the tool result, the quarantine it opens or refuses, and the
  remediation it selects. pyOCD's verify bucket has no row: pyOCD 0.45.1's
  flash prints no verify line, and ``fixtures/pyocd_failure_recordings.json``
  lists the phrase under ``not_in_the_package`` (#740).
* pyOCD's post-flash reset failure as a partial, non-retry-safe result.
* a debug server that exits before its GDB port is ready, and a GDB that dies
  under a session.
* GDB stop reasons recorded from the real Nucleo-F446RE bench. The captured
  HardFault, reset-handler and expected breakpoint records are replayed through
  the stop classifier from ``fixtures/gdb_mi_stop_recordings.json``; missing
  ``reason`` fields remain missing in the recording.
* the ``.hex`` and ``.bin`` plausibility refusals TROUBLESHOOTING promises.
"""

from __future__ import annotations

import copy
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import TypeVar

import pytest
from conftest import (
    FAKE_GDB,
    FAKE_OPENOCD,
    FAKE_OPENOCD_MISSING_CFG,
    FAKE_PYOCD,
    FAKE_STLINK,
    FAKE_STLINK_SHORT_READ,
    MACHINE_DEVICE_LOCK_ROOT_VARIABLE,
    elf_with_symbols,
    write_config,
)

# What the fake GDB answers for a refused read, which is what the product puts in
# the summary. Imported rather than repeated: a placeholder that drifted between
# the fake and the assertion would read like a product regression. The fixture
# says why it is a placeholder and names the recording that is owed.
from fixtures.fake_gdb import MEMORY_READ_REFUSAL as GDB_MEMORY_READ_REFUSAL
from parameter_rows import check_parameter_rows, parameter_rows
from support import scaled_time_bound, set_fake_child_controls

from agentic_hil.backends import gdbdebug
from agentic_hil.backends.common import NOT_CONTACTED
from agentic_hil.backends.gdbdebug import GdbDebugSession
from agentic_hil.backends.openocd import OpenOCDBackend
from agentic_hil.backends.pyocd import PyOCDBackend
from agentic_hil.backends.stlink import STLinkBackend
from agentic_hil.childenv import TOOLCHAIN_ENV, child_environment
from agentic_hil.config import load_config
from agentic_hil.gdbmi import GdbMiClient, stop_result_from_line
from agentic_hil.knowledge import ERROR_CATALOGUE, ErrorRemedy, catalogue_entry, remediation_fields
from agentic_hil.tools import AgenticHILToolService

T = TypeVar("T")

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / "fixtures"
FAKE_TRANSCRIPT = FIXTURES / "fake_debugger_transcript.py"
FAKE_PYOCD_RESET_REFUSED = FIXTURES / "fake_pyocd_reset_refused.py"
FAKE_PYOCD_READ_FAILED = FIXTURES / "fake_pyocd_read_failed.py"
FAKE_PYOCD_SILENT_READ = FIXTURES / "fake_pyocd_silent_read.py"
FAKE_PYOCD_RESET_HANGS = FIXTURES / "fake_pyocd_reset_hangs.py"
RECORDINGS_PATH = FIXTURES / "debugger_refusal_recordings.json"
RECORDINGS = json.loads(RECORDINGS_PATH.read_text(encoding="utf-8"))
# pyOCD 0.45.1's failures off the reference bench, and the lines its source
# prints for the ones no bench can provoke without unplugging the probe or
# protecting the flash (#516, #561).
PYOCD_FAILURES = json.loads((FIXTURES / "pyocd_failure_recordings.json").read_text(encoding="utf-8"))
# STM32CubeProgrammer 2.23.0's failures, each recording with the bench it came
# off: a raw binary based past the end of flash, through the product, and an
# input file that does not exist, by hand, because the product refuses a missing
# image before it starts the CLI (#516), on the reference NUCLEO-F446RE; a
# `probe_target` and a halt reset with the probe's USB port powered off (#737),
# a flash whose verify fails at a read-only register (#738), and a hot-plug
# flash that failed while the previous firmware ran from flash with the retry
# that programmed and verified 18 s later (#743), and four silent-target calls
# (#739), on a NUCLEO-H533RE behind an STLINK-V3.
CUBE_FAILURES = json.loads((FIXTURES / "stm32cubeprogrammer_2_23_0_failure_recordings.json").read_text(encoding="utf-8"))
# The verify failure, looked up by the tests that replay it rather than when the
# module is imported, so that a fixture without it fails those tests alone.
CUBE_VERIFY_FAILURE = "flash_elf_verify_read_only_register"
CUBE_VERIFY_FAILURE_ARGV = [
    "/opt/st/stm32cubeclt_1.22.0/STM32CubeProgrammer/bin/STM32_Programmer_CLI",
    "-q",
    "-c",
    "port=SWD",
    "mode=HOTPLUG",
    "sn=[redacted]",
    "-w",
    "[staging]/cpuid-ro.elf",
    "-v",
]
TROUBLESHOOTING = ROOT.parent / "TROUBLESHOOTING.md"

BACKENDS = ["openocd", "pyocd", "stlink"]
BACKEND_CLASS = {"openocd": OpenOCDBackend, "pyocd": PyOCDBackend, "stlink": STLinkBackend}
FAKE_BY_TYPE = {"openocd": FAKE_OPENOCD, "pyocd": FAKE_PYOCD, "stlink": FAKE_STLINK}
NOT_FOUND_BACKEND_ERROR = {"openocd": "openocd_not_found", "pyocd": "pyocd_not_found", "stlink": "stm32_programmer_cli_not_found"}
AVAILABLE_SUMMARY = {"openocd": "OpenOCD is available.", "pyocd": "pyOCD is available.", "stlink": "STM32CubeProgrammer CLI is available."}
# pyOCD needs a target type before it drives anything; the other two take
# their target from a script or from the probe.
TARGET_TYPE = {"openocd": None, "pyocd": "stm32f446re", "stlink": None}

# Independent expectations from #739's 2026-10-23 capture comment. Only the
# serial and staging placeholder have the fixture's documented replacements.
# Recording names remain data until a test call, including classifier rows.
CUBE_SILENT_TARGET_SOURCE = "https://github.com/agentic-hil/agentic-hil/issues/739#issuecomment-6365097626"
CUBE_SILENT_TARGET_CASES = {
    "connect_silent_target": (
        "probe_target",
        {},
        ["/opt/st/stm32cubeclt_1.22.0/STM32CubeProgrammer/bin/STM32_Programmer_CLI", "-q", "-c", "port=SWD", "mode=HOTPLUG", "sn=[redacted]"],
    ),
    "reset_run_silent_target": (
        "reset_target",
        {"mode": "run"},
        ["/opt/st/stm32cubeclt_1.22.0/STM32CubeProgrammer/bin/STM32_Programmer_CLI", "-q", "-c", "port=SWD", "mode=NORMAL", "sn=[redacted]", "-rst"],
    ),
    "reset_halt_silent_target": (
        "reset_target",
        {"mode": "halt"},
        ["/opt/st/stm32cubeclt_1.22.0/STM32CubeProgrammer/bin/STM32_Programmer_CLI", "-q", "-c", "port=SWD", "mode=NORMAL", "sn=[redacted]", "-halt"],
    ),
    "flash_elf_silent_target": (
        "flash_firmware",
        {"image_path": "build/firmware.elf"},
        ["/opt/st/stm32cubeclt_1.22.0/STM32CubeProgrammer/bin/STM32_Programmer_CLI", "-q", "-c", "port=SWD", "mode=HOTPLUG", "sn=[redacted]", "-w", "[staging]/hil-smoke-h533re.elf", "-v"],
    ),
}
CUBE_SILENT_TARGET_TOOL_VERSIONS = {"stm32cubeprogrammer": "2.23.0", "stm32cubeclt": "1.22.0", "agentic_hil": "0.24.1.dev0"}
CUBE_SILENT_TARGET_STDOUT = (
    "      -------------------------------------------------------------------\n"
    "                        STM32CubeProgrammer v2.23.0                  \n"
    "      -------------------------------------------------------------------\n"
    "\n"
    "ST-LINK SN  : [redacted]\n"
    "ST-LINK FW  : V3J13M4\n"
    "Board       : NUCLEO-H533RE\n"
    "Voltage     : 3.29V\n"
    "Error: Unable to get core ID\n"
    "Error: No STM32 target found! If your product embeds Debug Authentication, please perform a discovery using Debug Authentication\n"
    "2nd connect tentative with frequency (8MHz)\n"
    "ST-LINK SN  : [redacted]\n"
    "ST-LINK FW  : V3J13M4\n"
    "Board       : NUCLEO-H533RE\n"
    "Voltage     : 3.29V\n"
    "Error: Unable to get core ID\n"
    "Error: No STM32 target found! If your product embeds Debug Authentication, please perform a discovery using Debug Authentication\n"
)
CUBE_SILENT_TARGET_DIAGNOSTICS = {
    "core_id": "Error: Unable to get core ID\n",
    "target_not_found": "Error: No STM32 target found! If your product embeds Debug Authentication, please perform a discovery using Debug Authentication\n",
}

# The two strings OpenOCD's embedded `program` proc echoes about a flash that
# stopped, present in the installed binary (the recording counts them). A
# probeless run cannot print them, so a transcript carrying one is the flash
# that reached the board and failed there.
PROGRAMMING_FAILED = "** Programming Failed **"
VERIFY_FAILED = "** Verify Failed **"
assert PROGRAMMING_FAILED in RECORDINGS["phrases_in_the_openocd_binary"]["phrases"]
assert VERIFY_FAILED in RECORDINGS["phrases_in_the_openocd_binary"]["phrases"]


def recording(name: str) -> dict:
    return RECORDINGS["recordings"][name]


def pyocd_recording(name: str) -> dict:
    return PYOCD_FAILURES["recordings"][name]


def pyocd_source_line(name: str) -> str:
    return PYOCD_FAILURES["phrases_in_the_pyocd_source"]["phrases"][name]["line"] + "\n"


def cube_recording(name: str) -> dict:
    path = FIXTURES / "stm32cubeprogrammer_2_23_0_recordings.json"
    return json.loads(path.read_text(encoding="utf-8"))["recordings"][name]


def cube_failure_recording(name: str) -> dict:
    """One CubeProgrammer failure recording, or a failure that names the one the fixture does not hold."""
    if name not in CUBE_FAILURES["recordings"]:
        raise AssertionError(f"the CubeProgrammer failure recordings hold no {name}")
    return CUBE_FAILURES["recordings"][name]


def cube_verify_failure_recording() -> dict:
    """STM32CubeProgrammer 2.23.0's recorded verify failure, or the one refusal that says it is missing (#738)."""
    recording = CUBE_FAILURES["recordings"].get(CUBE_VERIFY_FAILURE)
    if recording is None:
        raise AssertionError("STM32CubeProgrammer 2.23.0's verify failure is not recorded")
    return recording


def cube_bench_image_recording(name: str) -> dict:
    path = FIXTURES / "stm32cubeprogrammer_2_23_0_bench_image_recordings.json"
    return json.loads(path.read_text(encoding="utf-8"))["recordings"][name]


def play_recording(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Have the transcript fake replay one recorded run, byte for byte."""
    set_fake_child_controls(monkeypatch, FAKE_TRANSCRIPT, {"AGENTIC_HIL_FAKE_TRANSCRIPT_RECORDING": name})


def play_cube_recording(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Replay a real CubeProgrammer recording without requiring its licensed binary."""
    transcript = cube_recording(name)
    play_transcript(
        monkeypatch,
        stdout=transcript["stdout"],
        stderr=transcript["stderr"],
        returncode=transcript["returncode"],
    )


def play_cube_bench_image_recording(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Replay a real CubeProgrammer transcript captured in the bench image build."""
    transcript = cube_bench_image_recording(name)
    play_transcript(
        monkeypatch,
        stdout=transcript["stdout"],
        stderr=transcript["stderr"],
        returncode=transcript["returncode"],
    )


def play_transcript(monkeypatch: pytest.MonkeyPatch, *, stdout: str = "", stderr: str = "", returncode: int = 1) -> None:
    """Have the transcript fake play a transcript the test wrote."""
    set_fake_child_controls(monkeypatch, FAKE_TRANSCRIPT, {
        "AGENTIC_HIL_FAKE_TRANSCRIPT_STDOUT": stdout,
        "AGENTIC_HIL_FAKE_TRANSCRIPT_STDERR": stderr,
        "AGENTIC_HIL_FAKE_TRANSCRIPT_EXIT": str(returncode),
    })


def config_for(workspace: Path, backend_name: str, executable: Path, **kwargs):
    firmware = workspace / "build" / "firmware.elf"
    firmware.parent.mkdir(parents=True, exist_ok=True)
    firmware.write_bytes(b"\x7fELFfake")
    return load_config(str(write_config(workspace, debugger_type=backend_name, debugger_executable=executable, target_type=TARGET_TYPE[backend_name], **kwargs)))


def answered_within(seconds: float, call: Callable[[], T]) -> T:
    """`call()`'s answer, or a failure that names the hang; never a suite that stops.

    A transport that refuses a command by taking a lock it already holds does
    not return at all, and a test that waited for it would take the whole run
    with it. The call runs on a thread this waits for, so the wrong behaviour is
    reported as a red test with the time it was given."""
    outcome: dict = {}

    def run() -> None:
        try:
            outcome["answer"] = call()
        except BaseException as error:  # noqa: BLE001 - re-raised on the test thread below
            outcome["error"] = error

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        pytest.fail(f"the call did not return within {seconds} s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["answer"]


def call(config, tool: str, arguments: dict | None = None) -> dict:
    service = AgenticHILToolService(config)
    try:
        return service.call(tool, arguments or {})
    finally:
        service.close()


def blocking_record_states(config) -> set[str]:
    records = Path(config.state_root) / "coordination" / "records"
    if not records.is_dir():
        return set()
    states = {json.loads(path.read_text(encoding="utf-8")).get("state") for path in records.glob("*.json")}
    return {state for state in states if isinstance(state, str)} & {"cleanup_required", "quarantined", "recovery_pending"}


def assert_refused_before_contact(result: dict, config) -> None:
    """A failed call over a channel that never carried anything: refused, not quarantined."""
    assert result["ok"] is False, result
    for key, value in NOT_CONTACTED.items():
        assert result.get(key) == value, (key, result)
    assert result.get("cleanup_required") is not True, result
    assert result.get("quarantined") is not True, result
    assert "quarantine_guidance" not in result, result
    assert not blocking_record_states(config), blocking_record_states(config)


def assert_effect_unconfirmed(result: dict) -> None:
    """A failure after the tool reached the board: the effect is unknown and the incident stands.

    The same fields the mid-flash and the refused-erase failures carry
    (test_quarantine_triggers): no claim that the hardware is unchanged, no
    retry, and the cleanup reason the coordination layer keys on. What the
    recovery policy then makes of the incident is that layer's own contract
    and is not pinned here."""
    assert result["ok"] is False, result
    assert result["side_effect_status"] == "unknown", result
    assert result["retry_safe"] is False, result
    assert result.get("hardware_state") != "unchanged", result
    assert result["cleanup_required"] is True, result
    assert result["cleanup_reasons"] == ["debugger_result_unconfirmed"], result


def log_of(config, result: dict) -> dict:
    return json.loads((Path(config.workspace_root) / result["log_path"]).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# debugger_info and doctor: the version check that does not answer a version.


@pytest.mark.parametrize("backend_name", ["openocd", "pyocd"])
def test_debugger_info_reports_a_failing_version_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend_name: str) -> None:
    """A `--version` that exits non-zero is a classified failure, not `ok` with no version.

    OpenOCD and pyOCD refuse an option they do not know with the recorded
    texts (exit 1 and exit 2). Neither text matches any bucket, so the
    backend's own classification is `unknown_debugger_error`, and the public
    error_type is `debugger_error`, the name the debug-session backend already
    gives an unclassified server failure, so a caller reads one word for "the
    debugger failed and its output says no more" wherever it meets it.

    STM32CubeProgrammer has no row here. Its 2.23.0 `--version` exits 0 and
    prints its version (the `version` recording, replayed below), and what it
    prints for an option it does not know has not been recorded, so there is
    no refusal of its own to play until the licensed image captures one
    (#740).
    """
    play_recording(monkeypatch, f"{backend_name}_unknown_option")
    config = config_for(tmp_path, backend_name, FAKE_TRANSCRIPT)

    result = call(config, "debugger_info")

    assert result["ok"] is False, result
    assert result["tool"] == "debugger_info"
    assert result["backend"] == backend_name
    assert result["backend_error_type"] == "unknown_debugger_error", result
    assert result["error_type"] == "debugger_error", result
    assert "version" not in result, result
    assert result["summary"] != AVAILABLE_SUMMARY[backend_name], result


def test_debugger_info_refuses_when_the_configured_tool_vanished(tmp_path: Path) -> None:
    """The not-found refusal, on a tool the configuration resolved and that is gone since.

    Config load pins the executable while the file is there; the check that
    runs later has to notice it is not, and answer the same refusal a never-
    installed tool gets rather than reporting the tool as available.
    """

    def check_row(tmp_path, _patch, backend_name: str) -> None:
        toolchain = tmp_path / "toolchain"
        toolchain.mkdir()
        executable = toolchain / FAKE_BY_TYPE[backend_name].name
        shutil.copy(FAKE_BY_TYPE[backend_name], executable)
        config = config_for(tmp_path, backend_name, executable)
        executable.unlink()

        result = call(config, "debugger_info")

        assert result["ok"] is False, result
        assert result["tool"] == "debugger_info"
        assert result["error_type"] == "debugger_not_found", result
        assert result["backend_error_type"] == NOT_FOUND_BACKEND_ERROR[backend_name], result
        assert "version" not in result, result

    rows = parameter_rows(BACKENDS)
    check_parameter_rows(tmp_path, rows, check_row)


def test_debugger_info_refuses_a_tool_that_went_between_the_resolve_and_the_spawn(tmp_path: Path) -> None:
    """The same refusal from the other side of a window nothing can close.

    `info()` resolves the executable and then spawns it, and nothing holds the
    file between the two: an upgrade, a cleanup or an operator can take it away
    in that window, and what the spawn reports then is a program that is not
    there. That report has a branch of its own, and it has to answer the same
    not-found refusal the resolve does rather than let a spawn failure out. The
    resolve here answers what it answered while the file was there, which is
    exactly what it would have answered a moment before the file went.
    """

    def check_row(tmp_path, monkeypatch, backend_name: str) -> None:
        toolchain = tmp_path / "toolchain"
        toolchain.mkdir()
        # No `.py` suffix: a fake with one is spawned as an argument to this
        # interpreter, and the interpreter is what the operating system would then
        # find. The path under test is the one where the tool itself is the program.
        executable = toolchain / f"{backend_name}-tool"
        executable.write_bytes(b"#!/bin/sh\nexit 0\n")
        config = config_for(tmp_path, backend_name, executable)
        backend = BACKEND_CLASS[backend_name](config)
        resolved = backend._resolve_executable()
        assert resolved["ok"] is True, resolved
        executable.unlink()
        monkeypatch.setattr(backend, "_resolve_executable", lambda: dict(resolved))

        result = backend.info()

        assert result["ok"] is False, result
        assert result["tool"] == "debugger_info"
        assert result["error_type"] == "debugger_not_found", result
        assert result["backend_error_type"] == NOT_FOUND_BACKEND_ERROR[backend_name], result
        assert "version" not in result, result

    rows = parameter_rows(BACKENDS)
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_failure_whose_words_match_no_bucket_is_the_same_public_error_everywhere(tmp_path: Path) -> None:
    """The neighbour of the version check: one public name for "the debugger failed and said no more".

    The version check above publishes `debugger_error` for a failure no bucket
    matched, which is the name the debug-session backend has always given an
    unclassified server failure. This pins that the name is the backend's answer
    for that classification wherever it is reached, not a special case of the
    version check: the same unmatched words through `probe_target` publish it
    too, with the backend's own `unknown_debugger_error` still carried beside it
    for a caller that reads the backend layer.
    """

    def check_row(tmp_path, monkeypatch, backend_name: str) -> None:
        play_transcript(monkeypatch, stderr="Error: the tool gave up and said nothing about why\n", returncode=1)
        config = config_for(tmp_path, backend_name, FAKE_TRANSCRIPT)

        result = call(config, "probe_target")

        assert result["ok"] is False, result
        assert result["backend_error_type"] == "unknown_debugger_error", result
        assert result["error_type"] == "debugger_error", result

    rows = parameter_rows(BACKENDS)
    check_parameter_rows(tmp_path, rows, check_row)


@pytest.mark.parametrize("backend_name", ["openocd", "pyocd"])
def test_debugger_info_reads_the_version_the_real_tool_prints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend_name: str) -> None:
    """The happy path, pinned to the world rather than to the fake's own idea of it.

    OpenOCD prints its four-line version banner on stderr and nothing on
    stdout; pyOCD prints one line on stdout. Both are in the recording, and the
    version the tool reports has to be the first line of either.
    """
    play_recording(monkeypatch, f"{backend_name}_version")
    config = config_for(tmp_path, backend_name, FAKE_TRANSCRIPT)

    result = call(config, "debugger_info")

    assert result["ok"] is True, result
    assert result["version"] == {"openocd": "Open On-Chip Debugger 0.12.0", "pyocd": "0.46.0"}[backend_name], result
    assert result["summary"] == AVAILABLE_SUMMARY[backend_name]


def test_stlink_debugger_info_reads_cubeprogrammer_223_from_its_real_recording(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    play_cube_recording(monkeypatch, "version")
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)

    result = call(config, "debugger_info")

    assert result["ok"] is True, result
    assert "2.23.0" in result["version"], result
    assert result["summary"] == AVAILABLE_SUMMARY["stlink"]


def test_stlink_probe_listing_accepts_cubeprogrammers_real_empty_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    play_cube_recording(monkeypatch, "list_no_probe")
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)

    result = call(config, "debugger_probes_list")

    assert result["ok"] is True, result
    assert result["probes"] == [], result
    assert result.get("target_contacted") is not True, result
    assert result["side_effect_status"] == "not_started", result
    assert result["retry_safe"] is True, result


def test_stlink_probe_target_classifies_cubes_real_no_probe_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = cube_recording("connect_no_probe")
    play_cube_recording(monkeypatch, "connect_no_probe")
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)

    result = call(config, "probe_target")

    assert result["ok"] is False, result
    assert result["backend_error_type"] == "probe_not_found", result
    assert result["error_type"] == "adapter_not_found", result
    assert result["programmer_output"]["stdout"] == transcript["stdout"], result
    assert_refused_before_contact(result, config)


def test_stlink_probe_listing_accepts_bench_recorded_libusb_no_probe_diagnostic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    play_cube_bench_image_recording(monkeypatch, "list_no_probe")
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)

    result = call(config, "debugger_probes_list")

    assert result["ok"] is True, result
    assert result["probes"] == [], result
    assert result.get("target_contacted") is not True, result
    assert result["side_effect_status"] == "not_started", result
    assert result["retry_safe"] is True, result


def test_stlink_probe_target_classifies_bench_recorded_dev_no_stlink_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transcript = cube_bench_image_recording("connect_no_probe")
    play_cube_bench_image_recording(monkeypatch, "connect_no_probe")
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)

    result = call(config, "probe_target")

    assert result["ok"] is False, result
    assert result["backend_error_type"] == "probe_not_found", result
    assert result["error_type"] == "adapter_not_found", result
    assert result["programmer_output"]["stdout"] == transcript["stdout"], result
    assert result["programmer_output"]["stderr"] == transcript["stderr"], result
    assert_refused_before_contact(result, config)


def test_stlink_probe_target_does_not_generalize_a_neighboring_vendor_error_code(tmp_path: Path) -> None:
    transcript = cube_bench_image_recording("connect_no_probe")
    output = transcript["stdout"].replace("DEV_NO_STLINK", "DEV_NO_STLINK_OTHER") + transcript["stderr"]
    config = load_config(str(write_config(tmp_path, debugger_type="stlink")))
    backend = STLinkBackend(config)

    assert backend._classify_output(output, "probe_target") == "config_file_not_found"


@pytest.mark.parametrize(
    ("tool", "arguments", "name"),
    [
        ("probe_target", {}, "connect_probe_powered_off"),
        ("reset_target", {"mode": "halt"}, "reset_halt_probe_powered_off"),
    ],
    ids=["connect_probe_powered_off", "reset_halt_probe_powered_off"],
)
def test_stlink_reads_cubes_serial_number_not_found_as_an_absent_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict, name: str) -> None:
    """`Error: Serial number not found. Wrong parameter: sn=...` is a probe that is not there, not a missing input file (#737).

    STM32CubeProgrammer 2.23.0 prints it, and exits 1, for a configured `sn=` with
    no ST-Link behind it. Both transcripts were captured through the product with
    the probe's USB port powered off through a switchable hub: `probe_target`, and
    the `reset_target` in halt mode that the cleanup after it ran. The generic
    `not found` rule read both as `config_file_not_found`, which sent the operator
    to a firmware path that was never wrong. The exit-0 probeless case of #516 is a
    different transcript and is not covered here.
    """
    transcript = cube_failure_recording(name)
    play_transcript(monkeypatch, stdout=transcript["stdout"], stderr=transcript["stderr"], returncode=transcript["returncode"])
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)

    result = call(config, tool, arguments)

    # Raised rather than asserted, so the message is exactly this and not
    # pytest's rewrite of the comparison appended to it.
    if result["backend_error_type"] != "probe_not_found":
        raise AssertionError(f"{tool} classified {name} as {result['backend_error_type']}")
    assert result["ok"] is False, result
    assert result["error_type"] == "adapter_not_found", result
    assert result.get("remediation") == remediation_fields("adapter_not_found", "stlink")["remediation"], result.get("remediation")
    assert result["programmer_output"]["stdout"] == transcript["stdout"], result["programmer_output"]
    assert result["programmer_output"]["returncode"] == transcript["returncode"], result["programmer_output"]
    assert_refused_before_contact(result, config)
    assert result.get("target_contacted") is False, result

    classified = call(config, "classify_last_error")

    assert classified["error_type"] == "adapter_not_found", classified
    assert classified["backend_error_type"] == "probe_not_found", classified
    assert classified["source_tool"] == tool, classified


def test_stlink_reads_cubes_recorded_data_mismatch_as_a_failed_verify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """STM32CubeProgrammer 2.23.0's own verify failure is `verify_failed`, public and backend (#738).

    Recorded through the product's `flash_firmware` of four zero bytes linked at
    the read-only CPUID register, so the read-back always differs and nothing in
    flash or the option bytes changes. The CLI prints `Error: Data mismatch found
    at address` with the byte read and the byte expected, then `Error: Download
    verification failed`, on the legacy verify path it announces for files under
    32KB. This replaces the rows that played a verify line the CLI never prints:
    the classifier's bucket, the tool result, the incident it opens and the
    scoped steps it hands over are all asserted here, on the recording.
    """
    recording = cube_verify_failure_recording()
    assert recording["recorded_on"] == "2026-10-23", recording["recorded_on"]
    assert recording["tool_versions"] == {"stm32cubeprogrammer": "2.23.0", "stm32cubeclt": "1.22.0", "agentic_hil": "0.24.1.dev0"}, recording["tool_versions"]
    for word in ("NUCLEO-H533RE", "STLINK-V3", "V3J13M4", "Linux"):
        assert word in recording["bench"], (word, recording["bench"])
    for word in ("flash_firmware", "1395351c"):
        assert word in recording["how"], (word, recording["how"])
    assert recording["argv"] == CUBE_VERIFY_FAILURE_ARGV, recording["argv"]
    assert recording["stderr"] == "", recording["stderr"]
    assert recording.get("timed_out", False) is False, recording
    stdout = recording["stdout"]
    assert "\nST-LINK SN  : [redacted]\n" in stdout, stdout
    # The CLI's own spacing: two spaces after `address`, blank lines around each line.
    assert "\n\nError: Data mismatch found at address  0xE000ED00 (byte = 0x14 instead of 0x00)\n\n\n" in stdout, stdout
    assert stdout.endswith("\n\nError: Download verification failed\n\n\n"), stdout
    image = recording["image"]
    assert image["asm"] == "    .syntax unified\n    .section .text, \"ax\"\n    .global _start\n_start:\n    .word 0x00000000\n", image["asm"]
    assert image["build"] == "arm-none-eabi-as -mcpu=cortex-m33 -mthumb ro.s -o ro.o && arm-none-eabi-ld -N -Ttext=0xE000ED00 -e _start ro.o -o cpuid-ro.elf", image["build"]
    assert image["sha256"] == "db23c9e91ff58d4281d1e5df9cbb449a34c74d35e522f4c29f24b3b8145128d6", image["sha256"]
    for word in ("PT_LOAD", "4-byte", "0xe000ed00"):
        assert word in image["load"], (word, image["load"])
    for word in ("-N", "0xE000E000", "NVIC", "CPUID", "read-only", "option bytes", "32KB"):
        assert word in image["why"], (word, image["why"])

    play_transcript(monkeypatch, stdout=recording["stdout"], stderr=recording["stderr"], returncode=recording["returncode"])
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)
    assert STLinkBackend(config)._classify_output(recording["stdout"] + recording["stderr"], "flash_firmware") == "verify_failed"

    result = call(config, "flash_firmware", {"image_path": "build/firmware.elf"})

    # Raised rather than asserted, so the message is exactly this and not
    # pytest's rewrite of the comparison appended to it.
    if result["backend_error_type"] != "verify_failed":
        raise AssertionError(f"flash_firmware classified the recorded verify failure as {result['backend_error_type']}")
    assert result["ok"] is False, result
    assert result["error_type"] == "verify_failed", result
    assert result.get("remediation") == remediation_fields("verify_failed", "stlink")["remediation"], result.get("remediation")
    assert any("STM32CubeProgrammer" in step for step in result["remediation"]), result["remediation"]
    # The scoped entry is what arrives: there is no unscoped one to fall back to.
    assert remediation_fields("verify_failed") == {}
    assert result["programmer_output"]["stdout"] == recording["stdout"], result["programmer_output"]
    assert result["programmer_output"]["returncode"] == 1, result["programmer_output"]
    # The write ran before the verify refused it, so the effect is unconfirmed.
    # The fake answers the cleanup's reset_target with the same transcript, so the
    # last-error classification is not this recording's.
    assert_effect_unconfirmed(result)


# A flash that lost its probe part-way through the download. Assembled, not
# recorded: the download-phase lines are STM32CubeProgrammer 2.23.0's own, in the
# order the bench flash recording prints them
# (fixtures/stm32cubeprogrammer_2_23_0_nucleo_f446re_flash_recordings.json), and
# `ST-LINK error (DEV_NO_STLINK)` is the line the USB-free bench image recorded
# for a handle with no device behind it. No checked-in transcript carries the two
# together, which is the whole point: what the backend may not do is treat a
# transcript that places a write phase as proof the probe was never there.
STLINK_DEV_NO_STLINK_MID_DOWNLOAD = (
    "Memory Programming ...\n"
    "  File          : firmware.elf\n"
    "  Size          : 9.99 KB \n"
    "  Address       : 0x08000000\n"
    "\n"
    "Erasing memory corresponding to segment 0:\n"
    "Erasing internal memory sector 0\n"
    "Download in Progress:\n"
    "ST-LINK error (DEV_NO_STLINK)\n"
)


def test_a_dev_no_stlink_after_the_download_started_leaves_the_flash_unconfirmed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`DEV_NO_STLINK` is a driver error code, not a phase, so a flash that printed it must not claim no contact.

    `probe_not_found` carries the CLI's discovery prose ("No ST-Link detected!"),
    which is measured with nothing on USB, and the driver library's
    `DEV_NO_STLINK`, which is measured in that same probe-free run and means no
    device behind this handle. A probe that drops off USB mid-download can print
    the second one with the write phase already started, and `Download in
    Progress:` is the repo's own evidence that it was. Reading that transcript as
    a pre-contact refusal publishes `hardware_state: unchanged`, `retry_safe:
    true` and no incident for a board whose flash is half written.
    """
    play_transcript(monkeypatch, stdout=STLINK_DEV_NO_STLINK_MID_DOWNLOAD, returncode=1)
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)

    result = call(config, "flash_firmware", {"image_path": "build/firmware.elf"})

    assert result["ok"] is False, result
    assert result["backend_error_type"] == "probe_not_found", result
    # The decisive line is still on the result, whichever way it is read.
    assert "ST-LINK error (DEV_NO_STLINK)" in result["programmer_output"]["stdout"], result["programmer_output"]
    assert_effect_unconfirmed(result)
    # An incident was opened for the half-written flash. A bare `flash_firmware`
    # call stands its own incident down when it ends, so what proves the incident
    # existed is this field, not a record left behind.
    assert result["incident_stood_down"]["reasons"] == ["debugger_result_unconfirmed"], result


def test_a_dev_no_stlink_with_no_flash_phase_behind_it_still_refuses_before_contact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The other direction, on the real recording: a flash that never reached the board keeps its clean refusal.

    The recorded transcript is the whole of what the CLI printed when there was
    no probe to open, and it places no phase of any kind. Quarantining that would
    send an operator to inspect a board the run never touched, and would deny the
    retry the missing probe is the only fix for.
    """
    play_cube_bench_image_recording(monkeypatch, "connect_no_probe")
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)

    result = call(config, "flash_firmware", {"image_path": "build/firmware.elf"})

    assert result["ok"] is False, result
    assert result["backend_error_type"] == "probe_not_found", result
    assert result["error_type"] == "adapter_not_found", result
    assert "ST-LINK error (DEV_NO_STLINK)" in result["programmer_output"]["stdout"], result["programmer_output"]
    assert "incident_stood_down" not in result, result
    assert_refused_before_contact(result, config)


def test_the_no_contact_claim_is_declined_only_for_the_tools_whose_command_drives_the_target(tmp_path: Path) -> None:
    """Which tool asked decides, because only a writing command can leave flash half changed.

    A `-r` read and a probe listing cannot, so they keep the unconditional claim:
    an upload progress bar in a read's own transcript must never be read as a
    flash change and quarantine a call that provably altered nothing. The
    discovery prose is unaffected in both directions, and a transcript with no
    phase in it still proves no contact for every tool.
    """
    config = load_config(str(write_config(tmp_path, debugger_type="stlink")))
    backend = STLinkBackend(config)
    discovery = cube_bench_image_recording("connect_no_probe")["stdout"]

    assert backend._proves_no_contact("flash_firmware", "probe_not_found", STLINK_DEV_NO_STLINK_MID_DOWNLOAD) is False
    assert backend._proves_no_contact("flash_firmware", "probe_not_found", discovery) is True
    assert backend._proves_no_contact("reset_target", "probe_not_found", discovery) is True
    # The pre-existing discovery prose, in both directions: on its own it proves
    # no contact, and behind a download line it no longer does either, because a
    # probe that carried a write phase was there whatever the CLI says next.
    assert backend._proves_no_contact("flash_firmware", "probe_not_found", "Error: No ST-LINK detected!\n") is True
    assert backend._proves_no_contact("flash_firmware", "probe_not_found", "Download in Progress:\nError: No ST-LINK detected!\n") is False
    for read_only in ["probe_target", "debugger_probes_list", "debug_symbol_value", "debug_dump_symbol_ihex"]:
        assert backend._proves_no_contact(read_only, "probe_not_found", STLINK_DEV_NO_STLINK_MID_DOWNLOAD) is True, read_only
        assert backend._proves_no_contact(read_only, "probe_not_found", "[=========                     ] 18%\nST-LINK error (DEV_NO_STLINK)\n") is True, read_only


def test_doctor_reports_the_classified_version_failure_and_exits_one(tmp_path: Path) -> None:
    """The operator's view of the same check: a document that carries the classification, and exit 1.

    `doctor` runs the configured debugger's version check first, so a tool that
    answers `--version` with a refusal is met on the first command a new bench
    runs, and what the operator reads must say the check failed and how, not
    that OpenOCD is available with an empty version.
    """
    name = "openocd_unknown_option"
    capture = tmp_path / "version-transcript.json"
    wrapper = tmp_path / "recorded_openocd.py"
    toolchain = child_environment(TOOLCHAIN_ENV)
    fake_environment = toolchain | {"AGENTIC_HIL_FAKE_TRANSCRIPT_RECORDING": name}
    wrapper.write_text(
        f"""import json
import subprocess
import sys
from pathlib import Path

arguments = sys.argv[1:]
replayed = subprocess.run(
    [sys.executable, {str(FAKE_TRANSCRIPT)!r}, *arguments],
    env={fake_environment!r},
    capture_output=True,
    check=False,
)
if arguments == ["--version"]:
    Path({str(capture)!r}).write_text(json.dumps({{
        "stdout": replayed.stdout.decode("utf-8"),
        "stderr": replayed.stderr.decode("utf-8"),
        "returncode": replayed.returncode,
    }}), encoding="utf-8")
sys.stdout.buffer.write(replayed.stdout)
sys.stderr.buffer.write(replayed.stderr)
raise SystemExit(replayed.returncode)
""",
        encoding="utf-8",
    )
    # The file lives outside the workspace, as the authoritative configuration
    # must; the service tests above load it in-process and never check that.
    workspace = tmp_path / "workspace"
    config = config_for(workspace, "openocd", wrapper, config_path=tmp_path / "config" / "config.yaml")
    environment = toolchain | {
        "AGENTIC_HIL_CONFIG": str(config.config_path),
        "PYTHONPATH": os.environ["PYTHONPATH"],
        MACHINE_DEVICE_LOCK_ROOT_VARIABLE: os.environ[MACHINE_DEVICE_LOCK_ROOT_VARIABLE],
    }

    answered = subprocess.run([sys.executable, "-m", "agentic_hil", "doctor", "--json"], capture_output=True, text=True, cwd=str(workspace), env=environment, timeout=scaled_time_bound(120), check=False)

    assert answered.returncode == 1, answered.stdout + answered.stderr
    assert answered.stdout.strip(), f"doctor --json wrote no document on stdout; stderr was:\n{answered.stderr}"
    document = json.loads(answered.stdout)
    check = document["debuggers"]["dut"]["check"]
    assert check["ok"] is False, check
    assert check["error_type"] == "debugger_error", check
    assert check["backend_error_type"] == "unknown_debugger_error", check
    assert "version" not in check, check
    assert capture.is_file(), "doctor did not run the configured fake with --version"
    expected = recording(name)
    assert json.loads(capture.read_text(encoding="utf-8")) == {
        field: expected[field] for field in ("stdout", "stderr", "returncode")
    }


# ---------------------------------------------------------------------------
# OpenOCD's scripts: which one is missing, and a flash that stopped with no marker.


def test_a_missing_target_cfg_is_target_config_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`Can't find target/xyz.cfg` is `target_config_not_found`, and the summary says `target_cfg`.

    The interface case was the only one ever faked, because the fake reported
    the first `-f` it could not find and OpenOCD's own search names are never
    files on the host; with the fake resolving the search names the real
    OpenOCD's package installs, the target script is the one that fails, in
    the recorded wording. An operator sent to check `interface_cfg` for a
    target script that is not there checks the wrong key, so the summary has
    to name the field.
    """
    set_fake_child_controls(monkeypatch, FAKE_OPENOCD_MISSING_CFG, {"AGENTIC_HIL_FAKE_OPENOCD_SCRIPTS": "interface/stlink.cfg"})
    config = config_for(tmp_path, "openocd", FAKE_OPENOCD_MISSING_CFG, target_cfg="target/does-not-exist.cfg")

    result = call(config, "probe_target")

    assert result["backend_error_type"] == "target_config_not_found", result
    assert result["error_type"] == "debugger_config_not_found", result
    assert "Can't find target/does-not-exist.cfg" in result["programmer_output"]["stderr"], result["programmer_output"]
    assert_refused_before_contact(result, config)
    assert result["remediation"] == remediation_fields("debugger_config_not_found", "openocd")["remediation"]
    assert "target_cfg" in result["summary"], result["summary"]


def test_a_missing_interface_cfg_is_still_interface_config_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The neighbour: the one case the fake always produced keeps its bucket, and is never blamed on `target_cfg`."""
    set_fake_child_controls(monkeypatch, FAKE_OPENOCD_MISSING_CFG, {"AGENTIC_HIL_FAKE_OPENOCD_SCRIPTS": "target/stm32f4x.cfg"})
    config = config_for(tmp_path, "openocd", FAKE_OPENOCD_MISSING_CFG, interface_cfg="interface/does-not-exist.cfg")

    result = call(config, "probe_target")

    assert result["backend_error_type"] == "interface_config_not_found", result
    assert result["error_type"] == "debugger_config_not_found", result
    assert "Can't find interface/does-not-exist.cfg" in result["programmer_output"]["stderr"], result["programmer_output"]
    assert_refused_before_contact(result, config)
    assert "target_cfg" not in result["summary"], result["summary"]


def test_a_script_that_is_neither_configured_field_is_config_file_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file a configured script sources and OpenOCD cannot find, in OpenOCD's recorded words.

    Neither configured name is in the transcript, so neither field is blamed:
    the generic bucket answers, still as a configuration refusal, still before
    the adapter was opened.
    """
    play_recording(monkeypatch, "openocd_missing_include")
    config = config_for(tmp_path, "openocd", FAKE_TRANSCRIPT)

    result = call(config, "probe_target")

    assert result["backend_error_type"] == "config_file_not_found", result
    assert result["error_type"] == "debugger_config_not_found", result
    assert "Can't find nothing-here.tcl" in result["programmer_output"]["stderr"], result["programmer_output"]
    assert_refused_before_contact(result, config)


def test_a_debug_start_names_a_missing_script_as_probe_target_does(tmp_path: Path) -> None:
    """#654: one missing script, one public word, whichever call met it.

    The session start published the classifier's own name as `error_type`
    while probe_target maps it through the backend's public names. Both now
    answer `debugger_config_not_found` with the classifier's name in
    `backend_error_type`, and the start's summary names the field as the probe's
    does."""

    def check_row(tmp_path, monkeypatch, stderr: str, backend_error_type: str, field: str | None) -> None:
        play_transcript(monkeypatch, stderr=stderr, returncode=1)
        probed = call(config_for(tmp_path / "probe", "openocd", FAKE_TRANSCRIPT), "probe_target")
        service = debug_service(tmp_path / "start", server=FAKE_TRANSCRIPT)
        try:
            started = service.call("debug_start_session", {"image_path": "build/app.elf", "mode": "attach", "timeout_s": START_TIMEOUT_S})
        finally:
            service.close()

        assert probed["error_type"] == "debugger_config_not_found", probed
        assert started["error_type"] == probed["error_type"], started
        assert started["backend_error_type"] == backend_error_type == probed["backend_error_type"], started
        assert started["summary"].startswith("Debug server exited before the GDB port became ready"), started["summary"]
        if field is not None:
            assert field in started["summary"], started["summary"]
        assert started["remediation"] == remediation_fields("debugger_config_not_found", "openocd")["remediation"], started
        assert started["side_effect_status"] == "not_started", started

    rows = parameter_rows([
        ("Error: Can't find target/stm32f4x.cfg\n", "target_config_not_found", "target_cfg"),
        ("Error: Can't find interface/stlink.cfg\n", "interface_config_not_found", "interface_cfg"),
        ("Error: Can't find board/other.cfg\n", "config_file_not_found", None),
    ], multiple=True, ids=["Error: Can't find target/stm32f4x.cfg\\n-target_config_not_found-target_cfg", "Error: Can't find interface/stlink.cfg\\n-interface_config_not_found-interface_cfg", "Error: Can't find board/other.cfg\\n-config_file_not_found-None"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_flash_that_failed_without_reaching_its_marker_is_flash_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """OpenOCD's own `** Programming Failed **`, with no erase, verify or reset word beside it.

    The `program` proc echoes it after `flash write_image` returned an error
    and before `shutdown error`, so the transcript carries a failure word and
    no marker. That is the operation-anchored bucket at the bottom of the
    classifier, and it was never driven: every failing flash fixture printed a
    more specific phrase. A flash that reached the board and stopped there is
    an unconfirmed effect, so the result quarantines rather than refuses.
    """
    play_transcript(monkeypatch, stdout=f"{PROGRAMMING_FAILED}\n", stderr="Error: failed to write memory at 0x08000000\n", returncode=1)
    config = config_for(tmp_path, "openocd", FAKE_TRANSCRIPT)

    result = call(config, "flash_firmware", {"image_path": "build/firmware.elf"})

    assert result["backend_error_type"] == "flash_failed", result
    assert result["error_type"] == "flash_failed", result
    assert "success_confirmed" not in result, result
    assert PROGRAMMING_FAILED in result["programmer_output"]["stdout"], result["programmer_output"]
    assert_effect_unconfirmed(result)
    assert result.get("remediation") == remediation_fields("flash_failed", "openocd").get("remediation"), result.get("remediation")


# ---------------------------------------------------------------------------
# An answering probe with a silent target: four recorded exit-1 refusals (#739).


def test_stlink_silent_target_recording_fidelity(tmp_path: Path) -> None:
    """Keep the captured commands, streams, status and provenance independent of the replay fake."""

    def check_row(_workspace, _patch, name: str) -> None:
        path = FIXTURES / "stm32cubeprogrammer_2_23_0_failure_recordings.json"
        recordings = json.loads(path.read_text(encoding="utf-8"))["recordings"]
        recorded = recordings.get(name)
        if recorded is None:
            raise AssertionError(f"CubeProgrammer silent-target recording is missing: {name}")
        tool, arguments, argv = CUBE_SILENT_TARGET_CASES[name]

        assert recorded["argv"] == argv
        assert type(recorded["returncode"]) is int
        assert recorded["returncode"] == 1
        assert recorded["timed_out"] is False
        assert recorded["stdout"] == CUBE_SILENT_TARGET_STDOUT
        assert recorded["stderr"] == ""
        assert recorded["recorded_on"] == "2026-10-23"
        assert recorded["source_url"] == CUBE_SILENT_TARGET_SOURCE
        assert recorded["tool_versions"] == CUBE_SILENT_TARGET_TOOL_VERSIONS
        provenance = recorded["bench"] + " " + recorded["how"]
        for token in ("Linux", "STLINK-V3", "V3J13M4", "NUCLEO-H533RE", "STM32CubeCLT 1.22.0", "1395351c"):
            assert token in provenance, (name, token, provenance)
        how = recorded["how"]
        assert tool in how
        if "mode" in arguments:
            assert f"mode {arguments['mode']}" in how
        for token in ("about a minute after reset", "PA13/PA14", "GPIO outputs", "answering probe", "silent target"):
            assert token in how, (name, token, how)

    rows = parameter_rows(list(CUBE_SILENT_TARGET_CASES))
    check_parameter_rows(tmp_path, rows, check_row)


def test_stlink_silent_target_recorded_refusal(tmp_path: Path) -> None:
    """Replay both recorded connection attempts, without inferring contact or recovery policy."""

    def check_row(tmp_path, monkeypatch, name: str) -> None:
        recorded = cube_failure_recording(name)
        tool, arguments, _ = CUBE_SILENT_TARGET_CASES[name]
        play_transcript(monkeypatch, stdout=recorded["stdout"], stderr=recorded["stderr"], returncode=recorded["returncode"])
        config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)

        result = call(config, tool, arguments)

        assert result["ok"] is False, result
        assert result["backend_error_type"] == "target_not_detected", result
        assert result["error_type"] == "target_not_detected", result
        for key in ("stdout", "stderr", "returncode"):
            assert result["programmer_output"][key] == recorded[key], result["programmer_output"]
        log = log_of(config, result)
        for key in ("stdout", "stderr", "returncode", "timed_out"):
            assert log[key] == recorded[key], log
        assert log["timed_out"] is False

    rows = parameter_rows(list(CUBE_SILENT_TARGET_CASES))
    check_parameter_rows(tmp_path, rows, check_row)


# ---------------------------------------------------------------------------
# Recorded pyOCD ST-Link IDCODE failure and its source-derived status boundary (#741).


def test_pyocd_stlink_idcode_recorded_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorded exit-zero connect failure refuses without leaving cleanup work."""
    recorded = json.loads((FIXTURES / "pyocd_failure_recordings.json").read_text(encoding="utf-8"))["recordings"]["pyocd_probe_stlink_idcode_error"]
    play_transcript(monkeypatch, stdout=recorded["stdout"], stderr=recorded["stderr"], returncode=recorded["returncode"])
    config = load_config(str(write_config(
        tmp_path, debugger_type="pyocd", debugger_executable=FAKE_TRANSCRIPT,
        target_type=None, probe_id=None, auto_probe_ids=False,
    )))

    result = call(config, "probe_target")

    if result.get("error_type") != "target_not_detected" or result.get("backend_error_type") != "target_not_detected":
        raise AssertionError("recorded pyOCD ST-Link IDCODE failure is not target_not_detected")
    assert result["ok"] is False, result
    assert result.get("remediation") == remediation_fields("target_not_detected", "pyocd").get("remediation"), result
    assert result["programmer_output"] == {key: recorded[key] for key in ("stdout", "stderr", "returncode")}
    log = log_of(config, result)
    assert {key: log[key] for key in ("stdout", "stderr", "returncode", "timed_out")} == {
        key: recorded[key] for key in ("stdout", "stderr", "returncode", "timed_out")
    }
    assert_refused_before_contact(result, config)


def test_pyocd_other_stlink_status_does_not_prove_no_contact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Code 18 is source-derived; this synthetic exit status is not a bench recording."""
    transcript = pyocd_source_line("stlink_status")
    play_transcript(monkeypatch, stderr=transcript, returncode=1)
    config = load_config(str(write_config(
        tmp_path, debugger_type="pyocd", debugger_executable=FAKE_TRANSCRIPT,
        target_type=None, probe_id=None, auto_probe_ids=False,
    )))

    result = PyOCDBackend(config)._run_pyocd("probe_target", ["commander", "--command", "status"])

    assert result["ok"] is False, result
    assert result["backend_error_type"] == "unknown_debugger_error", result
    assert result["error_type"] == "debugger_error", result
    assert result.get("target_contacted") is not False, result
    assert result.get("retry_safe") is not True, result


# ---------------------------------------------------------------------------
# Recorded diagnostic lines and existing classifier buckets.

# (backend, tool, transcript, expected bucket, where the words come from).
# `recorded`: a real tool recording. `recorded silent target`: a complete line
# selected at test-call time from #739's capture, with both occurrences checked.
# `in tree`: a phrase an existing fixture already prints, typed from the tool
# by whoever wrote it. No row plays the classifier's own table words with no recording
# behind them: the one that did, a STM32CubeProgrammer verify line the CLI never
# prints, gave way to the recorded verify failure, which
# test_stlink_reads_cubes_recorded_data_mismatch_as_a_failed_verify replays
# (#738). `pyocd source`: the line
# the pyOCD 0.45.1 package prints, with the file and line that print it in
# tests/fixtures/pyocd_failure_recordings.json, for a failure no bench provokes
# without unplugging the probe or protecting the flash.
CLASSIFIER_ROWS = [
    ("stlink", "flash_firmware", cube_failure_recording("flash_input_file_missing")["stdout"], "config_file_not_found", "recorded"),
    ("stlink", "flash_firmware", cube_failure_recording("flash_bin_outside_flash")["stdout"], "flash_failed", "recorded"),
    ("pyocd", "probe_target", recording("pyocd_commander_status_no_probe")["stdout"], "probe_not_found", "recorded"),
    ("pyocd", "probe_target", "0000000:ERROR:Error attempting to connect to target\nError: unable to connect to the target\n", "target_not_detected", "in tree"),
    ("pyocd", "probe_target", pyocd_source_line("swd_no_ack"), "target_not_detected", "pyocd source"),
    ("pyocd", "flash_firmware", "0001042 C Target type stm32f446re not recognized. Use 'pyocd list --targets' to see currently available target types. See <https://pyocd.io/docs/target_support.html> for how to install additional target support. [__main__]\n", "target_type_invalid", "in tree"),
    ("pyocd", "flash_firmware", pyocd_recording("pyocd_flash_bin_outside_flash")["stderr"], "flash_failed", "recorded"),
    ("pyocd", "flash_firmware", pyocd_source_line("flash_program_page_failure"), "flash_failed", "pyocd source"),
    ("pyocd", "flash_firmware", pyocd_source_line("flash_program_page_timeout"), "flash_failed", "pyocd source"),
    ("pyocd", "flash_firmware", pyocd_source_line("flash_init_failure"), "flash_failed", "pyocd source"),
    ("pyocd", "flash_firmware", pyocd_source_line("flash_erase_sector_failure"), "flash_erase_failed", "pyocd source"),
    ("pyocd", "flash_firmware", pyocd_source_line("flash_erase_sector_timed_out"), "flash_erase_failed", "pyocd source"),
    ("pyocd", "flash_firmware", pyocd_source_line("flash_erase_not_within_a_sector"), "flash_erase_failed", "pyocd source"),
    ("pyocd", "debug_symbol_value", pyocd_recording("pyocd_read_unmapped_address")["stdout"], "memory_read_failed", "recorded"),
    ("stlink", "probe_target", ("connect_silent_target", "core_id"), "target_not_detected", "recorded silent target"),
    ("stlink", "probe_target", ("connect_silent_target", "target_not_found"), "target_not_detected", "recorded silent target"),
    ("stlink", "reset_target", ("reset_run_silent_target", "core_id"), "target_not_detected", "recorded silent target"),
    ("stlink", "reset_target", ("reset_run_silent_target", "target_not_found"), "target_not_detected", "recorded silent target"),
    ("stlink", "flash_firmware", ("flash_elf_silent_target", "core_id"), "target_not_detected", "recorded silent target"),
    ("stlink", "flash_firmware", ("flash_elf_silent_target", "target_not_found"), "target_not_detected", "recorded silent target"),
]


def test_classifier_buckets_from_recorded_tool_output(tmp_path: Path) -> None:
    """Each phrase lands in its own bucket, and in no other."""

    def check_row(tmp_path, _patch, backend_name: str, tool: str, transcript: str | tuple[str, str], expected: str, source: str) -> None:
        config = load_config(str(write_config(tmp_path, debugger_type=backend_name, target_type=TARGET_TYPE[backend_name])))
        backend = BACKEND_CLASS[backend_name](config)

        if isinstance(transcript, tuple):
            recording_name, diagnostic_id = transcript
            recorded = cube_failure_recording(recording_name)
            diagnostic = CUBE_SILENT_TARGET_DIAGNOSTICS[diagnostic_id]
            lines = [line for line in recorded["stdout"].splitlines(keepends=True) if line == diagnostic]
            assert lines == [diagnostic, diagnostic], (source, recorded["stdout"])
            bucket = backend._classify_output(lines[0], tool)
            if bucket != "target_not_detected":
                raise AssertionError(f"{tool} did not classify the recorded {diagnostic_id} diagnostic as target_not_detected")
            return

        assert backend._classify_output(transcript, tool) == expected, (source, transcript)

    rows = parameter_rows(CLASSIFIER_ROWS, multiple=True, ids=[f"{row[0]}-{row[1]}-{row[2][1]}" if isinstance(row[2], tuple) else f"{row[0]}-{row[3]}-{index}" for index, row in enumerate(CLASSIFIER_ROWS)])
    check_parameter_rows(tmp_path, rows, check_row)


# The same rows through the service: the public error_type each bucket
# publishes, the remediation it selects out of the catalogue, and whether the
# failure refuses (the tool's own words say the board was never reached) or
# quarantines (the tool reached it and the effect is unconfirmed). The pyOCD
# memory read is driven below on its own, because a read needs a flashed ELF
# to resolve its symbol against, which no single transcript can provide.
#
# The remediation is compared against `remediation_fields` rather than spelled
# out, so a row follows its bucket's entry wherever the catalogue puts it. The
# five entries these rows once pinned as absent are written at the bottom of
# this file (#516).
TOOL_RESULT_ROWS = [
    ("stlink", "flash_firmware", {"image_path": "build/firmware.elf"}, cube_failure_recording("flash_bin_outside_flash")["stdout"], "flash_failed", "flash_failed", "quarantined"),
    ("pyocd", "probe_target", {}, "0000000:ERROR:Error attempting to connect to target\nError: unable to connect to the target\n", "target_not_detected", "target_not_detected", "refused"),
    ("pyocd", "flash_firmware", {"image_path": "build/firmware.elf"}, "0001042 C Target type stm32f446re not recognized. Use 'pyocd list --targets' to see currently available target types. See <https://pyocd.io/docs/target_support.html> for how to install additional target support. [__main__]\n", "target_type_invalid", "target_type_invalid", "refused"),
    ("pyocd", "flash_firmware", {"image_path": "build/firmware.elf"}, pyocd_recording("pyocd_flash_bin_outside_flash")["stderr"], "flash_failed", "flash_failed", "quarantined"),
    ("pyocd", "flash_firmware", {"image_path": "build/firmware.elf"}, pyocd_source_line("flash_program_page_failure"), "flash_failed", "flash_failed", "quarantined"),
]


@pytest.mark.parametrize(
    ("backend_name", "tool", "arguments", "transcript", "backend_error_type", "error_type", "contact"),
    TOOL_RESULT_ROWS,
    ids=[f"{row[0]}-{row[1]}-{row[4]}" for row in TOOL_RESULT_ROWS],
)
def test_each_bucket_drives_the_tool_result_its_quarantine_and_its_remediation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend_name: str, tool: str, arguments: dict, transcript: str, backend_error_type: str, error_type: str, contact: str) -> None:
    """A wrong bucket sends the operator the wrong next step; this is each bucket's right one."""
    play_transcript(monkeypatch, stderr=transcript, returncode=1)
    config = config_for(tmp_path, backend_name, FAKE_TRANSCRIPT)

    result = call(config, tool, arguments)

    assert result["ok"] is False, result
    assert result["backend_error_type"] == backend_error_type, result
    assert result["error_type"] == error_type, result
    # Whatever the catalogue holds for this error, and nothing else: a wrong
    # bucket would carry another entry's steps. Where the catalogue is silent
    # both sides are absent, and the bucket above is what the row pins.
    assert result.get("remediation") == remediation_fields(error_type, backend_name).get("remediation"), result.get("remediation")
    assert transcript.strip().splitlines()[-1] in result["programmer_output"]["stderr"], result["programmer_output"]
    if contact == "refused":
        assert_refused_before_contact(result, config)
    else:
        assert_effect_unconfirmed(result)


def recorded_usb_comm_refusal() -> dict:
    """STM32_Programmer_CLI's log of the first `probe_target` the direct stop round had refused.

    Recorded on the reference board after a killed ST-LINK_gdbserver had held
    the probe's USB itself, before anything gave the probe back
    (st_link_gdbserver_7_14_0_linux_session_stops_recordings.json)."""
    stops = json.loads((FIXTURES / "st_link_gdbserver_7_14_0_linux_session_stops_recordings.json").read_text(encoding="utf-8"))
    for cycle in stops["rounds"]["direct"]["scenarios"]["session_stops"]:
        refused = (cycle.get("given_back") or {}).get("cli")
        if refused:
            return json.loads("\n".join(refused["log"]))
    raise AssertionError("the direct stop round holds no refused CLI call")


def test_stlink_usb_comm_error_is_its_own_bucket_with_the_measured_way_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`ST-LINK error (DEV_USB_COMM_ERR)`: a probe that enumerates and refuses its opener, not an unknown error.

    The catalogue entry names what gave the probe back in the recorded cycles,
    an OpenOCD `reset_target` through the same probe, and the call keeps the
    contact it had as an unknown error, the same output with another code: a
    probe whose USB link failed mid-way is not proof that nothing was carried."""
    log = recorded_usb_comm_refusal()
    assert log["stdout"].rstrip().endswith("ST-LINK error (DEV_USB_COMM_ERR)"), log
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)
    assert STLinkBackend(config)._classify_output(f"{log['stdout']}{log['stderr']}", "probe_target") == "adapter_usb_error"
    with monkeypatch.context() as replay:
        play_transcript(replay, stdout=log["stdout"], stderr=log["stderr"], returncode=log["returncode"])
        result = call(config, "probe_target")

    play_transcript(monkeypatch, stdout=log["stdout"].replace("DEV_USB_COMM_ERR", "DEV_NO_SUCH_CODE"), stderr=log["stderr"], returncode=log["returncode"])
    unknown = call(config_for(tmp_path / "unknown", "stlink", FAKE_TRANSCRIPT), "probe_target")
    assert unknown["error_type"] == "debugger_error", unknown
    assert result["ok"] is False, result
    assert result["backend_error_type"] == "adapter_usb_error", result
    assert result["error_type"] == "adapter_usb_error", result
    assert result["remediation"], result
    assert result["remediation"] == remediation_fields("adapter_usb_error", "stlink")["remediation"], result
    assert "reset_target" in json.dumps(result["remediation"]), result["remediation"]
    contact = ("safe_state_confirmed", "side_effect_status", "side_effect_committed", "retry_safe", "target_contacted", "hardware_state", "cleanup_required", "cleanup_reasons", "quarantined")
    assert {key: result.get(key) for key in contact} == {key: unknown.get(key) for key in contact}, result
    assert result["safe_state_confirmed"] is False, result
    assert result["cleanup_required"] is True, result


def test_a_missing_input_file_on_stlink_is_not_answered_with_the_missing_configuration_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The one bucket whose public name collides with a catalogue entry about something else.

    `config_file_not_found` in the catalogue means this workspace has no
    authoritative configuration, and its steps say to write one. The ST-Link
    classifier uses the same name for a file STM32CubeProgrammer could not open,
    and its own summary says so (`Debugger input file could not be found.`), so
    the result must not carry the steps of the other refusal: an operator whose
    firmware path was wrong must not be sent to `agentic-hil init`.

    #506 lists `config_file_not_found` among the public error_types these
    phrases map to, so the name stays and the catalogue is what has to tell the
    two apart: the backend-scoped entry, the same mechanism the running-server
    variant of this error_type already uses. What the operator gets instead is
    asserted here rather than only what they must not get, so no fix can be had
    by publishing an undocumented error_type or by leaving the result silent.

    The refusal is the one STM32CubeProgrammer 2.23.0 printed on the bench for
    the flash argv this backend builds, handed an input that does not exist
    (`Error: File does not exist: firmware.elf`, exit 1). It was run by hand,
    because the product refuses a missing image before it starts the CLI.
    """
    missing = cube_failure_recording("flash_input_file_missing")
    play_transcript(monkeypatch, stdout=missing["stdout"], stderr=missing["stderr"], returncode=missing["returncode"])
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)

    result = call(config, "flash_firmware", {"image_path": "build/firmware.elf"})

    assert result["ok"] is False, result
    assert result["backend_error_type"] == "config_file_not_found", result
    assert result["error_type"] == "config_file_not_found", result
    assert result["summary"] == "Debugger input file could not be found.", result
    scoped = remediation_fields("config_file_not_found", "stlink")
    assert result.get("remediation") == scoped["remediation"], result.get("remediation")
    assert scoped["remediation"] != remediation_fields("config_file_not_found")["remediation"], scoped
    steps = json.dumps(scoped["remediation"])
    assert "agentic-hil init" not in steps, steps
    # The argument that was wrong, named, so the steps are about this refusal
    # and not a second copy of the configuration route under another name.
    assert "image_path" in steps, steps


def read_service(tmp_path: Path, executable: Path) -> AgenticHILToolService:
    """A pyOCD bench whose reads resolve their symbol against the ELF a flash put on the board."""
    config_path = write_config(tmp_path, debugger_type="pyocd", debugger_executable=executable, target_type="stm32f446re", gdb_executable=FAKE_GDB)
    elf_path = tmp_path / "build" / "app.elf"
    elf_path.parent.mkdir(parents=True, exist_ok=True)
    elf_path.write_bytes(elf_with_symbols([("boot_counter", 0x20000080, 4)]))
    return AgenticHILToolService(load_config(str(config_path)))


def test_a_pyocd_read_the_commander_reported_failed_is_memory_read_failed(tmp_path: Path) -> None:
    """The read bucket through the tool: the probe opened, the core answered, `savemem` failed.

    Not a refusal: the connect reached the target, so the words say nothing
    about the board being untouched, and the read reports contact. What it
    must not do is fall into the unknown bucket and tell the caller nothing
    about what was being attempted.
    """
    service = read_service(tmp_path, FAKE_PYOCD_READ_FAILED)
    try:
        assert service.call("flash_firmware", {"image_path": "build/app.elf"})["ok"] is True
        value = service.call("debug_symbol_value", {"symbol": "boot_counter"})
    finally:
        service.close()

    assert value["ok"] is False, value
    assert value["backend_error_type"] == "memory_read_failed", value
    assert value["error_type"] == "memory_read_failed", value
    assert "Error: memory transfer failed" in value["programmer_output"]["stdout"], value["programmer_output"]
    assert "hex" not in value, value
    assert value.get("remediation") == remediation_fields("memory_read_failed", "pyocd").get("remediation"), value.get("remediation")


# ---------------------------------------------------------------------------
# pyOCD: the firmware is on the board and the target would not reset.


def test_pyocd_flash_then_failed_reset_is_partial(tmp_path: Path) -> None:
    """Flashed, not running: a partial effect nobody may retry blindly."""
    config = config_for(tmp_path, "pyocd", FAKE_PYOCD_RESET_REFUSED)

    result = call(config, "flash_firmware", {"image_path": "build/firmware.elf", "reset_after_flash": True})

    assert result["ok"] is False, result
    assert result["error_type"] == "reset_failed", result
    assert result["summary"] == "Firmware flashed, but the post-flash reset failed.", result
    assert result["side_effect_committed"] is True, result
    assert result["side_effect_status"] == "partial", result
    assert result["retry_safe"] is False, result
    assert result["reset_after_flash"] is False, result
    assert result["verify"] is False, result
    assert result["artifact"]["path"] == "build/firmware.elf", result
    # The commander's own report of the reset that failed, the way pyOCD 0.45.1
    # prints it (on stdout, exit 0), classified as the reset it was and not as
    # the flash the tool is named after.
    assert "Error: memory transfer failed" in result["programmer_output"]["stdout"], result["programmer_output"]
    assert result["backend_error_type"] == "reset_failed", result
    assert result.get("remediation") == remediation_fields("reset_failed", "pyocd").get("remediation"), result.get("remediation")
    # The firmware is on the board, so the failure is not one of the refusals
    # that promise the hardware was never touched.
    assert result.get("target_contacted") is not False, result
    assert "success_confirmed" not in result, result


def test_pyocd_flash_then_timed_out_reset_names_the_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same partial effect, but the reset never answered: the timeout is a field, not only a cause (#655).

    `error_type` stays `reset_failed`, the word for a failed post-flash reset,
    and the partial-flash fields stay as the refused reset has them. What the
    reset's own run ended in, a timeout, travels in `backend_error_type`, and
    the summary, the causes and the steps are the timeout's, so a caller can
    tell a reset that hung from one the target refused.
    """
    from agentic_hil.backends import pyocd

    config = config_for(tmp_path, "pyocd", FAKE_PYOCD_RESET_HANGS, timeout_s=2)
    spawn = pyocd.spawn_command

    def allow_flash_startup(command: list[str], cwd: str, timeout_seconds: float) -> pyocd.CompletedCommand:
        if command[2] in {"flash", "json"}:
            timeout_seconds = max(timeout_seconds, scaled_time_bound(8))
        return spawn(command, cwd, timeout_seconds)

    # Commands that must return get startup slack. The hung reset uses exactly
    # the deadline the backend supplies.
    monkeypatch.setattr(pyocd, "spawn_command", allow_flash_startup)

    result = call(config, "flash_firmware", {"image_path": "build/firmware.elf", "reset_after_flash": True})

    assert result["ok"] is False, result
    assert result["error_type"] == "reset_failed", result
    assert result["backend_error_type"] == "timeout", result
    assert result["summary"] == "Firmware flashed, but the post-flash reset timed out.", result
    assert any("timeout_s" in cause for cause in result["likely_causes"]), result["likely_causes"]
    assert result.get("remediation") == remediation_fields("timeout", "pyocd").get("remediation"), result.get("remediation")
    assert result["side_effect_committed"] is True, result
    assert result["side_effect_status"] == "partial", result
    assert result["retry_safe"] is False, result
    assert result["reset_after_flash"] is False, result
    assert result["artifact"]["path"] == "build/firmware.elf", result
    assert result.get("target_contacted") is not False, result
    assert "success_confirmed" not in result, result


def test_pyocd_flash_without_a_reset_never_meets_the_failing_reset(tmp_path: Path) -> None:
    """The neighbour: with `reset_after_flash` false the reset is not run, so the same fake succeeds."""
    config = config_for(tmp_path, "pyocd", FAKE_PYOCD_RESET_REFUSED)

    result = call(config, "flash_firmware", {"image_path": "build/firmware.elf"})

    assert result["ok"] is True, result
    assert result["reset_after_flash"] is False, result
    assert result["summary"] == "Firmware flashed. Target was not reset.", result


# ---------------------------------------------------------------------------
# A debug server that exits before its port, and a GDB that dies under a session.

START_TIMEOUT_S = 10.0


def debug_service(tmp_path: Path, *, server: Path = FAKE_OPENOCD, fake_gdb_behavior: str | None = None) -> AgenticHILToolService:
    config_path = write_config(tmp_path, debugger_executable=server, gdb_executable=FAKE_GDB)
    elf_path = tmp_path / "build" / "app.elf"
    elf_path.parent.mkdir(parents=True, exist_ok=True)
    trailer = b"" if fake_gdb_behavior is None else f"\nFAKE_GDB_BEHAVIOR={fake_gdb_behavior}\n".encode()
    elf_path.write_bytes(b"\x7fELF" + b"\x00" * 12 + trailer)
    return AgenticHILToolService(load_config(str(config_path)))


def closed_reporting_its_own_failure(service: AgenticHILToolService) -> BaseException | None:
    """`service.close()`'s own error, if it has one, instead of an exception that hides the test.

    Raising out of `close` in a `finally` replaces every assertion the test came
    to make with the cleanup's own complaint, so the error is returned and
    asserted on with the rest.

    A close that refused leaves the coordinator open on purpose: the process is
    about to end and the operating system drops its device holds. This process
    is the test worker and goes on, so the hold is ended here, or its heartbeat
    thread keeps refreshing a record in a sandbox that no longer exists from
    inside whichever test runs next.
    """
    try:
        service.close()
    except BaseException as error:  # noqa: BLE001 - asserted on by the caller
        service.coordinator.bench.release_all()
        return error
    return None


# What closing a session whose GDB died has to keep doing. The target was last
# seen resumed and the debugger then died, so whether the core is halted is
# genuinely unknown, and the close contract already answers that: the session is
# left `cleanup_required` with `hardware_state_unconfirmed` set and the close
# raises rather than reporting a tidy end (`GdbDebugSessions.close`, pinned by
# tests/test_debug_sessions.py and tests/test_debug_session_run_state.py). #506
# asks nothing about `close`, so it is pinned here as unchanged: no fix for a
# GDB that dies may buy its green by skipping the halt reconfirmation for a
# board that may still be running.
UNCONFIRMED_CLOSE_SENTENCE = "reconfirming the target was halted"


def assert_close_refused_to_call_the_target_settled(closing: BaseException | None, service: AgenticHILToolService) -> None:
    assert isinstance(closing, RuntimeError), f"closing a session whose GDB exited answered {closing!r}"
    assert UNCONFIRMED_CLOSE_SENTENCE in str(closing), closing
    session = service.backend._debug.session
    assert session is not None, "the unsettled session was cleared by the close that could not settle it"
    assert session.status == "cleanup_required", session.status
    assert session.hardware_state_unconfirmed is True, session


@pytest.mark.parametrize(
    ("name", "decisive_line"),
    [
        ("openocd_server_stlink_no_probe", "Error: open failed"),
        ("openocd_server_ftdi_no_device", "Error: unable to open ftdi device"),
    ],
    ids=["stlink-open-failed", "ftdi-no-device"],
)
def test_a_server_that_dies_at_startup_is_classified_from_its_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, decisive_line: str) -> None:
    """OpenOCD exiting during startup is read from what it printed, not waited out as a timeout.

    Both recordings are the real OpenOCD asked to open a GDB port with no
    adapter to open: the ST-Link interface says `open failed`, the FTDI one says
    `no device found` and `unable to open ftdi device`. Either is
    `adapter_not_found`, the summary says the server exited, and the call ends
    the moment the process does rather than at `timeout_s`. No target was
    reached, so the failed start refuses and leaves nothing to clean up.
    """
    play_recording(monkeypatch, name)
    service = debug_service(tmp_path, server=FAKE_TRANSCRIPT)
    try:
        started = service.call("debug_start_session", {"image_path": "build/app.elf", "mode": "attach", "timeout_s": START_TIMEOUT_S})
    finally:
        service.close()

    assert started["ok"] is False, started
    assert started["error_type"] == "adapter_not_found", started
    assert started["backend_error_type"] == "adapter_not_found", started
    assert started["summary"] == "Debug server exited before the GDB port became ready.", started
    assert started["elapsed_ms"] < scaled_time_bound(START_TIMEOUT_S * 1000 / 2), started
    assert started["cleanup_confirmed"] is True, started
    assert started["side_effect_status"] == "not_started", started
    assert started["retry_safe"] is True, started
    assert decisive_line in Path(tmp_path / started["log_path"]).read_text(encoding="utf-8"), started["log_path"]


class ReaderHeldAtLine:
    """Holds the product's reader of the debug server's stderr at one line until
    a thread joins that reader.

    The server's stderr is handed to the reader through this, and every
    `Thread.join` is watched for the one thread it holds. The hold ends as soon
    as both have happened, in either order, so nothing depends on which thread
    the scheduler runs first; the bound only keeps a reader nobody ever joins
    from outliving the test.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, line: str):
        self.line = line
        self.reached = threading.Event()
        self._released = threading.Event()
        self._lock = threading.Lock()
        self._joined: set[threading.Thread] = set()
        self._holding: threading.Thread | None = None
        spawn = gdbdebug.spawn_managed_process
        join = threading.Thread.join

        def spawn_with_held_stderr(*args, **kwargs):
            server = spawn(*args, **kwargs)
            server.stderr = self._held(server.stderr)
            return server

        def join_releasing_the_held_reader(thread: threading.Thread, timeout: float | None = None) -> None:
            with self._lock:
                self._joined.add(thread)
                if thread is self._holding:
                    self._released.set()
            join(thread, timeout)

        monkeypatch.setattr(gdbdebug, "spawn_managed_process", spawn_with_held_stderr)
        monkeypatch.setattr(threading.Thread, "join", join_releasing_the_held_reader)

    def _held(self, stream):
        for line in stream:
            if line.rstrip("\r\n") == self.line and not self.reached.is_set():
                with self._lock:
                    self._holding = threading.current_thread()
                    if self._holding in self._joined:
                        self._released.set()
                self.reached.set()
                self._released.wait(scaled_time_bound(START_TIMEOUT_S))
            yield line


def test_a_server_that_dies_at_startup_is_classified_after_its_readers_finish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The start failure reads the server's output once the readers have it (#587).

    When a start sees that the server has exited, the lines the server printed
    last, which are the ones that say why, can still be in the pipe on their way
    to a reader. Here the reader of the server's stderr is held at the recorded
    decisive line until something joins it, which makes that order the only one:
    a start that classifies before it waits for its readers classifies a tail
    without the line, and a start that waits releases the reader and has it. The
    session log, written after the cleanup's own join, holds the line either
    way, which is how the failure showed: a type the log beside it contradicts.
    """
    decisive_line = "Error: open failed"
    play_recording(monkeypatch, "openocd_server_stlink_no_probe")
    held = ReaderHeldAtLine(monkeypatch, decisive_line)
    service = debug_service(tmp_path, server=FAKE_TRANSCRIPT)
    try:
        started = service.call("debug_start_session", {"image_path": "build/app.elf", "mode": "attach", "timeout_s": START_TIMEOUT_S})
    finally:
        closing = closed_reporting_its_own_failure(service)

    assert closing is None, closing
    assert held.reached.is_set(), "the reader never reached the recorded decisive line"
    assert started["ok"] is False, started
    assert started["error_type"] == "adapter_not_found", started
    assert started["backend_error_type"] == "adapter_not_found", started
    assert started["summary"] == "Debug server exited before the GDB port became ready.", started
    assert started["cleanup_confirmed"] is True, started
    assert started["side_effect_status"] == "not_started", started
    assert started["retry_safe"] is True, started
    assert decisive_line in Path(tmp_path / started["log_path"]).read_text(encoding="utf-8"), started["log_path"]


def test_a_gdb_that_dies_after_acknowledging_the_resume_ends_the_session_in_error(tmp_path: Path) -> None:
    """`^running`, then the pipe closes: a `debugger_error` stop naming the status GDB left with.

    This is the timing #506 names. The stop the product waited for never comes;
    what comes is the exit, and it is read as a debugger failure rather than as
    a target that did not stop before the timeout, so the caller is not told to
    wait longer. The pipe closed before the wait began, which is a fact about
    this run's timing and not about what the caller has to be told: a stop that
    never comes because the debugger died names the code it died with, here as
    in the two timings below, or a log reader cannot tell a GDB that crashed
    from one that was never there. The session is over: its status is `error`
    and a halt asked for afterwards is refused instead of being sent into a
    closed pipe.
    """
    service = debug_service(tmp_path, fake_gdb_behavior="gdb_exits_after_running")
    try:
        assert service.call("debug_start_session", {"image_path": "build/app.elf", "mode": "load", "timeout_s": START_TIMEOUT_S})["ok"] is True
        continued = answered_within(30.0, lambda: service.call("debug_continue", {"timeout_s": 5}))
        status = answered_within(30.0, lambda: service.call("debug_get_session_status"))
        halted = answered_within(30.0, lambda: service.call("debug_halt", {"timeout_s": 1}))
    finally:
        closing = answered_within(60.0, lambda: closed_reporting_its_own_failure(service))

    assert continued["ok"] is False, continued
    assert continued["error_type"] == "debugger_error", continued
    assert continued["stop_reason"] == "debugger_error", continued
    assert continued["stop"]["backend_error"] == "GDB process exited with code 0.", continued["stop"]
    assert continued["session"]["status"] == "error", continued
    assert status["status"] == "error", status
    assert halted["ok"] is False, halted
    # The session layer answers first: a session already in `error` takes no
    # further commands, so the transport's own "GDB process is not running." is
    # what a caller reaching past the session meets, and that is pinned on the
    # transport itself in test_the_transport_answers_an_exited_gdb_in_its_own_words.
    assert halted["error_type"] == "session_not_active", halted
    assert_close_refused_to_call_the_target_settled(closing, service)


def test_a_gdb_that_dies_while_the_stop_wait_is_pending_reports_the_exit_code(tmp_path: Path) -> None:
    """The exit lands on a wait that is already waiting, and that wait names the status GDB left with.

    This is the timing the transport writes the sentence for: something is
    pending when the pipe closes, so the stop the caller is waiting on carries
    `GDB process exited with code N` rather than a bare "not running". A caller
    reading the log has to be able to tell a GDB that crashed from one that was
    never there.
    """
    service = debug_service(tmp_path, fake_gdb_behavior="gdb_exits_during_the_stop_wait")
    try:
        assert service.call("debug_start_session", {"image_path": "build/app.elf", "mode": "load", "timeout_s": START_TIMEOUT_S})["ok"] is True
        continued = answered_within(30.0, lambda: service.call("debug_continue", {"timeout_s": 5}))
    finally:
        closing = answered_within(60.0, lambda: closed_reporting_its_own_failure(service))

    assert continued["ok"] is False, continued
    assert continued["error_type"] == "debugger_error", continued
    assert continued["stop_reason"] == "debugger_error", continued
    assert continued["stop"]["backend_error"] == "GDB process exited with code 0.", continued["stop"]
    assert_close_refused_to_call_the_target_settled(closing, service)


def test_a_gdb_that_dies_with_the_command_pending_answers_the_exit_code(tmp_path: Path) -> None:
    """The other timing: the pipe closes before `-exec-continue` was answered at all."""
    service = debug_service(tmp_path, fake_gdb_behavior="gdb_exits_before_answering")
    try:
        assert service.call("debug_start_session", {"image_path": "build/app.elf", "mode": "load", "timeout_s": START_TIMEOUT_S})["ok"] is True
        continued = answered_within(30.0, lambda: service.call("debug_continue", {"timeout_s": 5}))
    finally:
        closing = answered_within(60.0, lambda: closed_reporting_its_own_failure(service))

    assert continued["ok"] is False, continued
    assert continued["error_type"] == "debugger_error", continued
    assert continued["backend_error_type"] == "gdb_error", continued
    assert continued["summary"] == "GDB process exited with code 0.", continued
    assert_close_refused_to_call_the_target_settled(closing, service)


def test_the_transport_answers_an_exited_gdb_in_its_own_words(tmp_path: Path) -> None:
    """The GDB/MI client alone, for the three sentences the issue names.

    A stop wait that is pending when GDB exits ends with the exit status; a
    command sent afterwards is refused with the sentence for a transport that
    has no process behind it any more. That is the transport's contract,
    without the session layer's reading of it. Every call is given its own
    wall-clock ceiling, because a refusal that never returns is one of the
    failures this pins against, and a test that simply waited for it would take
    the whole run with it.
    """
    client = GdbMiClient(str(FAKE_GDB), str(FAKE_GDB.parent))
    try:
        assert client.command("-gdb-set mi-async on", 5.0).ok
        with_behavior = tmp_path / "app.elf"
        with_behavior.write_bytes(b"\x7fELF" + b"\x00" * 12 + b"\nFAKE_GDB_BEHAVIOR=gdb_exits_during_the_stop_wait\n")
        assert client.command(f'-file-exec-and-symbols "{with_behavior.as_posix()}"', 5.0).ok
        resumed = answered_within(20.0, lambda: client.command("-exec-continue", 5.0))
        stop = answered_within(20.0, lambda: client.wait_for_stop(5.0))
        after = answered_within(20.0, lambda: client.command("-exec-interrupt --all", 5.0))
    finally:
        answered_within(20.0, lambda: client.close(5.0))

    assert resumed.ok, resumed
    assert stop.reason == "debugger_error", stop
    assert stop.error_message == "GDB process exited with code 0.", stop
    assert after.ok is False, after
    assert after.error_message == "GDB process is not running.", after
    assert client.is_running() is False


# ---------------------------------------------------------------------------
# The stop reasons the fake had never produced.

# (behaviour of the fake, public stop_reason, whether the stop is abnormal, the
# public error_type an abnormal stop carries, the exception_type a fault carries,
# the signal name the stop carries, None for a stop that carries no signal).
#
# The `stop_in_reset_handler` row is the recorded reset: the fake answers it with
# `reset_halt_to_hardfault` records[0] of fixtures/gdb_mi_stop_recordings.json,
# which carries no reason and no signal. Every other row is manual-shaped: its
# stop is one of the fake's GDB_MANUAL_SHAPED_STOPS, shaped after the GDB
# manual's examples with an invented frame, and not a recording.
STOP_ROWS = [
    ("stop_exited_normally", "target_exit", False, None, None, None),
    ("stop_in_reset_handler", "reset", False, None, None, None),
    ("stop_sigtrap", "unexpected_breakpoint", True, "unexpected_breakpoint", None, "SIGTRAP"),
    ("stop_sigsegv", "exception", True, "target_exception", "sigsegv", "SIGSEGV"),
    ("stop_sigusr1", "signal", False, None, None, "SIGUSR1"),
]


def test_the_stop_reasons_a_plan_branches_on_come_through_the_fake_gdb(tmp_path: Path) -> None:
    """`debug_continue` and `debug_get_stop_reason` publish the documented stop_reason for each record."""

    def check_row(tmp_path, _patch, behavior: str, stop_reason: str, abnormal: bool, error_type: str | None, exception_type: str | None, signal_name: str | None) -> None:
        service = debug_service(tmp_path, fake_gdb_behavior=behavior)
        try:
            assert service.call("debug_start_session", {"image_path": "build/app.elf", "mode": "load", "timeout_s": START_TIMEOUT_S})["ok"] is True
            continued = service.call("debug_continue", {"timeout_s": 5})
            asked = service.call("debug_get_stop_reason")
        finally:
            service.close()

        assert continued["stop_reason"] == stop_reason, continued
        assert continued["ok"] is not abnormal, continued
        assert continued["target_ok"] is not abnormal, continued
        assert asked["stop_reason"] == stop_reason, asked
        assert asked["target_ok"] is not abnormal, asked
        if abnormal:
            assert continued["error_type"] == error_type, continued
            assert continued["suggested_actions"], continued
        else:
            assert "error_type" not in continued, continued
        if exception_type is not None:
            assert continued["stop"]["exception_type"] == exception_type, continued["stop"]
        else:
            assert "exception_type" not in continued["stop"], continued["stop"]
        if signal_name is not None:
            assert continued["stop"]["signal"]["name"] == signal_name, continued["stop"]
        elif "signal" in continued["stop"]:
            raise AssertionError("the stop carries a signal block; the row expects none")
        if stop_reason == "unexpected_breakpoint":
            assert continued["stop"]["breakpoint_expected"] is False, continued["stop"]
            assert "debug_clear_breakpoints" in " ".join(continued["suggested_actions"]), continued["suggested_actions"]

    rows = parameter_rows(STOP_ROWS, multiple=True, ids=[row[1] for row in STOP_ROWS])
    check_parameter_rows(tmp_path, rows, check_row)


def stop_reason_of(tmp_path: Path, line: str) -> dict:
    """`_stop_reason_from_gdb` on one `*stopped` record, with no breakpoint set."""
    config = load_config(str(write_config(tmp_path, gdb_executable=FAKE_GDB)))
    sessions = OpenOCDBackend(config)._debug
    session = GdbDebugSession("debug-test", {"path": "build/app.elf"}, "load", 0, SimpleNamespace(poll=lambda: None), [], str(tmp_path / "log.json"))
    return sessions._stop_reason_from_gdb(session, stop_result_from_line(line))


# Manual-shaped, every row: shaped after the GDB manual's Async Records and
# Program Execution examples, with invented frames, and none of them a recording.
# The recorded stops are replayed from fixtures/gdb_mi_stop_recordings.json in
# test_gdb_mi_recordings.py.
MI_ROWS = [
    ('*stopped,reason="exited-normally"', "target_exit", None),
    ('*stopped,reason="exited",exit-code="01"', "target_exit", None),
    ('*stopped,reason="signal-received",signal-name="SIGTRAP",signal-meaning="Trace/breakpoint trap",frame={addr="0x08000310",func="assert_failed",file="assert.c",line="9"},thread-id="1",stopped-threads="all"', "unexpected_breakpoint", None),
    ('*stopped,reason="signal-received",signal-name="SIGSEGV",signal-meaning="Segmentation fault",frame={addr="0x08000520",func="main",file="main.c",line="77"},thread-id="1",stopped-threads="all"', "exception", "sigsegv"),
    ('*stopped,reason="signal-received",signal-name="SIGBUS",signal-meaning="Bus error",frame={addr="0x08000520",func="main",file="main.c",line="77"},thread-id="1",stopped-threads="all"', "exception", "sigbus"),
    # A SIGINT in Reset_Handler: pins that the reset handler is read before the
    # signal. The recorded reset carries no signal, so no recording covers that
    # order, and this row stays manual-shaped.
    ('*stopped,reason="signal-received",signal-name="SIGINT",signal-meaning="Interrupt",frame={addr="0x080001c0",func="Reset_Handler",file="startup_stm32f446xx.s",line="65"},thread-id="1",stopped-threads="all"', "reset", None),
    ('*stopped,reason="signal-received",signal-name="SIGUSR1",signal-meaning="User defined signal 1",frame={addr="0x08000530",func="main",file="main.c",line="80"},thread-id="1",stopped-threads="all"', "signal", None),
]


def test_stop_reason_mapping_from_mi_stopped_records(tmp_path: Path) -> None:
    """The mapping for the documented MI cases not already covered by bench recordings.

    The separate real-recording fixture covers the board's HardFault, reset
    handler and main breakpoint stops exactly as Debian GDB emitted them.
    """

    def check_row(tmp_path, _patch, line: str, stop_reason: str, exception_type: str | None) -> None:
        stop = stop_reason_of(tmp_path, line)

        assert stop["stop_reason"] == stop_reason, stop
        assert stop["backend_stop_reason"] == stop_result_from_line(line).reason, stop
        if exception_type is None:
            assert "exception_type" not in stop, stop
        else:
            assert stop["exception_type"] == exception_type, stop
            assert stop["fault_type"] == exception_type, stop
        if stop_reason == "unexpected_breakpoint":
            assert stop["breakpoint_expected"] is False, stop

    rows = parameter_rows(MI_ROWS, multiple=True, ids=[f"{row[1]}-{index}" for index, row in enumerate(MI_ROWS)])
    check_parameter_rows(tmp_path, rows, check_row)


def halt_in(function: str, source: str) -> str:
    """The record a plain halt answers with: the core interrupted in `function`, whose source is at `source`.

    GDB puts the path in `file` as the debug information names it, which a
    CMake build makes absolute, and in `fullname` always.

    Manual-shaped: shaped after the GDB manual's Async Records examples, with
    an invented frame, and not a recording.
    """
    return f'*stopped,reason="signal-received",signal-name="SIGINT",signal-meaning="Interrupt",frame={{addr="0x08000520",func="{function}",args=[],file="{source}",fullname="{source}",line="77"}},thread-id="1",stopped-threads="all"'


def test_a_halt_at_main_reads_halted_whatever_the_project_is_called(tmp_path: Path) -> None:
    """Why the core stopped is not read off the source path (#576).

    Two of these projects are named with a word a handler is named by. The
    halt is the same in all three, and so is the answer.
    """

    def check_row(tmp_path, _patch, project: str) -> None:
        stop = stop_reason_of(tmp_path, halt_in("main", f"{project}/Src/main.c"))

        assert stop["stop_reason"] == "halted", stop
        assert "exception_type" not in stop, stop
        assert "fault_type" not in stop, stop

    rows = parameter_rows(["/home/dev/blinky", "/home/dev/hardfault-lab", "/home/dev/watchdog-reset-demo"])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_halt_in_a_function_named_with_a_handler_word_reads_halted(tmp_path: Path) -> None:
    """A function that carries a handler's word is not that handler (#576).

    A timer reset, a USB bus reset, a fault lab's own trigger before it has
    faulted and the code that installs a default handler all run on a healthy
    core, so a halt inside any of them is a halt.
    """

    def check_row(tmp_path, _patch, function: str) -> None:
        stop = stop_reason_of(tmp_path, halt_in(function, "/home/dev/blinky/Src/main.c"))

        assert stop["stop_reason"] == "halted", stop
        assert "exception_type" not in stop, stop

    rows = parameter_rows(["ResetTimer", "usb_reset", "trigger_hardfault", "install_default_handler"])
    check_parameter_rows(tmp_path, rows, check_row)


# Manual-shaped, every row: each is a halt_in() record, shaped after the GDB
# manual's examples with an invented frame, and not a recording.
HANDLER_ROWS = [
    ("HardFault_Handler", "exception", "hardfault"),
    ("hard_fault_handler", "exception", "hardfault"),
    ("HardFault_Handler_C", "exception", "hardfault"),
    ("MemManage_Handler", "exception", "memmanage"),
    ("BusFault_Handler", "exception", "busfault"),
    ("bus_fault_handler", "exception", "busfault"),
    ("UsageFault_Handler", "exception", "usagefault"),
    ("Default_Handler", "exception", "default_handler"),
    ("Reset_Handler", "reset", None),
    ("reset_handler", "reset", None),
]


def test_a_halt_in_a_handler_reads_what_the_handler_handles(tmp_path: Path) -> None:
    """A fault or a reset is read from the frame's function (#576).

    The handlers by their CMSIS names, the same handlers by libopencm3's lower
    case names, and a function named after a handler, such as the C body many
    fault handlers hand the stacked frame to, which is where a core in that
    fault loops.
    """

    def check_row(tmp_path, _patch, function: str, stop_reason: str, exception_type: str | None) -> None:
        stop = stop_reason_of(tmp_path, halt_in(function, "/home/dev/blinky/Src/handlers.c"))

        assert stop["stop_reason"] == stop_reason, stop
        if exception_type is None:
            assert "exception_type" not in stop, stop
        else:
            assert stop["exception_type"] == exception_type, stop
            assert stop["fault_type"] == exception_type, stop

    rows = parameter_rows(HANDLER_ROWS, multiple=True, ids=[row[0] for row in HANDLER_ROWS])
    check_parameter_rows(tmp_path, rows, check_row)


def test_the_end_of_a_step_is_not_read_as_an_error(tmp_path: Path) -> None:
    """`end-stepping-range` names no failure; the record's own reason is carried and nothing is quarantined.

    No tool here steps, so the product documents no name for this stop; what
    it must not do is answer it as an abnormal stop that blocks the session
    or loses what GDB said.

    Manual-shaped: the record is shaped after the GDB manual's Program
    Execution examples, with an invented frame, and is not a recording.
    """
    stop = stop_reason_of(tmp_path, '*stopped,reason="end-stepping-range",frame={addr="0x08000534",func="main",file="main.c",line="81"},thread-id="1",stopped-threads="all"')

    assert stop["backend_stop_reason"] == "end-stepping-range", stop
    assert stop["stop_reason"] not in {"debugger_error", "exception", "fault", "timeout", "unexpected_breakpoint"}, stop
    assert stop["frame"]["function"] == "main", stop


def test_a_gdb_error_is_a_debugger_error_stop_carrying_the_message(tmp_path: Path) -> None:
    """The last documented reason: not a record GDB wrote, but the transport's own report of a GDB that failed."""
    config = load_config(str(write_config(tmp_path, gdb_executable=FAKE_GDB)))
    sessions = OpenOCDBackend(config)._debug
    session = GdbDebugSession("debug-test", {"path": "build/app.elf"}, "load", 0, SimpleNamespace(poll=lambda: None), [], str(tmp_path / "log.json"))
    from agentic_hil.gdbmi import GdbMiStopResult

    stop = sessions._stop_reason_from_gdb(session, GdbMiStopResult(line="", reason="debugger_error", error_message="GDB process exited with code 1."))

    assert stop["stop_reason"] == "debugger_error", stop
    assert stop["backend_error"] == "GDB process exited with code 1.", stop


# ---------------------------------------------------------------------------
# The .hex and .bin plausibility refusals TROUBLESHOOTING promises.

OK_HEX = ":020000040800F2\n:00000001FF\n"


def test_hex_and_bin_artifacts_fail_their_documented_plausibility_checks(tmp_path: Path) -> None:
    """`hex_parseable: false` and `bin_size_plausible: false`, exactly as section 9 lists them.

    The check reads the file's bytes before any backend is spawned, so the
    fixture is the file itself: text that is not Intel HEX, a `.bin` of zero
    bytes, and a two-record Intel HEX that is accepted and flashed.
    """
    config = load_config(str(write_config(tmp_path)))
    build = tmp_path / "build"
    build.mkdir(parents=True, exist_ok=True)
    (build / "bad.hex").write_text("not hex\n", encoding="ascii")
    (build / "empty.bin").write_bytes(b"")
    (build / "ok.hex").write_text(OK_HEX, encoding="ascii")

    bad_hex = call(config, "flash_firmware", {"image_path": "build/bad.hex"})
    empty_bin = call(config, "flash_firmware", {"image_path": "build/empty.bin"})
    ok_hex = call(config, "flash_firmware", {"image_path": "build/ok.hex"})

    assert bad_hex["ok"] is False, bad_hex
    assert bad_hex["error_type"] == "artifact_validation_failed", bad_hex
    assert bad_hex["validation"]["hex_parseable"] is False, bad_hex["validation"]
    assert "plausibility" in bad_hex["summary"], bad_hex
    # Refused on the file's own bytes, so the flash never ran and there is no
    # artifact to point at.
    assert "artifact" not in bad_hex, bad_hex
    assert bad_hex.get("side_effect_committed") is not True, bad_hex

    assert empty_bin["ok"] is False, empty_bin
    assert empty_bin["error_type"] == "artifact_validation_failed", empty_bin
    assert empty_bin["validation"]["bin_size_plausible"] is False, empty_bin["validation"]
    assert "artifact" not in empty_bin, empty_bin

    assert ok_hex["ok"] is True, ok_hex
    assert ok_hex.get("validation", {}).get("hex_parseable") is not False, ok_hex.get("validation")
    assert ok_hex.get("validation", {}).get("bin_size_plausible") is not False, ok_hex.get("validation")
    assert ok_hex["artifact"]["path"] == "build/ok.hex", ok_hex
    assert ok_hex["success_confirmed"] is True, ok_hex


def test_troubleshooting_still_names_both_plausibility_keys() -> None:
    """The promise the test above holds the code to, held in the document that makes it."""
    text = TROUBLESHOOTING.read_text(encoding="utf-8")

    assert "`hex_parseable: false`" in text
    assert "`bin_size_plausible: false`" in text


# ---------------------------------------------------------------------------
# The five backend-scoped remediation entries the classifier buckets are owed.
#
# `verify_failed`, `flash_failed` and `memory_read_failed` had no catalogue
# entry at all, scoped or unscoped, so the row table above could pin only the
# bucket and the absence of steps: an operator whose flash failed to verify was
# told which bucket the failure fell in and nothing about what to do next.
# What each of them has to say is the tool's own account of that operation, so
# the entries are scoped per backend the way `flash_erase_failed` already is. A
# failed verify under STM32CubeProgrammer is a different investigation from a
# failed verify under pyOCD (one has a connect mode and option bytes, the other
# has an erase, a program and a flash algorithm out of a pack), and one generic
# entry that fitted both would name neither tool's options (#516).
#
# The lookup is the one the existing scoped entries use: `remediation_fields`
# forms `<error_type>:<scope>` and falls back to the unscoped key, so nothing
# on the result path changes for these to arrive.

# (bucket, backend, the tool's name as the catalogue writes it, the operation
# the steps have to be about, the subjects the decided entry covers).
OWED_SCOPED_ENTRIES = [
    ("verify_failed", "stlink", "STM32CubeProgrammer", "verify", ("connect_mode", "option bytes")),
    ("verify_failed", "pyocd", "pyOCD", "verify", ("erase", "probe", "target_type")),
    ("flash_failed", "pyocd", "pyOCD", "flash", ("target_type", "frequenc")),
    # `` `program` `` with its backticks and not the bare word: every
    # neighbouring entry opens by sending the reader to `programmer_output`, so
    # a bare `program` is satisfied by an entry that never names the command.
    ("flash_failed", "openocd", "OpenOCD", "flash", ("target_cfg", "bank", "`program`")),
    ("memory_read_failed", "pyocd", "pyOCD", "read", ("probe", "halt", "address", "memory")),
    # Written once a failed download was recorded for each of its two causes
    # (#743): an image past the end of flash under reset, and a core running
    # from flash under hot plug. The words are the same, so the steps name the
    # connect the banner reports and the flash size it reports beside it.
    ("flash_failed", "stlink", "STM32CubeProgrammer", "flash", ("connect_mode", "hot plug", "under_reset", "nvm size", "flash_address")),
]

# Advice is read clause by clause. A clause that names a retry or under_reset
# offers it unless the negation in that same clause governs the action: "do not
# switch to under_reset", "a retry cannot fix it". A negation in another clause
# of the sentence decides nothing about it, whether that clause is a condition
# ("if the image does not fit, retry", "under_reset if that does not work"), a
# qualifier ("retry without checking the address") or an unrelated instruction
# ("do not use a different image, but ... retry").
RETRY_ADVICE = re.compile(r"\b(retry|retries|again)\b", re.IGNORECASE)
UNDER_RESET_ADVICE = re.compile(r"under_reset|mode=UR\b")
OUT_OF_RANGE_CAUSE = re.compile(r"(outside|past the end of|beyond|does not fit|doesn't fit|out of range)", re.IGNORECASE)
CLAUSE_JOIN = re.compile(r"[,;:]|\s+(?:but|and|or|if|unless|when|then)\s+", re.IGNORECASE)
NEGATED_BEFORE_ACTION = re.compile(r"\b(do not|don't|never|not|cannot|can't|no)\s+(\w+\s+){0,2}(retry|retries|again|switch|set|use)\b", re.IGNORECASE)
NEGATED_AFTER_ACTION = re.compile(
    r"(\b(retry|retries|again)\b|under_reset|mode=UR\b).*?\b(cannot|can't|will not|won't|does not|doesn't|do not|did not|never)\s+(\w+\s+)?(fix|help|cure|change|succeed|work)\b",
    re.IGNORECASE,
)


def step_sentences(text: str) -> list[str]:
    return [sentence for sentence in re.split(r"(?<=[.;])\s+", text) if sentence.strip()]


def offers_an_action(clause: str) -> bool:
    """A clause naming a retry or under_reset whose own negation does not decline it."""
    if not (RETRY_ADVICE.search(clause) or UNDER_RESET_ADVICE.search(clause)):
        return False
    return not (NEGATED_BEFORE_ACTION.search(clause) or NEGATED_AFTER_ACTION.search(clause))


def advice_clauses(sentence: str) -> list[str]:
    """The clauses of one sentence that offer a retry or under_reset."""
    return [clause for clause in CLAUSE_JOIN.split(sentence) if offers_an_action(clause)]


def advice_sentences(text: str) -> list[str]:
    """The sentences with at least one clause that offers a retry or under_reset."""
    return [sentence for sentence in step_sentences(text) if advice_clauses(sentence)]


SINGLE_RETRY = re.compile(r"\b(?:retry\b[^.!?;]*?\bonce|one\s+(?:unchanged\s+)?retry)\b", re.IGNORECASE)
MEASUREMENT_OR_FIX = re.compile(r"\b(?:measured|fix(?:es|ed)?)\b", re.IGNORECASE)
NEGATED_MEASUREMENT_OR_FIX = re.compile(
    r"\b(?:not|never|no|cannot|can't)\s+(?:(?:been|be|a|the|proven|measured|durable|established)\s+)*"
    r"(?:measured|fix(?:es|ed)?)\b",
    re.IGNORECASE,
)
H533_DOWNLOAD = re.compile(r"\bdownload (?:failure|case)\b|\bH533(?:RE)?\b", re.IGNORECASE)


def offers_retry(clause: str) -> bool:
    # A reference to the previous retry can introduce a fallback without offering another one.
    clause = re.sub(r"\b(?:a|the|this|that)\s+retry\b", "", clause, flags=re.IGNORECASE)
    return bool(RETRY_ADVICE.search(clause) and offers_an_action(clause))


def check_stlink_retry_step(step: str) -> None:
    offers = list(SINGLE_RETRY.finditer(step))
    before_retry = step[: offers[0].start()] if offers else ""
    has_result_read = re.search(r"\b(?:read|check)\b[^.!?]*`quarantined`[^.!?]*\bresult\b", before_retry, re.IGNORECASE)
    has_lease_read = re.search(r"\b(?:read|check)\b[^.!?]*`incident_stands`[^.!?]*`hardware_lease_status`", before_retry, re.IGNORECASE)
    if not (has_result_read and has_lease_read):
        raise AssertionError(
            "flash_failed:stlink must read quarantined on the result and incident_stands from hardware_lease_status before offering the retry"
        )

    assert len(offers) == 1, step
    assert "Connect mode: Hot Plug" in before_retry, step
    assert re.search(r"\bfits?\b|\bwithin\b|\binside\b", before_retry, re.IGNORECASE), step
    retry_sentence = step[offers[0].start() :].split(".", 1)[0]
    assert re.search(r"\bunchanged\b|\bnothing chang\w*\b|\bwithout chang", retry_sentence, re.IGNORECASE), step
    assert re.search(r"`retry_safe`\s*(?:is\s+|:\s*)?`?false\b|`retry_safe:\s*false`", step, re.IGNORECASE), step
    assert re.search(r"\bnot a free retry\b", step, re.IGNORECASE), step
    standing_incident_guidance = [
        sentence
        for sentence in step_sentences(before_retry)
        if "`incident_stands`" in sentence and "`quarantine_guidance`" in sentence and re.search(r"\btrue\b", sentence)
    ]
    assert standing_incident_guidance, step
    assert re.search(r"\b(?:otherwise|false|no incident stands)\b", step_sentences(before_retry)[-1], re.IGNORECASE) or any(
        re.search(r"\bstop\b", sentence, re.IGNORECASE) or NEGATED_BEFORE_ACTION.search(sentence)
        for sentence in standing_incident_guidance
    ), step

    refusal, separator, guidance = step[offers[0].end() :].partition("`resource_quarantined`")
    assert separator and "`quarantine_guidance`" in guidance, step
    assert any("retry" in sentence.lower() for sentence in step_sentences(refusal)[-1:]), step
    guidance = re.sub(r"\b(?:rather than|instead of) (?:retrying|trying) again\b", "", guidance, flags=re.IGNORECASE)
    assert not any(offers_retry(clause) for sentence in step_sentences(guidance) for clause in CLAUSE_JOIN.split(sentence)), step


def check_stlink_under_reset_measurement(fields: list[str]) -> None:
    for field in fields:
        for sentence in step_sentences(field):
            under_reset = UNDER_RESET_ADVICE.search(sentence) or re.search(r"\bunder reset\b", sentence, re.IGNORECASE)
            for clause in CLAUSE_JOIN.split(sentence):
                if under_reset and (H533_DOWNLOAD.search(clause) or "that cause" in clause.lower()):
                    assert not MEASUREMENT_OR_FIX.search(NEGATED_MEASUREMENT_OR_FIX.sub("", clause)), clause
                if H533_DOWNLOAD.search(clause):
                    claim = re.sub(r"\b(?:not|never)\s+(?:been\s+)?reproduced\b", "", clause, flags=re.IGNORECASE)
                    assert not re.search(r"\breproduced\b", claim, re.IGNORECASE), clause


def the_flash_failed_stlink_steps_hold_for_both_recorded_causes(entry: dict) -> None:
    """The steps have to be true for both recordings, which print the same words (#743).

    `flash_bin_outside_flash` was recorded under reset, so under_reset is no fix
    for an image that does not fit, and a retry of it fails the same way. The
    H533RE failure was a core running from flash under hot plug, where the
    immediate retry programmed and verified. An entry that told the reader to
    switch to under_reset and retry, whatever the transcript showed, would read
    well and be wrong for the first recording.
    """
    meaning = entry["meaning"]
    steps = entry["remediation"]
    everything = " ".join([meaning, *steps, *entry.get("do_not", [])])

    # Both recorded causes, in the meaning.
    assert re.search(r"(outside|past the end of|beyond|does not fit|doesn't fit)[^.]*flash", meaning, re.IGNORECASE), meaning
    assert re.search(r"(running|executing)\b[^.]*\b(from|out of)\b[^.]*flash", meaning, re.IGNORECASE), meaning
    assert re.search(r"hot[ -]?plug", meaning, re.IGNORECASE), meaning
    # The words do not tell them apart, and the entry says so.
    assert "failed to download" in everything, everything
    assert re.search(r"(\bnot\b|\bcannot\b|n't\b)[^.]*\b(tell|separate|distinguish)", everything, re.IGNORECASE), everything
    # Whether the image fits is asked before any retry is offered.
    fit_steps = [index for index, step in enumerate(steps) if re.search(r"nvm size|flash_address", step, re.IGNORECASE)]
    retry_steps = [
        index
        for index, step in enumerate(steps)
        if any(
            SINGLE_RETRY.search(sentence) or any(offers_retry(clause) for clause in CLAUSE_JOIN.split(sentence))
            for sentence in step_sentences(step)
        )
    ]
    assert fit_steps, steps
    assert retry_steps, steps
    assert min(fit_steps) < min(retry_steps), (fit_steps, retry_steps, steps)
    check_stlink_retry_step(steps[retry_steps[0]])
    assert len(retry_steps) == 1, steps
    # A retry, and under_reset, are offered only for an image that fits under a
    # hot-plug connect, and never for the out-of-range cause, which was recorded
    # under reset and which no retry changes: a sentence that names that cause
    # may decline the action, but no clause of it may offer one.
    for step in steps:
        advised = advice_sentences(step)
        if advised:
            assert re.search(r"hot[ -]?plug", step, re.IGNORECASE), step
            assert re.search(r"\bfits?\b|\bwithin\b|\binside\b", step, re.IGNORECASE), step
        for sentence in advised:
            assert not OUT_OF_RANGE_CAUSE.search(sentence), sentence
    # The board holds an image nothing has vouched for until a flash programs and verifies.
    assert any(re.search(r"indeterminate|unknown|unconfirmed", step, re.IGNORECASE) and re.search(r"verif", step, re.IGNORECASE) for step in steps), steps
    setting_tokens = (
        "`debuggers.<name>.connect_mode`",
        "`under_reset`",
        "`project_config_set`",
        "`allow_config_description_write`",
        "NRST",
        "`project_config_reload_description`",
    )
    setting_steps = [step for step in steps if all(token in step for token in setting_tokens)]
    assert len(setting_steps) == 1, steps
    measurement_clauses = [clause for sentence in step_sentences(setting_steps[0]) for clause in CLAUSE_JOIN.split(sentence)]
    assert any(
        re.search(r"\bmeasured\b[^.!?]*\berase refusal\b", clause, re.IGNORECASE)
        and not NEGATED_MEASUREMENT_OR_FIX.search(clause)
        for clause in measurement_clauses
    ), setting_steps
    assert any(
        re.search(r"\b(?:not|never)\s+(?:been\s+)?measured\b", clause, re.IGNORECASE)
        and re.search(r"\bdownload (?:failure|case)\b", clause, re.IGNORECASE)
        and re.search(r"\bH533(?:RE)?\b", clause, re.IGNORECASE)
        for clause in measurement_clauses
    ), setting_steps
    check_stlink_under_reset_measurement([meaning, *steps, *entry.get("do_not", [])])

    assert re.search(r"\bexit(?:s|ed)?(?:\s+(?:code|status|with))?\s+`?0\b", meaning, re.IGNORECASE), meaning
    assert re.search(r"\b(?:without|missing|lacks?)\b[^.!?]*`Download verified successfully`", meaning), meaning
    assert re.search(r"`?backend_error_type`?\s*:\s*`?flash_unconfirmed\b", meaning), meaning
    assert "`operation_result`" in meaning, meaning
    assert any(
        re.search(r"\bread\b[^.!?]*`operation_result`", step, re.IGNORECASE)
        and re.search(r"\b(?:check|verify|confirm)\b[^.!?]*`debuggers\.<name>\.executable`", step, re.IGNORECASE)
        and re.search(r"\bCLI\b|STM32_Programmer_CLI", step)
        and re.search(r"\b(?:not|never|no|without)\s+(?:a\s+)?wrapper\b", step, re.IGNORECASE)
        for step in steps
    ), steps


# What an entry has to say beyond its subjects, where the recordings decide it.
ENTRY_CONTENT_CHECKS = {"flash_failed:stlink": the_flash_failed_stlink_steps_hold_for_both_recorded_causes}


# The synthetic entries give the same checker acceptable wording and examples
# with specific defects.
SYNTHETIC_HOT_PLUG_RETRY = (
    "If the image fits and the banner reads `Connect mode: Hot Plug`, read `quarantined` on the result and "
    "`incident_stands` from `hardware_lease_status`. If `incident_stands` is true, follow `quarantine_guidance`. "
    "Otherwise, retry the flash once with nothing changed. This is not a free retry (`retry_safe` is false). "
    "If the retry is refused with `resource_quarantined`, follow `quarantine_guidance`. Do not retry again."
)
SYNTHETIC_UNDER_RESET = (
    "If the image fits and the download failed under hot plug, set `debuggers.<name>.connect_mode` to `under_reset` through "
    "`project_config_set` with `allow_config_description_write`. This requires NRST wiring. Apply the setting with "
    "`project_config_reload_description` or a server restart. `under_reset` was measured for the erase refusal. "
    "`under_reset` was not measured for this H533 download failure."
)
SYNTHETIC_UNCONFIRMED_FLASH = (
    "For `flash_unconfirmed`, read `operation_result`. Check that `debuggers.<name>.executable` points to the "
    "STM32CubeProgrammer CLI itself, not a wrapper."
)
SYNTHETIC_FLASH_FAILED_STLINK = {
    "meaning": (
        "STM32CubeProgrammer stopped the download with `Error: failed to download  Sector[0]` and `Error: failed to "
        "download the File`. Two recorded causes print these same words: an image or a `.bin` address outside the "
        "part's flash, recorded under reset, and a core executing from the flash being written under hot plug, where "
        "the immediate retry programmed and verified. The words alone do not tell the two causes apart. "
        "An exit 0 without `Download verified successfully` also reaches this entry "
        "(`backend_error_type: flash_unconfirmed`, with `operation_result`)."
    ),
    "remediation": [
        "Read `programmer_output.stdout` first: its `Connect mode:`, `NVM size`, `Address` and `Size` lines are what "
        "separate the two causes.",
        "Check that the image fits the part's flash: compare `Address` and `Size` with `NVM size`, and for a `.bin` "
        "check `debuggers.<name>.flash_address`. If it does not fit, a retry cannot fix it.",
        SYNTHETIC_HOT_PLUG_RETRY,
        SYNTHETIC_UNDER_RESET,
        SYNTHETIC_UNCONFIRMED_FLASH,
        "Treat the image as indeterminate until a flash programs and verifies.",
    ],
    "do_not": [
        "Do not read this as a reset problem.",
        "Do not grant `allow_mass_erase`.",
        "Do not take the error words, or one successful retry, as having identified the cause.",
    ],
}
HOT_PLUG_STEP = 2


def synthetic_entry(*, append_to_hot_plug_step: str = "", append_to_fit_step: str = "", replace_step: tuple[str, str] | None = None) -> dict:
    entry = copy.deepcopy(SYNTHETIC_FLASH_FAILED_STLINK)
    steps = entry["remediation"]
    if replace_step:
        original, replacement = replace_step
        steps[steps.index(original)] = replacement
    if append_to_hot_plug_step:
        steps[HOT_PLUG_STEP] += " " + append_to_hot_plug_step
    if append_to_fit_step:
        steps[1] += " " + append_to_fit_step
    return entry


ACCEPTED_FLASH_FAILED_STLINK = {
    "decided_content": synthetic_entry(),
    "a_declined_under_reset_for_the_out_of_range_cause": synthetic_entry(
        append_to_fit_step="Do not switch to under_reset for an image outside flash: that recording was already made under reset."
    ),
    "under_reset_as_the_fallback_if_the_retry_does_not_work": synthetic_entry(
        replace_step=(
            SYNTHETIC_UNDER_RESET,
            SYNTHETIC_UNDER_RESET.replace(
                "If the image fits and the download failed under hot plug", "If the image fits under hot plug and the retry fails"
            ),
        )
    ),
}
REJECTED_FLASH_FAILED_STLINK = {
    "under_reset_and_retry_for_an_image_that_does_not_fit": synthetic_entry(
        append_to_hot_plug_step="If the image does not fit flash, switch to under_reset and retry."
    ),
    "under_reset_and_retry_for_an_image_outside_flash": synthetic_entry(
        append_to_hot_plug_step="For an image outside flash, switch to under_reset and retry without checking the address."
    ),
    "an_unconditional_under_reset_retry": synthetic_entry(
        replace_step=(SYNTHETIC_HOT_PLUG_RETRY, "Set `debuggers.<name>.connect_mode` to `under_reset` and retry the flash.")
    ),
    "an_unrelated_negation_beside_under_reset_and_retry_for_an_image_outside_flash": synthetic_entry(
        append_to_hot_plug_step="Do not use a different image, but for an image outside flash switch to under_reset and retry."
    ),
    "another_retry_after_a_quarantine_refusal": synthetic_entry(
        replace_step=(
            SYNTHETIC_HOT_PLUG_RETRY,
            SYNTHETIC_HOT_PLUG_RETRY.replace("Do not retry again.", "Retry again."),
        )
    ),
    "an_unqualified_h533_fix_claim": synthetic_entry(
        replace_step=(
            SYNTHETIC_UNDER_RESET,
            SYNTHETIC_UNDER_RESET + " Do not change the artifact, but `under_reset` is a measured fix for the H533 download failure.",
        )
    ),
    "a_wrapper_in_the_unconfirmed_flash_step": synthetic_entry(
        replace_step=(SYNTHETIC_UNCONFIRMED_FLASH, SYNTHETIC_UNCONFIRMED_FLASH.replace("not a wrapper", "or a wrapper")),
    ),
}


def test_the_flash_failed_stlink_content_check_accepts_advice_true_for_both_causes(tmp_path: Path) -> None:
    def check_row(_workspace, _patch, name: str) -> None:
        the_flash_failed_stlink_steps_hold_for_both_recorded_causes(ACCEPTED_FLASH_FAILED_STLINK[name])

    rows = parameter_rows(sorted(ACCEPTED_FLASH_FAILED_STLINK))
    check_parameter_rows(tmp_path, rows, check_row)


def test_the_flash_failed_stlink_content_check_refuses_advice_the_out_of_range_recording_contradicts(tmp_path: Path) -> None:
    def check_row(_workspace, _patch, name: str) -> None:
        with pytest.raises(AssertionError):
            the_flash_failed_stlink_steps_hold_for_both_recorded_causes(REJECTED_FLASH_FAILED_STLINK[name])

    rows = parameter_rows(sorted(REJECTED_FLASH_FAILED_STLINK))
    check_parameter_rows(tmp_path, rows, check_row)


def test_each_bucket_the_catalogue_left_unanswered_has_its_own_backend_scoped_entry(tmp_path: Path) -> None:
    """A refusal that names a bucket and hands over no next step is the gap this closes.

    Non-empty is the first half; the second is that the steps are about this
    tool and this operation, because the reason the entries are scoped at all
    is that a generic answer for `verify_failed` could name neither tool's own
    verify. The subjects each entry has to cover are the ones the issue's
    decision names for it, so an entry that reads well and answers a different
    question fails here rather than shipping.

    The prose is what those checks read, and the key fields are excluded from
    it on purpose: `verify_failed` contains `verify` and `memory_read_failed`
    contains `read`, so an operation checked against the serialized entry would
    be satisfied by the `error_type` the line above already pinned and could
    never fail.
    """

    def check_row(_workspace, _patch, bucket: str, backend_name: str, tool_name: str, operation: str, subjects: tuple[str, ...]) -> None:
        key = f"{bucket}:{backend_name}"

        fields = remediation_fields(bucket, backend_name)
        if not fields.get("remediation"):
            raise AssertionError(f"the catalogue hands {key} no remediation")
        assert key in ERROR_CATALOGUE, sorted(ERROR_CATALOGUE)
        entry = catalogue_entry(key)
        assert entry["error_type"] == bucket, entry
        assert entry["scope"] == backend_name, entry
        assert entry["meaning"].strip(), entry
        said = json.dumps([entry["meaning"], entry["remediation"], entry.get("do_not", [])])
        assert tool_name in said, said
        assert operation in said.lower(), (operation, said)
        for subject in subjects:
            assert subject in said.lower(), (subject, said)
        # The nearest neighbour in the other direction: the same backend's
        # `flash_erase_failed`, which is the entry an implementer would most
        # plausibly copy. Its steps are about an erase the device refused, so an
        # entry that repeated them would answer a different failure under this name.
        erase = remediation_fields("flash_erase_failed", backend_name)
        assert erase.get("remediation"), backend_name
        assert fields["remediation"] != erase["remediation"], key
        content_check = ENTRY_CONTENT_CHECKS.get(key)
        if content_check is not None:
            content_check(entry)

    rows = parameter_rows(OWED_SCOPED_ENTRIES, multiple=True, ids=[f"{row[0]}-{row[1]}" for row in OWED_SCOPED_ENTRIES])
    check_parameter_rows(tmp_path, rows, check_row)


SHARED_BUCKETS = {"verify_failed": ("stlink", "pyocd"), "flash_failed": ("pyocd", "openocd", "stlink")}


@pytest.mark.parametrize("bucket", sorted(SHARED_BUCKETS))
def test_the_two_backends_that_share_a_bucket_do_not_share_its_steps(bucket: str) -> None:
    """Scoping is the point: two entries under one bucket that said the same thing would be the generic entry again.

    The steps are what has to differ, and only the steps. Nothing decides that
    two backends may not warn against the same thing, and the three
    `flash_erase_failed` entries show `do_not` lists across backends legitimately
    opening with one sentence, so a check over `do_not` would be a gate this
    design never asked for. A bucket three backends answer is held pair by
    pair, so no two of them say the same thing.
    """
    fields: dict[str, dict] = {}
    for backend_name in SHARED_BUCKETS[bucket]:
        fields[backend_name] = remediation_fields(bucket, backend_name)
        if not fields[backend_name].get("remediation"):
            raise AssertionError(f"the catalogue hands {bucket}:{backend_name} no remediation")

    for first_backend, second_backend in itertools.combinations(SHARED_BUCKETS[bucket], 2):
        assert fields[first_backend]["remediation"] != fields[second_backend]["remediation"], (bucket, first_backend, second_backend)


SILENT_PAIRS = [
    ("verify_failed", "openocd"),
    ("memory_read_failed", "stlink"),
    ("memory_read_failed", "openocd"),
]


def test_a_bucket_on_a_backend_the_catalogue_does_not_name_stays_silent(tmp_path: Path) -> None:
    """The neighbour that must not move: writing five entries is not writing fifteen.

    Each of these pairs is a bucket a backend can produce and for which nobody
    has written the tool's own steps. Silence is what a result carries there
    today, and silence is better than another backend's advice arriving under a
    generic name: an operator whose OpenOCD verify failed must not be told about
    STM32CubeProgrammer's connect mode.
    """

    def check_row(_workspace, _patch, bucket: str, backend_name: str) -> None:
        assert f"{bucket}:{backend_name}" not in ERROR_CATALOGUE, sorted(ERROR_CATALOGUE)
        assert remediation_fields(bucket, backend_name) == {}, (bucket, backend_name)

    rows = parameter_rows(SILENT_PAIRS, multiple=True, ids=[f"{row[0]}-{row[1]}" for row in SILENT_PAIRS])
    check_parameter_rows(tmp_path, rows, check_row)


def test_the_three_buckets_grow_no_unscoped_entry(tmp_path: Path) -> None:
    """`flash_erase_failed`'s convention, which these follow: scoped entries and no generic one.

    An unscoped entry would be reached by every backend that has no scoped one,
    which is the fallback `lookup_remedy` performs, so adding one would answer
    the silent pairs above with advice nobody wrote for them.
    """

    def check_row(_workspace, _patch, bucket: str) -> None:
        assert {key for key in ERROR_CATALOGUE if key.partition(":")[0] == "flash_erase_failed"} == {
            "flash_erase_failed:stlink",
            "flash_erase_failed:openocd",
            "flash_erase_failed:pyocd",
        }
        assert bucket not in ERROR_CATALOGUE, bucket
        assert remediation_fields(bucket) == {}, bucket

    rows = parameter_rows(["verify_failed", "flash_failed", "memory_read_failed"])
    check_parameter_rows(tmp_path, rows, check_row)


# The two transcripts the row table already plays for these pairs, driven here
# for the one thing the row table cannot assert while the catalogue is silent:
# that the refusal reaching the operator carries this backend's steps and not an
# empty field. STM32CubeProgrammer's failed verify is driven the same way, on its
# recording, by test_stlink_reads_cubes_recorded_data_mismatch_as_a_failed_verify
# (#738).
#
# The OpenOCD row replays the transcript
# `test_a_flash_that_failed_without_reaching_its_marker_is_flash_failed` owns, so
# a change to `** Programming Failed **` or to the rule that reads it has two
# call sites in this file and not one.
SCOPED_REMEDIATION_ROWS = [
    ("pyocd", "", pyocd_recording("pyocd_flash_bin_outside_flash")["stderr"], "flash_failed", "pyOCD"),
    ("openocd", f"{PROGRAMMING_FAILED}\n", "Error: failed to write memory at 0x08000000\n", "flash_failed", "OpenOCD"),
]


@pytest.mark.parametrize(
    ("backend_name", "stdout", "stderr", "error_type", "tool_name"),
    SCOPED_REMEDIATION_ROWS,
    ids=[f"{row[0]}-{row[3]}" for row in SCOPED_REMEDIATION_ROWS],
)
def test_a_failed_verify_or_flash_hands_the_operator_that_tools_own_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend_name: str, stdout: str, stderr: str, error_type: str, tool_name: str) -> None:
    """The whole point of the entries, seen where an operator meets them: on the refusal itself."""
    play_transcript(monkeypatch, stdout=stdout, stderr=stderr, returncode=1)
    config = config_for(tmp_path, backend_name, FAKE_TRANSCRIPT)

    result = call(config, "flash_firmware", {"image_path": "build/firmware.elf"})

    assert result["ok"] is False, result
    assert result["error_type"] == error_type, result
    assert result.get("remediation"), result
    assert result["remediation"] == remediation_fields(error_type, backend_name)["remediation"], result["remediation"]
    assert any(tool_name in step for step in result["remediation"]), result["remediation"]
    # The scoped entry is what arrives, not the fallback: there is no unscoped
    # entry for these buckets, and a result carrying one would mean somebody
    # wrote the generic entry this design decided against.
    assert remediation_fields(error_type) == {}, error_type


# The two recorded failed downloads (#743): a raw binary past the end of a
# NUCLEO-F446RE's flash under reset, and a valid image on a NUCLEO-H533RE whose
# core was running from the flash being written under hot plug. They print the
# same `Error:` lines, so one entry answers both, and both are driven here
# through the product rather than one standing in for the other. The name is
# looked up inside the test, so a fixture without it fails this test alone.
CUBE_DOWNLOAD_FAILURES = ["flash_bin_outside_flash", "flash_elf_hotplug_core_running_from_flash"]


@pytest.mark.parametrize("name", CUBE_DOWNLOAD_FAILURES, ids=CUBE_DOWNLOAD_FAILURES)
def test_a_failed_cubeprogrammer_download_hands_the_operator_its_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Each recorded failed download is `flash_failed`, leaves the effect unconfirmed, and carries the stlink steps."""
    transcript = cube_failure_recording(name)
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)
    assert STLinkBackend(config)._classify_output(transcript["stdout"] + transcript["stderr"], "flash_firmware") == "flash_failed"
    play_transcript(monkeypatch, stdout=transcript["stdout"], stderr=transcript["stderr"], returncode=transcript["returncode"])

    result = call(config, "flash_firmware", {"image_path": "build/firmware.elf"})

    assert result["ok"] is False, result
    assert result["backend_error_type"] == "flash_failed", result
    assert result["error_type"] == "flash_failed", result
    assert result["programmer_output"]["stdout"] == transcript["stdout"], result["programmer_output"]
    assert_effect_unconfirmed(result)
    steps = remediation_fields("flash_failed", "stlink").get("remediation")
    if not steps or result.get("remediation") != steps:
        raise AssertionError(f"a failed STM32CubeProgrammer download ({name}) reached the operator without the flash_failed:stlink steps")
    assert any("STM32CubeProgrammer" in step for step in steps), steps
    assert remediation_fields("flash_failed") == {}


def test_an_exit_zero_flash_without_verification_hands_the_operator_the_stlink_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)
    play_transcript(monkeypatch, stdout="Download in Progress:\n\nFile download complete\n", returncode=0)

    result = call(config, "flash_firmware", {"image_path": "build/firmware.elf"})

    assert result["backend_error_type"] == "flash_unconfirmed", result
    assert result["error_type"] == "flash_failed", result
    steps = remediation_fields("flash_failed", "stlink").get("remediation")
    assert steps and result.get("remediation") == steps, result


# pyOCD's own defaults for the two options the `flash_failed:pyocd` steps put to
# the tool, each out of a recording rather than out of memory: the erase method
# as `pyocd flash --help` documents it, and the clock as `pyocd json --features`
# lists it, because the help names no default for `--frequency`. The backend
# passes neither option, so a step that offers a default back as the thing to
# try asks a question the failed run has already answered (#516).
FLASH_TOOL_HELP_RECORDINGS = FIXTURES / "flash_tool_help_recordings.json"
PYOCD_OPTION_DEFAULTS_RECORDING = FIXTURES / "pyocd_option_defaults_recording.json"


def pyocd_hertz(value: str) -> int:
    """pyOCD's grammar for `--frequency` as its recorded help states it: `1000`, `2.5khz`, `10m`."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([km]?)(?:hz)?", value.strip().lower())
    assert match, value
    return int(float(match.group(1)) * {"": 1, "k": 1_000, "m": 1_000_000}[match.group(2)])


def hertz_as_written(hertz: int) -> str:
    """A clock the way the catalogue's sentences write one: 1000000 as `1 MHz`, 400000 as `400 kHz`."""
    for factor, unit in ((1_000_000, "MHz"), (1_000, "kHz")):
        if hertz % factor == 0:
            return f"{hertz // factor} {unit}"
    return f"{hertz} Hz"


def test_the_erase_method_the_pyocd_flash_steps_offer_is_not_pyocds_recorded_default() -> None:
    """An erase method offered "against the default" has to be something other than the default."""
    recorded = json.loads(FLASH_TOOL_HELP_RECORDINGS.read_text(encoding="utf-8"))["tools"]["pyocd"]
    assert recorded["version"] == "0.45.1", recorded["version"]
    documented = re.search(r"Choose flash erase method\.\s+Default is (\w+)\.", recorded["help"])
    assert documented, recorded["help"]
    steps = " ".join(remediation_fields("flash_failed", "pyocd")["remediation"])
    offered = set(re.findall(r"--erase (\w+)", steps))

    assert documented.group(1) not in offered, (documented.group(1), offered)


def test_the_clock_the_pyocd_flash_steps_offer_as_slower_is_below_pyocds_recorded_default() -> None:
    """A clock offered as "a slower SWD clock" has to be slower than the one the run already used."""
    recorded = json.loads(PYOCD_OPTION_DEFAULTS_RECORDING.read_text(encoding="utf-8"))
    assert recorded["version"] == "0.45.1", recorded["version"]
    (frequency,) = [option for option in recorded["output"]["options"] if option["name"] == "frequency"]
    steps = " ".join(remediation_fields("flash_failed", "pyocd")["remediation"])
    offered = re.findall(r"--frequency ([0-9][0-9.]*[kKmM]?(?:[hH][zZ])?)", steps)

    assert offered, steps
    for value in offered:
        assert pyocd_hertz(value) < frequency["default"], (value, pyocd_hertz(value), frequency["default"])

    # The sentence names the clock the failed run used, so it has to be the
    # recorded default: a re-recording that finds another one fails here rather
    # than leaving the sentence stale.
    named = f"default of {hertz_as_written(frequency['default'])}"
    assert named in steps, (named, steps)


# The two shapes a pyOCD read fails in, both classified `memory_read_failed` and
# both reaching for one entry. The first is the commander reporting the read
# failed; the second is a run that exited 0 and left no file holding the window
# that was asked for, which is a failed read that did reach the target. One
# entry answers both, so the steps have to be about a read that could not be
# taken rather than about the words of one transcript.
PYOCD_READ_FAILURE_SHAPES = [
    (FAKE_PYOCD_READ_FAILED, "Error: memory transfer failed"),
    (FAKE_PYOCD_SILENT_READ, "pyOCD reported a completed run but left no file holding the requested bytes."),
]


@pytest.mark.parametrize(("executable", "evidence"), PYOCD_READ_FAILURE_SHAPES, ids=["commander-reported-failed", "completed-run-left-no-bytes"])
def test_a_failed_pyocd_read_hands_the_operator_the_read_steps(tmp_path: Path, executable: Path, evidence: str) -> None:
    """The third bucket, through the two paths that can produce it: a read against a flashed ELF.

    The first row drives the flow
    `test_a_pyocd_read_the_commander_reported_failed_is_memory_read_failed`
    already owns, for the assertions that test cannot make while the catalogue is
    silent; the second is the shape `tests/test_debug_sessions.py` pins, and it
    is here because it receives the same steps the moment the entry exists and
    nothing else says the wording fits it.
    """
    service = read_service(tmp_path, executable)
    try:
        assert service.call("flash_firmware", {"image_path": "build/app.elf"})["ok"] is True
        value = service.call("debug_symbol_value", {"symbol": "boot_counter"})
    finally:
        service.close()

    assert value["ok"] is False, value
    assert value["error_type"] == "memory_read_failed", value
    assert evidence in json.dumps(value), value
    assert value.get("remediation"), value
    assert value["remediation"] == remediation_fields("memory_read_failed", "pyocd")["remediation"], value["remediation"]
    assert any("pyOCD" in step for step in value["remediation"]), value["remediation"]


def test_a_read_that_never_left_this_host_carries_the_same_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The shape of this bucket the entry opens by naming, and the one that answered with nothing.

    A read whose private staging file cannot be created is `memory_read_failed`
    like the two above, and it is the shape the entry's first step is written
    for: it tells the reader that this summary is about the host's temporary
    directory rather than about the board, so that a caller does not go looking
    at a probe that was never opened. That step is unreachable on the one result
    it is about unless this branch merges the bucket's steps as the branches
    that go through the classifier do.
    """
    import tempfile as tempfile_module

    real_mkdtemp = tempfile_module.mkdtemp

    def refuse_the_read_staging_directory(*args: object, **kwargs: object):
        if kwargs.get("prefix") == "agentic-hil-pyocd-read-":
            raise OSError("no space left on device")
        return real_mkdtemp(*args, **kwargs)

    service = read_service(tmp_path, FAKE_PYOCD_READ_FAILED)
    try:
        assert service.call("flash_firmware", {"image_path": "build/app.elf"})["ok"] is True
        monkeypatch.setattr(tempfile_module, "mkdtemp", refuse_the_read_staging_directory)
        value = service.call("debug_symbol_value", {"symbol": "boot_counter"})
    finally:
        service.close()

    assert value["ok"] is False, value
    assert value["error_type"] == "memory_read_failed", value
    assert value["summary"] == "The private file this read needs could not be created.", value
    # The half that must not move with it: nothing was sent, so the promise that
    # the board is exactly as the flash left it stands.
    assert value["target_contacted"] is False, value
    assert value["remediation"] == remediation_fields("memory_read_failed", "pyocd")["remediation"], value.get("remediation")
    assert any(value["summary"] in step for step in value["remediation"]), value["remediation"]


# ---------------------------------------------------------------------------
# The five `memory_read_failed` results the other two backends build by hand.
#
# #516 wrote the read bucket its first entry, `memory_read_failed:pyocd`, and
# that backend merges it where each result is built, including the three it
# assembles by hand rather than reads out of a transcript. The GDB session
# backend and the ST-Link backend build the same bucket in five more places and
# none of them asks the catalogue: the response GDB refuses, the contents that
# do not parse, the read that comes back short, the read whose private staging
# file could not be created, and the run STM32CubeProgrammer confirmed that left
# no parseable Intel HEX covering the requested bytes. Nothing is missing on
# screen today only because `memory_read_failed:openocd` and
# `memory_read_failed:stlink` have no entry; the day either is written it would
# arrive on every result the classifier builds and on none of these five (#521).
#
# Whether those two entries get written is a separate decision about each tool's
# own investigation, so none is added here and the silence #516 pinned stands.
# Each test plants an entry for the duration of the test instead and reads it
# back off the result, which is exactly what the result path has to do the
# moment a real entry exists, and the silence without a planted entry is pinned
# beside it so writing this merge cannot invent advice nobody wrote.

# The planted entries. Their words say nothing about a read on purpose: what is
# under test is that whatever the catalogue holds for this bucket on this
# backend reaches the result, and a step that read like real advice would let a
# hand-copied sentence pass for the lookup.
PLANTED_READ_ENTRY = ErrorRemedy(
    meaning="Planted for one test: what this backend's failed read would mean.",
    remediation=("Planted first step for the read bucket.", "Planted second step for the read bucket."),
    do_not=("Planted step this backend's failed read must not be answered with.",),
)
# The timeout keeps its own error_type, so it has to reach its own entry: a
# merge that handed every shape of this branch the read bucket's steps would
# tell an operator whose command never came back what to do about a read the
# target refused. No `do_not`, so a result carrying one is the read entry.
PLANTED_TIMEOUT_ENTRY = ErrorRemedy(
    meaning="Planted for one test: what a GDB/MI command that did not answer would mean.",
    remediation=("Planted first step for the timeout bucket.",),
)
# The fake GDB answers a hang by never replying, so the read waits out this cap
# rather than the configured `timeout_s`. Two seconds for the reason
# test_debug_sessions gives its own cap: on a loaded machine a tighter one times
# out a healthy round trip and the test reports the wrong shape.
MEMORY_READ_TIMEOUT_CAP_S = 2.0
# The fake GDB answer each session shape is driven by, and the tool the read is
# driven through. `_read_memory_bytes` has two callers, and the merge belongs
# where the result is built rather than in either of them, so one shape is driven
# through the dump as well: an implementation that merged in `symbol_value` alone
# would leave `debug_dump_symbol_ihex` with exactly the gap this pins.
GDB_READ_CASES = {
    "gdb-refused": ("memory_read_refused", "debug_symbol_value"),
    "gdb-refused-dump": ("memory_read_refused", "debug_dump_symbol_ihex"),
    "gdb-unparsable-contents": ("memory_read_without_contents", "debug_symbol_value"),
    "gdb-short-read": ("memory_read_short", "debug_symbol_value"),
}
# The output the dump would have written, had the read it needs come back. The
# file is asserted absent: a read that failed writes nothing.
DUMP_OUTPUT_PATH = "build/symbol.hex"


def gdb_read_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, behavior: str, tool: str = "debug_symbol_value") -> dict:
    """One failed read over a session, on the fake GDB's answer named by `behavior`."""
    if behavior == "memory_read_hangs":
        # Only the hang waits this cap out. The other answers come straight back,
        # and shortening their margin on a loaded machine would buy a flake for
        # nothing.
        monkeypatch.setattr("agentic_hil.backends.gdbdebug.GDB_COMMAND_TIMEOUT_CAP_S", MEMORY_READ_TIMEOUT_CAP_S)
    arguments: dict = {"symbol": "boot_counter"}
    if tool == "debug_dump_symbol_ihex":
        arguments["output_path"] = DUMP_OUTPUT_PATH
    service = debug_service(tmp_path, fake_gdb_behavior=behavior)
    try:
        assert service.call("debug_start_session", {"image_path": "build/app.elf", "mode": "load", "timeout_s": START_TIMEOUT_S})["ok"] is True
        value = answered_within(60.0, lambda: service.call(tool, arguments))
        if tool == "debug_dump_symbol_ihex":
            assert not (tmp_path / DUMP_OUTPUT_PATH).exists(), "the dump wrote a file for a read that failed"
    finally:
        closing = answered_within(60.0, lambda: closed_reporting_its_own_failure(service))
    # Unchanged by any of this: a session command that failed leaves where the
    # target stopped unproven, so the close refuses to call it settled.
    assert isinstance(closing, RuntimeError), f"closing a session whose read failed answered {closing!r}"
    return value


def stlink_read_service(tmp_path: Path, executable: Path = FAKE_STLINK) -> AgenticHILToolService:
    """An ST-Link bench whose reads resolve their symbol against the ELF a flash put on the board."""
    config_path = write_config(tmp_path, debugger_type="stlink", debugger_executable=executable, gdb_executable=FAKE_GDB)
    elf_path = tmp_path / "build" / "app.elf"
    elf_path.parent.mkdir(parents=True, exist_ok=True)
    elf_path.write_bytes(b"\x7fELF" + b"\x00" * 12)
    return AgenticHILToolService(load_config(str(config_path)))


def stlink_read_without_a_staging_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """The read this host would not give a private file to, so nothing was sent."""
    real_mkdtemp = tempfile.mkdtemp

    def refuse_the_read_staging_directory(*args: object, **kwargs: object):
        if kwargs.get("prefix") == "agentic-hil-symbol-value-":
            raise OSError("no space left on device")
        return real_mkdtemp(*args, **kwargs)

    service = stlink_read_service(tmp_path)
    try:
        assert service.call("flash_firmware", {"image_path": "build/app.elf"})["ok"] is True
        monkeypatch.setattr(tempfile, "mkdtemp", refuse_the_read_staging_directory)
        return service.call("debug_symbol_value", {"symbol": "boot_counter"})
    finally:
        service.close()


def stlink_read_without_parseable_hex(tmp_path: Path) -> dict:
    """The confirmed read whose file does not cover the window that was asked for."""
    service = stlink_read_service(tmp_path, FAKE_STLINK_SHORT_READ)
    try:
        assert service.call("flash_firmware", {"image_path": "build/app.elf"})["ok"] is True
        return service.call("debug_symbol_value", {"symbol": "boot_counter"})
    finally:
        service.close()


def drive_hand_built_read_failure(case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    if case == "stlink-staging-file":
        return stlink_read_without_a_staging_file(tmp_path, monkeypatch)
    if case == "stlink-no-parseable-hex":
        return stlink_read_without_parseable_hex(tmp_path)
    behavior, tool = GDB_READ_CASES[case]
    return gdb_read_failure(tmp_path, monkeypatch, behavior, tool)


# (case, the backend the result names, its summary, its `target_contacted`). The
# summary is the result's own and is asserted unchanged in both directions,
# because the merge may add fields to these results and may move nothing else.
# `target_contacted` is None where the result does not carry the field: the
# session backend's reads answer that question through the session and the
# incident they open, and this must not start answering it a second way.
HAND_BUILT_READ_FAILURES = [
    ("gdb-refused", "openocd", GDB_MEMORY_READ_REFUSAL, None),
    ("gdb-refused-dump", "openocd", GDB_MEMORY_READ_REFUSAL, None),
    ("gdb-unparsable-contents", "openocd", "GDB returned unparsable memory contents.", None),
    ("gdb-short-read", "openocd", "GDB returned fewer memory bytes than requested.", None),
    ("stlink-staging-file", "stlink", "The private file this read needs could not be created.", False),
    ("stlink-no-parseable-hex", "stlink", "STM32CubeProgrammer confirmed the read but left no parseable Intel HEX covering the requested bytes.", True),
]


def test_a_hand_built_read_failure_carries_the_entry_its_backend_has(tmp_path: Path) -> None:
    """The gap: an entry for this backend's read bucket reaches every other result and none of these.

    The entry is planted for the duration of the test rather than written into
    the catalogue, because whether these two backends get real steps is a
    separate decision about each tool's own investigation. What is decided is
    that the lookup happens where the result is built, so an entry arrives the
    moment one exists.

    `do_not` is asserted with the steps: the merge is the catalogue's whole
    answer for this bucket, and a merge that carried only `remediation` would
    drop the wrong fix an entry names on purpose.
    """

    def check_row(tmp_path, monkeypatch, case: str, backend_name: str, summary: str, target_contacted: bool | None) -> None:
        monkeypatch.setitem(ERROR_CATALOGUE, f"memory_read_failed:{backend_name}", PLANTED_READ_ENTRY)

        result = drive_hand_built_read_failure(case, tmp_path, monkeypatch)

        assert result["ok"] is False, result
        assert result["error_type"] == "memory_read_failed", result
        assert result["summary"] == summary, result
        assert result.get("target_contacted") is target_contacted, result
        assert result.get("remediation") == list(PLANTED_READ_ENTRY.remediation), result.get("remediation")
        assert result.get("do_not") == list(PLANTED_READ_ENTRY.do_not), result.get("do_not")
        # The lookup and not a copy: what arrives is what the catalogue answers for
        # this bucket on this backend, through the same scoped lookup every other
        # result on this path already goes through.
        assert result["remediation"] == remediation_fields("memory_read_failed", backend_name)["remediation"], result["remediation"]

    rows = parameter_rows(HAND_BUILT_READ_FAILURES, multiple=True, ids=[row[0] for row in HAND_BUILT_READ_FAILURES])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_hand_built_read_failure_stays_silent_while_its_backend_has_no_entry(tmp_path: Path) -> None:
    """The neighbour that must not move, on the result rather than on the lookup.

    #516 pins that `remediation_fields` answers nothing for a bucket on a
    backend nobody has written for. This is the same silence where an operator
    would meet it: writing the merge must not put another tool's advice on these
    five under a generic name, and it must add no empty field either.
    """

    def check_row(tmp_path, monkeypatch, case: str, backend_name: str, summary: str, target_contacted: bool | None) -> None:
        assert f"memory_read_failed:{backend_name}" not in ERROR_CATALOGUE, sorted(ERROR_CATALOGUE)

        result = drive_hand_built_read_failure(case, tmp_path, monkeypatch)

        assert result["ok"] is False, result
        assert result["error_type"] == "memory_read_failed", result
        assert result["summary"] == summary, result
        assert result.get("target_contacted") is target_contacted, result
        assert "remediation" not in result, result
        assert "do_not" not in result, result

    rows = parameter_rows(HAND_BUILT_READ_FAILURES, multiple=True, ids=[row[0] for row in HAND_BUILT_READ_FAILURES])
    check_parameter_rows(tmp_path, rows, check_row)


def test_a_read_that_timed_out_carries_the_timeout_entry_and_not_the_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The one shape of this branch that is not the read bucket, and keeps its own entry.

    `_read_memory_bytes` answers a GDB that did not reply at all with `timeout`
    and everything else it refused with `memory_read_failed`, and that split is
    what a caller reads to know whether waiting longer is the answer. So the
    merge is over the error_type the result actually carries: both entries are
    planted here, and the timeout result has to carry the timeout's steps and
    not the read's.
    """
    monkeypatch.setitem(ERROR_CATALOGUE, "memory_read_failed:openocd", PLANTED_READ_ENTRY)
    monkeypatch.setitem(ERROR_CATALOGUE, "timeout:openocd", PLANTED_TIMEOUT_ENTRY)

    value = gdb_read_failure(tmp_path, monkeypatch, "memory_read_hangs")

    assert value["ok"] is False, value
    assert value["error_type"] == "timeout", value
    assert value["summary"] == "GDB/MI command timed out.", value
    assert value.get("remediation") == list(PLANTED_TIMEOUT_ENTRY.remediation), value.get("remediation")
    # The read entry is the one carrying a `do_not`, so its absence is the
    # second half of the claim: the read bucket's advice did not arrive here.
    assert "do_not" not in value, value


def test_a_read_that_timed_out_carries_the_openocd_timeout_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The timeout's own entry, written by #644: the read GDB never answered carries OpenOCD's timeout steps.

    The neighbouring read bucket stays silent (above); what changed is that the
    timeout has an entry of its own now, and it is that entry, under the
    backend that ran the session, that arrives on the result.
    """
    advice = remediation_fields("timeout", "openocd")
    assert advice, "no catalogue entry answers timeout under openocd"

    value = gdb_read_failure(tmp_path, monkeypatch, "memory_read_hangs")

    assert value["ok"] is False, value
    assert value["error_type"] == "timeout", value
    assert value["summary"] == "GDB/MI command timed out.", value
    assert value.get("remediation") == advice["remediation"], value
    assert value.get("do_not") == advice.get("do_not"), value


# DEV_TARGET_CMD_ERR after OpenOCD probing in the committed direct stop cycles.
STLINK_TARGET_COMMAND_CYCLES = ((7, 8), (15, 16), (22, 23), (24, 25), (26, 27), (27, 28), (28, 29), (34, 35))
STLINK_TARGET_COMMAND_PHASES = (
    ("cli_after_openocd_open", "first-open"),
    ("cli_after_second_openocd_open", "second-open"),
)
STLINK_TARGET_COMMAND_DIAGNOSTIC = "Error: ST-LINK error (DEV_TARGET_CMD_ERR)"


def stlink_session_stop_cycles() -> list[dict]:
    path = FIXTURES / "st_link_gdbserver_7_14_0_linux_session_stops_recordings.json"
    return json.loads(path.read_text(encoding="utf-8"))["rounds"]["direct"]["scenarios"]["session_stops"]


def stlink_target_command_log(given_back: dict, phase: str) -> dict:
    return json.loads("\n".join(given_back[phase]["log"]))


def test_stlink_target_command_error_recorded_refusal(tmp_path: Path) -> None:
    """Replay each paired diagnostic without claiming the failed call never contacted the target."""

    def check_row(tmp_path, monkeypatch, index: int, cycle_number: int, phase: str) -> None:
        cycle = stlink_session_stop_cycles()[index]
        assert cycle["cycle"] == cycle_number
        recorded = stlink_target_command_log(cycle["given_back"], phase)
        assert "Error: Unable to get core ID\n" in recorded["stdout"]
        assert STLINK_TARGET_COMMAND_DIAGNOSTIC in recorded["stdout"].splitlines()
        assert recorded["returncode"] == 1
        assert recorded["timed_out"] is False
        assert recorded["stderr"] == ""
        play_transcript(monkeypatch, stdout=recorded["stdout"], stderr=recorded["stderr"], returncode=recorded["returncode"])
        config = config_for(tmp_path, "stlink", FAKE_TRANSCRIPT)

        result = call(config, "probe_target")

        if result.get("backend_error_type") != "target_command_error" or result.get("error_type") != "target_command_error":
            raise AssertionError("DEV_TARGET_CMD_ERR replay must classify as target_command_error")
        assert result["ok"] is False, result
        assert "target_contacted" not in result, result
        assert result["retry_safe"] is False, result
        for key in ("stdout", "stderr", "returncode"):
            assert result["programmer_output"][key] == recorded[key], result["programmer_output"]
        log = log_of(config, result)
        for key in ("stdout", "stderr", "returncode", "timed_out"):
            assert log[key] == recorded[key], log
        advice = remediation_fields("target_command_error", "stlink")
        assert result.get("remediation"), result
        assert result["remediation"] == advice["remediation"], result
        assert result.get("do_not") == advice.get("do_not"), result

    rows = parameter_rows([
        pytest.param(index, cycle, phase, id=f"cycle-{cycle:02d}-{suffix}")
        for index, cycle in STLINK_TARGET_COMMAND_CYCLES
        for phase, suffix in STLINK_TARGET_COMMAND_PHASES
    ], multiple=True)
    check_parameter_rows(tmp_path, rows, check_row)


def target_command_advice_clauses(steps: list[str]) -> list[str]:
    return [" ".join(clause.lower().split()) for step in steps for clause in re.split(r"(?<=[.;])\s+", step) if clause.strip()]


def test_stlink_target_command_error_guidance_matches_recorded_recovery() -> None:
    """The recorded recovery is evidence for the advice, not proof of contact during each refusal."""
    advice = remediation_fields("target_command_error", "stlink")
    if not advice.get("remediation"):
        raise AssertionError("DEV_TARGET_CMD_ERR recovery guidance is missing")

    cycles = stlink_session_stop_cycles()
    captured = []
    for index, cycle in enumerate(cycles):
        given_back = cycle.get("given_back", {})
        phases = [
            phase for phase, _suffix in STLINK_TARGET_COMMAND_PHASES
            if phase in given_back and STLINK_TARGET_COMMAND_DIAGNOSTIC in stlink_target_command_log(given_back, phase)["stdout"]
        ]
        if not phases:
            continue
        captured.append((index, cycle["cycle"]))
        assert phases == [phase for phase, _suffix in STLINK_TARGET_COMMAND_PHASES]
        for phase in phases:
            assert given_back[phase]["ok"] is False
            log = stlink_target_command_log(given_back, phase)
            assert log["returncode"] == 1
            assert log["timed_out"] is False
        for probe in ("openocd_probe_target", "openocd_probe_target_again"):
            assert given_back[probe]["ok"] is True
        assert given_back["openocd_reset_target"]["ok"] is False
        assert given_back["openocd_reset_target"]["error_type"] == "target_not_detected"
        for recovered in ("cli_after_openocd_reset", "start_after_openocd_reset", "stop_after_openocd_reset"):
            assert given_back[recovered]["ok"] is True
        assert given_back["stop_after_openocd_reset"]["safe_state_confirmed"] is True
    assert captured == list(STLINK_TARGET_COMMAND_CYCLES)

    entry = catalogue_entry("target_command_error:stlink")
    assert entry is not None
    assert entry["error_type"] == "target_command_error"
    assert entry["scope"] == "stlink"
    clauses = target_command_advice_clauses(entry["remediation"])
    wrong_fixes = target_command_advice_clauses(entry.get("do_not", []))
    assert any(
        "openocd" in clause and "reset_target" in clause
        and re.search(r"\brun\b", clause) and re.search(r"\b(same|this)\s+(physical\s+)?probe\b", clause)
        for clause in clauses
    ), entry
    assert any(
        "probe_target" in clause and "openocd" in clause
        and re.search(r"\b(alone|only|without.*reset)\b", clause)
        and re.search(r"\b(not|never|failed|unsuccessful|insufficient|cannot|didn't|doesn't)\b", clause)
        for clause in clauses + wrong_fixes
    ), entry
    assert any(
        "target_not_detected" in clause and "reset" in clause
        and re.search(r"\b(reported|returned|answered|failed|failure)\b", clause)
        for clause in clauses
    ), entry
    assert any(
        re.search(r"\b(st-link|stlink|cubeprogrammer|stm32_programmer_cli)\b", clause)
        and re.search(r"\b(after|following|subsequent|then)\b", clause)
        and re.search(r"\b(successful|succeeded|successfully|confirmed|worked|detected|recovered)\b", clause)
        for clause in clauses
    ), entry
    assert any(re.search(r"\b(recorded|observed|captured)\b", clause) for clause in clauses), entry
    assert any(
        re.search(r"\b(retry|retries|retrying|repeat|repeating)\b", clause)
        and re.search(r"\b(unchanged|same|identical)\b", clause)
        for clause in wrong_fixes
    ), entry
    assert any(re.search(r"\b(lease|quarantine|quarantined|recovery)\b", clause) for clause in clauses), entry
    for clause in clauses + wrong_fixes:
        assert not re.search(r"\b(always|guaranteed|guarantees)\b", clause), clause
        if "usb" in clause and re.search(r"reconnect|replug|unplug", clause):
            assert re.search(r"(?:not|never|wasn't|was not|has not been)\s+(?:been\s+)?(?:measured|tested|verified|recorded)", clause), clause
