"""How this repository's own workflows invoke the suite and reach the bench.

Two halves, because this repository runs on two kinds of machine. The hosted
jobs in `ci.yml` run the Python suite, and how they invoke it is the first half
below. The nightly job in `hardware-bench.yml` runs the Nucleo-F446RE demo on a
machine with that board attached, and the second half holds it to the rules a
self-hosted runner cannot recover from getting wrong: no `pull_request` trigger,
a runner addressed by labels alone, one queue for one board, every action pinned
by commit, every hardware action through the `agentic-hil` CLI and under the
machine's run lock, and evidence uploaded whatever the run did. The gate in `bench-gate.yml`, which runs the
bench tier on that board for one commit a maintainer names, is held to the same
rules and to one of its own: the commit it names runs only inside the container.

The first half:

In one process the Windows legs of this suite grew to about fourteen minutes of
pytest on an ordinary runner and twenty-three on a slow one, against a job limit
of twenty-five, and the limit cancelled two runs whose tests were green: one
inside the test step with 2307 tests already passed, one in the step after
pytest had printed its own summary. Nothing was hanging. The runner was slow,
and a serial suite has no answer to that except the retry, which costs the same
again for a result that was already known. Running across the runner's cores
bought those minutes back; at 4174 tests the Windows legs reached the same limit
again, so the limit is now held here as a floor with the measurements behind it,
and why a Windows leg costs four times a Linux one is #536.

The suite is parallel by construction rather than by permission: every test gets
its own HOME, config, state and temporary storage, and its device-lock root, its
CAN broker endpoint and its run records all follow that HOME, which is why every
developer run has used `-n auto` all along. The hosted jobs pass it too.

What is pinned here is the split, because one word moves it in either direction:
the hosted run is parallel, the collection out of the built source distribution
stays a collection, and `addopts` still says nothing about workers, so a bare
`pytest` in a checkout is one process and a failure can be read without a worker
id in front of it.
"""

from __future__ import annotations

import posixpath
import re
import shlex
import shutil
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on 3.10 only
    import tomli as tomllib

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "ci.yml"
BENCH_WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "hardware-bench.yml"
# Every spelling pytest-xdist takes for "how many workers". A step that reaches
# parallelism the long way round is still parallel, and a test that only knew
# `-n auto` would call it serial.
WORKER_OPTIONS = ("-n", "--numprocesses")


def worker_setting(command: list[str]) -> str | None:
    """What a command line says about xdist workers, or None if it says nothing."""
    for index, argument in enumerate(command):
        for option in WORKER_OPTIONS:
            if argument == option:
                return command[index + 1] if index + 1 < len(command) else ""
            if argument.startswith(f"{option}="):
                return argument.split("=", 1)[1]
        if argument.startswith("-n") and len(argument) > 2:
            return argument[2:]
    return None


def hosted_step(name: str) -> list[str]:
    """What one step of the matrix job runs, split the way a shell splits it.

    `.github/` is repository content and MANIFEST.in does not ship it, so an
    unpacked source distribution has no workflow to read. That checkout is
    collected rather than run in CI, and every checkout that runs this file has
    the file this reads.
    """
    if not WORKFLOW.is_file():
        pytest.skip(f"{WORKFLOW.name} is repository content and this checkout has none")
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["test"]["steps"]
    named = [step for step in steps if step.get("name") == name]
    assert len(named) == 1, f"the test job has {len(named)} steps named {name!r}; this test is not reading it any more"
    return shlex.split(named[0]["run"])


def test_the_hosted_suite_runs_across_the_runners_cores() -> None:
    """One process is what put a green Windows run over the job's time limit."""
    command = hosted_step("Run tests")

    assert command[0] == "pytest", command
    assert worker_setting(command) == "auto", command


def test_the_matrix_limit_stays_above_what_a_slow_windows_leg_takes() -> None:
    """The limit is margin for a slow runner, not a deadline a slow runner beats.

    Running the suite across the runner's cores bought back the minutes the
    serial run had lost, and then the suite grew again. On one commit, the four
    Windows legs of the same suite took 20m13s, 21m17s and 22m17s, and the
    fourth was cancelled at the limit with every test that had run green; the
    next run cancelled a different leg the same way. A Linux leg of that same
    suite is about five and a half minutes, so it is the platform's own cost
    and not one slow machine.

    A cancelled leg is the least readable red this repository can produce,
    because the summary names no test, so the limit is held here well above the
    slowest leg anybody has measured. It is a floor rather than the number
    itself: raising it needs no edit here, lowering it back into the measured
    range does. Why a Windows leg costs four times a Linux one is #536 and is
    not answered by this bound.
    """
    job = workflow_document(WORKFLOW)["jobs"]["test"]

    assert job["timeout-minutes"] >= 40, job["timeout-minutes"]


# What `Run tests` leaves behind for the step after it, and what reads it (#536).
LEDGER_VARIABLE = "AGENTIC_HIL_TEST_LEDGER"
LEDGER_READER = "tests/suite_ledger.py"

# The Windows legs of ten runs between 2026-09-16 and 2026-09-24, and the leg
# before them that the job's limit cancelled, read step by step. `Run tests` took
# 25m48s at the slowest. The steps before it took up to 1m14s, and 2m13s on the
# cancelled leg, where installing the dependencies alone took 1m37s; the steps
# after it took up to 37s, and after a `Run tests` that fails only the ledger's
# reader and the post steps run. So five minutes between the two limits is
# about twice what the steps around the suite have been seen to take, and the
# suite's own limit starts well above the slowest suite anybody has measured.
SUITE_STEP_FLOOR_MINUTES = 35
ROOM_AROUND_THE_SUITE_MINUTES = 5


def matrix_steps() -> list[dict]:
    """The matrix job's steps, parsed, in the order the runner takes them."""
    return workflow_document(WORKFLOW)["jobs"]["test"]["steps"]


def option_value(command: list[str], option: str) -> str | None:
    """What a command line gives one long option, in either spelling, or None."""
    for index, argument in enumerate(command):
        if argument == option:
            return command[index + 1] if index + 1 < len(command) else ""
        if argument.startswith(f"{option}="):
            return argument.split("=", 1)[1]
    return None


def test_every_leg_prints_its_slowest_tests() -> None:
    """Where a leg's time goes is printed by the leg itself.

    A Windows leg costs about four times a Linux one on the same commit, and a
    green log said nothing about where that goes: dots, a count and a total.
    Thirty is the list #536 asked every leg for. `--durations=0` would print
    every test, four and a half thousand lines that bury the thirty that matter.
    """
    command = hosted_step("Run tests")

    assert option_value(command, "--durations") == "30", command


def test_the_suite_uses_a_dedicated_pytest_temp_root_per_matrix_leg() -> None:
    """Windows pytest temp I/O is measurably faster on the hosted runner's D: drive.

    A temp root beneath `runner.temp` keeps suite scratch off Windows' default
    C: temp drive, outside the checkout, and gives every OS/Python leg its own
    directory. It cannot collide with another matrix leg's files.
    """
    command = hosted_step("Run tests")
    basetemp = option_value(command, "--basetemp")

    assert basetemp is not None, command
    assert "runner.temp" in basetemp, basetemp
    assert "matrix.os" in basetemp and "matrix.python-version" in basetemp, basetemp
    assert "github.workspace" not in basetemp and "GITHUB_WORKSPACE" not in basetemp, basetemp


def test_the_suite_keeps_all_testcase_durations_in_an_external_junit_report() -> None:
    """The slowest-30 console list cannot identify aggregate per-test cost."""
    command = hosted_step("Run tests")
    junit_path = option_value(command, "--junitxml")

    assert junit_path is not None, command
    assert "runner.temp" in junit_path, junit_path
    assert "matrix.os" in junit_path and "matrix.python-version" in junit_path, junit_path
    assert "github.workspace" not in junit_path and "GITHUB_WORKSPACE" not in junit_path, junit_path


def test_each_leg_uploads_its_junit_report_even_after_a_test_failure() -> None:
    """The timing report remains available when a test fails, with unique artifact names."""
    steps = matrix_steps()
    run_index = next(index for index, step in enumerate(steps) if step.get("name") == "Run tests")
    uploads = [
        (index, step)
        for index, step in enumerate(steps)
        if "actions/upload-artifact" in str(step.get("uses", ""))
        and "pytest-timings" in str((step.get("with") or {}).get("name", ""))
    ]

    assert len(uploads) == 1, uploads
    upload_index, upload = uploads[0]
    settings = upload["with"]
    junit_path = option_value(hosted_step("Run tests"), "--junitxml")
    assert upload.get("if") == "always()", upload
    assert upload_index > run_index, (run_index, upload_index)
    assert settings["path"] == junit_path, (settings, junit_path)
    assert "pytest-${{ matrix.os }}-${{ matrix.python-version }}.xml" in settings["path"], settings
    assert "${{ matrix.os }}" in settings["name"] and "${{ matrix.python-version }}" in settings["name"], settings
    assert settings.get("if-no-files-found") == "warn", settings
    assert settings.get("retention-days") == 14, settings


@pytest.mark.parametrize("artifact", ["agent-registration-gate", "plugin-install-gate"])
def test_agent_registration_evidence_always_uploads_and_errors_if_missing(artifact: str) -> None:
    """Both gates must upload evidence even when a gate fails."""
    steps = workflow_document(WORKFLOW)["jobs"]["agent-registration"]["steps"]
    uploads = [
        step for step in steps
        if step.get("uses", "").startswith("actions/upload-artifact@")
        and step.get("with", {}).get("name") == artifact
    ]

    assert len(uploads) == 1, uploads
    upload = uploads[0]
    assert upload.get("if") == "${{ always() }}", upload
    assert upload["with"].get("if-no-files-found") == "error", upload


def test_every_leg_names_its_worker_count() -> None:
    """pytest-xdist names the workers it started only at the default verbosity.

    A leg's log says `created: 2/2 workers` and `2 workers [4572 items]` before
    the first dot, which is what tells a slow leg from one that had fewer cores.
    Under `-q` the same place says `bringing up nodes...` with no count in it, so
    the step passes no quiet flag.
    """
    command = hosted_step("Run tests")

    quiet = [argument for argument in command if argument == "--quiet" or re.fullmatch(r"-q+", argument)]
    assert quiet == [], command


def test_a_leg_runs_out_of_time_inside_run_tests_with_room_left_after_it() -> None:
    """The suite has a limit of its own, below the job's, so the job outlives it.

    A leg that reached the job's limit was cancelled whole: `Run tests` ended in
    `The operation was canceled.`, every step after it was skipped, and nothing
    was left running that could say which tests had been going. A limit on the
    step ends the step instead, and the job carries on to the step that reads
    the ledger. So the step's limit sits below the job's by the time the steps
    around the suite take, and above the slowest `Run tests` measured by a
    margin; both are floors, for the reason the job's limit is one.
    """
    job = workflow_document(WORKFLOW)["jobs"]["test"]
    run_tests = [step for step in job["steps"] if step.get("name") == "Run tests"]
    assert len(run_tests) == 1, run_tests
    step_limit = run_tests[0].get("timeout-minutes")

    assert isinstance(step_limit, int), run_tests[0]
    assert step_limit >= SUITE_STEP_FLOOR_MINUTES, step_limit
    assert job["timeout-minutes"] - step_limit >= ROOM_AROUND_THE_SUITE_MINUTES, (job["timeout-minutes"], step_limit)


