"""`agentic-hil upgrade` behind the TLS-inspecting proxy the installer already handles.

A bench whose network re-signs TLS gets `invalid peer certificate: UnknownIssuer`
out of uv, because uv validates against roots compiled into its own binary while
curl and the system package manager on the same host read the machine's store and
keep working. `install.sh` has recognised that signature since #293 and retries
the manager once against the machine's own store. The upgrade command runs the
same managers against the same index, and used to do neither: no detection, no
retry, and a summary that stopped at "Agentic HIL package manager reported an
upgrade failure" while the certificate chain sat in a field the human rendering
did not print.

What is pinned here is the whole of that answer, in both directions:

*It retries exactly the failure the installer retries.* The signature list and
the bundle search order are a deliberate mirror of `trust_failure()` and
`system_cert_bundle()` in install.sh, and the last test in this file reads that
script and compares the two copies, so a change to one that is not made to the
other fails here rather than on somebody's proxied bench.

*It retries once, and only where there is something new to try.* A failure that
names no certificate is never retried. An operator who already exported
`UV_SYSTEM_CERTS` or `PIP_CERT` is not overridden and gets no second attempt
either, because the variable they set was in force for the attempt that just
failed and setting it again would repeat a run rather than retry it.

*It says what it did.* The success after a retry names the store that made it
work; the refusal after both attempts names the cause, carries both attempts'
own words nested under `install`, and points at the standing export
TROUBLESHOOTING recommends.

Nothing here runs a package manager. The manager, the process runner and the
bundle search are all replaced, which is also what lets the pip half of this run
on a host that has no `/etc/ssl` at all.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.request import Request

import pytest
from conftest import read_the_release_index
from test_plugin_route import INSTALLATION_GUIDE
from test_server_upgrade import upgradable_config

from agentic_hil import __version__, cli, upgrade
from agentic_hil.cli import upgrade_installation
from agentic_hil.humanize import render_result
from agentic_hil.tools import AgenticHILToolService
from agentic_hil.upgrade import CLI_UPGRADE_TOOL, SERVER_UPGRADE, replace_installation

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

UV_TOOL_UPGRADE = ["uv.exe", "tool", "upgrade", "agentic-hil"]
UV_PIP_UPGRADE = ["uv.exe", "pip", "install", "--python", sys.executable, "--upgrade", "agentic-hil"]
PIP_UPGRADE = [sys.executable, "-m", "pip", "install", "--upgrade", "agentic-hil"]
PIP_WOULD_INSTALL_A_RELEASE = subprocess.CompletedProcess[str]([], 0, json.dumps({"version": "1", "install": [{"metadata": {"name": "agentic-hil", "version": "9.9.9"}}]}), "")
# What `uv pip install --dry-run` prints on an environment that already
# satisfies the requirement: the answer the #191 guard is waiting for.
UV_PIP_WOULD_MAKE_NO_CHANGES = subprocess.CompletedProcess[str]([], 0, "", "Resolved 41 packages in 812ms\nAudited 41 packages in 0.19ms\nWould make no changes")
# The same resolution query, met by the proxy. uv fails the question exactly as
# it fails the install, because it is the same request to the same index.
UV_PIP_RESOLUTION_TRUST_FAILURE = subprocess.CompletedProcess[str](
    [],
    2,
    "",
    "error: Failed to fetch: `https://pypi.org/simple/agentic-hil/`\n  Caused by: invalid peer certificate: UnknownIssuer",
)
# `uv tool upgrade` on an installation pinned to the release it is already
# running: it resolves under the pin, finds nothing to move, and names that same
# version in its hint. The independent unpinned currency probe is what tells this
# pin (holding nothing back) from one below a newer release, and that probe meets
# the same proxy the install does.
UV_TOOL_PIN_AT_CURRENT = subprocess.CompletedProcess[str](
    [],
    0,
    "",
    "Nothing to upgrade\n\n"
    f"hint: `agentic-hil` is pinned to `{__version__}` (installed with an exact version pin); "
    "reinstall with `uv tool install agentic-hil@latest` to upgrade to a new version.",
)

# What the reporting bench's uv said on 2026-08-20, verbatim from #326. The
# decisive line is the last one, and it is at the bottom of a stack of five
# `Caused by:` lines, which is exactly why it has to survive to the operator.
UV_TRUST_FAILURE = subprocess.CompletedProcess[str](
    [],
    2,
    "",
    "error: Failed to upgrade agentic-hil\n"
    "  Caused by: Request failed after 3 retries in 9.6s\n"
    "  Caused by: Failed to fetch: `https://pypi.org/simple/agentic-hil/`\n"
    "  Caused by: error sending request for url (https://pypi.org/simple/agentic-hil/)\n"
    "  Caused by: client error (Connect)\n"
    "  Caused by: invalid peer certificate: UnknownIssuer",
)
# The same failure again, from the second attempt: a store that does not carry
# the proxy's CA either fails identically, which is the end the refusal has to
# tell apart from the first one.
UV_TRUST_FAILURE_AGAIN = subprocess.CompletedProcess[str]([], 2, "", "error: Failed to upgrade agentic-hil\n  Caused by: invalid peer certificate: UnknownIssuer")
# A second attempt that got past the trust failure, its words name no
# certificate at all, and then fell over resolving dependencies. That is a
# different failure from the first, and the third end the refusal has to tell
# apart: the store was read, so the proxy CA is not what is missing now.
UV_RETRY_FAILS_ANEW = subprocess.CompletedProcess[str]([], 1, "", "error: no solution found when resolving dependencies")
PIP_TRUST_FAILURE = subprocess.CompletedProcess[str](
    [],
    1,
    "",
    "SSLError(SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate (_ssl.c:1006)'))",
)
MANAGER_INSTALLED = subprocess.CompletedProcess[str]([], 0, "installed\n", "")


class Attempt:
    """One recorded call into the package manager: what was run, and with what."""

    def __init__(self, command: list[str], env: dict[str, str] | None) -> None:
        self.command = command
        self.env = env

    @property
    def inherited(self) -> bool:
        """Whether this child was given no environment of its own, which is the default."""
        return self.env is None

    @property
    def certificate_variables(self) -> dict[str, str]:
        """Only the two variables this feature is allowed to add to a child."""
        return {name: value for name, value in (self.env or {}).items() if name in {"UV_SYSTEM_CERTS", "PIP_CERT"}}


class ManagerCalls(list[Attempt]):
    """The calls that could replace this installation, with the questions beside them.

    A plain list of the mutating attempts, because that is what nearly every test
    here counts and it is how "nothing was installed" is asserted: an empty list.
    `questions` is the `--dry-run` resolution query's own attempts, kept apart
    because a question is not a call that can replace anything and counting the
    two together would let a test that meant to prove no install happened pass on
    a run that installed.
    """

    def __init__(self) -> None:
        super().__init__()
        self.questions: list[Attempt] = []


def stub_manager(
    monkeypatch: pytest.MonkeyPatch,
    *,
    answers: list[subprocess.CompletedProcess[str]],
    manager: str = "uv",
    command: list[str] | None = None,
    version_after: str = "9.9.9",
    resolution: subprocess.CompletedProcess[str] = PIP_WOULD_INSTALL_A_RELEASE,
    resolutions: list[subprocess.CompletedProcess[str]] | None = None,
) -> ManagerCalls:
    """A package manager with a queue of canned answers, recording every call.

    `answers` is consumed in order by the mutating invocations only, so a test
    that offers one answer and gets two calls fails on the missing answer rather
    than on an assertion at the end: running the manager twice when it was meant
    to run once is the defect, and it is caught where it happens.

    The resolution query answers with `resolution` however often it is asked,
    which is what a test that is not about the query wants. A test that is about
    it passes `resolutions` instead and gets a queue with the same property: one
    answer per ask, and an ask too many fails where it happens rather than
    silently receiving the previous answer again.

    The import check answers itself. It is not a command that can replace an
    installation, and it is not what these tests are about.
    """
    attempts = ManagerCalls()
    queued = list(answers)
    queued_questions = None if resolutions is None else list(resolutions)

    def run(invoked: list[str], *, cwd: str | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        if "--dry-run" in invoked:
            attempts.questions.append(Attempt(invoked, env))
            if queued_questions is None:
                return resolution
            if not queued_questions:
                pytest.fail(f"the upgrade asked the resolution query once more than it was given an answer for: {invoked}")
            return queued_questions.pop(0)
        if invoked[-1] == "--version":
            return subprocess.CompletedProcess([], 0, f"{version_after}\n", "")
        attempts.append(Attempt(invoked, env))
        if not queued:
            pytest.fail(f"the upgrade ran the package manager once more than it was given an answer for: {invoked}")
        return queued.pop(0)

    monkeypatch.setattr("agentic_hil.upgrade._upgrade_command", lambda: (manager, command or UV_TOOL_UPGRADE))
    monkeypatch.setattr("agentic_hil.upgrade._processes_holding_installation", list)
    monkeypatch.setattr("agentic_hil.upgrade._installed_extras", tuple)
    monkeypatch.setattr("agentic_hil.upgrade._run_upgrade_process", run)
    return attempts


@pytest.fixture(autouse=True)
def _no_inherited_certificate_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bench that exported one of these would otherwise decide these tests.

    Every test here states for itself whether the operator has already made that
    choice, so the machine the suite runs on must not make it for them.
    """
    monkeypatch.delenv("UV_SYSTEM_CERTS", raising=False)
    monkeypatch.delenv("PIP_CERT", raising=False)


