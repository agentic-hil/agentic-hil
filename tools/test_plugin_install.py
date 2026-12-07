"""Gate the Claude Code plugin install in a clean container, with the real Claude Code CLI.

Usage: python tools/test_plugin_install.py --engine PATH [--output DIRECTORY]

The `plugin-gate` target of evals/install/container/Dockerfile is built, then run
offline with no credentials, host directories or hardware. The container's own report
decides the verdict. A missing engine, a failed build or run, a timeout, and a report
without both cases all exit non-zero. --engine takes a path, or a name on PATH such as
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


def run_logged(command: list[str], log: Path, timeout: int) -> None:
    with log.open("w", encoding="utf-8") as handle:
        result = subprocess.run(command, cwd=ROOT, stdout=handle, stderr=subprocess.STDOUT, text=True, timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError(f"{' '.join(command[:2])} exited with status {result.returncode}; see {log.name}")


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
    engine: Path | None = None
    try:
        engine = resolve_engine(arguments.engine)
        require_linux_docker(engine)
        run_logged(
            [str(engine), "build", "--target", "plugin-gate", "--tag", name, "--file", "evals/install/container/Dockerfile", "."],
            output / "build.log",
            BUILD_TIMEOUT_S,
        )
        run_logged(
            [
                str(engine), "run", "--rm", "--name", name,
                "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "256",
                name,
            ],
            output / "container.log",
            RUN_TIMEOUT_S,
        )
        report = read_report(output / "container.log")
        report_path.write_text(json.dumps({"ok": True, "engine": engine.name, "image": name, "report": report}, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, AssertionError, RuntimeError, subprocess.SubprocessError) as error:
        report_path.write_text(json.dumps({"ok": False, "error": str(error)}, indent=2) + "\n", encoding="utf-8")
        print(f"Plugin install gate FAILED: {error}", file=sys.stderr)
        return 1
    finally:
        # Only the uniquely named container; this also cleans up after a timeout.
        if engine is not None:
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run([str(engine), "rm", "--force", name], capture_output=True, timeout=60, check=False)

    print(f"PASS: {len(report['cases'])} plugin install cases; report: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