def test_the_ledger_is_kept_for_run_tests_alone() -> None:
    """The variable reaches the one session whose tests it records.

    Set on the job or the workflow, it would also reach the build and the
    collection out of the source distribution, and a ledger that a collection
    wrote beside the suite's would be read as part of the suite. It names a
    directory under the runner's temporary root, outside the checkout, so
    nothing a later step builds or collects can pick it up.
    """
    workflow = workflow_document(WORKFLOW)
    carriers = [
        (job_name, step.get("name"))
        for job_name, job in workflow["jobs"].items()
        for step in job.get("steps", [])
        if LEDGER_VARIABLE in (step.get("env") or {})
    ]

    assert carriers == [("test", "Run tests")], carriers
    assert LEDGER_VARIABLE not in (workflow.get("env") or {})
    for job_name, job in workflow["jobs"].items():
        assert LEDGER_VARIABLE not in (job.get("env") or {}), job_name
        for step in job.get("steps", []):
            assert LEDGER_VARIABLE not in step.get("run", ""), (job_name, step.get("name"))
    run_tests = [step for step in matrix_steps() if step.get("name") == "Run tests"][0]
    assert "runner.temp" in str(run_tests["env"][LEDGER_VARIABLE]), run_tests["env"]


def test_the_suite_sandbox_temp_root_is_set_only_for_run_tests() -> None:
    """The autouse fixture follows tempfile's root on Windows; POSIX keeps /tmp.

    The dependency install is the one other step with the runner's short
    temporary directory, where pip builds hidapi on a Python it publishes no
    wheel for and the profile's temporary directory makes its object paths
    longer than MSVC can open. No test runs in that step.
    """
    temp_variables = ("TEMP", "TMP", "TMPDIR")
    workflow = workflow_document(WORKFLOW)
    carriers = [
        (job_name, step.get("name"), variable)
        for job_name, job in workflow["jobs"].items()
        for step in job.get("steps", [])
        for variable in temp_variables
        if variable in (step.get("env") or {})
    ]
    steps = {step.get("name"): step for step in matrix_steps()}

    assert carriers == [("test", name, variable) for name in ("Install dependencies", "Run tests") for variable in temp_variables], carriers
    for name in ("Install dependencies", "Run tests"):
        assert all(steps[name]["env"][variable] == "${{ runner.temp }}" for variable in temp_variables), steps[name]["env"]
    assert not any(variable in (workflow.get("env") or {}) for variable in temp_variables)
    for job_name, job in workflow["jobs"].items():
        assert not any(variable in (job.get("env") or {}) for variable in temp_variables), job_name


def test_the_ledger_is_read_after_run_tests_fails() -> None:
    """The step that names the tests a leg ran out of time on runs on a failure.

    The runner skips a step with no condition once an earlier step has failed,
    and a `Run tests` that runs out of its own time has failed, so the reader
    carries `failure()`. It does not carry `always()` or `cancelled()`: a push
    that supersedes a run cancels it, which is not a leg running out of time,
    and a reader running then would say it was. The directory reaches it on its
    command line, because the variable belongs to `Run tests` alone.
    """
    steps = matrix_steps()
    names = [step.get("name") for step in steps]
    run_tests = names.index("Run tests")
    readers = [index for index, step in enumerate(steps) if LEDGER_READER in step.get("run", "")]

    assert len(readers) == 1, names
    reader = steps[readers[0]]
    assert readers[0] > run_tests, names
    condition = str(reader.get("if", ""))
    assert "failure()" in condition, reader
    assert "always()" not in condition and "cancelled()" not in condition, reader
    ledger = str((steps[run_tests].get("env") or {}).get(LEDGER_VARIABLE, ""))
    assert ledger, steps[run_tests]
    assert ledger in reader["run"], reader


def test_the_source_distribution_is_still_only_collected() -> None:
    """That step asks whether pytest can find its way through what the sdist ships.

    Collecting is the whole question, the dev dependencies are already on the
    interpreter that built it, and running the suite a second time per matrix
    leg would buy nothing and cost every minute the step above just saved.
    """
    command = hosted_step("Collect the source distribution's tests")

    assert "--collect-only" in command, command
    assert worker_setting(command) is None, command


def test_a_bare_pytest_in_a_checkout_is_still_one_process(pytestconfig: pytest.Config) -> None:
    """The parallel run is a command line, not a property of the checkout.

    A worker count in `addopts` would reach every invocation, including the one
    a developer types to read a single failure without a worker id in front of
    it, and including tooling that runs pytest for reasons of its own.
    """
    addopts = list(pytestconfig.getini("addopts"))

    # The real ini, not an empty answer that would pass whatever it carried.
    assert "--strict-markers" in addopts, addopts
    assert worker_setting(addopts) is None, addopts


# The production dependency audit: what `pip install 'agentic-hil[can,esptool,pyocd]'`
# resolves to, locked with hashes so the audit reads pins rather than whatever
# the index served that minute, and the auditor's own lock beside it.
PRODUCTION_LOCK = REPOSITORY_ROOT / "requirements" / "production.txt"
AUDIT_LOCK = REPOSITORY_ROOT / "requirements" / "audit.txt"
# The type checker's own lock, held to the auditor's rule.
TYPECHECK_LOCK = REPOSITORY_ROOT / "requirements" / "typecheck.txt"


def hosted_installs() -> list[str]:
    """Every `pip install` any job of the hosted workflow runs."""
    workflow = workflow_document(WORKFLOW)
    return [line for job in workflow["jobs"].values() for line in run_lines(job) if re.search(r"\bpip install\b", line)]


def locked_pins(lock: Path) -> dict[str, list[str]]:
    """Each `name==version` in a lock, with the lines that follow it up to the next pin."""
    entries: dict[str, list[str]] = {}
    current: list[str] = []
    for line in lock.read_text(encoding="utf-8").splitlines():
        pin = re.match(r"^([A-Za-z0-9._-]+)==", line)
        if pin is not None:
            current = entries.setdefault(pin.group(1).lower().replace("_", "-"), [])
        else:
            current.append(line)
    return entries


def test_no_hosted_job_installs_from_the_index_without_hashes() -> None:
    """A version is a name the index answers for; a hash is the bytes.

    The matrix installs its dependency set from `requirements/dev.txt` with
    `--require-hashes` and the checkout with `--no-deps`, so nothing it runs
    came off the index on the index's word alone. The audit job installed the
    production extras and pip-audit the other way, and Scorecard read both
    commands (code scanning alerts 77 and 78). One unpinned install in any job
    is what every other pin is cosmetic against, so every job is held to the
    matrix's rule: a hash for everything fetched, and `--no-deps` for the
    checkout, which comes off the runner's disk and has no artifact to hash.
    """
    installs = hosted_installs()

    assert installs
    for line in installs:
        if "--require-hashes" in line:
            continue
        assert re.search(r"--no-deps(\s+-e)?\s+\.$", line), line


def test_the_auditor_is_installed_from_its_own_lock() -> None:
    """pip-audit is the one program whose word the audit's verdict is.

    A release of it substituted on the index would run inside the job that
    exists to notice substituted releases, so it is installed from
    `requirements/audit.txt` with `--require-hashes` like the build tooling of
    the release pipeline is, and the lock pins it with its hash.
    """
    audit = workflow_document(WORKFLOW)["jobs"]["audit"]
    installs = [line for line in run_lines(audit) if re.search(r"\bpip install\b", line)]

    assert installs == ["python -m pip install --require-hashes -r requirements/audit.txt"], installs
    pins = locked_pins(AUDIT_LOCK)
    assert "pip-audit" in pins, sorted(pins)
    for name, tail in pins.items():
        assert any("--hash=sha256:" in line for line in tail), name


def test_the_type_check_is_installed_from_its_own_lock_and_blocks_the_merge() -> None:
    """mypy reads the modules the safety boundary is made of (`[tool.mypy]`).

    It comes from `requirements/typecheck.txt` with `--require-hashes`, with
    the stubs for the two libraries those modules import, like the auditor
    does, and the required check waits for its result: a check that runs and
    blocks nothing is a report nobody has to read.
    """
    workflow = workflow_document(WORKFLOW)
    typecheck = workflow["jobs"]["typecheck"]
    installs = [line for line in run_lines(typecheck) if re.search(r"\bpip install\b", line)]

    assert installs == ["python -m pip install --require-hashes -r requirements/typecheck.txt"], installs
    assert "mypy" in run_lines(typecheck), run_lines(typecheck)
    pins = locked_pins(TYPECHECK_LOCK)
    for name in ("mypy", "types-pyyaml", "types-jsonschema"):
        assert name in pins, sorted(pins)
    for name, tail in pins.items():
        assert any("--hash=sha256:" in line for line in tail), name

    required = workflow["jobs"]["required-ci"]
    assert "typecheck" in required["needs"]
    assert "needs.typecheck.result" in "\n".join(step.get("run", "") for step in required["steps"])