def test_release_index_request_excludes_pip_cert_and_ambient_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_bundle = str(tmp_path / "fixture-manager-trust.pem")
    credentials = ("fixture-index-bench-token", "fixture-index-api-key")
    monkeypatch.setenv("PIP_CERT", local_bundle)
    monkeypatch.setenv("AGENTIC_HIL_BENCH_TOKEN", credentials[0])
    monkeypatch.setenv("OPENAI_API_KEY", credentials[1])
    requests: list[Request] = []

    def index(request: Request, **options):
        requests.append(request)
        return io.BytesIO(b'{"info":{"version":"9.9.9"}}')

    monkeypatch.setattr(upgrade, "urlopen", index)

    assert read_the_release_index() == "9.9.9"
    [request] = requests
    assert request.full_url == "https://pypi.org/pypi/agentic-hil/json"
    assert request.get_method() == "GET"
    assert request.data is None
    headers = {name.lower(): value for name, value in request.header_items()}
    assert headers["accept"] == "application/json"
    assert headers["user-agent"] == f"agentic-hil/{__version__}"
    for value in (local_bundle, *credentials):
        assert value not in repr(headers)


def test_manager_and_certificate_retry_keep_trust_settings_without_inheriting_unrelated_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured_bundle = str(tmp_path / "configured-ca.pem")
    system_bundle = str(tmp_path / "system-ca.pem")
    credentials = {"AGENTIC_HIL_BENCH_TOKEN": "fixture-manager-bench-token", "OPENAI_API_KEY": "fixture-manager-api-key"}
    for name, value in credentials.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(upgrade, "_system_cert_bundle", lambda: system_bundle)
    observed_bundles: list[str | None] = []
    leaks: list[bool] = []
    answers = iter([MANAGER_INSTALLED, PIP_TRUST_FAILURE, MANAGER_INSTALLED])

    def manager(argv, *, env=None, **options):
        assert argv == PIP_UPGRADE
        effective = os.environ if env is None else env
        observed_bundles.append(effective.get("PIP_CERT"))
        leaks.append(not set(credentials.values()).isdisjoint(effective.values()))
        return next(answers)

    monkeypatch.setattr(upgrade.subprocess, "run", manager)
    monkeypatch.setenv("PIP_CERT", configured_bundle)
    initial, _, _ = upgrade._manager_run("pip", PIP_UPGRADE)
    monkeypatch.delenv("PIP_CERT")
    after_retry, _, _ = upgrade._manager_run("pip", PIP_UPGRADE)

    assert initial.returncode == after_retry.returncode == 0
    assert observed_bundles == [configured_bundle, None, system_bundle]
    if any(leaks):
        raise AssertionError("The package manager received an unrelated credential on the initial attempt or certificate retry.")
    assert "PIP_CERT" not in os.environ
    assert {name: os.environ[name] for name in credentials} == credentials


PIPX_UPGRADE = ["pipx.exe", "upgrade", "agentic-hil"]
PIP_INDEX_SETTINGS = {
    "PIP_INDEX_URL": "https://fixture:synthetic-primary@index.example.invalid/simple",
    "PIP_EXTRA_INDEX_URL": "https://fixture:synthetic-extra@extra.example.invalid/simple",
    "PIP_CLIENT_CERT": "fixture-client.pem",
    "PIP_KEYRING_PROVIDER": "subprocess",
    "PIP_TIMEOUT": "41",
    "PIP_DEFAULT_TIMEOUT": "42",
    "PIP_RETRIES": "3",
    "PIP_RESUME_RETRIES": "4",
}
UV_INDEX_SETTINGS = {
    "UV_INDEX": "fixture_1=https://uv-index.example.invalid/simple",
    "UV_KEYRING_PROVIDER": "subprocess",
    "UV_INDEX_FIXTURE_1_USERNAME": "fixture-uv-user",
    "UV_INDEX_FIXTURE_1_PASSWORD": "fixture-uv-password",
    "UV_HTTP_TIMEOUT": "43",
    "UV_HTTP_CONNECT_TIMEOUT": "5",
    "UV_HTTP_RETRIES": "6",
}
UNRELATED_INSTALL_CREDENTIALS = {
    "AGENTIC_HIL_BENCH_TOKEN": "fixture-bench-token",
    "OPENAI_API_KEY": "fixture-api-key",
    "FIXTURE_SERVICE_SECRET": "fixture-manager-service-secret",
    "UV_INDEX__PASSWORD": "fixture-empty-index-name",
    "UV_INDEX_FIXTURE-1_PASSWORD": "fixture-unnormalized-index-name",
    "UV_INDEX_FIXTURE_1_TOKEN": "fixture-unrecognized-suffix",
    "UV_INDEX_FIXTURE_1_USERNAME_BACKUP": "fixture-suffix-with-extra-text",
}


