"""Explicit checks for hosted measurement evidence and the pip-free command."""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
from pathlib import Path, PureWindowsPath

from test_ci_workflow import worker_setting
from test_suite_reduction_selection import LEGS, ROOT, duration, read_inventory, static_exclusions

MANIFEST_VARIABLE = "SUITE_REDUCTION_MEASUREMENT_MANIFEST"
BASELINE = "d0373f4b821b499bf7a20a8f57919758100c10e6"
BASELINE_RUN = "45500560760"
PRE_D = "e0b1c828e9b92ec01c45843eeb553e1f764af097"
PRE_D_RUN = "45885126992"
HISTORICAL_DIGEST = "b9a4e3bb6639dcea4e747d5a791d02395f12a241f4f102fbff509f0c050b3816"
HISTORICAL_KEYS = {"before": "before", "after": "after_abc_before_d"}
MATRIX = {f"{system}/{version}" for system, version in LEGS}
PIP_EVIDENCE_VARIABLE = "SUITE_REDUCTION_PIP_EVIDENCE"
PIP_PYTHON_VARIABLE = "SUITE_REDUCTION_PIP_FREE_PYTHON"
GROUPING_MODULE = "tests/test_process_table_grouping.py"
NESTED_GROUPING = f"{GROUPING_MODULE}::test_two_workers_run_the_whole_group_on_one_of_them"
USER_INSTALL = "tests/test_bench_tier.py::test_the_question_a_clean_login_is_asked_is_answered_by_the_interpreter_that_runs_it"
PASSING_WITNESSES = {USER_INSTALL, NESTED_GROUPING}
PIP_PAIR_RUN = "45916560727"
DISTLIB_REASON = "pip's vendored distlib is required to build Windows test launchers"
OFFLINE_REASON = "The running Python has no pip for the offline download check"
UV_REASON = "the index did not serve the uv wheel, so the real manager is not available here:"
UV_MISSING_PIP = re.compile(
    rf"{re.escape(UV_REASON)} (?:['\"]?[A-Za-z]:[\\/][^:\r\n]+[\\/]python\.exe['\"]?: )?"
    r"No module named (?:'pip'|\"pip\"|pip)"
)
MISSING_PIP_COMMAND = "CONTRIBUTING.md is missing the executable pip-free pytest command"


def evidence_file(reference: str) -> Path:
    path = (ROOT / reference).resolve()
    assert path.is_relative_to(ROOT), f"Measurement evidence must be inside the worktree: {reference}"
    assert path.is_file(), f"Missing measurement evidence: {reference}"
    return path


def junit_measurements(report: bytes, modules: set[str], label: str) -> dict[str, tuple[int, float]]:
    class_paths = {module.removesuffix(".py").replace("/", "."): module for module in modules}
    xml = ET.fromstring(report)
    suites = [xml] if xml.tag == "testsuite" else xml.findall("testsuite")
    cases = list(xml.iter("testcase"))
    assert cases and len(cases) == sum(int(suite.attrib["tests"]) for suite in suites), (
        f"{label}: incomplete JUnit report"
    )

    seconds = defaultdict(list)
    for case in cases:
        module = case.get("file", "").replace("\\", "/")
        if module not in modules:
            classname = case.get("classname", "")
            while classname and classname not in class_paths:
                classname, _, _ = classname.rpartition(".")
            module = class_paths.get(classname, "")
        assert module in modules, f"{label}: unknown testcase module {case.attrib}"
        elapsed = float(case.attrib["time"])
        assert duration(elapsed), f"{label}: invalid testcase time {case.attrib}"
        seconds[module].append(elapsed)
    return {module: (len(times), math.fsum(times)) for module, times in seconds.items()}


def collection_nodes(transcript: str) -> list[str]:
    return [line for line in transcript.splitlines() if line.startswith("tests/") and "::" in line]


