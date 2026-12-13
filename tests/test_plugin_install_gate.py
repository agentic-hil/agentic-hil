"""The plugin install gate reports the result and cleans up its own image."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from evals.install.plugin_gate import REPORT_PREFIX
from tools.test_plugin_install import main, resolve_engine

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
OTHER_IMAGE = "agentic-hil-plugin-gate-other-run"


def require(condition: object, message: str) -> None:
    """Fail with exactly `message`, so a declared expected failure carries no rewritten assertion text."""
    if not condition:
        raise AssertionError(message)


def fake_engine(
    directory: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    name: str,
    build: tuple[str, int],
    run: tuple[str, int],
    build_failure_after_tag: str | None = None,
) -> Path:
    """Run a fake subprocess with image state shared across engine commands."""
    directory.mkdir(parents=True, exist_ok=True)
    engine = directory / name
    engine.touch()
    state = directory / "state.json"
    state.write_text(json.dumps({"images": [OTHER_IMAGE], "cleanup": []}), encoding="utf-8")
    answers = json.dumps({"build": list(build), "run": list(run)})
    script = directory / "fake-engine-impl.py"
    script.write_text(
        f"ANSWERS = {answers}\n"
        f"TAG_FAILED_BUILD = {build_failure_after_tag is not None}\n"
        """\
import json
import sys
from pathlib import Path

args = sys.argv[1:]
state_path = Path(__file__).with_name('state.json')
state = json.loads(state_path.read_text(encoding='utf-8'))
output, code = ANSWERS.get(args[0], ('', 0))
if args[0] == 'info':
    output = 'linux\\n'
elif args[0] == 'build' and (code == 0 or TAG_FAILED_BUILD):
    tag = args[args.index('--tag') + 1]
    state['build_tag'] = tag
    state['images'].append(tag)
elif args[0] == 'rm' or args[:2] == ['container', 'rm']:
    state['cleanup'].append(['container', args[-1]])
elif args[0] == 'rmi' or args[:2] == ['image', 'rm']:
    targets = args[1:] if args[0] == 'rmi' else args[2:]
    for tag in targets:
        if tag.startswith('-'):
            continue
        state['cleanup'].append(['image', tag])
        if tag in state['images']:
            state['images'].remove(tag)
        else:
            code = 1
elif args[:2] == ['image', 'inspect']:
    code = int(args[-1] not in state['images'])
elif args[0] == 'images' or args[:2] == ['image', 'ls']:
    reference = next((arg.removeprefix('reference=') for arg in args if arg.startswith('reference=')), None)
    output = '\\n'.join(tag for tag in state['images'] if reference is None or tag == reference)

state_path.write_text(json.dumps(state), encoding='utf-8')
sys.stdout.write(output)
raise SystemExit(code)
""",
        encoding="utf-8",
    )

    real_run = subprocess.run

    def run_fake_engine(command, *args, **kwargs):
        if isinstance(command, list) and command and command[0] == str(engine):
            result = real_run([sys.executable, str(script), *command[1:]], *args, **kwargs)
            if command[1] == "build" and build_failure_after_tag == "timeout":
                # The child has written the tag and the build log. Simulate the deadline without sleeping.
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return result
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_fake_engine)
    return engine


def assert_image_cleanup(engine: Path) -> None:
    state = json.loads(engine.with_name("state.json").read_text(encoding="utf-8"))
    tag = state["build_tag"]
    require(tag not in state["images"], "plugin install gate left its build image tagged")
    assert OTHER_IMAGE in state["images"]
    cleanup = state["cleanup"]
    assert ["container", tag] in cleanup
    assert ["image", tag] in cleanup
    assert cleanup.index(["container", tag]) < cleanup.index(["image", tag])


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


def test_missing_engine_has_a_report_before_resolution_and_leaves_failure_evidence_in_the_output_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failure handler can create a report even if the initial write was lost."""
    engine = tmp_path / "missing-engine"
    output = tmp_path / "output"
    report_path = output / "report.json"
    report_before_resolution = False

    def observe_resolution(value: str) -> Path:
        nonlocal report_before_resolution
        report_before_resolution = report_path.is_file()
        return resolve_engine(value)

    monkeypatch.setattr("tools.test_plugin_install.resolve_engine", observe_resolution)
    assert main(["--engine", engine.as_posix(), "--output", str(output)]) == 1

    assert report_before_resolution
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert engine.name in report["error"]