@pytest.mark.parametrize(
    ("manager", "command", "message"),
    [
        pytest.param(
            "pip", PIP_UPGRADE,
            "pip must preserve its index authentication, PIP_TIMEOUT, PIP_DEFAULT_TIMEOUT, PIP_RETRIES and "
            "PIP_RESUME_RETRIES on both attempts while excluding unrelated credentials.",
            id="pip",
        ),
        pytest.param(
            "pipx", PIPX_UPGRADE,
            "pipx must preserve its pip index authentication, PIP_TIMEOUT, PIP_DEFAULT_TIMEOUT, PIP_RETRIES and "
            "PIP_RESUME_RETRIES on both attempts while excluding unrelated credentials.",
            id="pipx",
        ),
        pytest.param(
            "uv", UV_TOOL_UPGRADE,
            "uv tool must preserve UV_INDEX_URL, named index usernames and passwords, UV_HTTP_TIMEOUT, "
            "UV_HTTP_CONNECT_TIMEOUT and UV_HTTP_RETRIES on both attempts while excluding malformed names "
            "and unrelated credentials.",
            id="uv-tool",
        ),
        pytest.param(
            "uv", UV_PIP_UPGRADE,
            "uv pip must preserve UV_INDEX_URL, named index usernames and passwords, UV_HTTP_TIMEOUT, "
            "UV_HTTP_CONNECT_TIMEOUT and UV_HTTP_RETRIES on both attempts while excluding malformed names "
            "and unrelated credentials.",
            id="uv-pip",
        ),
    ],
)
def test_manager_environment_on_initial_attempt_and_certificate_retry(
    manager: str, command: list[str], message: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    system_bundle = str(tmp_path / "system-ca.pem")
    monkeypatch.setattr(upgrade, "_system_cert_bundle", lambda: system_bundle)
    proxies = {
        "HTTPS_PROXY": "https://upgrade-proxy.example.invalid:8443",
        "NO_PROXY": "upgrade-internal.example.invalid",
    }
    uv_settings = UV_INDEX_SETTINGS | {"UV_INDEX_URL": "https://uv-index.example.invalid/legacy/simple"}
    for name, value in (proxies | PIP_INDEX_SETTINGS | uv_settings | UNRELATED_INSTALL_CREDENTIALS).items():
        monkeypatch.setenv(name, value)
    before = dict(os.environ)
    if manager == "uv":
        wanted = uv_settings
        excluded = PIP_INDEX_SETTINGS
        trust_name, trust_value = "UV_SYSTEM_CERTS", "1"
        initial_failure = UV_TRUST_FAILURE
    else:
        wanted = PIP_INDEX_SETTINGS
        excluded = UV_INDEX_SETTINGS
        trust_name, trust_value = "PIP_CERT", system_bundle
        initial_failure = PIP_TRUST_FAILURE
    excluded = excluded | UNRELATED_INSTALL_CREDENTIALS
    environments: list[dict[str, str]] = []
    answers = iter([initial_failure, MANAGER_INSTALLED])

    def run(argv, *, env=None, **options):
        assert argv == command
        environments.append(dict(os.environ if env is None else env))
        return next(answers)

    monkeypatch.setattr(upgrade.subprocess, "run", run)
    completed, _, _ = upgrade._manager_run(manager, command)

    assert completed.returncode == 0
    initial, retried = environments
    assert dict(os.environ) == before
    for env in environments:
        assert {name: env.get(name) for name in proxies} == proxies
        if (
            any(env.get(name) != value for name, value in wanted.items())
            or excluded.keys() & {name.upper() for name in env}
            or not set(UNRELATED_INSTALL_CREDENTIALS.values()).isdisjoint(env.values())
        ):
            raise AssertionError(message)
    assert trust_name not in initial
    assert retried == initial | {trust_name: trust_value}


def test_resolution_queries_forward_manager_settings_and_match_troubleshooting_section_14(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    supplied = PIP_INDEX_SETTINGS | UV_INDEX_SETTINGS | UNRELATED_INSTALL_CREDENTIALS
    for name, value in supplied.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(upgrade, "_installed_extras", tuple)
    environments: list[dict[str, str]] = []

    def run(argv, *, env, **options):
        assert "--dry-run" in argv
        environments.append(dict(env))
        if argv[1:3] == ["pip", "install"]:
            return UV_PIP_WOULD_MAKE_NO_CHANGES
        return subprocess.CompletedProcess(argv, 0, '{"install":[]}', "")

    monkeypatch.setattr(upgrade.subprocess, "run", run)
    assert upgrade._would_install_nothing("pip", PIP_UPGRADE)[0] is True
    assert upgrade._would_install_nothing("uv", UV_PIP_UPGRADE)[0] is True
    assert upgrade._installed_release_is_current("pipx", PIPX_UPGRADE)[0] is True
    assert upgrade._installed_release_is_current("uv", UV_TOOL_UPGRADE)[0] is True
    expected_settings = (PIP_INDEX_SETTINGS, UV_INDEX_SETTINGS, PIP_INDEX_SETTINGS, UV_INDEX_SETTINGS)
    assert len(environments) == len(expected_settings)
    settings_forwarded = all(
        {name: env[name] for name in supplied.keys() & env.keys()} == wanted
        for env, wanted in zip(environments, expected_settings, strict=True)
    )

    document = (REPOSITORY_ROOT / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    heading_and_section = re.search(r"^## 14\. [^\n]*\n(.*?)(?=^## |\Z)", document, flags=re.MULTILINE | re.DOTALL)
    section = heading_and_section[1] if heading_and_section else ""
    pip_names = set(PIP_INDEX_SETTINGS)
    uv_names = (UV_INDEX_SETTINGS.keys() - {"UV_INDEX_FIXTURE_1_USERNAME", "UV_INDEX_FIXTURE_1_PASSWORD"}) | {
        "UV_INDEX_<NAME>_USERNAME", "UV_INDEX_<NAME>_PASSWORD",
    }

    blocks = section.split("\n\n")

    def documents_settings(names: set[str], *managers: str) -> bool:
        return any(
            all(re.search(manager, block, flags=re.IGNORECASE) for manager in managers)
            and names <= set(re.findall(r"`([A-Z_<>]+)`", block))
            for block in blocks
        )

    def describes_boundary(*patterns: str) -> bool:
        return any(
            all(re.search(pattern, block, flags=re.IGNORECASE) for pattern in patterns)
            for block in blocks
        )

    documented = (
        documents_settings(pip_names, r"\bpip\b", r"\bpipx\b")
        and documents_settings(uv_names, r"\buv\b")
        and describes_boundary(
            r"\bplugin\b",
            r"\bpip\b",
            r"\bdependenc(?:y|ies)\b",
            r"\b(?:venv|virtual environment)\b",
            r"\bserver\s+(?:startup|launch)\b",
            r"\b(?:only|excluded?|without|neither|do not|does not)\b",
        )
        and describes_boundary(
            r"\bunrelated\s+credentials\b",
            r"\b(?:excluded?|filtered|not forwarded|not inherited|kept out)\b",
        )
        and describes_boundary(
            r"\bretr(?:y|ies|ied)\b",
            r"`UV_SYSTEM_CERTS(?:=1)?`",
            r"`PIP_CERT`",
            r"\bverification\b",
        )
    )
    if not (settings_forwarded and documented):
        raise AssertionError(
            "Resolution queries must receive the supported manager settings and TROUBLESHOOTING.md section 14 must "
            "describe the forwarding contract, credential exclusions, certificate retries and plugin installation boundaries."
        )


def test_version_verification_and_agent_refresh_exclude_package_index_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    credentials = {
        "PIP_INDEX_URL": PIP_INDEX_SETTINGS["PIP_INDEX_URL"],
        "PIP_EXTRA_INDEX_URL": PIP_INDEX_SETTINGS["PIP_EXTRA_INDEX_URL"],
        "PIP_CLIENT_CERT": PIP_INDEX_SETTINGS["PIP_CLIENT_CERT"],
        "UV_INDEX": "fixture_1=https://fixture:synthetic-uv@index.example.invalid/simple",
        "UV_INDEX_URL": "https://fixture:synthetic-legacy-uv@index.example.invalid/simple",
        "UV_EXTRA_INDEX_URL": "https://fixture:synthetic-extra-uv@index.example.invalid/simple",
        "UV_DEFAULT_INDEX": "https://fixture:synthetic-default-uv@index.example.invalid/simple",
        "UV_INDEX_FIXTURE_1_USERNAME": UV_INDEX_SETTINGS["UV_INDEX_FIXTURE_1_USERNAME"],
        "UV_INDEX_FIXTURE_1_PASSWORD": UV_INDEX_SETTINGS["UV_INDEX_FIXTURE_1_PASSWORD"],
    }
    for name, value in credentials.items():
        monkeypatch.setenv(name, value)
    observed: dict[str, dict[str, str]] = {}

    def run(argv, *, env, **options):
        assert argv[:3] == [sys.executable, "-m", "agentic_hil"]
        operation = argv[3]
        observed[operation] = dict(env)
        if operation == "--version":
            return subprocess.CompletedProcess(argv, 0, f"{__version__}\n", "")
        assert operation == "agent-install"
        return subprocess.CompletedProcess(
            argv, 0, '{"steps":{"skill_install":{"ok":true},"mcp_config":{"ok":true}}}', "",
        )

    monkeypatch.setattr(upgrade.subprocess, "run", run)
    agent = cli.resolve_skill_agent("opencode")
    assert agent is not None
    assert upgrade._loaded_version()[1] == __version__
    assert cli._refresh_one_agent(agent, str(tmp_path))["ok"] is True
    assert tuple(observed) == ("--version", "agent-install")
    if any(not set(credentials.values()).isdisjoint(env.values()) for env in observed.values()):
        raise AssertionError("Version verification and agent refresh must exclude package-index credentials.")


# ---------------------------------------------------------------------------
# The retry, and the two ends it can have.


def test_a_trust_failure_is_retried_once_against_this_machines_own_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reported transcript, answered instead of merely reported.

    uv fails on a certificate it cannot trace to a root it carries, the manager
    is run a second time with `UV_SYSTEM_CERTS=1` in its environment and nothing
    else changed, and that attempt upgrades the machine. The result has to say
    which store made it work: an operator who is only told the upgrade succeeded
    learns nothing about the proxy that will meet the next one.
    """
    attempts = stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE, MANAGER_INSTALLED])

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert result["ok"] is True
    assert result["upgraded_on_disk"] is True
    assert result["version"] == "9.9.9"
    # Twice, with the same command, and the second differing from the first in
    # exactly one variable.
    assert [attempt.command for attempt in attempts] == [UV_TOOL_UPGRADE, UV_TOOL_UPGRADE]
    assert attempts[0].certificate_variables == {}
    assert attempts[1].certificate_variables == {"UV_SYSTEM_CERTS": "1"}
    # Said twice on purpose and in two lengths: the paragraph in the summary a
    # person reads first, one clause in the field that survives a surface
    # rewriting that summary.
    assert "TLS-intercepting proxy" in result["summary"]
    assert "UV_SYSTEM_CERTS=1" in result["summary"]
    assert "second attempt is the one that succeeded" in result["summary"]
    assert result["certificates"] == "Retried once against this machine's own certificate store with UV_SYSTEM_CERTS=1, and that is the attempt that succeeded."
    # And the standing fix, so the next upgrade needs no second attempt at all.
    assert any("Export UV_SYSTEM_CERTS=1" in step for step in result["next_steps"])
    assert any("TROUBLESHOOTING.md section 1" in step for step in result["next_steps"])


def test_the_attempt_the_retry_replaced_is_kept_rather_than_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A success still carries the words that made the second attempt happen.

    `install` is the attempt whose outcome the result reports, which after a
    retry is the one that worked. The one it replaced is the only thing on the
    document that names the proxy in the manager's own voice, so it is kept under
    `install.certificate_retry.first_attempt` with the variable that was added.
    """
    stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE, MANAGER_INSTALLED])

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    install = result["install"]
    assert install["returncode"] == 0
    retry = install["certificate_retry"]
    assert retry["variable"] == "UV_SYSTEM_CERTS"
    assert retry["value"] == "1"
    assert retry["first_attempt"]["returncode"] == 2
    assert "invalid peer certificate: UnknownIssuer" in retry["first_attempt"]["stderr"]


def test_both_attempts_failing_is_a_refusal_that_carries_both_of_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """The end where the machine's own store does not trust the proxy either.

    Two attempts, two failures, and the refusal has to be able to tell that from
    a single failure: it names what it tried, carries both attempts' stderr
    nested under `install` so the decisive `Caused by` line survives without
    `--json`, and points at installing the proxy's CA and at the standing export
    TROUBLESHOOTING recommends.
    """
    attempts = stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE, UV_TRUST_FAILURE_AGAIN], version_after=__version__)

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_failed"
    assert result["installation_intact"] is True
    assert len(attempts) == 2
    # Both attempts' own words, and the second one is the outcome being reported.
    install = result["install"]
    assert "invalid peer certificate: UnknownIssuer" in install["stderr"]
    assert install["stderr"] == UV_TRUST_FAILURE_AGAIN.stderr
    assert install["certificate_retry"]["first_attempt"]["stderr"] == UV_TRUST_FAILURE.stderr
    # The cause, named, and the two things that actually fix it. Both are the
    # measured next steps this run attached: installing the CA where this
    # machine's store did not trust the proxy, and the export that spares the
    # next upgrade a second attempt. The catalogue names the CA only through its
    # conditional `certificates` clause, never as a bare imperative, so a failure
    # that met no proxy is not told to touch a trust store.
    assert "TLS-intercepting proxy" in result["summary"]
    assert "the proxy's own CA is missing from this machine's store as well" in result["summary"]
    assert any("Install the proxy's own CA" in step for step in result["next_steps"])
    assert any("Export UV_SYSTEM_CERTS=1" in step for step in result["next_steps"])
    assert not any("Install the proxy's own CA" in step for step in result["remediation"])
    # Never a way to a switch that turns verification off, on any path here.
    assert "--allow-insecure-host" not in json.dumps(result)
    assert "--trusted-host" not in json.dumps(result)