def measure_revision(source: dict, reports: set[Path]) -> tuple[dict, dict]:
    label = f"revision {source['revision']} run {source['timing_run']}"
    assert source["timing_run"] and source["discovery_source"], f"{label}: missing measurement provenance"
    modules = set(source["discovered_modules"])
    transcript = evidence_file(source["collection_source"]).read_text(encoding="utf-8-sig")
    nodes = collection_nodes(transcript)
    assert nodes and len(set(nodes)) == len(nodes), f"{label}: missing or duplicate collection node IDs"
    collected = Counter(node.partition("::")[0] for node in nodes)
    assert not collected.keys() - modules, f"{label}: collected an undiscovered module"
    counts = {module: collected[module] for module in sorted(modules)}
    assert counts == source["collection_counts"], f"{label}: counts differ from the collection transcript"
    assert source["legs"].keys() == MATRIX, f"{label}: expected a JUnit report for each hosted leg"
    measurements = {module: {} for module in counts}
    for leg, evidence in sorted(source["legs"].items()):
        location = f"{label} / {leg}"
        report = evidence_file(evidence["junit_report"])
        assert report not in reports, f"{location}: JUnit report reused"
        reports.add(report)
        contents = report.read_bytes()
        assert sha256(contents).hexdigest() == evidence["sha256"], f"{location}: JUnit digest differs"
        measured = junit_measurements(contents, modules, location)
        deselected = set(evidence.get("deselected_modules", []))
        assert evidence.get("selection_source"), f"{location}: missing selection provenance"
        assert not deselected - modules, f"{location}: deselection names an undiscovered module"
        for module, count in counts.items():
            selected = 0 if module in deselected else count
            reported, seconds = measured.get(module, (0, 0.0))
            assert reported == selected, (
                f"{location} / {module}: expected {selected} selected testcases, JUnit reported {reported}"
            )
            measurements[module][leg] = "deselected" if module in deselected else seconds
    return counts, measurements


def manifest_bytes() -> bytes:
    reference = os.environ.get(MANIFEST_VARIABLE)
    assert reference, f"{MANIFEST_VARIABLE} must name the staged measurement manifest"
    return evidence_file(reference).read_bytes()


def historical_evidence() -> dict:
    contents = manifest_bytes()
    assert sha256(contents).hexdigest() == HISTORICAL_DIGEST, "Historical measurement manifest digest differs"
    evidence = json.loads(contents)["measurements"]
    for key, revision, run in (("before", BASELINE, BASELINE_RUN), ("after_abc_before_d", PRE_D, PRE_D_RUN)):
        assert (evidence[key]["revision"], evidence[key]["timing_run"]) == (revision, run), key
    return evidence


def revision_metadata(source: dict) -> dict:
    return {key: value for key, value in source.items() if key != "collection_counts"}


def test_inventory_matches_before_45500560760_and_after_abc_before_d_45885126992() -> None:
    evidence = historical_evidence()
    inventory = read_inventory("repository_tooling")
    rows = {row["module"]: row for row in inventory["modules"] + inventory["measurement_supplement"]}
    reports = set()
    for side, key in HISTORICAL_KEYS.items():
        source = evidence[key]
        counts, measurements = measure_revision(source, reports)
        assert revision_metadata(source) == inventory["measurements"][key], f"{key}: historical provenance differs"
        assert counts.keys() <= rows.keys(), f"{key}: discovered modules are missing from the inventory"
        for module, row in rows.items():
            label = f"{key} / {module}"
            if module in counts:
                assert row[f"tests_{side}"] == counts[module], f"{label}: collection count differs"
                assert row[f"legs_{side}"] == measurements[module], f"{label}: leg measurements differ from JUnit"
            else:
                assert row.get(f"status_{side}") == "absent", f"{label}: inventory must record historical absence"


def test_published_d_head_matches_hosted_collection_and_timings() -> None:
    evidence = json.loads(manifest_bytes())["measurements"]
    assert "published_d_head" in evidence, "Missing hosted measurement evidence for the published Slice D head"
    source = evidence["published_d_head"]
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    assert head == source["revision"] and head not in {BASELINE, PRE_D}, "Measurements must match the published head"
    metadata = json.loads(evidence_file(source["job_metadata"]).read_text(encoding="utf-8-sig"))
    jobs = {job["name"]: job for job in metadata["jobs"]}
    for system, version in sorted(LEGS):
        leg = f"{system}/{version}"
        job = jobs[f"Python {version} on {system}"]
        assert job["head_sha"] == head and str(job["run_id"]) == source["timing_run"], leg
        assert any(step["name"] == "Run tests" and step["conclusion"] == "success" for step in job["steps"]), leg
        assert set(source["legs"][leg].get("deselected_modules", [])) == (
            {"tests/test_tool_definition_score_model.py"} | static_exclusions(version)
        ), f"{leg}: hosted selection differs from the intended selection"
    measure_revision(source, set())


