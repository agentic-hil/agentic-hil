"""The plugin install gate says why a failed step failed, on stderr and in report.json."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from evals.install.plugin_gate import REPORT_PREFIX
from tools.test_plugin_install import main

PREREQUISITES = {"claude": "2.1.218 (Claude Code)", "python3": "Python 3.12.3"}
LAUNCH = {"command": "agentic-hil"}
FAILED_DETAIL = (
    "Traceback (most recent call last):\n"
    '  File "evals/install/plugin_gate.py", line 412, in run_cases\n'
    "    row = runner()\n"
    '  File "evals/install/plugin_gate.py", line 397, in first_install\n'
    "    require(not plugin_tools(init), message)\n"
    "AssertionError: the plugin's server listed tools beside the user-level server: ['plugin-tool']"
)
RUN_DIAGNOSTIC = "plugin-gate fixture: the bundled launcher printed nothing before its first answer"
BUILD_OUTPUT = (
    "Step 7/9 : COPY plugin-bundle /opt/plugin-marketplace\n"
    " ---> Using cache\n"
    "failed to solve: plugin-bundle is missing from the build context\n"
)
BUILD_END = "failed to solve: plugin-bundle is missing from the build context"


def require(condition: object, message: str) -> None:
    """Fail with exactly `message`, so a declared expected failure carries no rewritten assertion text."""
    if not condition:
        raise AssertionError(message)


def fake_engine(directory: Path, *, build: tuple[str, int], run: tuple[str, int]) -> Path:
    """An engine that answers `build` and `run` with the given output and exit status, and succeeds for `rm`.

    It is a real process, so the tool's own logs of the two steps are what the test reads. Its name is not
    "docker", so the tool does not ask it for an OS. The launcher is a shell script on POSIX and a batch file
    on Windows, because an interpreter path with a space in it cannot be a shebang.
    """
    directory.mkdir(parents=True, exist_ok=True)
    answers = json.dumps({"build": list(build), "run": list(run)})
    script = directory / "fake-engine-impl.py"
    script.write_text(
        "import sys\n"
        f"ANSWERS = {answers}\n"
        "text, code = ANSWERS.get(sys.argv[1], ['', 0])\n"
        "sys.stdout.write(text)\n"
        "raise SystemExit(code)\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        launcher = directory / "fake-engine.bat"
        launcher.write_text(f'@echo off\n"{sys.executable}" "{script}" %*\nexit /b %ERRORLEVEL%\n', encoding="utf-8")
    else:
        launcher = directory / "fake-engine"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
    return launcher


def passing_report() -> dict:
    return {
        "ok": True,
        "prerequisites": PREREQUISITES,
        "launch": LAUNCH,
        "cases": [
            {"name": "plugin-first-install", "status": "passed", "seconds": 3.42},
            {"name": "plugin-over-user-install", "status": "passed", "seconds": 4.07},
        ],
    }


def failing_report() -> dict:
    report = passing_report()
    report["ok"] = False
    report["cases"][0] = {"name": "plugin-first-install", "status": "failed", "detail": FAILED_DETAIL, "seconds": 3.42}
    return report


def test_a_failed_case_reaches_stderr_and_the_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A failed run names its failing case and its detail on stderr and in report.json."""
    run_output = RUN_DIAGNOSTIC + "\n" + REPORT_PREFIX + json.dumps(failing_report()) + "\n"
    engine = fake_engine(tmp_path / "engine", build=("", 0), run=(run_output, 1))
    output = tmp_path / "output"

    assert main(["--engine", str(engine), "--output", str(output)]) == 1
    stderr = capsys.readouterr().err

    require(FAILED_DETAIL in stderr, "the detail of the failing case is not on stderr")
    assert "plugin-first-install" in stderr
    assert RUN_DIAGNOSTIC in stderr
    recorded = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert recorded["ok"] is False
    assert isinstance(recorded["error"], str) and recorded["error"]
    assert recorded["report"] == failing_report()


def test_a_failed_build_shows_the_end_of_its_log(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A failed build step shows the end of build.log on stderr, where the failure is."""
    engine = fake_engine(tmp_path / "engine", build=(BUILD_OUTPUT, 1), run=("", 0))

    assert main(["--engine", str(engine), "--output", str(tmp_path / "output")]) == 1

    require(BUILD_END in capsys.readouterr().err, "the end of build.log is not on stderr")


def test_a_passing_run_is_reported_as_before(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A passing run keeps its report.json shape and its PASS line."""
    report = passing_report()
    engine = fake_engine(tmp_path / "engine", build=("", 0), run=(REPORT_PREFIX + json.dumps(report) + "\n", 0))
    output = tmp_path / "output"

    assert main(["--engine", str(engine), "--output", str(output)]) == 0

    recorded = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert recorded["image"].startswith("agentic-hil-plugin-gate-")
    assert recorded == {"ok": True, "engine": engine.name, "image": recorded["image"], "report": report}
    assert f"PASS: 2 plugin install cases; report: {output / 'report.json'}" in capsys.readouterr().out