def test_a_retry_that_gets_past_the_trust_failure_is_not_reported_as_a_missing_ca(monkeypatch: pytest.MonkeyPatch) -> None:
    """The second attempt read the store, and then failed for a reason of its own.

    Once `UV_SYSTEM_CERTS=1` lets uv reach the index, a failure there is a
    resolution or install failure, not the trust failure again, its words name
    no certificate at all. Reporting it as "the proxy's own CA is missing" would
    send the operator to edit a trust store that had just started working and
    bury the manager's real reason under a certificate diagnosis. So the retry is
    classified on its own output: it got past the trust failure, and what stopped
    it next is the manager's to name and is kept under `install`.
    """
    attempts = stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE, UV_RETRY_FAILS_ANEW], version_after=__version__)

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_failed"
    assert len(attempts) == 2
    # It got past the trust failure, and is not diagnosed as one.
    assert "got the manager past the trust failure" in result["summary"]
    assert "the proxy's own CA is missing" not in result["summary"]
    assert "failed the same way" not in result["summary"]
    assert result["certificates"].endswith("failed for a different reason the manager records under install.")
    # And so the CA install is not prescribed anywhere in the result the caller
    # acts out of. The store just worked and the new failure is not a certificate
    # to install: neither the measured `next_steps` nor the standing `remediation`
    # tells the operator to install a CA, and the catalogue's certificates clause
    # is a pointer to this result's own diagnosis rather than a standing "install
    # the proxy CA first" that would contradict the summary here (finding #2).
    assert not any("Install the proxy's own CA" in step for step in result["next_steps"])
    assert not any("proxy's own CA" in step for step in result["remediation"])
    assert any("If this result carries `certificates`" in step for step in result["remediation"])
    assert "install the proxy's own ca" not in json.dumps(result).lower()
    # And the rendering a person reads carries no CA imperative either.
    assert "install the proxy's own ca" not in render_result(result, "upgrade").lower()
    # The new failure survives where the renderer walks for it, and the first
    # attempt's certificate error is still kept beside it under `install`.
    install = result["install"]
    assert install["stderr"] == UV_RETRY_FAILS_ANEW.stderr
    assert install["certificate_retry"]["first_attempt"]["stderr"] == UV_TRUST_FAILURE.stderr
    # The standing export still stands: the store did answer the trust failure,
    # so exporting it keeps the next upgrade from needing a second attempt at all.
    assert any("Export UV_SYSTEM_CERTS=1" in step for step in result["next_steps"])
    # Still no path to a switch that turns verification off.
    assert "--allow-insecure-host" not in json.dumps(result)
    assert "--trusted-host" not in json.dumps(result)