def documented_pytest_arguments(document: str) -> list[str]:
    heading = re.search(r"(?m)^(#{1,6}) Running the suite on all cores[ \t]*$", document)
    commands = []
    if heading:
        level = len(heading[1])
        section = re.split(rf"(?m)^#{{1,{level}}} ", document[heading.end():], maxsplit=1)[0]
        previous_block_end = 0
        for block in re.finditer(r"(?ms)^```[^\n]*\n(.*?)^```[ \t]*$", section):
            context = re.split(r"(?m)^#{1,6} ", section[previous_block_end:block.start()])[-1]
            previous_block_end = block.end()
            if not re.search(r"pip-free|without pip|pip[- ]absent", context, re.IGNORECASE):
                continue
            line = block[1].strip()
            if len(line.splitlines()) == 1 and re.match(r"python -m pytest(?:[ \t]|$)", line):
                commands.append((line, context))
    if not commands:
        raise AssertionError(MISSING_PIP_COMMAND)
    assert len(commands) == 1, "CONTRIBUTING.md must identify one pip-free pytest command"
    command, context = commands[0]
    assert re.search(r"\bactivat\w*\b|\bactive\b", context, re.IGNORECASE) and re.search(
        r"\b(?:python|interpreter|environment)\b", context, re.IGNORECASE
    ), "CONTRIBUTING.md must state the prerequisite of an activated pip-free test interpreter"
    return shlex.split(command)


def semantic_outcome(status: str, reason: str) -> tuple[str, str]:
    reason = " ".join(reason.split()).removeprefix("Skipped:").lstrip()
    if status == "skipped" and UV_MISSING_PIP.fullmatch(reason):
        reason = f"{UV_REASON} No module named pip"
    return status, reason


def junit_outcomes(report: Path, nodes: set[str], host: str | None = None) -> dict[str, tuple[str, str]]:
    index = {}
    for node in nodes:
        module, _, qualified = node.partition("::")
        function, bracket, parameter = qualified.partition("[")
        *classes, name = function.split("::")
        classname = ".".join([module.removesuffix(".py").replace("/", "."), *classes])
        index[classname, name + bracket + parameter] = node
    assert len(index) == len(nodes), "Collection contains ambiguous JUnit identities"

    assert report.is_file(), f"Missing JUnit report {report.name}"
    xml = ET.parse(report).getroot()
    suites = [xml] if xml.tag == "testsuite" else xml.findall("testsuite")
    assert suites and all(suite.get("errors") == suite.get("failures") == "0" for suite in suites), report.name
    assert host is None or all(suite.get("hostname") == host for suite in suites), f"{report.name}: wrong host"
    outcomes = {}
    for case in xml.iter("testcase"):
        classname, name = case.attrib["classname"], case.attrib["name"]
        # xdist may append the worker group to the JUnit testcase name.
        node = index.get((classname, name)) or index.get((classname, name.rpartition("@")[0]))
        assert node is not None and node not in outcomes, f"{report.name}: unexpected testcase {classname}::{name}"
        assert case.find("failure") is None and case.find("error") is None, f"{report.name}: {node} failed"
        skipped = case.find("skipped")
        outcome = ("passed", "") if skipped is None else semantic_outcome("skipped", skipped.get("message", ""))
        assert outcome[0] == "passed" or outcome[1], f"{report.name}: unexplained skip of {node}"
        outcomes[node] = outcome
    assert outcomes.keys() == nodes, f"{report.name}: missing JUnit cases {sorted(nodes - outcomes.keys())}"
    assert sum(int(suite.attrib["tests"]) for suite in suites) == len(outcomes), report.name
    assert sum(int(suite.attrib["skipped"]) for suite in suites) == sum(
        status == "skipped" for status, _ in outcomes.values()
    ), f"{report.name}: reported skip count differs from testcase results"
    return outcomes


