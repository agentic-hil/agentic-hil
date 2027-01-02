"""pytest plugin exposing Agentic HIL fixtures for hardware-in-the-loop test suites.

Usage in a configured firmware project:

    from agentic_hil.report import overall_success

    def test_target_is_available(agentic_hil):
        result = agentic_hil.call("probe_target")
        assert overall_success(result)

``result["ok"] is True`` alone is not success: a result can carry ``ok: true``
together with ``audit_ok: false``, ``side_effect_status: unknown``, or
``lease_state: stale``. Assert the composite ``overall_success()`` predicate
instead of ``ok`` on any result from a hardware action.

Tests using the fixtures are skipped when neither the canonical external config nor
an ``AGENTIC_HIL_CONFIG`` override exists. An invalid configuration fails loudly
instead, so a typo cannot silently disable the hardware suite in CI.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from agentic_hil.report import overall_success

if TYPE_CHECKING:
    from collections.abc import Iterator

    from agentic_hil.tools import AgenticHILToolService
    from agentic_hil.types import AgenticHILConfig

CONFIG_ENV = "AGENTIC_HIL_CONFIG"
DEFAULT_CONFIG_PATH = ".agentic-hil/config.yaml"


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("agentic_hil")
    group.addoption(
        "--agentic-hil-config",
        action="store",
        default=None,
        # What it does rather than what it is. It is accepted only while it
        # names the configuration discovery already found, and it does not
        # degrade to a warning: anything else fails the session, so a reader who
        # meets this line in `--help` learns that before CI does.
        help=(
            "Deprecated. Accepted only while it resolves to the discovered authoritative config; "
            f"any other path fails the session. Drop it, or set {CONFIG_ENV} for an operator-controlled override."
        ),
    )
    parser.addini(
        "agentic_hil_config",
        help=(
            "Deprecated. Same rule as --agentic-hil-config: accepted only while it resolves to the "
            f"discovered authoritative config, and any other path fails the session. Drop it, or set {CONFIG_ENV}."
        ),
        default=None,
    )


def resolve_plugin_config_path(config: pytest.Config) -> str:
    option = config.getoption("--agentic-hil-config")
    if option:
        return str(Path(str(option)).resolve())
    ini_value = config.getini("agentic_hil_config")
    if ini_value:
        return rootdir_anchored(config, str(ini_value))
    return rootdir_anchored(config, DEFAULT_CONFIG_PATH)


def rootdir_anchored(config: pytest.Config, path: str) -> str:
    return path if Path(path).is_absolute() else str(config.rootpath / path)


def configured_legacy_selector(config: pytest.Config) -> str | None:
    option = config.getoption("--agentic-hil-config")
    if option:
        return str(Path(str(option)).resolve())
    ini_value = config.getini("agentic_hil_config")
    return rootdir_anchored(config, str(ini_value)) if ini_value else None


@pytest.fixture(scope="session")
def agentic_hil_config(request: pytest.FixtureRequest) -> AgenticHILConfig:
    """The validated Agentic HIL project configuration.

    Skips when no config exists; fails when an available config is invalid.
    """
    from agentic_hil.config import ConfigError, load_authoritative_config, project_config_path

    authoritative_path = Path(os.environ.get(CONFIG_ENV) or project_config_path(request.config.rootpath)).resolve()
    legacy_selector = configured_legacy_selector(request.config)
    if legacy_selector is not None and Path(legacy_selector).resolve() != authoritative_path:
        # Failing is the answer, not a step on the way to one: a
        # repository-controlled flag that redirected policy authority would
        # decide what this bench may be told to do, and degrading to the
        # discovered file with a warning would run the suite under a policy
        # nobody chose.
        #
        # The message says all three things a reader needs, because until now it
        # said only the last one and no page in the tree said any of them: that
        # the option is deprecated, that it fails rather than falls back, and
        # which two ways of selecting a configuration are supported instead.
        pytest.fail(
            "Deprecated Agentic HIL config selector cannot change policy authority.\n"
            "--agentic-hil-config / the agentic_hil_config ini key are deprecated. They\n"
            "are accepted only while they resolve to the discovered authoritative config,\n"
            "and any other path fails the session rather than falling back to it.\n"
            f"  selector:      {legacy_selector}\n"
            f"  authoritative: {authoritative_path}\n"
            "Drop the option and let the configuration be discovered from the workspace,\n"
            f"or set {CONFIG_ENV} to an absolute operator-controlled config path.",
            pytrace=False,
        )
    if not os.environ.get(CONFIG_ENV) and not authoritative_path.is_file():
        pytest.skip("Agentic HIL configuration unavailable: canonical external config does not exist")

    try:
        return load_authoritative_config(request.config.rootpath)
    except ConfigError as error:
        pytest.fail(
            f"Agentic HIL configuration invalid ({error.error_type}): {error.summary}",
            pytrace=False,
        )


@pytest.fixture(scope="session")
def _agentic_hil_service(agentic_hil_config: AgenticHILConfig) -> Iterator[AgenticHILToolService]:
    from agentic_hil.tools import AgenticHILToolService

    service = AgenticHILToolService(agentic_hil_config, frontend="pytest")
    try:
        yield service
    finally:
        service.close()


@pytest.fixture()
def agentic_hil(_agentic_hil_service: AgenticHILToolService) -> Iterator[AgenticHILToolService]:
    """A ready AgenticHILToolService; call tools by name exactly like an MCP agent would.

    The service (config, debugger backend) is shared across the session, but
    Debug, COM, CAN and SCPI adapter sessions opened during a test are stopped
    afterwards so state cannot leak between tests.
    """
    try:
        yield _agentic_hil_service
    finally:
        errors: list[str] = []
        interrupt: BaseException | None = None
        if _agentic_hil_service._debug_artifact is not None:
            try:
                stopped = _agentic_hil_service.call("debug_stop_session")
                if not overall_success(stopped):
                    errors.append(f"debug: {stopped.get('summary', stopped.get('error_type'))}")
            except BaseException as error:
                errors.append(f"debug: {type(error).__name__}: {error}")
                if isinstance(error, (KeyboardInterrupt, SystemExit)):
                    interrupt = error
        # Through the tool, so an output that is not confirmed off fails the test and
        # the incident is settled as after any other call.
        for adapter_id in list(_agentic_hil_service.adapters.sessions):
            try:
                ended = _agentic_hil_service.call("adapter_output", {"adapter_id": adapter_id, "on": False, "release": True})
                if not overall_success(ended):
                    errors.append(f"adapter {adapter_id}: {ended.get('summary', ended.get('error_type'))}")
            except BaseException as error:
                errors.append(f"adapter {adapter_id}: {type(error).__name__}: {error}")
                if interrupt is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
                    interrupt = error
        for name, resource in [("COM", _agentic_hil_service.com_ports), ("CAN", _agentic_hil_service.can_buses)]:
            try:
                resource.close()
            except BaseException as error:
                errors.append(f"{name}: {type(error).__name__}: {error}")
                if interrupt is None and isinstance(error, (KeyboardInterrupt, SystemExit)):
                    interrupt = error
        if interrupt is not None:
            interrupt.args = (*interrupt.args, "Cleanup errors: " + "; ".join(errors))
            raise interrupt
        if errors:
            pytest.fail("Agentic HIL fixture cleanup failed: " + "; ".join(errors), pytrace=False)