def test_a_failure_that_names_no_certificate_is_never_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other half of the guarantee, and the reason the list is narrow.

    A manager that failed for any other reason is run once and reported once. A
    retry there would double the time every unrelated failure takes and would
    put a certificate diagnosis on a result that has nothing to do with one.
    """
    attempts = stub_manager(monkeypatch, answers=[subprocess.CompletedProcess([], 1, "", "error: no solution found when resolving dependencies")], version_after=__version__)

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert result["ok"] is False
    assert result["error_type"] == "upgrade_failed"
    assert len(attempts) == 1
    assert "certificates" not in result
    assert "certificate_retry" not in result["install"]
    assert "next_steps" not in result


# ---------------------------------------------------------------------------
# The guard that runs before anything can be replaced, behind the same proxy.


def test_the_resolution_query_is_retried_and_the_already_current_guard_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The #191 guard, asked behind the proxy instead of falling through it.

    The pip and `uv pip` routes ask the resolver what it would do before they let
    it do anything. Behind a TLS-intercepting proxy that question failed like
    every other request to the index, read as "cannot tell", and fell through to
    the mutating install -- which met the same proxy, was retried against this
    machine's own store, and succeeded. The end state was right and the guard had
    silently not guarded: a machine that needed nothing was uninstalled and
    reinstalled to establish that it needed nothing.

    So the question gets the same one-shot retry, and the proof is that no
    command capable of replacing this installation runs at all: the stub is given
    no install answer, so reaching one fails the test where it happens.
    """
    attempts = stub_manager(
        monkeypatch,
        answers=[],
        command=UV_PIP_UPGRADE,
        resolutions=[UV_PIP_RESOLUTION_TRUST_FAILURE, UV_PIP_WOULD_MAKE_NO_CHANGES],
        version_after=__version__,
    )

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    # The guard's own answer, reached without a manager having run.
    assert result["ok"] is True
    assert result["already_current"] is True
    assert result["install_skipped"] is True
    assert result["restart_required"] is False
    assert list(attempts) == []
    # Asked twice, the same question both times, and the second differing in
    # exactly the one variable the install's retry would have added.
    assert [question.command for question in attempts.questions] == [[*UV_PIP_UPGRADE, "--dry-run"]] * 2
    assert attempts.questions[0].certificate_variables == {}
    assert attempts.questions[1].certificate_variables == {"UV_SYSTEM_CERTS": "1"}
    # And it says what it did, in the same two lengths the install path uses, so
    # the operator learns about the proxy on the call that met it rather than on
    # the next upgrade that has something to install.
    assert "TLS-intercepting proxy" in result["summary"]
    assert "second attempt is the one that succeeded" in result["summary"]
    assert result["certificates"] == "Retried once against this machine's own certificate store with UV_SYSTEM_CERTS=1, and that is the attempt that succeeded."
    assert any("Export UV_SYSTEM_CERTS=1" in step for step in result["next_steps"])
    # Both attempts' own words survive under the field this outcome carries them
    # in, the way the install path carries them under `install`.
    resolution = result["resolution"]
    assert "Would make no changes" in resolution["stderr"]
    assert resolution["certificate_retry"]["first_attempt"]["stderr"] == UV_PIP_RESOLUTION_TRUST_FAILURE.stderr


def test_the_exact_pin_currency_probe_carries_its_certificate_retry_when_it_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pin-at-current note met the proxy on its own query, and says so (round 1, finding 2).

    A pin naming the installed release is reported as a note only once the
    independent unpinned resolution confirms nothing newer exists, and that
    resolution meets the same TLS-intercepting proxy every index request does.
    When it fails once and the system-store retry then establishes currency, the
    `already_current` result has to carry what that query met -- the same
    certificate evidence the pip-shaped guard carries -- rather than the bare pin
    fields it used to return with the resolution and its note discarded.

    The install here is `uv tool upgrade`, which reports the pin cleanly, so the
    only proxy this run met is the currency probe's; its account is the whole of
    what reaches the result.
    """
    stub_manager(
        monkeypatch,
        answers=[UV_TOOL_PIN_AT_CURRENT],
        command=UV_TOOL_UPGRADE,
        resolutions=[UV_PIP_RESOLUTION_TRUST_FAILURE, UV_PIP_WOULD_MAKE_NO_CHANGES],
        version_after=__version__,
    )

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    # The pin holds nothing back: current, exit 0, reported as a note.
    assert result["ok"] is True
    assert result["already_current"] is True
    assert "error_type" not in result
    # And the currency probe's proxy is on the result, in the same two lengths the
    # guard uses, so the operator learns about it on the call that met it.
    assert "TLS-intercepting proxy" in result["summary"]
    assert result["certificates"] == "Retried once against this machine's own certificate store with UV_SYSTEM_CERTS=1, and that is the attempt that succeeded."
    assert any("Export UV_SYSTEM_CERTS=1" in step for step in result["next_steps"])
    # The unpinned resolution and both its attempts survive under `resolution`,
    # rather than being dropped with the currency decision.
    resolution = result["resolution"]
    assert "Would make no changes" in resolution["stderr"]
    assert resolution["certificate_retry"]["first_attempt"]["stderr"] == UV_PIP_RESOLUTION_TRUST_FAILURE.stderr


def test_the_exact_pin_refusal_keeps_the_currency_probes_unrecovered_certificate_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the probe cannot get past the proxy, the block does not hide why (round 1, finding 2).

    The currency probe failing behind the proxy leaves the release's currency
    unestablished, which is the safe direction: the pin stays reported as a block.
    But the reason it could not be established is the operator's to see -- a
    generic `upgrade_blocked_by_pin` with no certificate evidence reads as a plain
    pin when the truth is that the index could not be reached to check it. So the
    resolution and its note ride on the refusal, both attempts' words included.
    """
    stub_manager(
        monkeypatch,
        answers=[UV_TOOL_PIN_AT_CURRENT],
        command=UV_TOOL_UPGRADE,
        resolutions=[UV_PIP_RESOLUTION_TRUST_FAILURE, UV_TRUST_FAILURE_AGAIN],
        version_after=__version__,
    )

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    # Currency could not be established, so the pin is still the block it may be.
    assert result["ok"] is False
    assert result["error_type"] == "upgrade_blocked_by_pin"
    assert "already_current" not in result
    # The proxy the probe met is named rather than hidden behind the block.
    assert "TLS-intercepting proxy" in result["summary"]
    assert "the proxy's own CA is missing from this machine's store as well" in result["summary"]
    assert any("Install the proxy's own CA" in step for step in result["next_steps"])
    # And both the probe's attempts survive under `resolution`.
    resolution = result["resolution"]
    assert resolution["certificate_retry"]["first_attempt"]["stderr"] == UV_PIP_RESOLUTION_TRUST_FAILURE.stderr