def pip_evidence_json(reference: str | Path) -> dict:
    return json.loads(evidence_file(str(reference)).read_bytes())


def verify_hosted_pip_pair(directory: Path, pair: dict) -> tuple[str, dict]:
    host = pip_evidence_json(pair["host"])
    metadata = pip_evidence_json(directory / "actions-metadata.json")
    assert host["revision"] == PRE_D and host["run"] == PIP_PAIR_RUN and host["machine"] and host["image"]
    assert host["sequence"] == ["with-pip", "without-pip"]
    assert str(metadata["databaseId"]) == PIP_PAIR_RUN and metadata["url"] == pair["run_url"]
    assert metadata["status"] == "completed" and metadata["conclusion"] == "success"
    job, = metadata["jobs"]
    assert job["name"] == "Both pip variants on one Windows host" and job["conclusion"] == "success"
    steps = {step["name"]: step for step in job["steps"]}
    assert steps["Prepare and compare two isolated interpreters"]["conclusion"] == "success"
    suite_step = steps["Run both complete suites consecutively"]
    assert suite_step["conclusion"] == "success"

    packages = {}
    receipts = {}
    previous_finish = datetime.fromisoformat(suite_step["startedAt"])
    step_finished = datetime.fromisoformat(suite_step["completedAt"])
    variants = zip((True, False), host["sequence"], (pair["pip_present"], pair["pip_absent"]), strict=True)
    for expected_pip, variant, record in variants:
        environment = pip_evidence_json(directory / f"{variant}-environment.json")
        receipt = pip_evidence_json(record["receipt"])
        assert record["revision"] == receipt["revision"] == PRE_D and receipt["variant"] == variant
        assert environment["python"] == "3.13.14" and environment["pip"] is record["pip_present"] is expected_pip
        interpreter = PureWindowsPath(record["interpreter"])
        assert interpreter.is_absolute() and interpreter == PureWindowsPath(environment["interpreter"])
        assert interpreter == PureWindowsPath(receipt["interpreter"])
        installed = dict(environment["packages"])
        assert (installed.pop("pip", None) is not None) is expected_pip, variant
        packages[variant] = installed
        args = receipt["arguments"]
        assert args == record["pytest_args"] and args[:2] == ["-n", "auto"], variant
        assert len(args) == 5 and {arg.split("=", 1)[0] for arg in args[2:]} == {
            "--durations", "--basetemp", "--junitxml"
        }, f"{variant}: receipt does not run the full parallel suite"
        assert receipt["exit_code"] == 0 and duration(receipt["elapsed_seconds"]) and receipt["elapsed_seconds"] > 0
        started, finished = (datetime.fromisoformat(receipt[field]) for field in ("started", "finished"))
        # Actions step timestamps have second precision. Keep full receipt
        # precision for the ordering of the two pytest processes.
        assert previous_finish <= started < finished and finished.replace(microsecond=0) <= step_finished, variant
        previous_finish = finished
        receipts[variant] = receipt
    assert packages["with-pip"] == packages["without-pip"], "Hosted environments differ apart from pip"
    return host["machine"], receipts


