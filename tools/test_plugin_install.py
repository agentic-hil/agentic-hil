"""Gate the Claude Code plugin install in a clean container, with the real Claude Code CLI.

Usage: python tools/test_plugin_install.py --engine PATH [--output DIRECTORY]

The `plugin-gate` target of evals/install/container/Dockerfile is built, then run
offline with no credentials, host directories or hardware. A missing engine, a
failed build or run, a timeout, a report without both cases, and failure to clean
up the run's image all exit non-zero. --engine takes a path, or a name on PATH such as
docker or podman. Only a docker engine is asked for its OS; podman is not.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import uuid
from contextlib import suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evals.install.plugin_gate import REPORT_PREFIX, validate_report  # noqa: E402

BUILD_TIMEOUT_S = 1800
RUN_TIMEOUT_S = 1800
CLEANUP_TIMEOUT_S = 60
LOG_TAIL_LINES = 40


def read_report(log: Path) -> dict:
    lines = [line.removeprefix(REPORT_PREFIX) for line in log.read_text(encoding="utf-8").splitlines() if line.startswith(REPORT_PREFIX)]
    if len(lines) != 1:
        raise ValueError("the container must emit exactly one plugin gate report")
    report = json.loads(lines[0])
    validate_report(report)
    return report


def resolve_engine(value: str) -> Path:
    found = value if "/" in value else shutil.which(value)
    if found is None or not Path(found).is_file():
        raise RuntimeError(f"container engine {value!r} is not installed")
    return Path(found)


def require_linux_docker(engine: Path) -> None:
    """Docker names the OS of its engine; podman has no such question to answer, so it is not asked."""
    if engine.name != "docker":
        return
    info = subprocess.run([str(engine), "info", "--format", "{{.OSType}}"], capture_output=True, text=True, timeout=30, check=True)
    if info.stdout.strip() != "linux":
        raise RuntimeError("the plugin gate requires a Linux Docker engine")


def log_tail(log: Path) -> str:
    """The last LOG_TAIL_LINES lines of a step's log; empty when the log cannot be read."""
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-LOG_TAIL_LINES:])


def failed_report(log: Path) -> dict | None:
    """The one PLUGIN_GATE= report of a failed run, read without validation; None unless there is exactly one object."""
    try:
        lines = [line for line in log.read_text(encoding="utf-8", errors="replace").splitlines() if line.startswith(REPORT_PREFIX)]
        if len(lines) != 1:
            return None
        report = json.loads(lines[0].removeprefix(REPORT_PREFIX))
    except (OSError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def render_failed_report(report: dict, log_name: str) -> str:
    """Each case's name and status, with its detail verbatim, so a traceback stays readable."""
    lines = [f"--- plugin gate report in {log_name} ---"]
    rows = report.get("cases")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        lines.append(f"{row.get('name')}: {row.get('status')}")
        detail = row.get("detail")
        if isinstance(detail, str) and detail:
            lines.append(detail)
    return "\n".join(lines)


def run_logged(command: list[str], log: Path, timeout: int) -> None:
    with log.open("w", encoding="utf-8") as handle:
        result = subprocess.run(command, cwd=ROOT, stdout=handle, stderr=subprocess.STDOUT, text=True, timeout=timeout, check=False)
    if result.returncode:
        tail = log_tail(log)
        if tail:
            print(f"--- last lines of {log.name} ---\n{tail}", file=sys.stderr)
        raise RuntimeError(f"{' '.join(command[:2])} exited with status {result.returncode}; see {log.name}")


def remove_run_resources(engine: Path, name: str) -> None:
    # A missing container is normal after --rm or a failed build.
    with suppress(OSError, subprocess.SubprocessError):
        subprocess.run([str(engine), "rm", "--force", name], capture_output=True, timeout=CLEANUP_TIMEOUT_S, check=False)

    try:
        subprocess.run([str(engine), "image", "rm", name], capture_output=True, timeout=CLEANUP_TIMEOUT_S, check=True)
    except (OSError, subprocess.SubprocessError) as removal_error:
        # A failed build might never have tagged an image. Listing must succeed to establish absence.
        try:
            images = subprocess.run(
                [str(engine), "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"],
                capture_output=True, text=True, errors="replace", timeout=CLEANUP_TIMEOUT_S, check=True,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError(f"could not verify removal of image {name}: {error}") from removal_error
        # Podman may qualify the local name with localhost/.
        if any(reference.rsplit("/", 1)[-1] in (name, f"{name}:latest") for reference in images.stdout.splitlines()):
            raise RuntimeError(f"could not remove image {name}: {removal_error}") from removal_error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--engine", required=True, help="container engine: a path, or a name on PATH such as docker or podman")
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "evals/install/artifacts/plugin-gate",
        help="directory for report.json and the build and run logs",
    )
    arguments = parser.parse_args(argv)

    output = arguments.output
    output.mkdir(parents=True, exist_ok=True)
    # Never leave a previous passing report beside a new run that failed.
    report_path = output / "report.json"
    report_path.write_text(json.dumps({"ok": False, "error": "run has not completed"}) + "\n", encoding="utf-8")

    name = f"agentic-hil-plugin-gate-{uuid.uuid4().hex}"
    run_exited_nonzero = False
    cleanup_error: RuntimeError | None = None
    try:
        engine = resolve_engine(arguments.engine)
        require_linux_docker(engine)
        try:
            run_logged(
                [str(engine), "build", "--target", "plugin-gate", "--tag", name, "--file", "evals/install/container/Dockerfile", "."],
                output / "build.log",
                BUILD_TIMEOUT_S,
            )
            try:
                run_logged(
                    [
                        str(engine), "run", "--rm", "--name", name,
                        "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "256",
                        name,
                    ],
                    output / "container.log",
                    RUN_TIMEOUT_S,
                )
            except RuntimeError:
                run_exited_nonzero = True
                raise
            report = read_report(output / "container.log")
        finally:
            try:
                remove_run_resources(engine, name)
            except RuntimeError as error:
                cleanup_error = error
        if cleanup_error is not None:
            raise cleanup_error
        report_path.write_text(json.dumps({"ok": True, "engine": engine.name, "image": name, "report": report}, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, AssertionError, RuntimeError, subprocess.SubprocessError) as error:
        # Only a run step of this invocation that exited non-zero has a report of its own; never an earlier run's log.
        report = failed_report(output / "container.log") if run_exited_nonzero else None
        document: dict = {"ok": False, "error": str(error)}
        if report is not None:
            document["report"] = report
            print(render_failed_report(report, "container.log"), file=sys.stderr)
        report_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        print(f"Plugin install gate FAILED: {error}", file=sys.stderr)
        if cleanup_error is not None and cleanup_error is not error:
            print(f"Plugin install gate cleanup FAILED: {cleanup_error}", file=sys.stderr)
        return 1

    print(f"PASS: {len(report['cases'])} plugin install cases; report: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