def test_a_resolution_failure_that_names_no_certificate_still_falls_through_to_the_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other half, pinned: only a trust failure changed, everything else did not.

    An older pip that rejects `--report`, an index that answered 500, a resolver
    that could not solve: none of those is a certificate, none is retried, and
    all of them still mean "cannot tell" and still run the upgrade exactly as it
    ran before. A guard that started refusing to fall through would turn every
    unreadable question into a machine that cannot be upgraded at all.
    """
    unreadable = subprocess.CompletedProcess[str]([], 2, "", "error: unrecognized subcommand `--report`")
    attempts = stub_manager(
        monkeypatch,
        answers=[MANAGER_INSTALLED],
        manager="pip",
        command=PIP_UPGRADE,
        resolutions=[unreadable],
    )

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    # Asked once, never retried, and the install ran as it always did.
    assert len(attempts.questions) == 1
    assert attempts.questions[0].inherited
    assert [attempt.command for attempt in attempts] == [PIP_UPGRADE]
    assert result["ok"] is True
    assert result["upgraded_on_disk"] is True
    # And no certificate diagnosis is put on a result that has nothing to do with
    # one, on either the question or the install.
    assert "certificates" not in result
    assert "next_steps" not in result


def test_an_exported_variable_earns_the_resolution_query_no_second_attempt_either(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The operator-respect rule is the install's, and it is the question's too.

    A `PIP_CERT` the operator exported was in force for the question that just
    failed, so asking again with the same value would repeat a run rather than
    retry it, and overriding it would swap the bundle they chose for one this
    module picked off a list. Neither happens here for the same reason neither
    happens on the install, and the fall-through is what it has always been.
    """
    chosen = tmp_path / "corporate-roots.pem"
    chosen.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setenv("PIP_CERT", str(chosen))
    attempts = stub_manager(
        monkeypatch,
        answers=[PIP_TRUST_FAILURE],
        manager="pip",
        command=PIP_UPGRADE,
        resolutions=[PIP_TRUST_FAILURE],
        version_after=__version__,
    )

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    # One question, inheriting the environment whole, and nothing rewritten in it.
    assert len(attempts.questions) == 1
    assert attempts.questions[0].inherited
    assert os.environ["PIP_CERT"] == str(chosen)
    # It could not tell, so the install ran, and it is the install's own account
    # of the same proxy that the result reports.
    assert len(attempts) == 1
    assert result["error_type"] == "upgrade_failed"
    assert result["certificates"].startswith("Not retried, because PIP_CERT is already set here")


# ---------------------------------------------------------------------------
# The operator's own environment, which is theirs.


def test_an_exported_uv_system_certs_is_not_overridden_and_earns_no_second_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    """The variable was in force for the attempt that failed, so repeating it is not a retry.

    TROUBLESHOOTING recommends exporting exactly this, so the bench that took
    that advice is the one most likely to arrive here. Setting it again would
    run the identical command a second time and call it a retry, which is a
    minute of somebody's life and a false claim in the result.
    """
    monkeypatch.setenv("UV_SYSTEM_CERTS", "1")
    attempts = stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE], version_after=__version__)

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert result["ok"] is False
    assert len(attempts) == 1
    # The one attempt inherited the environment whole, so what the operator
    # exported was in force for it, and nothing here rewrote it.
    assert attempts[0].inherited
    assert os.environ["UV_SYSTEM_CERTS"] == "1"
    assert "UV_SYSTEM_CERTS is already set in this environment" in result["summary"]
    assert "a second one would only repeat it" in result["summary"]
    assert result["certificates"].startswith("Not retried, because UV_SYSTEM_CERTS is already set here")
    assert "certificate_retry" not in result["install"]
    # What is left to do is the store itself, not another variable. That is the
    # proxy CA imperative, and it is a measured next step this run attached
    # because the store is exactly what UV_SYSTEM_CERTS already pointed uv at and
    # the CA it lacks. The catalogue names the CA only through its conditional
    # `certificates` clause, never as a bare remediation item, so it does not
    # reach a failure that met no proxy.
    assert result["next_steps"] == [
        "Install the proxy's own CA certificate into this machine's certificate store. Until that is done there is nothing this command can be pointed at that trusts what the proxy presents, and no switch that turns verification off is a fallback. TROUBLESHOOTING.md section 1 is the rest of it."
    ]
    assert not any("Install the proxy's own CA" in step for step in result["remediation"])


def test_an_exported_pip_cert_keeps_the_bundle_the_operator_chose(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A bundle an operator aimed pip at is their decision and is not replaced.

    Overriding it would silently swap the store they chose for one this module
    picked off a list, on the run where they are already debugging trust.
    """
    chosen = tmp_path / "corporate-roots.pem"
    chosen.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setenv("PIP_CERT", str(chosen))
    monkeypatch.setattr("agentic_hil.upgrade._system_cert_bundle", lambda: "/etc/ssl/certs/ca-certificates.crt")
    attempts = stub_manager(monkeypatch, answers=[PIP_TRUST_FAILURE], manager="pip", command=PIP_UPGRADE, version_after=__version__)

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert len(attempts) == 1
    assert attempts[0].inherited
    assert os.environ["PIP_CERT"] == str(chosen)
    assert "PIP_CERT is already set in this environment" in result["summary"]
    assert result["certificates"].startswith("Not retried, because PIP_CERT is already set here")
    # The bundle this module would have picked is never named, because the
    # operator's choice was not weighed against it.
    assert "/etc/ssl/certs/ca-certificates.crt" not in json.dumps(result)


def test_a_disabled_uv_system_certs_is_a_missing_enable_not_a_missing_ca(monkeypatch: pytest.MonkeyPatch) -> None:
    """`UV_SYSTEM_CERTS=false` keeps uv on its bundled roots, so it never read the store.

    An exported value is not overridden, but a disabled one is not the same as an
    enabled one: uv is on its own roots by the operator's own choice, so it did
    not read this machine's store on the attempt that failed. Saying it did, and
    prescribing a CA install into a store uv is not reading, would be two wrong
    turns. The opt-out is theirs and stays; the remedy is to name how to enable
    the store rather than to reverse their choice for them.
    """
    monkeypatch.setenv("UV_SYSTEM_CERTS", "false")
    attempts = stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE], version_after=__version__)

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert result["ok"] is False
    # No retry: the disabled value was in force for the one attempt, and it is
    # neither repeated nor overridden.
    assert len(attempts) == 1
    assert attempts[0].inherited
    assert os.environ["UV_SYSTEM_CERTS"] == "false"
    assert "certificate_retry" not in result["install"]
    # The summary says uv stayed on its own roots, not that it read the store.
    assert "keeps uv on its own bundled roots" in result["summary"]
    assert "uv did not read this machine's store on the attempt that failed" in result["summary"]
    assert "read this machine's own store on the attempt that just failed" not in result["summary"]
    assert result["certificates"].startswith("Not retried, because UV_SYSTEM_CERTS is set to the disabled value")
    # The remedy is to enable the store, not only to install a CA into it.
    steps = " ".join(result["next_steps"])
    assert "set UV_SYSTEM_CERTS to 1" in steps
    assert "until uv is reading the store, installing the CA there cannot help" in steps


def test_a_custom_pip_cert_is_told_to_trust_its_own_bundle_not_the_machine_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """pip reads the bundle PIP_CERT names, so a CA in the machine store need not reach it.

    Installing the proxy CA only into this machine's certificate store does not
    change the file the operator pointed pip at. The remedy names that file and
    says to add the CA there, or to change or unset PIP_CERT, rather than sending
    the operator at a store pip was told to read past.
    """
    chosen = tmp_path / "corporate-roots.pem"
    chosen.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setenv("PIP_CERT", str(chosen))
    attempts = stub_manager(monkeypatch, answers=[PIP_TRUST_FAILURE], manager="pip", command=PIP_UPGRADE, version_after=__version__)

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert len(attempts) == 1
    assert attempts[0].inherited
    assert "certificate_retry" not in result["install"]
    # The remedy names the operator's own bundle, both in the summary and in the
    # step, so the CA goes where pip actually reads.
    assert str(chosen) in result["summary"]
    steps = " ".join(result["next_steps"])
    assert f"Add the proxy's own CA certificate to the bundle PIP_CERT names ({chosen})" in steps
    assert "or point PIP_CERT at a bundle that already trusts the proxy" in steps
    # And it does not fall back to the blanket machine-store instruction, which
    # cannot reach a bundle pip was pointed at instead of the store.
    assert "Install the proxy's own CA certificate into this machine's certificate store" not in steps


def test_the_retry_never_writes_to_this_processs_own_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The child gets the variable; the process the operator started does not.

    `os.environ` belongs to whoever ran this command, and an upgrade that
    exported into it would change every later child of this run, the MCP server
    included, on the strength of one manager's error message.
    """
    before = dict(os.environ)
    stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE, MANAGER_INSTALLED])

    replace_installation(tool=CLI_UPGRADE_TOOL)

    assert "UV_SYSTEM_CERTS" not in os.environ
    assert dict(os.environ) == before