def verify_nested_grouping(receipt: dict, stdout: Path, interpreter: PureWindowsPath, variant: str) -> set[str]:
    argv = receipt["inner_command"]
    assert PureWindowsPath(argv[0]) == interpreter and argv[1:3] == ["-m", "pytest"]
    args = argv[3:]
    assert worker_setting(args) == "2" and args[args.index("--dist") + 1] == "loadgroup" and "-v" in args
    requested = {arg for arg in args if arg.startswith("tests/test_install_scripts.py::")}
    assert len(requested) == 4, f"{variant}: expected four child tests in the recorded command"
    text = stdout.read_text(encoding="utf-8-sig")
    stderr = evidence_file(str(stdout.with_name("nested.stderr.txt"))).read_text(encoding="utf-8-sig")
    header = re.search(r"(?m)^platform win32 -- Python 3\.13\.14, .* -- (.+)$", text)
    assert header and PureWindowsPath(header[1]) == interpreter, (variant, stderr)
    assert "created: 2/2 workers" in text and "scheduling tests via LoadGroupScheduling" in text, stderr
    results = re.findall(r"(?m)^\[(gw\d+)\] \[\s*\d+%\] ([A-Z]+) (\S+)[ \t]*$", text)
    children = {node.removesuffix("@install-step-five-process-table"): status for _, status, node in results}
    assert len(results) == len(children) == 4 and children.keys() == requested, (variant, children, stderr)
    assert {worker for worker, _, _ in results} == {"gw0"}, (variant, results, stderr)
    skip_lines = re.findall(r"(?m)^SKIPPED \[\d+\].*$", text)
    if variant == "with-pip":
        assert set(children.values()) == {"PASSED"} and not skip_lines, (children, skip_lines, stderr)
    else:
        direct_pid = (
            "tests/test_install_scripts.py::test_step_five_names_the_agent_cli_this_test_started_in_the_real_process_table"
        )
        assert children == {node: "PASSED" if node == direct_pid else "SKIPPED" for node in requested}, (children, stderr)
        assert len(skip_lines) == 1 and re.fullmatch(
            rf"SKIPPED \[3\] tests[\\/]test_install_scripts\.py:\d+: {re.escape(DISTLIB_REASON)}", skip_lines[0]
        ), (skip_lines, stderr)
    return requested


def verify_passing_witnesses(pair: dict, receipts: dict) -> None:
    claims = pair["passing_behavior_witnesses"]
    assert claims.keys() == PASSING_WITNESSES, "Both named PASS/PASS witnesses are required"
    sources = {item["source"] for item in claims.values()}
    assert len(sources) == 1, "Both witnesses must reference the same focused observations"
    observed = pip_evidence_json(sources.pop())
    assert observed["revision"] == PRE_D
    child_selections = []
    for variant, hosted in receipts.items():
        raw = {Path(source).name: evidence_file(source) for source in observed["source_files"][variant]}
        receipt = pip_evidence_json(raw["receipt.json"])
        interpreter = PureWindowsPath(hosted["interpreter"])
        assert receipt["revision"] == PRE_D and receipt["variant"] == variant
        assert PureWindowsPath(receipt["interpreter"]) == interpreter and receipt["outer_exit"] == receipt["inner_exit"] == 0
        answer = pip_evidence_json(raw["user-install-answer.json"])
        assert PureWindowsPath(answer["python"]) == interpreter and answer["pip"] is (variant == "with-pip")
        assert junit_outcomes(raw["outer.xml"], PASSING_WITNESSES) == dict.fromkeys(PASSING_WITNESSES, ("passed", ""))
        child_selections.append(verify_nested_grouping(receipt, raw["nested.stdout.txt"], interpreter, variant))
    assert child_selections[0] == child_selections[1], "The focused grouping runs selected different children"


