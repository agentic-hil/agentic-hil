"""Replay genuine STM32CubeProgrammer flash results captured on the bench."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FAKE_STLINK, write_config

from agentic_hil.backends import stlink
from agentic_hil.backends.common import CompletedCommand
from agentic_hil.backends.stlink import STLinkBackend
from agentic_hil.config import load_config

FIXTURE = Path(__file__).parent / "fixtures" / "stm32cubeprogrammer_2_23_0_nucleo_f446re_flash_recordings.json"
RECORDINGS = json.loads(FIXTURE.read_text(encoding="utf-8"))["recordings"]


def _cubeprogrammer(tmp_path: Path) -> STLinkBackend:
    config_path = write_config(tmp_path, debugger_type="stlink", debugger_executable=FAKE_STLINK, probe_id="recorded-probe")
    return STLinkBackend(load_config(str(config_path)))


def _cubeprogrammer_answering(monkeypatch: pytest.MonkeyPatch, artifact_path: Path, recording: dict) -> None:
    def replay(command: list[str], cwd: str, timeout_seconds: float) -> CompletedCommand:
        assert "mode=HOTPLUG" in command
        assert command[command.index("-w") + 1] == str(artifact_path)
        return CompletedCommand(
            stdout=recording["stdout"],
            stderr=recording["stderr"],
            returncode=recording["returncode"],
            timed_out=False,
            not_found=False,
        )

    monkeypatch.setattr(stlink, "spawn_command", replay)


def _backend(tmp_path: Path, monkeypatch, recording_name: str) -> tuple[STLinkBackend, Path]:
    backend = _cubeprogrammer(tmp_path)
    artifact_path = tmp_path / "build" / "nucleo-f446re_demo.elf"
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_bytes(b"recorded demo image")
    _cubeprogrammer_answering(monkeypatch, artifact_path, RECORDINGS[recording_name])
    return backend, artifact_path


def test_real_cubeprogrammer_sector_erase_refusal_is_classified_and_preserved(tmp_path: Path, monkeypatch) -> None:
    recording = RECORDINGS["flash_erase_refused"]
    backend, artifact_path = _backend(tmp_path, monkeypatch, "flash_erase_refused")

    result = backend.flash_firmware({"resolved_path": str(artifact_path), "path": "build/nucleo-f446re_demo.elf"}, reset_after_flash=True)

    assert result["ok"] is False, result
    assert result["error_type"] == "flash_erase_failed", result
    assert result["backend_error_type"] == "flash_erase_failed", result
    assert result["summary"] == recording["summary"], result
    assert result["programmer_output"] == {
        "returncode": recording["returncode"],
        "stdout": recording["stdout"],
        "stderr": recording["stderr"],
    }
    assert result["erase_abort_point"]["reading"] == "erase_refused_effect_unconfirmed"
    assert result["verify"] is True
    assert result["reset_after_flash"] is True


def test_real_cubeprogrammer_recovery_retry_requires_verified_flash_and_reset(tmp_path: Path, monkeypatch) -> None:
    recording = RECORDINGS["flash_recovery_succeeded"]
    backend, artifact_path = _backend(tmp_path, monkeypatch, "flash_recovery_succeeded")

    result = backend.flash_firmware({"resolved_path": str(artifact_path), "path": "build/nucleo-f446re_demo.elf"}, reset_after_flash=True)

    assert result["ok"] is True, result
    assert result["success_confirmed"] is True, result
    assert result["operation_result"]["confirmed"] is True
    assert "Download verified successfully" in result["operation_result"]["matched_success_text"]
    assert result["summary"] == recording["summary"]
    assert result["verify"] is True
    assert result["reset_after_flash"] is True
    assert recording["cleanup_required"] is False
    assert recording["quarantined"] is False
    assert recording["side_effect_status"] == "committed"


def test_verified_flash_ignores_echoed_image_paths_and_basenames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _cubeprogrammer(tmp_path)
    recording = RECORDINGS["flash_recovery_succeeded"]
    original_name = "nucleo-f446re_demo.elf"
    names = ("firmware.elf", "firmware-failure.elf", "firmware-failed.elf", "firmware-error:.elf", "firmware-mismatch.elf")
    images = [tmp_path / "build" / name for name in names]
    images.append(tmp_path / "FAILURE" / "firmware.elf")

    verdicts = {}
    for image in images:
        name = image.name
        stdout = recording["stdout"].replace(original_name, name).replace(f"Opening and parsing file: {name}", f"Opening and parsing file: {image}")
        _cubeprogrammer_answering(monkeypatch, image, {**recording, "stdout": stdout})

        result = backend.flash_firmware({"resolved_path": str(image)}, reset_after_flash=True)
        verdicts[image] = (result.get("ok"), result.get("success_confirmed"), result.get("verify"), bool(result.get("backend_warnings")))

    if verdicts != dict.fromkeys(images, (True, True, True, False)):
        raise AssertionError(
            "CubeProgrammer must confirm the same verified flash for neutral, failure, failed, error: and mismatch image names "
            "and the echoed full path ending in FAILURE/firmware.elf"
        )


def test_flash_preserves_nonzero_exit_and_reports_the_real_erase_failure_line_naming_the_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _cubeprogrammer(tmp_path)
    image = tmp_path / "build" / "firmware-failure.elf"
    recording = RECORDINGS["flash_erase_refused"]
    diagnostic = f"Error: failed to erase memory while programming {image.name}"
    stdout = recording["stdout"].replace("nucleo-f446re_demo.elf", image.name).replace("Error: failed to erase memory", diagnostic)
    verdicts = {}
    for returncode in (0, recording["returncode"]):
        _cubeprogrammer_answering(monkeypatch, image, {**recording, "stdout": stdout, "returncode": returncode})

        result = backend.flash_firmware({"resolved_path": str(image)}, reset_after_flash=True)
        verdicts[returncode] = (result.get("ok"), result.get("error_type"), result.get("backend_error_type"), result.get("backend_error"))

    if verdicts != dict.fromkeys((0, 1), (False, "flash_erase_failed", "flash_erase_failed", diagnostic)):
        raise AssertionError("CubeProgrammer must preserve flash_erase_failed and report the original erase refusal in backend_error")


def test_zero_exit_flash_reports_generic_programming_failure_after_echoing_failure_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _cubeprogrammer(tmp_path)
    image = tmp_path / "build" / "firmware-failure.elf"
    diagnostic = "Programming failure at 0x08004000"
    stdout = f"Opening and parsing file: {image.name}\nMemory Programming ...\n  File          : {image.name}\n{diagnostic}\n"
    _cubeprogrammer_answering(monkeypatch, image, {"stdout": stdout, "stderr": "", "returncode": 0})

    result = backend.flash_firmware({"resolved_path": str(image)}, reset_after_flash=True)
    verdict = (result.get("ok"), result.get("error_type"), result.get("backend_error_type"), result.get("backend_error"))
    if verdict != (False, "debugger_error", "unknown_debugger_error", diagnostic):
        raise AssertionError(
            "After echoing firmware-failure.elf and exiting zero, CubeProgrammer must return ok=False, error_type=debugger_error, "
            "backend_error_type=unknown_debugger_error and backend_error='Programming failure at 0x08004000'"
        )
