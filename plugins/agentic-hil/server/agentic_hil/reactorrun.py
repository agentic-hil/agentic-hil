"""Running a plan, for whichever frontend asked for it.

The reactor used to be reachable one way: a person typing `agentic-hil
test-reactor` at a shell. The machinery underneath was never the command's (it
is a configuration, a plan, a lock declaration and a report), but it lived in
`cli.py`, so the only door to it was a subprocess. An agent holding the MCP
tools therefore had to leave them to run the one feature that ties them
together, which is exactly what those tools exist to stop.

So the run lives here and the frontends are thin. `cli.py` binds these to the
configuration it discovers from the working directory; the MCP tools bind them
to the configuration their server was started on. Neither one decides anything
else: the devices a plan declares, the permissions each step is judged by and
the report at the end are the same because they are the same code, not because
two copies were kept in step.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from agentic_hil.config import ConfigError
from agentic_hil.coordination import CoordinationError
from agentic_hil.devices import declared_keys
from agentic_hil.junit import result_with_junit_xml, write_refusal_junit_xml
from agentic_hil.knowledge import TEST_REACTOR_SCOPE, lookup_remedy, remediation_fields, with_run_remediation
from agentic_hil.report import write_report
from agentic_hil.runlifecycle import RunRegistration, new_run_handle, start_detached_run
from agentic_hil.test_reactor import (
    DEFAULT_TEST_CONFIG_PATH,
    TestConfig,
    TestReactor,
    load_test_config,
    plan_devices,
    plan_digest_field,
)
from agentic_hil.tools import AgenticHILToolService
from agentic_hil.types import AgenticHILConfig, JsonObject

_SAVE_JOB_READBACKS: ContextVar[Callable[[str, JsonObject], None] | None] = ContextVar(
    "save_job_readbacks", default=None,
)


@contextmanager
def capture_job_readbacks(save: Callable[[str, JsonObject], None]) -> Iterator[None]:
    """Capture supplemental readbacks during one shared-bench worker run."""
    token = _SAVE_JOB_READBACKS.set(save)
    try:
        yield
    finally:
        _SAVE_JOB_READBACKS.reset(token)


def start_plan_detached(config: AgenticHILConfig, test_config_path: str | None = None, *, wait_s: float = 0.0, command_line: bool = False) -> JsonObject:
    """Start a run in its own process and answer at once.

    The plan is loaded here as well as in the worker, and deliberately: a plan
    that does not load is a fault in the file, and answering it with a handle to
    go and ask about would put a refusal a caller could have had immediately
    behind a second command. `command_line` is the one thing the frontend adds:
    whether the answer names the commands or the tools that follow the run."""
    load_test_config(test_config_path, config.work_dir)
    return start_detached_run(config, test_config_path or DEFAULT_TEST_CONFIG_PATH, wait_s=wait_s, command_line=command_line)


def run_plan(
    config: AgenticHILConfig,
    test_config_path: str | None = None,
    *,
    wait_s: float = 0.0,
    run_handle: str | None = None,
    junit_xml: str | None = None,
    return_failed_report: bool = False,
) -> JsonObject:
    """Run a plan to its end and answer with the report.

    Registered under a run handle either way. A detached worker is handed the
    handle its start command printed; a synchronous run mints its own, so a
    plan running in one terminal can still be asked to stop from another
    instead of being killed, which is the dead-owner route.

    `junit_xml` asks for a second document beside the report, for a CI job that
    reads test reports rather than this project's JSON. It changes nothing about
    the run: the same plan, the same locks, the same report, the same answer.
    Written wherever the command answers at all, refusals included, and the
    refusals are why it is written from here rather than from the caller: the
    plan that would name the skipped cases is loaded here, and a run refused
    before its first step is exactly the run whose artifact a CI job needs.

    Library callers can retain exception propagation or request the failed
    report for an ordinary reactor exception. The CLI and MCP frontends request
    that report; `KeyboardInterrupt` and `SystemExit` always propagate after
    their report and terminal record are written."""
    test_config: TestConfig | None = None
    try:
        test_config = load_test_config(test_config_path, config.work_dir)
        registration = RunRegistration.take(
            config,
            run_handle or new_run_handle(),
            name=test_config.name,
            test_config_path=test_config.path,
            detached=run_handle is not None,
        )
    except ConfigError as error:
        # A plan that does not load, or a handle another process already runs, is
        # as red to a CI job as a plan that failed on the board, and it is the
        # case where no report file is written at all either. The steps go in
        # when the plan did load, so the document still says what the run would
        # have done.
        #
        # Name the plan that was asked for, so the refusal document a CI job
        # captures says which plan it is about. A run that failed to load names
        # the file only as the absolute `path` the loader rejected; the evidence
        # bundle reads `test_config_path`, and a refusal that never named it
        # would produce a bundle that could not say which plan the outcome
        # belongs to.
        error.details.setdefault("test_config_path", test_config_path or DEFAULT_TEST_CONFIG_PATH)
        write_refusal_junit_xml(junit_xml, {"tool": "test_reactor_run", **error.to_dict()}, plan_steps=() if test_config is None else test_config.steps)
        raise
    with registration:
        try:
            result = run_registered_plan(config, test_config, wait_s=wait_s, registration=registration)
        except BaseException as error:
            written = getattr(error, "agentic_hil_report", None)
            if isinstance(written, dict):
                registration.finish(written)
            if return_failed_report and isinstance(error, Exception) and isinstance(written, dict):
                result = written
            else:
                raise
        else:
            registration.finish(result)
    if junit_xml is None:
        return result
    return result_with_junit_xml(result, junit_xml, plan_steps=test_config.steps)


def _plan_services(config: AgenticHILConfig) -> tuple[AgenticHILToolService, Callable[[AgenticHILConfig], AgenticHILToolService]]:
    """Construct the base service and its bound-debugger service factory."""
    service = AgenticHILToolService(config, frontend="reactor")

    def debugger_service_factory(bound_config: AgenticHILConfig) -> AgenticHILToolService:
        return AgenticHILToolService(
            bound_config,
            coordinator=service.coordinator,
            frontend="reactor",
            plan_defmt=service.share_plan_defmt(),
        )

    return service, debugger_service_factory


def run_registered_plan(config: AgenticHILConfig, test_config: TestConfig, *, wait_s: float, registration: RunRegistration) -> JsonObject:
    service, debugger_service_factory = _plan_services(config)
    # The plan's devices are held from before its first step to after its last,
    # not around each call: between two steps there would otherwise be no lock at
    # all, and an observation from outside could reach the board exactly where
    # the plan assumes nothing moved. The same declaration fixes what this run
    # may touch, so a step reaching past the plan is refused rather than
    # silently widening what the plan says it does.
    plan = plan_devices(config, test_config)
    devices = sorted(set(declared_keys(plan)))
    if devices:
        try:
            # The registration's stop check goes into the wait, so a stop asked
            # of a run that is still waiting for a held device ends the wait
            # and the run, as stopped, instead of being read only once a step
            # boundary comes, which a wait of up to fifteen minutes has none of.
            service.coordinator.begin_run(plan, label=test_config.name, wait_s=wait_s, stop_requested=registration.stop_requested)
        except CoordinationError as error:
            service.close()
            # The refusal's own advice when the coordinator chose one for it,
            # and otherwise the advice for the type it refused with. A type the
            # catalogue reads differently for a plan run is the exception: the
            # coordinator's advice is written for whoever holds `bench_run_start`,
            # and a plan run cannot take the moves it names, such as a `wait_s`
            # its tool refuses (#673).
            refusal = dict(error.result)
            if lookup_remedy(str(refusal.get("error_type")), TEST_REACTOR_SCOPE) is not lookup_remedy(str(refusal.get("error_type"))):
                refusal.pop("remediation", None)
                refusal.pop("do_not", None)
            return write_report(
                config,
                with_run_remediation(
                    {
                        "name": test_config.name,
                        "test_config_path": test_config.path,
                        **plan_digest_field(test_config),
                        "steps": [],
                        "cleanup": [],
                        "cleanup_ok": True,
                        "declared_devices": devices,
                        **refusal,
                        "tool": "test_reactor_run",
                        "summary": str(error.result.get("summary", "A device this plan declares is unavailable.")) + " No step ran.",
                        "run": registration.handle,
                    }
                ),
            )
    # Published only now: a run says it is running once it holds the devices it
    # declared, so a handle reported as running is a handle that has the bench.
    # A run refused the bench above never reaches this and is answered as the
    # finished run it is.
    registration.running()
    # Construction happens inside the guarded block: the factory builds real
    # per-probe services while the plan runs, so a failure there must still
    # produce a JSON error result and fall through to service.close() below.
    reactor: TestReactor | None = None
    primary_error: BaseException | None = None
    save_readbacks = _SAVE_JOB_READBACKS.get()
    readbacks: JsonObject | None = {} if save_readbacks is not None else None
    try:
        reactor = TestReactor(
            service.config,
            service,
            service_factory=debugger_service_factory,
            stop_requested=registration.stop_requested,
            on_progress=registration.progress,
            readbacks=readbacks,
        )
        result = reactor.run(test_config)
    except BaseException as error:
        primary_error = error
        result = {
            "ok": False,
            "tool": "test_reactor_run",
            "name": test_config.name,
            "test_config_path": test_config.path,
            **plan_digest_field(test_config),
            "error_type": "interrupted" if isinstance(error, (KeyboardInterrupt, SystemExit)) else "reactor_exception",
            "exception_type": type(error).__name__,
            "summary": (
                "Test reactor was interrupted; all containment steps were attempted."
                if isinstance(error, (KeyboardInterrupt, SystemExit))
                else "Test reactor raised unexpectedly; all containment steps were attempted."
            ),
            "steps": [],
            "cleanup": getattr(error, "agentic_hil_cleanup", []),
            "cleanup_ok": False,
        }
    try:
        if reactor is not None:
            reactor.close()
    except BaseException as error:
        cleanup_error = {
            "device": "reactor",
            "action": "close",
            "result": {
                "ok": False,
                "tool": "test_reactor_run",
                "error_type": "cleanup_exception",
                "summary": "Per-device service cleanup raised an exception.",
                "exception_type": type(error).__name__,
                "backend_error": str(error),
                **remediation_fields("cleanup_exception"),
            },
        }
        result["ok"] = False
        result["cleanup_ok"] = False
        result.setdefault("cleanup", []).append(cleanup_error)
        result.setdefault("cleanup_errors", []).append(cleanup_error)
        result.setdefault("step_error_type", result.get("error_type"))
        result["error_type"] = "cleanup_failed"
        result["summary"] = "Test reactor sequence failed during cleanup."
        # The advice on the result was for the type this replaces.
        result.pop("remediation", None)
        result.pop("do_not", None)
        if primary_error is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
            primary_error = error
    try:
        service.close()
    except BaseException as error:
        cleanup_error = {
            "device": "service",
            "action": "close",
            "result": {
                "ok": False,
                "tool": "test_reactor_run",
                "error_type": "cleanup_exception",
                "summary": "Agentic HIL service cleanup raised an exception.",
                "exception_type": type(error).__name__,
                "backend_error": str(error),
                **remediation_fields("cleanup_exception"),
            },
        }
        result["ok"] = False
        result["cleanup_ok"] = False
        result.setdefault("cleanup", []).append(cleanup_error)
        result.setdefault("cleanup_errors", []).append(cleanup_error)
        result.setdefault("step_error_type", result.get("error_type"))
        result["error_type"] = "cleanup_failed"
        result["summary"] = "Test reactor sequence failed during cleanup."
        # The advice on the result was for the type this replaces.
        result.pop("remediation", None)
        result.pop("do_not", None)
        if primary_error is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
            primary_error = error
    written = write_report(config, with_run_remediation({**result, "run": registration.handle}))
    if save_readbacks is not None and readbacks:
        save_readbacks(registration.handle, readbacks)
    if primary_error is not None:
        if written.get("audit_ok") is False:
            primary_error.args = (*primary_error.args, "Final reactor audit failed.")
        primary_error.agentic_hil_report = written
        raise primary_error
    return written