# ---------------------------------------------------------------------------
# pip takes a file, so the file has to be found first.


def test_pip_is_retried_against_the_bundle_the_installers_search_order_finds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """pip has no switch for this, so the retry is only as good as the bundle it finds.

    The search order is the installer's, and the first readable candidate wins:
    the same file `system_cert_bundle()` would hand pip on this host.
    """
    bundle = tmp_path / "ca-bundle.crt"
    bundle.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    missing = tmp_path / "not-here.crt"
    monkeypatch.setattr("agentic_hil.upgrade._SYSTEM_CERT_BUNDLES", (str(missing), str(bundle)))
    attempts = stub_manager(monkeypatch, answers=[PIP_TRUST_FAILURE, MANAGER_INSTALLED], manager="pip", command=PIP_UPGRADE)

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert result["ok"] is True
    assert [attempt.certificate_variables for attempt in attempts] == [{}, {"PIP_CERT": str(bundle)}]
    assert f"PIP_CERT={bundle}" in result["certificates"]
    assert any(f"Export PIP_CERT={bundle}" in step for step in result["next_steps"])


def test_no_bundle_anywhere_means_no_second_attempt_and_the_refusal_says_why(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Windows every time, and any host whose store is not a file.

    There is nothing to point pip at, so there is nothing to retry, and the one
    thing the refusal must not do is stay silent about that: an operator who
    reads "retried once" nowhere and no explanation cannot tell this from a
    feature that did not run.
    """
    monkeypatch.setattr("agentic_hil.upgrade._SYSTEM_CERT_BUNDLES", (str(tmp_path / "not-here.crt"),))
    attempts = stub_manager(monkeypatch, answers=[PIP_TRUST_FAILURE], manager="pip", command=PIP_UPGRADE, version_after=__version__)

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert result["ok"] is False
    assert len(attempts) == 1
    assert "No certificate bundle was readable at any of" in result["summary"]
    assert "no second attempt was made" in result["summary"]
    assert result["certificates"] == "Not retried, because no certificate bundle was found on this host for pip to be pointed at."
    assert any("Set PIP_CERT to this machine's certificate bundle" in step for step in result["next_steps"])


def test_the_bundle_search_takes_the_first_readable_candidate_and_ignores_directories(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`system_cert_bundle()` returns a file, and so does this.

    A directory at one of those paths is not a bundle, and handing pip one as
    `PIP_CERT` would turn a recognised trust failure into an unrecognisable one.
    """
    from agentic_hil.upgrade import _system_cert_bundle

    directory = tmp_path / "certs"
    directory.mkdir()
    first = tmp_path / "first.crt"
    second = tmp_path / "second.crt"
    for candidate in (first, second):
        candidate.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setattr("agentic_hil.upgrade._SYSTEM_CERT_BUNDLES", (str(tmp_path / "absent.crt"), str(directory), str(first), str(second)))

    assert _system_cert_bundle() == str(first)

    monkeypatch.setattr("agentic_hil.upgrade._SYSTEM_CERT_BUNDLES", (str(tmp_path / "absent.crt"),))
    assert _system_cert_bundle() is None


# ---------------------------------------------------------------------------
# What the operator actually sees.


def test_the_rendered_refusal_names_the_proxy_without_the_json_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """The defect in #326 was a summary that stopped before the diagnosis.

    The rendering a person gets is the one that has to carry it. The summary is
    the paragraph, `certificates` is a scalar that reaches Details on every
    renderer this project has had, and the two fixes are steps rather than prose,
    so the cause and what to do about it are on the screen of somebody who typed
    `agentic-hil upgrade` and nothing else.
    """
    stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE, UV_TRUST_FAILURE_AGAIN], version_after=__version__)

    rendered = render_result(replace_installation(tool=CLI_UPGRADE_TOOL), "upgrade")

    assert "Refused: upgrade_failed" in rendered
    assert "TLS-intercepting proxy" in rendered
    assert "Install the proxy's own CA certificate" in rendered
    assert "Export UV_SYSTEM_CERTS=1" in rendered


def test_an_upgrade_failure_renders_the_standing_what_to_do_from_the_catalogue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every `upgrade_failed`, not only the one that met a proxy, now says what to do.

    Until `upgrade_failed` had a catalogue entry, a refusal of this type rendered
    Details and whatever `next_steps` the producing code had attached, and every
    reason an upgrade fails except the certificate one attached nothing. So the
    most ordinary failure there is, an index that could not be reached, went out
    with no What-to-do section at all while `installation_broken` and
    `upgrade_blocked_by_pin` beside it each carried one.

    Deliberately a failure that names no certificate, so nothing but the
    catalogue can be the source of what is on the screen.
    """
    stub_manager(monkeypatch, answers=[subprocess.CompletedProcess([], 1, "", "error: no solution found when resolving dependencies")], version_after=__version__)

    result = replace_installation(tool=CLI_UPGRADE_TOOL)
    rendered = render_result(result, "upgrade")

    assert result["error_type"] == "upgrade_failed"
    assert "next_steps" not in result
    # On the document, because an MCP caller acts out of `remediation` and never
    # sees a rendering at all.
    assert result["remediation"] and result["do_not"]
    assert any("install.stderr" in step for step in result["remediation"])
    # And a failure that met no proxy is never told to install one's CA. The
    # imperative was an unconditional remediation item, so a resolver error with
    # no `certificates` evidence still read "install the proxy's own CA
    # certificate"; it is now attached only through the certificate note, which a
    # non-proxy failure never carries. The conditional `certificates` clause is
    # still in the catalogue, and it is self-gating.
    assert "certificates" not in result
    assert "Install the proxy's own CA certificate" not in json.dumps(result)
    assert any("If this result carries `certificates`" in step for step in result["remediation"])
    # And on the screen, in the sections every other refusal type gets.
    assert "Refused: upgrade_failed" in rendered
    assert "What to do" in rendered
    assert "Do not" in rendered
    assert "install.stderr" in rendered

    if not any(INSTALLATION_GUIDE in step for step in result["remediation"]):
        raise AssertionError("The failed upgrade must include the installation guide link in its repair steps")


def test_the_standing_proxy_remedy_is_said_once_and_the_measured_one_beside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two attempts failed, and the operator is told to install the CA exactly once.

    The proxy CA imperative is a measured next step attached only when a run met
    a proxy, not an unconditional catalogue item, so a failure that met none
    never reads it (finding #2). When one did, it is said once, here under Next
    steps, beside the export measured on this host, and never doubled onto What
    to do. The catalogue's own mention of the CA is the conditional `certificates`
    clause, which points at these steps rather than repeating them.
    """
    stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE, UV_TRUST_FAILURE_AGAIN], version_after=__version__)

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert result["error_type"] == "upgrade_failed"
    assert json.dumps(result).count("Install the proxy's own CA certificate") == 1
    assert any("Install the proxy's own CA" in step for step in result["next_steps"])
    assert not any("Install the proxy's own CA" in step for step in result["remediation"])
    # The measured export stands beside it, and the two together are the whole of
    # the steps this run attached.
    assert any("Export UV_SYSTEM_CERTS=1" in step for step in result["next_steps"])
    assert all(("Install the proxy's own CA" in step) or ("Export UV_SYSTEM_CERTS=1" in step) for step in result["next_steps"])