@pytest.mark.parametrize("engine_name", ["docker", "podman"])
def test_a_failed_case_reaches_stderr_and_the_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, engine_name: str,
) -> None:
    """A failed run names its failing case and its detail on stderr and in report.json."""
    run_output = RUN_DIAGNOSTIC + "\n" + REPORT_PREFIX + json.dumps(failing_report()) + "\n"
    engine = fake_engine(tmp_path / "engine", monkeypatch, name=engine_name, build=("", 0), run=(run_output, 1))
    output = tmp_path / "output"

    assert main(["--engine", engine.as_posix(), "--output", str(output)]) == 1
    stderr = capsys.readouterr().err

    require(FAILED_DETAIL in stderr, "the detail of the failing case is not on stderr")
    assert "plugin-first-install" in stderr
    assert RUN_DIAGNOSTIC in stderr
    recorded = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert recorded["ok"] is False
    assert isinstance(recorded["error"], str) and recorded["error"]
    assert recorded["report"] == failing_report()
    assert_image_cleanup(engine)


def test_a_failed_build_shows_the_end_of_its_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed build step shows the end of build.log on stderr, where the failure is."""
    engine = fake_engine(tmp_path / "engine", monkeypatch, name="podman", build=(BUILD_OUTPUT, 1), run=("", 0))

    assert main(["--engine", engine.as_posix(), "--output", str(tmp_path / "output")]) == 1

    require(BUILD_END in capsys.readouterr().err, "the end of build.log is not on stderr")


@pytest.mark.parametrize(
    ("engine_name", "failure"),
    [
        pytest.param("docker", "nonzero", id="docker-nonzero"),
        pytest.param("docker", "timeout", id="docker-timeout"),
        pytest.param("podman", "nonzero", id="podman-nonzero"),
        pytest.param("podman", "timeout", id="podman-timeout"),
    ],
)
def test_a_failed_build_removes_its_image(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, engine_name: str, failure: str,
) -> None:
    engine = fake_engine(
        tmp_path / "engine",
        monkeypatch,
        name=engine_name,
        build=(BUILD_OUTPUT, 1 if failure == "nonzero" else 0),
        run=("", 0),
        build_failure_after_tag=failure,
    )
    output = tmp_path / "output"

    assert main(["--engine", engine.as_posix(), "--output", str(output)]) == 1

    diagnostic = "exited with status 1" if failure == "nonzero" else "timed out"
    stderr = capsys.readouterr().err
    assert diagnostic in stderr
    if failure == "nonzero":
        require(BUILD_END in stderr, "the end of build.log is not on stderr")
    assert BUILD_END in (output / "build.log").read_text(encoding="utf-8")
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert diagnostic in report["error"]
    assert_image_cleanup(engine)


@pytest.mark.parametrize("engine_name", ["docker", "podman"])
def test_a_passing_run_is_reported_as_before(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, engine_name: str,
) -> None:
    """A passing run keeps its report.json shape and its PASS line."""
    report = passing_report()
    run_output = REPORT_PREFIX + json.dumps(report) + "\n"
    engine = fake_engine(tmp_path / "engine", monkeypatch, name=engine_name, build=("", 0), run=(run_output, 0))
    output = tmp_path / "output"

    assert main(["--engine", engine.as_posix(), "--output", str(output)]) == 0

    recorded = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert recorded["image"].startswith("agentic-hil-plugin-gate-")
    assert recorded == {"ok": True, "engine": engine.name, "image": recorded["image"], "report": report}
    assert f"PASS: 2 plugin install cases; report: {output / 'report.json'}" in capsys.readouterr().out
    assert_image_cleanup(engine)