def paired_pip_selection() -> tuple[dict[str, tuple[str, str]], str]:
    reference = os.environ.get(PIP_EVIDENCE_VARIABLE)
    assert reference, f"{PIP_EVIDENCE_VARIABLE} must bind verified #834 and paired full-suite evidence"
    path = evidence_file(reference)
    evidence = pip_evidence_json(path)
    issue = pip_evidence_json(evidence["issue_source"])
    assert issue["number"] == 834 and all(
        term in issue["body"] for term in (GROUPING_MODULE, "pytest -n auto", "same test selection")
    ), "Missing verified #834 scope"
    host, receipts = verify_hosted_pip_pair(path.parent, evidence)
    present, absent = evidence["pip_present"], evidence["pip_absent"]
    paired_nodes = [collection_nodes(evidence_file(run["collection_source"]).read_text(encoding="utf-8-sig"))
                    for run in (present, absent)]
    nodes = set(paired_nodes[0])
    assert len(nodes) == len(paired_nodes[0]) == len(paired_nodes[1]) == 8154 and nodes == set(paired_nodes[1]), (
        "#834 requires the same 8,154 unique full-suite IDs on both sides"
    )
    with_pip, without_pip = (junit_outcomes(evidence_file(run["junit_report"]), nodes, host) for run in (present, absent))
    counts = {variant: Counter(status for status, _ in results.values())
              for variant, results in (("with-pip", with_pip), ("without-pip", without_pip))}
    assert counts == {"with-pip": {"passed": 7510, "skipped": 644}, "without-pip": {"passed": 7480, "skipped": 674}}
    assert all(with_pip[node] == without_pip[node] == ("passed", "") for node in PASSING_WITNESSES)
    verify_passing_witnesses(evidence, receipts)

    changed = {node for node in nodes if with_pip[node] != without_pip[node]}
    assert len(changed) == 30 and all(with_pip[node][0] == "passed" and without_pip[node][0] == "skipped" for node in changed)
    required = changed | PASSING_WITNESSES | {NESTED_GROUPING}
    selected = {node: without_pip[node] for node in required}
    assert Counter(selected.values()) == {
        ("passed", ""): 2, ("skipped", DISTLIB_REASON): 25, ("skipped", OFFLINE_REASON): 3,
        ("skipped", f"{UV_REASON} No module named pip"): 2,
    }
    staged = pip_evidence_json(path.with_name("selection.json"))
    assert staged["revision"] == PRE_D and str(staged["run"]) == PIP_PAIR_RUN and staged["counts"] == counts
    assert staged["elapsed_seconds"] == {variant: receipt["elapsed_seconds"] for variant, receipt in receipts.items()}
    assert staged["selection"].keys() == required
    for node in sorted(required):
        expected = tuple(semantic_outcome(*staged["selection"][node][key]) for key in ("with_pip", "without_pip"))
        assert expected == (with_pip[node], without_pip[node]), f"{node}: staged outcomes differ from original JUnit"
    return selected, absent["interpreter"]


def test_paired_full_suite_evidence_covers_verified_issue_834() -> None:
    paired_pip_selection()


def test_documented_pip_free_command_reproduces_verified_issue_834_selection(tmp_path: Path) -> None:
    documented = documented_pytest_arguments((ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8"))
    required, recorded_python = paired_pip_selection()
    python = os.environ.get(PIP_PYTHON_VARIABLE)
    assert python, f"{PIP_PYTHON_VARIABLE} must bind the verified pip-free interpreter"
    assert Path(python) == Path(recorded_python), "The bound interpreter differs from the paired pip-free run"
    probe = (
        "import importlib.util, json, sys; "
        "print(json.dumps([sys.executable, importlib.util.find_spec('pip') is not None]))"
    )
    observed = subprocess.run(
        [python, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert observed.returncode == 0, observed.stderr
    executable, pip_available = json.loads(observed.stdout)
    assert Path(executable) == Path(python) and pip_available is False, "The bound interpreter must run Python without pip"
    argv = [python, *documented[1:]]
    collection = subprocess.run([*argv, "--collect-only", "-q"], cwd=ROOT, capture_output=True, text=True, check=False)
    assert collection.returncode == 0, collection.stdout + collection.stderr
    selected = Counter(collection_nodes(collection.stdout))
    assert selected == dict.fromkeys(required, 1), (
        f"Documented pip-free selection differs. Missing {sorted(required.keys() - selected.keys())}. "
        f"Extra {sorted(selected.keys() - required.keys())}. Repeated {sorted(node for node in selected if selected[node] > 1)}"
    )
    report = tmp_path / "pip-free.xml"
    # Put the reporting option on this invocation only, so nested pytest
    # sessions cannot write to the acceptance report.
    execution = subprocess.run([*argv[:3], f"--junitxml={report}", *argv[3:]], cwd=ROOT, check=False)
    assert execution.returncode == 0, f"The documented pip-free command exited {execution.returncode}"
    outcomes = junit_outcomes(report, set(required))
    discrepancies = {node: (required[node], outcomes[node]) for node in sorted(required)
                     if outcomes[node] != required[node]}
    assert not discrepancies, f"Documented pip-free outcomes differ from paired evidence {discrepancies}"