def test_the_standing_remedy_survives_on_an_outcome_whose_own_entry_omits_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other direction, and the reason the de-duplication is done at the merge.

    A manager that met the proxy and left nothing that loads answers
    `installation_broken`, which has a catalogue entry of its own about the
    reinstall and says nothing about certificates. Dropping the standing sentence
    from the attached steps outright would take it off exactly the operator who
    needs it most: their repair command goes back through the same proxy. So the
    copy is dropped where the outcome's own remediation already says it, and
    nowhere else.
    """
    stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE, UV_TRUST_FAILURE_AGAIN], version_after="")

    result = replace_installation(tool=CLI_UPGRADE_TOOL)

    assert result["error_type"] == "installation_broken"
    assert not any("Install the proxy's own CA" in step for step in result["remediation"])
    assert any("Install the proxy's own CA" in step for step in result["next_steps"])
    assert json.dumps(result).count("Install the proxy's own CA certificate") == 1


def test_both_attempts_stderr_sits_under_install_where_the_renderer_walks_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shape #314 fixed the renderer to walk, pinned as a shape.

    That renderer prints a captured `stdout` or `stderr` as a literal block
    wherever a result nests it, and walks nested objects to whatever depth they
    go. So the contract this module owes it is structural: both attempts' words
    reachable under `install`, under those names, as strings. A refactor that
    flattened them into one field or renamed them would pass every other test
    here and put the operator back on `--json`.
    """
    stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE, UV_TRUST_FAILURE_AGAIN], version_after=__version__)

    install = replace_installation(tool=CLI_UPGRADE_TOOL)["install"]

    def captured_streams(value: object) -> list[str]:
        if not isinstance(value, dict):
            return []
        found = [text for key, text in value.items() if key in {"stdout", "stderr"} and isinstance(text, str)]
        for key, nested in value.items():
            if key not in {"stdout", "stderr"}:
                found.extend(captured_streams(nested))
        return found

    streams = captured_streams(install)
    assert sum("Caused by: invalid peer certificate: UnknownIssuer" in text for text in streams) == 2


def test_the_command_line_rewrites_the_summary_and_keeps_the_certificate_sentence(monkeypatch: pytest.MonkeyPatch) -> None:
    """`agentic-hil upgrade` writes its own summary too, and had been dropping this one.

    The command line replaces the shared summary with the one about restarting
    agent hosts, and refreshing the agent integrations may add a sentence to it
    after that. Neither of them carried `certificates` over, so the operator on
    the proxied bench read the persistent-export step in Next steps with nothing
    on the screen saying why it was being offered: the upgrade had simply
    succeeded, as far as the rendering was concerned. The MCP surface had already
    been taught to carry it, which made the command line the half of the product
    that knew less about the operator's own network.

    Asserted through the rendering rather than through the field, because the
    rendering is what somebody who typed the command and nothing else sees.
    """
    stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE, MANAGER_INSTALLED])

    result = upgrade_installation([])
    rendered = render_result(result, "upgrade")

    assert result["ok"] is True
    assert result["upgraded_on_disk"] is True
    # The command's own sentence still comes first and is unchanged; the
    # certificate clause is appended to it rather than replacing anything.
    assert result["summary"].startswith(f"Agentic HIL upgraded from {__version__} to 9.9.9 on disk.")
    assert result["summary"].endswith(result["certificates"])
    # And it is on the screen, above the step that would otherwise be advice
    # with no reason attached to it.
    assert "certificate store" in rendered
    assert "UV_SYSTEM_CERTS=1" in rendered
    assert "Export UV_SYSTEM_CERTS=1" in rendered


def test_the_mcp_surface_rewrites_the_summary_and_keeps_the_certificate_sentence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`server_upgrade` writes its own summary, and has to carry this one over.

    That surface replaces the shared summary with the one about the restart,
    because the fact a host most needs is that this server is still the old code.
    A rewrite that dropped the certificate sentence would leave the MCP half of
    the product knowing less about the operator's own network than the command
    line does, on the one call that found out about it.
    """
    monkeypatch.setattr("agentic_hil.upgrade._host_locks_running_files", lambda: False)
    stub_manager(monkeypatch, answers=[UV_TRUST_FAILURE, MANAGER_INSTALLED])
    tools = AgenticHILToolService(upgradable_config(tmp_path))
    try:
        result = tools.call(SERVER_UPGRADE)
    finally:
        tools.close()

    assert result["ok"] is True
    assert result["upgraded_on_disk"] is True
    assert result["running_version"] == __version__
    assert "UV_SYSTEM_CERTS=1" in result["summary"]
    assert result["certificates"] in result["summary"]
    # Both next steps survive, in the order that matters: the restart is what
    # makes this server the new code, and the export is what keeps the next
    # upgrade from needing a second attempt at all.
    assert any("restart the MCP server" in step for step in result["next_steps"])
    assert any("Export UV_SYSTEM_CERTS=1" in step for step in result["next_steps"])


# ---------------------------------------------------------------------------
# The mirror, checked against the copy it mirrors.


def _shell_case_patterns(script: str, function: str) -> list[str]:
    """The literal strings one `case` arm of a POSIX shell function tests for."""
    body = script.split(f"{function}() {{", 1)[1].split("\n}", 1)[0]
    arm = re.search(r"case \"\$1\" in\s*\n\s*(.+?)\)\n", body, re.DOTALL)
    assert arm is not None, f"{function} no longer matches with a case statement"
    return [pattern.strip().strip('"').strip("*").strip('"') for pattern in arm.group(1).split("|")]


def test_the_signature_list_and_the_bundle_order_still_match_the_installers() -> None:
    """The two mirrored lists, read out of install.sh and compared.

    They are mirrored rather than shared because they cannot be shared:
    `install.sh` runs on a machine where this package does not exist yet, so it
    can read nothing from here, and this module cannot call a POSIX shell
    function. What a deliberate mirror owes in exchange is a test that fails when
    the copies drift, instead of a proxied bench finding out that the installer
    recognises a signature the upgrade does not.
    """
    from agentic_hil.upgrade import _SYSTEM_CERT_BUNDLES, _TRUST_FAILURE_SIGNATURES

    script = (REPOSITORY_ROOT / "install.sh").read_text(encoding="utf-8")

    assert list(_TRUST_FAILURE_SIGNATURES) == _shell_case_patterns(script, "trust_failure")

    bundles = script.split("system_cert_bundle() {", 1)[1].split("\n}", 1)[0]
    assert list(_SYSTEM_CERT_BUNDLES) == re.findall(r"(/etc/\S+\.(?:crt|pem))", bundles)