def test_image_pip_locks_cover_every_base_and_block_the_merge() -> None:
    workflow = workflow_document(WORKFLOW)
    job = workflow["jobs"]["image_pip_locks"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 30
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["matrix"]["image"] == ["default", *runner_distributions()]
    assert run_lines(job) == ["python tools/check_image_pip_locks.py --image ${{ matrix.image }}"]
    assert workflow["permissions"] == {"contents": "read"}
    required = workflow["jobs"]["required-ci"]
    assert "image_pip_locks" in required["needs"]
    assert "needs.image_pip_locks.result" in "\n".join(step.get("run", "") for step in required["steps"])


def test_sbom_lock_blocks_pull_requests_on_the_release_python() -> None:
    workflow = workflow_document(WORKFLOW)
    release = workflow_document(WORKFLOW.with_name("workflow.yml"))
    jobs = workflow["jobs"]
    if "sbom_lock" not in jobs:
        raise AssertionError("Required CI is missing the SBOM lock job")

    events = triggers(workflow)
    assert "pull_request" in events
    assert {"paths", "paths-ignore"}.isdisjoint(events["pull_request"] or {})
    job = jobs["sbom_lock"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] > 0
    assert "if" not in job
    assert job.get("continue-on-error", False) is False

    checkout, setup, check = job["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert PINNED_ACTION.fullmatch(checkout["uses"])
    assert checkout["with"]["persist-credentials"] is False
    assert setup["uses"].startswith("actions/setup-python@")
    assert PINNED_ACTION.fullmatch(setup["uses"])
    release_setup = next(
        step for step in release["jobs"]["release-assets"]["steps"]
        if step.get("uses", "").startswith("actions/setup-python@")
    )
    assert setup["with"] == release_setup["with"]
    assert "run" not in checkout and "run" not in setup
    assert run_lines(job) == ["python tools/check_sbom_lock.py"]
    assert all("if" not in step for step in job["steps"])
    assert check.get("continue-on-error", False) is False

    required = jobs["required-ci"]
    assert "sbom_lock" in required["needs"]
    assert required["if"] == "${{ always() }}"
    assert required.get("continue-on-error", False) is False
    non_success_branch = re.compile(
        r'^if \[\[ "\$\{\{ needs\.sbom_lock\.result \}\}" != "success" \]\]; then\n'
        r'(?:(?!fi$)[^\n]*\n)*?exit [1-9]\d*\nfi$',
        re.MULTILINE,
    )
    result_step = next(
        step for step in required["steps"]
        if non_success_branch.search("\n".join(run_lines({"steps": [step]})))
    )
    assert "if" not in result_step
    assert result_step.get("continue-on-error", False) is False


def test_dependabot_schedules_weekly_pip_updates_for_docs() -> None:
    config = REPOSITORY_ROOT / ".github" / "dependabot.yml"
    updates = yaml.safe_load(config.read_text(encoding="utf-8"))["updates"]
    if not any(
        entry.get("package-ecosystem") == "pip"
        and entry.get("directory") == "/docs"
        and entry.get("schedule", {}).get("interval") == "weekly"
        and entry.get("versioning-strategy") == "increase-if-necessary"
        and entry.get("open-pull-requests-limit", 5) > 0
        for entry in updates
    ):
        raise AssertionError("Dependabot must enable weekly pip updates for /docs with increase-if-necessary")


def test_dependency_graph_runs_on_docs_lock_changes_on_master() -> None:
    path = WORKFLOW.with_name("dependency-graph.yml")
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    push = triggers(workflow).get("push") or {}
    if "master" not in push.get("branches", []) or "docs/requirements.txt" not in push.get("paths", []):
        raise AssertionError("A push changing only docs/requirements.txt on master must trigger dependency graph submission")


def test_dependency_graph_submits_on_requirements_only_push_to_master() -> None:
    path = WORKFLOW.with_name("dependency-graph.yml")
    assert path.is_file(), "The dependency graph workflow is missing"
    workflow = workflow_document(path)
    push = triggers(workflow).get("push") or {}
    branches = push.get("branches", [])
    paths = push.get("paths", [])
    assert "master" in branches, "Dependency graph submission must run on pushes to master"
    assert "requirements/*.txt" in paths, "A requirements lock must trigger submission on its own"
    assert {"branches-ignore", "paths-ignore"}.isdisjoint(push), push

    # A later negative pattern can undo either inclusion.
    for pattern in branches[branches.index("master") + 1:]:
        assert not (pattern.startswith("!") and fnmatchcase("master", pattern[1:])), pattern
    lock_paths = [lock.relative_to(REPOSITORY_ROOT).as_posix() for lock in REPOSITORY_ROOT.glob("requirements/*.txt")]
    for pattern in paths[paths.index("requirements/*.txt") + 1:]:
        if pattern.startswith("!"):
            assert not any(fnmatchcase(lock, pattern[1:]) for lock in lock_paths), pattern

    job = workflow["jobs"]["submit"]
    assert "if" not in job, "The submission job must be eligible on a lock-only push"
    assert any(
        "if" not in step and "python3 tools/submit_lock_graph.py" in run_lines({"steps": [step]})
        for step in job["steps"]
    ), "The submission script must run on a lock-only push"


def test_pull_requests_install_docs_requirements_and_gate_required_ci_on_strict_mkdocs() -> None:
    workflow = workflow_document(WORKFLOW)
    jobs = workflow["jobs"]
    if "docs" not in jobs:
        raise AssertionError(
            "Required CI is missing the docs job that installs docs/requirements.txt "
            "and runs python -m mkdocs build --strict"
        )

    lock = (REPOSITORY_ROOT / "docs" / "requirements.txt").read_text(encoding="utf-8")
    blocks = re.split(r"(?=^[A-Za-z0-9._-]+(?:\[[^\]\n]+\])?==)", lock, flags=re.MULTILINE)[1:]
    sha256_hash = re.compile(r"^[ \t]+--hash=sha256:[0-9a-fA-F]{64}(?=\s|$)", re.MULTILINE)
    pins = set()
    for block in blocks:
        pin = block.splitlines()[0]
        pins.add(pin.split("==", 1)[0].split("[", 1)[0].lower().replace("_", "-"))
        assert sha256_hash.search(block), f"{pin} must have a SHA-256 hash"
    for name in ("mkdocs", "mkdocs-material"):
        assert name in pins, f"docs/requirements.txt must pin {name}"

    events = triggers(workflow)
    assert "pull_request" in events
    assert {"paths", "paths-ignore"}.isdisjoint(events["pull_request"] or {})
    docs = jobs["docs"]
    assert "if" not in docs
    assert docs.get("continue-on-error", False) is False

    install = "python -m pip install --require-hashes -r docs/requirements.txt"
    build = "python -m mkdocs build --strict"
    build_steps = [step for step in docs["steps"] if step.get("run", "").strip() in (install, build)]
    assert run_lines({"steps": build_steps}) == [install, build]
    for step in build_steps:
        assert "if" not in step
        assert step.get("continue-on-error", False) is False

    required = jobs["required-ci"]
    assert "docs" in required["needs"]
    assert required["if"] == "${{ always() }}"
    assert required.get("continue-on-error", False) is False
    non_success_branch = re.compile(
        r'^if \[\[ "\$\{\{ needs\.docs\.result \}\}" != "success" \]\]; then\n'
        r'(?:(?!fi$)[^\n]*\n)*?exit [1-9]\d*\nfi$',
        re.MULTILINE,
    )
    assert any(
        "if" not in step
        and step.get("continue-on-error", False) is False
        and non_success_branch.search("\n".join(run_lines({"steps": [step]})))
        for step in required["steps"]
    ), "Required CI must fail on a non-success docs result"


def test_the_audit_reads_the_locked_production_dependency_set() -> None:
    """What is audited is what a bench's install resolves to, pinned.

    `requirements/production.txt` is compiled from `pyproject.toml` with the three
    optional extras a bench installs and without the dev extra, so a pytest
    advisory does not turn the production audit red and a python-can, esptool or pyOCD
    one does. pip-audit reads it with `--require-hashes`, which is the mode in
    which it audits the pins as written instead of resolving through pip, and
    every pin carries its hash so that mode has nothing to fall back to. Every
    dependency `pyproject.toml` declares for that set is in the lock, so a
    dependency added without regenerating it fails here rather than going
    unaudited.
    """
    audit = workflow_document(WORKFLOW)["jobs"]["audit"]
    audits = [line for line in run_lines(audit) if line.startswith("pip-audit")]

    assert audits == ["pip-audit --require-hashes -r requirements/production.txt"], run_lines(audit)

    lock = PRODUCTION_LOCK.read_text(encoding="utf-8")
    recorded = re.search(r"^#\s+(uv pip compile .*)$", lock, flags=re.MULTILINE)
    assert recorded is not None, lock[:200]
    command = shlex.split(recorded.group(1))
    assert "--generate-hashes" in command and "--universal" in command, command
    assert "pyproject.toml" in command, command
    extras = [command[index + 1] for index, word in enumerate(command) if word == "--extra"]
    assert sorted(extras) == ["can", "esptool", "pyocd"], extras

    project = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extras_declared = project["optional-dependencies"]
    declared = project["dependencies"] + extras_declared["can"] + extras_declared["pyocd"]
    pins = locked_pins(PRODUCTION_LOCK)
    for requirement in declared:
        name = re.match(r"[A-Za-z0-9._-]+", requirement).group(0).lower().replace("_", "-")
        assert name in pins, (requirement, sorted(pins))
    for name, tail in pins.items():
        assert any("--hash=sha256:" in line for line in tail), name


# The nightly bench job, held to the rules that keep a machine with a board on
# it out of reach of code nobody reviewed.

# The demo the bench job runs, and the directory the bench's authoritative
# configuration is bound to by its mandatory absolute `workspace_root`. A job
# that ran the CLI anywhere else would be refused rather than reading another
# configuration.
DEMO_DIRECTORY = "examples/nucleo-f446re_demo"

# How the machine is named, and the whole of how it is named: the bench label,
# and the board label that says which board it holds.
BENCH_LABELS = ["self-hosted", "agentic-hil", "nucleo-f446re"]

# This repository's own bench queue. A GitHub concurrency group is scoped to one
# repository, so this serialises this workflow's own runs and nothing across
# repositories; the single self-hosted runner (see BENCH_LABELS) is what keeps
# the STM32 starter and this one off the same board.
BENCH_CONCURRENCY_GROUP = "nucleo-f446re-bench"

# Every trigger that would put code from a head repository, or from a branch
# nobody has merged, on that machine.
UNTRUSTED_TRIGGERS = ("pull_request", "pull_request_target", "workflow_run")

# `owner/name@<commit>`. The tag the commit stood for lives in a trailing YAML
# comment the parser has already dropped by the time this reads the value.
PINNED_ACTION = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")

# Reaching the board without the tool: a debugger driven directly, a serial line
# opened behind the CLI's back, a CAN interface poked at by hand. Any of these
# in a step would be a hardware action nothing validated, nothing locked and
# nothing recorded.
RAW_HARDWARE = re.compile(
    r"\b(openocd|st-?flash|st-?info|STM32_Programmer_CLI|pyocd|arm-none-eabi-gdb|gdbserver"
    r"|minicom|picocom|stty|cansend|candump|cangen|ip\s+link)\b",
    re.IGNORECASE,
)

# Anything that pulls bytes off the network in a shell step. The bench's
# installation is the operator's, and a bench may be deliberately offline.
FETCH_TOOL = re.compile(r"(?:^|[\s|(`$])(?:curl|wget|iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b")


def workflow_document(path: Path) -> dict:
    """One workflow, parsed, or a skip where this checkout has no `.github/`."""
    if not path.is_file():
        pytest.skip(f"{path.name} is repository content and this checkout has none")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def triggers(workflow: dict) -> dict:
    """The workflow's `on:` block.

    PyYAML implements YAML 1.1, where a bare `on` is the boolean true, so the key
    this reads is `True` and not the string somebody typed. Asking for both keeps
    the test honest whichever way a future parser resolves it.
    """
    return workflow.get("on", workflow.get(True, {}))


def unpinned_actions(workflow: dict) -> list[str]:
    """Every `uses:` in the document that names a mutable reference."""
    found = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            used = step.get("uses")
            if used is not None and not PINNED_ACTION.match(used):
                found.append(used)
    return found


def run_lines(job: dict) -> list[str]:
    """Every command line the job runs, comments and blank lines dropped."""
    lines = []
    for step in job.get("steps", []):
        for raw in step.get("run", "").splitlines():
            line = raw.strip()
            if line and not line.startswith("#"):
                lines.append(line)
    return lines


def line_index(lines: list[str], needle: str) -> int:
    for index, line in enumerate(lines):
        if needle in line:
            return index
    raise AssertionError(f"no step runs {needle!r}: {lines}")


def bench_job() -> dict:
    return workflow_document(BENCH_WORKFLOW)["jobs"]["bench"]


def test_the_bench_workflow_never_subscribes_to_a_pull_request() -> None:
    """The rule a self-hosted runner cannot recover from getting wrong.

    The runner executes whatever the checked-out branch says, on a machine with a
    board wired to it. A `pull_request` trigger would hand that machine to
    whoever opened the pull request; `pull_request_target` and `workflow_run`
    hand base-repository trust to head-repository code, which is the same thing
    in another spelling. The bench is reached by merging first and then by the
    schedule or by a maintainer, and nothing else.
    """
    subscribed = set(triggers(workflow_document(BENCH_WORKFLOW)))

    assert subscribed == {"workflow_dispatch", "schedule"}
    for trigger in UNTRUSTED_TRIGGERS:
        assert trigger not in subscribed, trigger


def test_the_bench_workflow_asks_the_board_for_one_run_a_night() -> None:
    """One nightly cron, not an hourly one and not a weekly one.

    The minute is deliberately not the top of an hour, which is when every
    scheduled workflow on the service asks at once, but the property held here is
    the cadence: every day, once.
    """
    schedule = triggers(workflow_document(BENCH_WORKFLOW))["schedule"]

    assert len(schedule) == 1, schedule
    minute, hour, day_of_month, month, day_of_week = schedule[0]["cron"].split()
    assert (day_of_month, month, day_of_week) == ("*", "*", "*"), schedule[0]
    assert minute.isdigit() and hour.isdigit(), schedule[0]


def test_the_bench_job_selects_its_runner_by_label_alone() -> None:
    """No host name, no user and no address: three labels and a time limit.

    These labels are also the cross-repository serialisation this bench relies
    on. One self-hosted runner is registered on the machine wired to the board,
    it runs one job at a time, and the STM32 starter's hardware workflow selects
    the same runner by the same labels, so a run from either repository waits in
    that one runner's queue while the other holds the board. The concurrency
    group cannot do this, it is scoped to one repository. The limit is held
    below, beside the wait it has to make room for.
    """
    job = bench_job()

    assert job["runs-on"] == BENCH_LABELS
    assert isinstance(job["timeout-minutes"], int), job


def test_a_forks_schedule_never_goes_looking_for_this_bench() -> None:
    """A fork inherits the file and the schedule, and has no runner behind it."""
    condition = " ".join(bench_job()["if"].split())

    assert condition == "github.repository == 'agentic-hil/agentic-hil'"


def test_the_bench_workflow_reads_the_repository_and_nothing_more() -> None:
    assert workflow_document(BENCH_WORKFLOW)["permissions"] == {"contents": "read"}


def test_the_bench_serialises_its_own_runs_and_is_never_cancelled_mid_plan() -> None:
    """This repository's own runs share one queue, and a plan is never stopped
    half way through it.

    A GitHub concurrency group only coordinates runs within one repository, so
    this group serialises this workflow's own runs, a manual dispatch that lands
    while the nightly is on the board, and not the STM32 starter's; the single
    self-hosted runner selected by BENCH_LABELS is what serialises the two
    repositories on one board (see that test). Cancelling in progress is how a
    board is left half flashed, so the group never does.
    """
    concurrency = workflow_document(BENCH_WORKFLOW)["concurrency"]

    assert concurrency["group"] == BENCH_CONCURRENCY_GROUP
    assert concurrency["cancel-in-progress"] is False


def test_the_bench_workflow_pins_every_action_by_commit() -> None:
    """A tag moves; a commit does not. This job runs on a machine with a board."""
    assert unpinned_actions(workflow_document(BENCH_WORKFLOW)) == []


@pytest.mark.parametrize(
    "used",
    ["actions/checkout@v7", "actions/checkout@main", "actions/checkout", "actions/upload-artifact@v7.0.1"],
)
def test_a_mutable_action_reference_is_caught(used: str) -> None:
    """The predicate has to be able to fail, or the test above proves nothing."""
    workflow = {"jobs": {"only": {"steps": [{"uses": used}]}}}

    assert unpinned_actions(workflow) == [used]


def test_a_commit_pinned_action_is_accepted() -> None:
    pinned = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
    workflow = {"jobs": {"only": {"steps": [{"uses": pinned}, {"run": "echo hello"}]}}}

    assert unpinned_actions(workflow) == []


def test_the_bench_job_runs_the_demo_where_its_configuration_is_bound() -> None:
    """`workspace_root` is absolute and mandatory, and it names this directory."""
    assert bench_job()["defaults"]["run"]["working-directory"] == DEMO_DIRECTORY


def test_the_bench_job_runs_the_demo_the_way_its_readme_documents_it() -> None:
    """Doctor, then the build, then the declared plan, then the pytest variant.

    Doctor before the plan because an unreadable bench is a clearer failure there
    than half way through a run, and the evidence after the plan because it is
    built from that run's own report.
    """
    lines = run_lines(bench_job())

    doctor = line_index(lines, "agentic-hil doctor")
    plan = line_index(lines, "agentic-hil test-reactor --test-config testconfig.yaml")
    suite = line_index(lines, "pytest tests/")
    evidence = line_index(lines, "agentic-hil run-evidence")
    assert doctor < plan < suite < evidence, lines
    assert "cmake --preset Debug" in lines
    assert "cmake --build --preset Debug" in lines


def test_the_evidence_is_built_from_this_runs_own_report() -> None:
    """Never the shared `last-report.json`, which a refused plan never writes.

    A plan refused before its first step leaves the shared file holding an
    earlier run's report, so a job that read it would publish that report under
    this run's name. `--json` is written on every path, a refusal included, and
    it reaches the file as the plan wrote it, through the withholding wrapper's
    `--stdout-file` (see the withholding tests below).
    """
    lines = run_lines(bench_job())
    plan = lines[line_index(lines, "agentic-hil test-reactor")]
    evidence = lines[line_index(lines, "agentic-hil run-evidence")]

    assert "--json" in plan
    report = option_value(shlex.split(plan), "--stdout-file")
    assert report, plan
    assert f"--report {report}" in evidence
    assert " --out " in evidence
    assert "last-report.json" not in evidence


def test_every_hardware_action_on_the_bench_goes_through_the_cli() -> None:
    """No raw debugger command, no serial line opened behind the tool's back.

    A hardware action outside the CLI is one nothing validated against the
    configuration, nothing locked against a second run, and nothing recorded in
    the audit chain.
    """
    lines = run_lines(bench_job())

    assert [line for line in lines if line.startswith("agentic-hil ")], lines
    for line in lines:
        assert not RAW_HARDWARE.search(line), line


def test_the_bench_job_installs_nothing_and_downloads_nothing() -> None:
    """The installation on that machine is the operator's, and may be offline."""
    for line in run_lines(bench_job()):
        assert "pip install" not in line, line
        assert not FETCH_TOOL.search(line), line


@pytest.mark.parametrize(
    "command",
    [
        "openocd -f board/st_nucleo_f4.cfg -c 'program firmware.elf'",
        "STM32_Programmer_CLI -c port=SWD -w firmware.elf",
        "stty -F /dev/ttyACM0 115200",
        "candump can0",
    ],
)
def test_a_raw_hardware_command_is_caught(command: str) -> None:
    """The predicate has to be able to fail, or the test above proves nothing."""
    assert RAW_HARDWARE.search(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "agentic-hil doctor",
        "agentic-hil test-reactor --test-config testconfig.yaml",
        "cmake --build --preset Debug",
        "pytest tests/",
    ],
)
def test_a_command_that_goes_through_the_tool_is_accepted(command: str) -> None:
    assert RAW_HARDWARE.search(command) is None
    assert FETCH_TOOL.search(command) is None


def test_the_bench_run_uploads_its_evidence_whatever_the_run_did() -> None:
    """The red run is the one whose evidence matters most, and it is kept.

    Whatever the run did, once what names the bench has been withheld from it:
    the condition is the one the withholding tests below hold.
    """
    upload = [step for step in bench_job()["steps"] if "upload-artifact" in str(step.get("uses", ""))]

    assert len(upload) == 1, upload
    assert upload[0]["if"] == UPLOAD_ONCE_WITHHELD
    assert upload[0]["with"]["retention-days"] == 14
    assert f"{DEMO_DIRECTORY}/artifacts/" in upload[0]["with"]["path"]


# The machine's run lock, the one tools/run_lock.py keeps and every container
# runner on that machine queues on before it builds anything. The job takes it
# before its first step that reaches the board and gives it back after its last,
# so a run started on the machine meanwhile waits for the job rather than
# meeting it as `device_busy` in the middle of a plan, and the job waits for such
# a run the same way.
RUN_LOCK = "tools/run_lock.py"
# What the job's own work had before it queued for the machine, and still has:
# the wait has a limit of its own, on the step that waits, so a long queue fails
# that step instead of stopping a plan half way through a flash.
BENCH_WORK_MINUTES = 20


def run_lock_step(action: str) -> tuple[int, dict, list[str]]:
    """The one bench step that runs `run_lock.py <action>`: its index, the step, its command."""
    found = []
    for index, step in enumerate(bench_job()["steps"]):
        lines = run_lines({"steps": [step]})
        commands = [shlex.split(line) for line in lines]
        if any(action in command and any(word.endswith(RUN_LOCK) for word in command) for command in commands):
            found.append((index, step, commands))
    assert len(found) == 1, found
    index, step, commands = found[0]
    assert len(commands) == 1, commands
    return index, step, commands[0]


def step_index(needle: str) -> int:
    """The index of the one bench step whose command runs `needle`."""
    found = [index for index, step in enumerate(bench_job()["steps"]) if needle in step.get("run", "")]
    assert len(found) == 1, (needle, found)
    return found[0]


def resolved_script(step: dict, script: str) -> str:
    """Where a step's script is, from the workspace root, whatever directory the step runs in."""
    return posixpath.normpath(posixpath.join(step.get("working-directory", DEMO_DIRECTORY), script))


def test_the_bench_job_takes_the_machines_run_lock_before_it_reaches_the_board() -> None:
    """Queued behind any run already on the machine, and held for the job's life.

    `exec`, so the command is the step's own process and its parent is the job's
    process, the one `--for-the-life-of` names with `$PPID`: the lock follows
    the job rather than the step that took it, and a job that ends however it
    ends leaves a record naming a process that is gone, which the next run on
    the machine breaks as stale. No `--no-wait`, because a nightly that met
    another run would otherwise fail instead of running after it. The state
    goes where the runner empties before and after every job.
    """
    index, step, command = run_lock_step("take")

    assert command[:2] == ["exec", "python3"], command
    assert resolved_script(step, command[2]) == RUN_LOCK, (step, command)
    assert command[3] == "take", command
    assert option_value(command, "--for-the-life-of") == "$PPID", command
    assert (option_value(command, "--state") or "").startswith("$RUNNER_TEMP/"), command
    assert option_value(command, "--tool") == ".github/workflows/hardware-bench.yml", command
    assert option_value(command, "--runs-for"), command
    assert "--no-wait" not in command, command
    assert "if" not in step, step
    assert index < step_index("agentic-hil doctor"), index


def test_the_bench_job_gives_the_lock_back_after_its_last_step_on_the_board_whatever_happened() -> None:
    """From the state the take wrote, after the plan and the pytest variant, always.

    `always()`, because a red plan and a cancelled run hold the machine as much
    as a green one; a take that never held it finds nothing to give back and
    says so. Nothing after it reaches the board: the evidence is built from the
    report the plan already wrote.
    """
    _, _, taken = run_lock_step("take")
    index, step, command = run_lock_step("give-back")

    assert command[0] == "python3", command
    assert resolved_script(step, command[1]) == RUN_LOCK, (step, command)
    assert command[2] == "give-back", command
    assert option_value(command, "--state") == option_value(taken, "--state"), (command, taken)
    assert step["if"] == "always()", step
    assert index > step_index("agentic-hil test-reactor"), index
    assert index > step_index("pytest tests/"), index
    for later in bench_job()["steps"][index + 1 :]:
        assert "agentic-hil doctor" not in later.get("run", ""), later
        assert "test-reactor" not in later.get("run", ""), later
        assert "pytest" not in later.get("run", ""), later


def test_the_wait_for_the_machine_never_eats_into_the_time_the_jobs_work_has() -> None:
    """The wait has its own limit, and the job's is that limit plus the work's twenty minutes.

    Before the job queued for the machine it had twenty minutes for the whole
    of its work. A wait counted against that would stop a plan that started
    late in the middle of a flash, so the step that waits fails on its own
    limit instead, before anything reached the board.
    """
    _, step, _ = run_lock_step("take")

    assert isinstance(step["timeout-minutes"], int), step
    assert bench_job()["timeout-minutes"] == step["timeout-minutes"] + BENCH_WORK_MINUTES


# What names the bench, kept out of what anybody can read. The job's log and its
# uploaded evidence are public, and doctor, the plan's report, the OpenOCD logs
# and the port logs name the probe by its serial number and the machine by its
# paths. tools/withhold.py withholds both the way tools/bench_in_container.py
# does in the gate's log and the distributions' reports, by the runner's own
# withholding: every command this job runs on the board runs through it, and the
# evidence is withheld in place before it is uploaded.
WITHHOLD = "tools/withhold.py"
# The id of the step that withholds the evidence, and the upload's condition:
# whatever the run did, as before, and only once that step has succeeded.
WITHHOLD_STEP_ID = "withhold"
UPLOAD_ONCE_WITHHELD = "${{ always() && steps.withhold.outcome == 'success' }}"
# What the bench job runs on its own that names nothing: the release's number.
NAMES_NOTHING = (["agentic-hil", "--version"],)


def withheld_commands(step: dict) -> list[list[str]]:
    """Every command line a step runs, as words."""
    return [shlex.split(line) for line in run_lines({"steps": [step]})]


def test_every_command_the_bench_job_runs_on_the_board_prints_through_the_withholding() -> None:
    """Doctor, the plan, the pytest variant and the evidence, each through `withhold.py run`.

    Doctor names the probe by its serial number and the port by a link that
    carries it, a red plan or a failing test says which probe it was, and the
    evidence says where the reports were. Each is run by the wrapper, which
    prints both its streams withheld and exits with the command's status, so a
    red step stays red. Only the release's number is printed directly.
    """
    wrapped = []
    for step in bench_job()["steps"]:
        for command in withheld_commands(step):
            if not ({"agentic-hil", "pytest"} & set(command)) or command in NAMES_NOTHING:
                continue
            assert command[0] == "python3", command
            assert resolved_script(step, command[1]) == WITHHOLD, (step, command)
            assert command[2] == "run", command
            assert "--" in command, command
            wrapped.append(shlex.join(command[command.index("--") + 1 :]))

    for needed in ("agentic-hil doctor", "agentic-hil test-reactor", "pytest tests/", "agentic-hil run-evidence"):
        assert any(command.startswith(needed) for command in wrapped), (needed, wrapped)


def test_the_evidence_is_withheld_in_place_before_it_is_uploaded_and_uploaded_only_then() -> None:
    """After the last step that writes it, before the upload, whatever the run did.

    Every path the upload takes is a path the step withholds, resolved from the
    workspace root, so a directory added to the upload and not to this step
    fails here. The upload waits for the step to succeed: a step that could not
    withhold, because no attached probe showed a serial number to withhold, is a
    step after which nothing goes out.
    """
    steps = bench_job()["steps"]
    found = [(index, step) for index, step in enumerate(steps) if step.get("id") == WITHHOLD_STEP_ID]
    assert len(found) == 1, found
    index, step = found[0]
    commands = withheld_commands(step)
    assert len(commands) == 1, commands
    command = commands[0]
    upload = [i for i, later in enumerate(steps) if "upload-artifact" in str(later.get("uses", ""))]

    assert command[0] == "python3", command
    assert resolved_script(step, command[1]) == WITHHOLD, (step, command)
    assert command[2] == "files", command
    assert step["if"] == "always()", step
    assert step_index("agentic-hil run-evidence") < index < upload[0], (index, upload)
    withheld = {resolved_script(step, path) for path in command[3:]}
    uploaded = {posixpath.normpath(path.strip()) for path in steps[upload[0]]["with"]["path"].split("\n") if path.strip()}
    assert withheld == uploaded, (withheld, uploaded)
    assert steps[upload[0]]["if"] == UPLOAD_ONCE_WITHHELD, steps[upload[0]]


# The bench tier on every other distribution tools/bench_in_container.py builds
# its image on, one after another on the same board once the demo's job is done,
# each distribution's report and log uploaded under a name of its own.
DISTRIBUTION_RUNNER = "tools/bench_in_container.py"
DISTRIBUTION_RESULTS = "bench-results"
# Measured on the bench on 2026-09-27 and 2026-09-28, from the moment a run held
# the machine to its verdict, each image built without a cache of its own layers:
# Ubuntu 24.04 12m42s, Debian 12 11m43s and Fedora 44 19m26s, the slowest, of
# which its build took 2m23s and the others' about a minute and a half. Ubuntu
# 22.04's run ends within four minutes, since its OpenOCD refuses every run on the
# board before it starts (see tools/bench/README.md). A step's limit counts its
# wait for the machine too, as the gate's does, so the floor is twice the slowest
# run, rounded up: a whole run of the tier started on the machine itself in front
# of a distribution still leaves it its own time. The job's limit is the four
# steps' and room for the checkout and the uploads, which took seconds.
DISTRIBUTION_STEP_FLOOR_MINUTES = 39
ROOM_AROUND_THE_DISTRIBUTIONS_MINUTES = 5
# The check of the room the builds have on the runner's disk, by the id the
# distributions name it by: each runs unless the run was cancelled, and only
# once the check has found that room.
ROOM_STEP_ID = "room"
# The killed flash (#620): its own stage after each distribution's tier, under
# the live device tree, with the forced USB reset beside it; the tier leaves
# both out by the mark they carry.
REENUMERATES_THE_PROBE = "reenumerates_the_probe"
LIVE_DEVICE_TREE = "--live-device-tree"
TIER_ARGUMENTS = ["--", "tests/bench", "-v", "-m", f"not {REENUMERATES_THE_PROBE}"]
KILLED_FLASH_ARGUMENTS = [
    "--", "-v", "-m", REENUMERATES_THE_PROBE, "tests/bench/test_bench_faults.py", "tests/bench/usb_reset_reenumeration.py",
]
DISTRIBUTION_CONDITION = "${{ !cancelled() && steps.room.outcome == 'success' }}"
# The four images are 1.5 to 2.9 GB each on the bench, and a build copies the
# layer it commits through a temporary directory before the layer lands in the
# store. A floor, as the limits above are.
ROOM_THE_BUILDS_NEED_GIB = 6
# Working containers go before the labelled bench images and dangling layers.
# Bench images are removed without force so an in-use image is refused; base
# images keep their names and stay for the next build.
STOPPED_BUILDS = [
    "podman",
    "ps",
    "--all",
    "--external",
    "--no-trunc",
    "--format",
    '{{if eq .State "storage"}}{{.ID}}{{end}}',
]
REMOVE_THEM = ["xargs", "--no-run-if-empty", "podman", "rm", "--force"]
LIST_BENCH_IMAGES = ["podman", "image", "ls", "--quiet", "--filter", "label=agentic-hil.image=bench-tier"]
REMOVE_BENCH_IMAGES = ["xargs", "--no-run-if-empty", "podman", "image", "rm"]
IMAGE_STORE_TOOL = "tools/bench_image_store.py"
PRUNE_UNNAMED_IMAGES = ["podman", "image", "prune", "--force"]


def distributions_job() -> dict:
    return workflow_document(BENCH_WORKFLOW)["jobs"]["distributions"]


def runner_distributions() -> tuple[str, ...]:
    """What the runner's `--distribution` offers, in its own order.

    Read from the runner rather than repeated here, so a distribution it gains
    is one the nightly has to prove before this goes green again. Imported only
    once the workflow has been read: an unpacked source distribution carries
    neither the workflow nor tools/, and skips at the first.
    """
    tools = str(REPOSITORY_ROOT / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    import bench_in_container

    return tuple(bench_in_container.DISTRIBUTIONS)


def distribution_steps() -> list[tuple[str, dict, dict]]:
    """Each distribution the job runs, in order: its name, its tier's run step, and the step after its killed flash."""
    steps = distributions_job()["steps"]
    found = []
    for index, step in enumerate(steps):
        if DISTRIBUTION_RUNNER not in step.get("run", "") or LIVE_DEVICE_TREE in step["run"]:
            continue
        lines = run_lines({"steps": [step]})
        assert len(lines) == 1, lines
        command = shlex.split(lines[0])
        distribution = option_value(command, "--distribution")
        assert distribution, command
        following = steps[index + 2] if index + 2 < len(steps) else {}
        found.append((distribution, step, following))
    return found


def test_the_other_distributions_run_after_the_nightlys_job_on_the_same_board() -> None:
    """After the demo's job, on its runner, after a red one too, never after a cancel.

    What the tier proves on another distribution does not depend on what the
    demo found, so a red demo still gets its distributions; a cancelled run
    starts nothing more on the machine. A fork has no runner behind these
    labels either.
    """
    job = distributions_job()

    assert job["needs"] == "bench", job
    assert job["runs-on"] == BENCH_LABELS
    assert " ".join(job["if"].split()) == "${{ !cancelled() && github.repository == 'agentic-hil/agentic-hil' }}", job
    checkouts = [step for step in job["steps"] if "actions/checkout" in str(step.get("uses", ""))]
    assert len(checkouts) == 1, checkouts
    assert checkouts[0]["with"]["persist-credentials"] is False, checkouts


def test_every_distribution_the_runner_builds_runs_its_whole_tier_one_after_another() -> None:
    """The runner, once per distribution, in its own order, and nothing else.

    The whole tier each time, so nothing after `--`, and `exec` for the gate's
    reason: the runner is the step's process and the SIGINT a cancelled run
    sends reaches it rather than a shell. After a red distribution the next
    still runs; after a cancel, none, and none once the check of the runner's
    disk found no room for the images. Each takes the machine's run lock
    itself, as the gate's run does, and queues for it, and each states, as the
    gate's does, that the board's USB-UART adapter is there.

    Each names its probe by the directory whose authoritative configuration
    binds it, and that is the demo's directory, the one the job before it
    drives the board from: the probe the distributions run against is the one
    the bench's operator bound, never one the runner chose among several, and
    never one this file names by serial number or node.
    """
    ran = distribution_steps()
    demo = bench_job()["defaults"]["run"]["working-directory"]

    assert demo == DEMO_DIRECTORY
    assert [distribution for distribution, _, _ in ran] == list(runner_distributions()), ran
    for distribution, step, _ in ran:
        line = run_lines({"steps": [step]})[0]
        command = shlex.split(line)
        assert command == [
            "exec", "python3", DISTRIBUTION_RUNNER, "--distribution", distribution, "--probe-from-config", demo,
            "--require-usb-uart", "--output", f"{DISTRIBUTION_RESULTS}/{distribution}", *TIER_ARGUMENTS,
        ], command
        assert step["if"] == DISTRIBUTION_CONDITION, step
        assert "working-directory" not in step, step
        assert not RAW_HARDWARE.search(line), line
        assert not FETCH_TOOL.search(line), line


def test_each_distribution_runs_the_killed_flash_right_after_its_tier_under_the_live_device_tree() -> None:
    """The killed flash and the forced USB reset, on the tier's image, in a stage of their own (#620).

    Under `--live-device-tree` the port's name leads to the node the kernel
    created again, where the tier's fixed bindings keep the one it removed. The
    report goes into a directory inside the distribution's, which its upload
    takes along.
    """
    steps = distributions_job()["steps"]
    for distribution, tier, _ in distribution_steps():
        killed = steps[steps.index(tier) + 1]
        line = run_lines({"steps": [killed]})[0]
        assert shlex.split(line) == [
            "exec", "python3", DISTRIBUTION_RUNNER, "--distribution", distribution, "--runtime", "podman",
            LIVE_DEVICE_TREE, "--probe-from-config", DEMO_DIRECTORY,
            "--output", f"{DISTRIBUTION_RESULTS}/{distribution}/live-device-tree", *KILLED_FLASH_ARGUMENTS,
        ], line
        assert killed["if"] == DISTRIBUTION_CONDITION, killed
        assert "working-directory" not in killed, killed


def test_each_distributions_report_and_log_are_uploaded_under_its_own_name_whatever_happened() -> None:
    """Right after its run, so a later distribution's limit cannot cost an earlier one's report."""
    for distribution, _, upload in distribution_steps():
        assert "upload-artifact" in str(upload.get("uses", "")), (distribution, upload)
        assert upload["if"] == "always()", upload
        assert upload["with"]["name"] == f"bench-tier-{distribution}", upload
        assert upload["with"]["path"].strip() == f"{DISTRIBUTION_RESULTS}/{distribution}/", upload
        assert upload["with"]["if-no-files-found"] == "warn", upload
        assert upload["with"]["retention-days"] == 14, upload


def test_each_distribution_reports_space_before_building_and_retires_its_image_after_upload() -> None:
    steps = distributions_job()["steps"]
    for distribution, build, upload in distribution_steps():
        index = steps.index(build)
        before = steps[index - 1]
        after = steps[index + 3]
        assert steps[index + 2] == upload
        assert before["run"] == f"python3 {IMAGE_STORE_TOOL} before --distribution {distribution}"
        assert before["if"] == DISTRIBUTION_CONDITION
        assert before["continue-on-error"] is True
        assert before["timeout-minutes"] == 5
        assert after["run"] == f"python3 {IMAGE_STORE_TOOL} after --distribution {distribution}"
        assert after["if"] == "always()"
        assert after["continue-on-error"] is True
        assert after["timeout-minutes"] == 30


def test_the_distributions_run_inside_a_limit_measured_on_the_bench() -> None:
    """Each distribution has room for what the slowest one took, and the job for all of them.

    A floor rather than the number itself, as the hosted suite's limit is:
    raising it needs no edit here, lowering it back into the measured range
    does. The job's limit is the steps' together and the room around them, the
    clearings of the image store and the check of the disk among the steps, so
    no distribution loses its time to the ones before it or to them.
    """
    limits = [step["timeout-minutes"] for step in distributions_job()["steps"] if DISTRIBUTION_RUNNER in step.get("run", "")]
    others = [
        step.get("timeout-minutes")
        for step in distributions_job()["steps"]
        if "run" in step and DISTRIBUTION_RUNNER not in step["run"]
    ]

    for limit in limits:
        assert isinstance(limit, int) and limit >= DISTRIBUTION_STEP_FLOOR_MINUTES, limits
    for limit in others:
        assert isinstance(limit, int), others
    needed = sum(limits) + sum(others) + ROOM_AROUND_THE_DISTRIBUTIONS_MINUTES
    assert distributions_job()["timeout-minutes"] >= needed, (limits, others)


def image_store_clearings() -> list[tuple[int, dict]]:
    """Each step of the job that prunes the image store: its index and the step."""
    steps = distributions_job()["steps"]
    return [(index, step) for index, step in enumerate(steps) if "image prune" in step.get("run", "")]


def room_check() -> tuple[int, dict]:
    """The step that checks the room the images have on the runner's disk: its index and the step."""
    found = [(index, step) for index, step in enumerate(distributions_job()["steps"]) if step.get("id") == ROOM_STEP_ID]
    assert len(found) == 1, found
    return found[0]


def test_the_job_runs_the_distributions_the_clearings_and_the_check_and_nothing_else() -> None:
    """Every step that runs a command is one the tests here hold."""
    steps = distributions_job()["steps"]
    held = {index for index, _ in image_store_clearings()} | {room_check()[0]}
    held |= {index for index, step in enumerate(steps) if IMAGE_STORE_TOOL in step.get("run", "")}
    held |= {index for index, step in enumerate(steps) if DISTRIBUTION_RUNNER in step.get("run", "")}

    assert {index for index, step in enumerate(steps) if "run" in step} == held, steps


def test_the_image_store_is_cleared_before_the_first_build_and_after_the_last_whatever_happened() -> None:
    """Before the check of the room, which measures what the clearing left, and as the job's last step.

    The first clearing runs once the checkout has, so what earlier nights left
    is gone before the room is measured and anything is built. The last runs
    whatever the night did, so a red night and a cancelled one do not leave
    their layers and their stopped builds to the next night's room either.
    """
    steps = distributions_job()["steps"]
    clearings = image_store_clearings()
    room, _ = room_check()
    first_build = min(index for index, step in enumerate(steps) if DISTRIBUTION_RUNNER in step.get("run", ""))

    assert len(clearings) == 2, clearings
    (before, first), (after, last) = clearings
    assert "if" not in first, first
    assert before < room < first_build, (before, room, first_build)
    assert last["if"] == "always()", last
    assert after == len(steps) - 1, (after, len(steps))


def test_each_clearing_removes_the_stopped_builds_then_the_unnamed_images_under_the_machines_run_lock() -> None:
    """The run lock covers stopped builds, labelled images and dangling layers.

    Under the machine's run lock, the one each build queues on: a run of the
    tier started on the machine itself builds in the same store, and a working
    container removed under a build is a build that fails. The take follows the
    step's own shell, `$$`, the process that starts it, so a step that fails
    before it gives the lock back leaves a record the next build breaks as
    stale; no `--no-wait`, so it queues behind such a run as the builds do; the
    state goes where the runner empties before and after every job, each
    clearing's its own. `bash` for `pipefail`: a listing that failed is a failed
    step and not one that found nothing to remove.
    """
    import bench_in_container

    assert LIST_BENCH_IMAGES[-1] == f"label={bench_in_container.IMAGE_LABEL}"
    states = []
    for _, step in image_store_clearings():
        commands = [shlex.split(line) for line in run_lines({"steps": [step]})]
        assert len(commands) == 5, commands
        take, stopped_builds, bench_images, prune, give_back = commands
        state = option_value(take, "--state") or ""

        assert take[:3] == ["python3", RUN_LOCK, "take"], take
        assert option_value(take, "--for-the-life-of") == "$$", take
        assert state.startswith("$RUNNER_TEMP/"), take
        assert option_value(take, "--tool") == ".github/workflows/hardware-bench.yml", take
        assert option_value(take, "--runs-for"), take
        assert "--no-wait" not in take, take
        assert "|" in stopped_builds, stopped_builds
        bar = stopped_builds.index("|")
        assert stopped_builds[:bar] == STOPPED_BUILDS, stopped_builds
        assert stopped_builds[bar + 1 :] == REMOVE_THEM, stopped_builds
        bar = bench_images.index("|")
        refused = bench_images.index("||")
        assert bench_images[:bar] == LIST_BENCH_IMAGES, bench_images
        assert bench_images[bar + 1 : refused] == REMOVE_BENCH_IMAGES, bench_images
        assert bench_images[refused + 1] == "echo", bench_images
        assert bench_images[refused + 2].startswith("::warning::"), bench_images
        assert prune == PRUNE_UNNAMED_IMAGES, prune
        assert give_back == ["python3", RUN_LOCK, "give-back", "--state", state], give_back
        assert step["shell"] == "bash", step
        assert step["timeout-minutes"] == 30, step
        assert "working-directory" not in step, step
        for command in commands:
            assert not RAW_HARDWARE.search(shlex.join(command)), command
            assert not FETCH_TOOL.search(shlex.join(command)), command
        states.append(state)
    assert len(set(states)) == 2, states


def test_the_room_for_the_images_is_checked_unless_the_run_was_cancelled() -> None:
    """After the first clearing whatever it did, in Python, with a limit of its own.

    A clearing that failed still leaves the night its builds when the room is
    there: the check is what decides, and the distributions name it by its id.
    """
    _, step = room_check()

    assert step["if"] == "${{ !cancelled() }}", step
    assert step["shell"] == "python3 {0}", step
    assert isinstance(step["timeout-minutes"], int), step
    assert f"steps.{ROOM_STEP_ID}.outcome == 'success'" in DISTRIBUTION_CONDITION


GIB = 1024**3
# Where a rootless store is, for the check to ask about and never print: the
# path names the runner's account.
A_STORE = "/home/someone/.local/share/containers/storage"


def check_the_room(
    monkeypatch: pytest.MonkeyPatch, free: dict[str, float], info: Exception | None = None
) -> tuple[object, list[str]]:
    """The check's own source, run against a machine with `free` GiB in each place.

    How it exited, None for a check that passed, and every place it asked about.
    `info` is what `podman info` raises instead of naming the store; a place
    missing from `free` is a directory that is not there.
    """
    asked: list[str] = []

    def podman(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        assert command == ["podman", "info", "--format", "{{.Store.GraphRoot}}"], command
        if info is not None:
            raise info
        return subprocess.CompletedProcess(command, 0, stdout=f"{A_STORE}\n", stderr="")

    def disk_usage(place: str) -> SimpleNamespace:
        asked.append(place)
        if place not in free:
            raise FileNotFoundError(2, "No such file or directory", place)
        return SimpleNamespace(total=1000 * GIB, used=0, free=int(free[place] * GIB))

    _, step = room_check()
    monkeypatch.setattr(subprocess, "run", podman)
    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    try:
        exec(compile(step["run"], "the room check", "exec"), {"__name__": "__main__"})
    except SystemExit as stopped:
        return stopped.code, asked
    return None, asked


@pytest.mark.parametrize("free", [4.3, ROOM_THE_BUILDS_NEED_GIB - 0.1])
def test_without_room_for_the_images_nothing_is_built_and_the_runners_machine_is_named_as_the_cause(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], free: float
) -> None:
    """One line with the room there is and the room the builds need, in place of four builds failing in turn.

    Each of those failed with `no space left on device` part way through its
    build, and the log left its reader to work out that the commit had nothing
    to do with it. The store's path is not printed, since it names the runner's
    account.
    """
    monkeypatch.delenv("TMPDIR", raising=False)

    code, asked = check_the_room(monkeypatch, {A_STORE: free, "/var/tmp": free})
    out = capsys.readouterr().out
    needed = re.search(r"below the (\d+) GiB", out)

    assert code == 1, out
    assert out.startswith(f"::error title=Runner disk full::{free:.1f} GiB free on the runner's disk"), out
    assert needed and int(needed[1]) >= ROOM_THE_BUILDS_NEED_GIB, out
    assert "The cause is the runner's machine, not the commit." in out, out
    assert A_STORE not in out, out
    assert sorted(asked) == sorted([A_STORE, "/var/tmp"]), asked


def test_with_room_for_the_images_the_check_says_how_much_and_the_builds_go_ahead(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TMPDIR", raising=False)

    code, _ = check_the_room(monkeypatch, {A_STORE: 64.0, "/var/tmp": 64.0})
    out = capsys.readouterr().out

    assert code is None, out
    assert out.startswith("64.0 GiB free on the runner's disk"), out
    assert "::error" not in out, out
    assert A_STORE not in out, out


@pytest.mark.parametrize("temporary", [None, "/scratch"])
def test_the_room_is_the_lesser_of_the_store_and_the_directory_a_build_copies_its_layers_through(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], temporary: str | None
) -> None:
    """`$TMPDIR` where the machine sets one and `/var/tmp` otherwise, the directory Podman copies a layer through."""
    if temporary is None:
        monkeypatch.delenv("TMPDIR", raising=False)
    else:
        monkeypatch.setenv("TMPDIR", temporary)
    copied_through = temporary or "/var/tmp"

    code, asked = check_the_room(monkeypatch, {A_STORE: 64.0, copied_through: 5.9})
    out = capsys.readouterr().out

    assert code == 1, out
    assert out.startswith("::error title=Runner disk full::5.9 GiB free"), out
    assert sorted(asked) == sorted([A_STORE, copied_through]), asked


@pytest.mark.parametrize(
    ("info", "free"),
    [
        (subprocess.CalledProcessError(125, ["podman", "info"]), {}),
        (subprocess.TimeoutExpired(["podman", "info"], 120), {}),
        (FileNotFoundError(2, "No such file or directory", "podman"), {}),
        (None, {"/var/tmp": 64.0}),
    ],
    ids=["podman-failed", "podman-hung", "no-podman", "no-store"],
)
def test_a_check_that_cannot_read_the_room_builds_nothing_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    info: Exception | None,
    free: dict[str, float],
) -> None:
    """A store nothing could measure is not a store with room, and the cause is still the machine."""
    monkeypatch.delenv("TMPDIR", raising=False)

    code, _ = check_the_room(monkeypatch, free, info)
    out = capsys.readouterr().out

    assert code == 1, out
    assert out.startswith("::error title=Runner disk not checked::"), out
    assert "The cause is the runner's machine, not the commit." in out, out
    assert A_STORE not in out, out


# The gate: the bench tier, run by tools/bench_in_container.py in its image on
# the same board, for one commit a maintainer names when starting it.

GATE_WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "bench-gate.yml"
GATE_RUNNER = "tools/bench_in_container.py"
# Where the report and the log land, as the run steps say and the upload reads:
# the tier's in the directory itself, the stage's without the device group in a
# directory of its own inside it.
GATE_RESULTS = "$BENCH_RESULTS"
GATE_STAGE_RESULTS = f"{GATE_RESULTS}/without-device-group"
GATE_KILLED_FLASH = "Run the killed flash under the live device tree"
GATE_UPLOAD_RESULTS = "${{ env.BENCH_RESULTS }}/"
# The directory whose authoritative configuration names the probe, as the run
# steps spell it from the named commit's checkout they work in: the demo's
# directory of the nightly's checkout at the workspace root, beside the gate's.
GATE_PROBE_CONFIG = "../examples/nucleo-f446re_demo"


def gate_job() -> dict:
    return workflow_document(GATE_WORKFLOW)["jobs"]["bench-tier"]


def gate_checkouts() -> list[dict]:
    return [step for step in gate_job()["steps"] if "actions/checkout" in str(step.get("uses", ""))]


def gate_run_steps() -> list[dict]:
    """The tier's step, then the step of the stage that withholds the probe's groups."""
    running = [
        step for step in gate_job()["steps"]
        if "run" in step
        and "bench_diagnostic.py" not in step.get("run", "")
        and "recovery_check.py" not in step.get("run", "")
        and "pyocd_recordings.py" not in step.get("run", "")
        and "cubeprogrammer_recordings.py" not in step.get("run", "")
        and "usb_reset_reenumeration.py" not in step.get("run", "")
    ]
    assert len(running) == 2, running
    return running


def test_the_gate_is_started_by_hand_and_by_nothing_else() -> None:
    """Dispatch only: no pull request, no push, no schedule, no other workflow.

    The gate puts a commit's tests on the board, and which commit goes there is
    a maintainer's decision each time, a pull request's head included. No
    trigger may make it on a maintainer's behalf, and the nightly proof of what
    is merged is `hardware-bench.yml`'s schedule, not this file's.
    """
    subscribed = triggers(workflow_document(GATE_WORKFLOW))

    assert set(subscribed) == {"workflow_dispatch"}, subscribed
    for trigger in (*UNTRUSTED_TRIGGERS, "push", "schedule"):
        assert trigger not in subscribed, trigger


def test_the_gate_asks_which_commit_to_run() -> None:
    inputs = triggers(workflow_document(GATE_WORKFLOW))["workflow_dispatch"]["inputs"]

    assert set(inputs) == {"ref", "diagnose_only", "run_recovery_check", "cubeprogrammer_asset_id", "run_pyocd_recordings", "run_cubeprogrammer_recordings", "run_usb_reset_reenumeration"}, inputs
    assert inputs["ref"]["required"] is True
    assert inputs["ref"]["type"] == "string"
    assert inputs["diagnose_only"]["default"] is False
    assert inputs["diagnose_only"]["type"] == "boolean"
    assert inputs["run_recovery_check"]["default"] is False
    assert inputs["run_recovery_check"]["type"] == "boolean"
    assert inputs["cubeprogrammer_asset_id"]["required"] is False
    assert inputs["run_pyocd_recordings"]["default"] is False
    assert inputs["run_pyocd_recordings"]["type"] == "boolean"
    assert inputs["run_cubeprogrammer_recordings"]["default"] is False
    assert inputs["run_cubeprogrammer_recordings"]["type"] == "boolean"
    assert inputs["run_usb_reset_reenumeration"]["default"] is False
    assert inputs["run_usb_reset_reenumeration"]["type"] == "boolean"


def test_the_gate_drives_no_board_but_the_one_its_labels_name() -> None:
    """No stage hands the tier a second board, and no input asks for one.

    The runner is addressed as the bench that holds the Nucleo-F446RE, and the
    account it runs as opens that board's probe and the USB-UART adapter wired
    to it and no other device on the machine. A stage for another board, such
    as the ESP32 stage, would be refused there on every dispatch, so the gate
    has none; that stage runs from a terminal on the machine.
    """
    inputs = triggers(workflow_document(GATE_WORKFLOW))["workflow_dispatch"]["inputs"]

    assert not [name for name in inputs if "esp32" in name], inputs
    for step in gate_job()["steps"]:
        assert "--esp32" not in step.get("run", ""), step
        assert "esp32_recordings.py" not in step.get("run", ""), step


def test_the_gate_runs_on_the_nightlys_board_and_queues_with_it() -> None:
    """The same labels, the same repository guard, and the nightly's group.

    Sharing the group is what keeps a dispatched gate from starting while the
    nightly holds the board, and the reverse; never cancelling in progress is
    what keeps either from being stopped half way through a flash.
    """
    workflow = workflow_document(GATE_WORKFLOW)
    job = gate_job()

    assert job["runs-on"] == BENCH_LABELS
    assert "github.repository == 'agentic-hil/agentic-hil'" in job["if"]
    assert "inputs.diagnose_only" in job["if"]
    assert "inputs.cubeprogrammer_asset_id" in job["if"]
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"]["group"] == BENCH_CONCURRENCY_GROUP
    assert workflow["concurrency"]["cancel-in-progress"] is False
    assert isinstance(job["timeout-minutes"], int), job


def test_the_gate_pins_every_action_by_commit() -> None:
    assert unpinned_actions(workflow_document(GATE_WORKFLOW)) == []


def test_the_gate_runs_the_runner_and_nothing_else() -> None:
    """Two commands, both the runner: the tier, then the stage the tier cannot hold.

    The runner builds the image and runs the tier in it. Nothing on the host
    installs, fetches, writes a configuration or reaches a debugger or a port;
    the product itself runs only inside the container. `exec`, so the runner is
    the step's process and the SIGINT a cancelled run sends reaches it, and not
    a shell that would take it and leave the container running.

    The second command is the stage with the probe attached and this user not
    allowed to open it, which only a container that withholds the groups the
    probe is opened through can put the product in, and which every other test
    of the tier would fail in.

    Both state that the board's USB-UART adapter is there: the runner hands it
    in either way, and without the statement a bench that lost it would pass
    with the tests that drive the board over it deselected.

    Both name the probe by the directory whose authoritative configuration
    binds it, since the bench carries more than one and the runner never
    chooses between them.
    """
    lines = [
        line
        for step in gate_run_steps()
        for line in step.get("run", "").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    assert len(lines) == 2, lines
    tier, stage = (shlex.split(line) for line in lines)
    for command, line in zip((tier, stage), lines, strict=True):
        assert command[:2] == ["exec", "python3"], command
        assert command[2].endswith(GATE_RUNNER), command
        assert not RAW_HARDWARE.search(line), line
        assert not FETCH_TOOL.search(line), line
        for word in ("pip", "agentic-hil", "podman", "docker", "sudo"):
            assert word not in command, command
    source_args = ["--source", "../under-test", "--expected-commit", "$(git -C ../under-test rev-parse HEAD)"]
    probe_args = ["--probe-from-config", GATE_PROBE_CONFIG]
    assert tier[3:] == [*source_args, *probe_args, "--require-usb-uart", "--output", GATE_RESULTS, *TIER_ARGUMENTS], tier
    assert stage[3:] == [
        *source_args, *probe_args, "--without-device-group", "--require-usb-uart", "--output", GATE_STAGE_RESULTS,
    ], stage


def test_the_stage_without_the_device_group_runs_after_the_tier_unless_the_run_was_cancelled() -> None:
    """Its verdict is worth having beside a red tier, and a stopped run starts nothing more.

    It runs second, on the image the tier's run built, and after a red tier
    too: whether the product names a refused probe as one does not depend on
    what the tier found on the board. After a cancelled run, or one the job's
    limit stopped, nothing more goes near the machine.
    """
    tier, stage = gate_run_steps()

    assert "if" in tier and "diagnose_only" in tier["if"], tier
    # Wrapped, because YAML reads a bare leading `!` as a tag.
    assert stage["if"] == (
        chr(36)
        + "{{ !cancelled() && !inputs.diagnose_only && (!inputs.run_recovery_check || steps.recovery_check.outcome == 'success') }}"
    ), stage


def test_the_gate_runs_the_killed_flash_after_the_stage_without_the_device_group_under_the_live_device_tree() -> None:
    """The killed flash and the forced USB reset the tier leaves out, in a stage of their own (#620).

    Only when the USB reset stage is selected, since the stage hands the named
    commit the whole host /dev and a reset. Then after a red tier too, as the
    stage before it, and ahead of the opt-in recordings, which a red one still
    holds back.
    """
    steps = gate_job()["steps"]
    names = [step.get("name") for step in steps]
    killed = steps[names.index(GATE_KILLED_FLASH)]
    _, stage = gate_run_steps()

    assert names.index(GATE_KILLED_FLASH) == steps.index(stage) + 1, names
    assert names.index(GATE_KILLED_FLASH) < names.index("Run pyOCD hardware recordings"), names
    assert killed["if"] == stage["if"].removesuffix(" }}") + " && inputs.run_usb_reset_reenumeration }}", killed
    assert killed["working-directory"] == stage["working-directory"], killed
    command = shlex.split(run_lines({"steps": [killed]})[0])
    assert command[:3] == shlex.split(run_lines({"steps": [stage]})[0])[:3], command
    assert command[3:] == [
        "--runtime", "podman", LIVE_DEVICE_TREE, "--source", "../under-test",
        "--expected-commit", "$(git -C ../under-test rev-parse HEAD)", "--probe-from-config", GATE_PROBE_CONFIG,
        "--output", f"{GATE_RESULTS}/killed-flash", *KILLED_FLASH_ARGUMENTS,
    ], command


def test_the_commit_under_test_runs_only_inside_the_container() -> None:
    """The runner comes from the workflow's own commit; the named one is built and tested.

    Dispatched on a pull request's head, the runner from that head would run on
    the machine itself, as the runner's user, beside the runner's own files.
    So the runner is checked out from the commit the workflow was dispatched
    from, the named commit into a directory of its own, and the run step works
    in the latter with the runner from the former: the named commit reaches the
    machine only as the image the runner builds from it and the tier that image
    runs.
    """
    checkouts = gate_checkouts()
    assert len(checkouts) == 2, checkouts
    harness = [step for step in checkouts if "ref" not in step.get("with", {})]
    named = [step for step in checkouts if step.get("with", {}).get("ref") == "${{ inputs.ref }}"]
    assert len(harness) == 1 and len(named) == 1, checkouts
    harness_path = harness[0]["with"]["path"]
    named_path = named[0]["with"]["path"]
    assert harness_path != named_path

    for step in gate_run_steps():
        assert step["working-directory"] == named_path, step
        command = shlex.split(run_lines({"steps": [step]})[0])
        assert command[2] == f"../{harness_path}/{GATE_RUNNER}", command
        assert command[command.index("--source") + 1] == f"../{named_path}", command
        assert command[command.index("--expected-commit") + 1] == f"$(git -C ../{named_path} rev-parse HEAD)", command


def test_the_gates_board_stages_name_the_probe_the_nightlys_demo_job_drives() -> None:
    """By the demo's directory of the nightly's checkout, which the gate's two sit beside.

    The bench carries more than one probe and the runner never chooses between
    them, so each stage on the demo's board names its probe with
    `--probe-from-config` and none by its nodes. The configuration that option
    reads is the operator's, made once with `agentic-hil init` in the demo's
    directory of the checkout the nightly's jobs make at the workspace root,
    and bound to that directory by its path: the demo's directory in either of
    the gate's own checkouts has none. The gate's job runs in the same
    workspace, so the option, read from the directory each stage works in,
    lands on that one directory.
    """
    nightly = [
        step
        for job in (bench_job(), distributions_job())
        for step in job["steps"]
        if "actions/checkout" in str(step.get("uses", ""))
    ]
    assert nightly and all("path" not in step.get("with", {}) for step in nightly), nightly
    demo = bench_job()["defaults"]["run"]["working-directory"]
    own = {step["with"]["path"] for step in gate_checkouts()}

    named_stages = {
        "Run the opt-in incident recovery check",
        "Run the bench tier in its container",
        "Run the stage without the probe's device group",
        "Run pyOCD hardware recordings",
        "Run CubeProgrammer hardware recordings",
        "Run USB reset and re-enumeration recording",
    }
    stages = [step for step in gate_job()["steps"] if step.get("name") in named_stages]
    assert {step["name"] for step in stages} == named_stages, stages
    for step in stages:
        command = shlex.split(run_lines({"steps": [step]})[0])
        named = option_value(command, "--probe-from-config")
        assert named, (step["name"], command)
        landed = posixpath.normpath(posixpath.join(step["working-directory"], named))
        assert landed == demo, (step["name"], landed)
        assert landed.split("/")[0] not in own, (step["name"], landed)
        assert option_value(command, "--usb-device") is None, command
        assert option_value(command, "--serial-device") is None, command


def test_the_gate_keeps_the_token_out_of_both_checkouts() -> None:
    """Neither checkout leaves the job's token in a `.git/config` a later step could read."""
    for step in gate_checkouts():
        assert step["with"]["persist-credentials"] is False, step


def test_the_named_commit_never_reaches_a_shell() -> None:
    """The ref is typed by whoever starts the gate, so it goes to the checkout
    action as a value and is never expanded into a command line."""
    for step in gate_job()["steps"]:
        assert "${{" not in step.get("run", ""), step


def test_diagnostic_mode_skips_all_bench_tier_commands_and_never_modifies_sysfs() -> None:
    steps = gate_job()["steps"]
    diagnostic = [step for step in steps if "bench_diagnostic.py" in step.get("run", "")]

    assert len(diagnostic) == 1, diagnostic
    assert "inputs.diagnose_only" in diagnostic[0]["if"]
    assert "inputs.cubeprogrammer_asset_id" in diagnostic[0]["if"]
    assert "GH_TOKEN" in diagnostic[0]["env"]
    assert "CUBEPROGRAMMER_ASSET_ID" in diagnostic[0]["env"]
    assert all("diagnose_only" in step.get("if", "") for step in gate_run_steps())
    assert "authorized" not in diagnostic[0].get("run", "")
    assert "bind" not in diagnostic[0].get("run", "")


def test_the_gate_uploads_the_tiers_report_whatever_the_run_did() -> None:
    """The red run's report is the one that matters most, and it is kept."""
    upload = [step for step in gate_job()["steps"] if "upload-artifact" in str(step.get("uses", ""))]

    assert len(upload) == 1, upload
    assert "always()" in upload[0]["if"]
    assert "!inputs.diagnose_only" in upload[0]["if"]
    assert upload[0]["with"]["path"].strip() == GATE_UPLOAD_RESULTS
    assert upload[0]["with"]["if-no-files-found"] == "warn"
    assert upload[0]["with"]["retention-days"] == 14


def test_every_gate_stage_writes_under_the_one_run_scoped_upload_root() -> None:
    """Each selected stage writes beneath the unique root the upload reads."""
    uploaded = next(step for step in gate_job()["steps"] if "upload-artifact" in str(step.get("uses", "")))["with"]["path"].strip()
    assert uploaded == GATE_UPLOAD_RESULTS
    expected = {
        "Run the bench tier in its container": GATE_RESULTS,
        "Run the stage without the probe's device group": GATE_STAGE_RESULTS,
        GATE_KILLED_FLASH: f"{GATE_RESULTS}/killed-flash",
        "Run the opt-in incident recovery check": f"{GATE_RESULTS}/recovery-check",
        "Run pyOCD hardware recordings": f"{GATE_RESULTS}/pyocd",
        "Run CubeProgrammer hardware recordings": f"{GATE_RESULTS}/cubeprogrammer",
        "Run USB reset and re-enumeration recording": f"{GATE_RESULTS}/usb-reset",
    }
    runner_steps = [
        step for step in gate_job()["steps"] if "bench_in_container.py" in step.get("run", "")
    ]
    assert {step["name"] for step in runner_steps} == set(expected)
    for step in runner_steps:
        command = shlex.split(run_lines({"steps": [step]})[0])
        assert command[command.index("--output") + 1] == expected[step["name"]], command
        assert '--output "$BENCH_RESULTS' in step["run"], step


def test_pyocd_recording_stage_gets_live_device_tree_for_bounded_usb_reset_diagnostic() -> None:
    """Only stages that request USB re-enumeration receive the live device tree."""
    runner_steps = {
        step["name"]: step
        for step in gate_job()["steps"]
        if "bench_in_container.py" in step.get("run", "")
    }
    pyocd = runner_steps["Run pyOCD hardware recordings"]
    recovery = runner_steps["Run the opt-in incident recovery check"]
    usb_reset = runner_steps["Run USB reset and re-enumeration recording"]
    default_tier = runner_steps["Run the bench tier in its container"]
    cube = runner_steps["Run CubeProgrammer hardware recordings"]

    for step in (pyocd, usb_reset, recovery):
        command = shlex.split(run_lines({"steps": [step]})[0])
        assert command[command.index("--runtime") + 1] == "podman", command
        assert "--live-device-tree" in command, command
    for step in (default_tier, cube):
        command = shlex.split(run_lines({"steps": [step]})[0])
        assert "--live-device-tree" not in command, command

    assert "tests/bench/pyocd_recordings.py" in pyocd["run"]
    assert "tests/bench/usb_reset_reenumeration.py" in usb_reset["run"]
    assert "tests/bench/recovery_check.py" in recovery["run"]


def test_run_attempt_scopes_upload_away_from_stale_skipped_stage_artifacts(tmp_path: Path) -> None:
    """A self-hosted workspace may retain an earlier run's optional stage folders."""
    job = gate_job()
    root_template = job.get("env", {}).get("BENCH_RESULTS")
    assert root_template == "${{ github.workspace }}/bench-results/${{ github.run_id }}-${{ github.run_attempt }}"
    upload = next(step for step in job["steps"] if "upload-artifact" in str(step.get("uses", "")))
    assert upload["with"]["path"].strip() == GATE_UPLOAD_RESULTS

    workspace = tmp_path / "workspace"

    def run_root(run_id: str, run_attempt: str) -> Path:
        expanded = (
            root_template.replace("${{ github.workspace }}", str(workspace))
            .replace("${{ github.run_id }}", run_id)
            .replace("${{ github.run_attempt }}", run_attempt)
        )
        return Path(expanded)

    run_id = "36446424113"
    current_root = run_root(run_id, "2")
    stale_roots = (run_root("36442634601", "1"), run_root(run_id, "1"))
    upload_path = Path(upload["with"]["path"].strip().replace("${{ env.BENCH_RESULTS }}", str(current_root)).rstrip("/\\"))
    stale_usb_files = []
    for stale_root in stale_roots:
        stale_usb = stale_root / "usb-reset" / "bench-junit.xml"
        stale_usb.parent.mkdir(parents=True)
        stale_usb.write_text("old skipped USB stage", encoding="utf-8")
        stale_usb_files.append(stale_usb)
    current_root.mkdir(parents=True)
    current_standard = current_root / "bench-junit.xml"
    current_standard.write_text("current standard stage", encoding="utf-8")

    published = sorted(path.relative_to(upload_path).as_posix() for path in upload_path.rglob("*"))
    assert published == ["bench-junit.xml"]
    assert upload_path == current_root
    assert run_root(run_id, "1") != current_root
    assert run_root("36442634601", "1") != current_root
    assert all(stale_usb.exists() and upload_path not in stale_usb.parents for stale_usb in stale_usb_files)
