from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass
from http.server import ThreadingHTTPServer
from importlib import resources
from pathlib import Path, PurePath
from typing import Any

import yaml

from agentic_hil import __version__, benchview, httpapi, httpserver, remote, serverusers, upgrade
from agentic_hil.adopt import discovery_remedy, enumerated_stlink_ports, is_unset, project_config_adopt_hardware
from agentic_hil.bench import (
    BENCH_ROOT_NAME,
    DEVICE_LOCK_DIRECTORY_NAME,
    BenchMutex,
    DeviceBusyError,
    machine_device_lock_root,
)
from agentic_hil.bootstrap import (
    BOOTSTRAP_BACKEND,
    DEFAULT_PROJECT_PROFILE,
    apply_discovery_to_template,
    apply_profile_to_placeholder,
    bound_off_incomplete_inventory,
    enumerate_attached_probes,
    load_project_profile,
)
from agentic_hil.childenv import PYTHON_INSTALL_ENV, child_environment
from agentic_hil.comports import list_available_com_ports, port_identity_fields, port_names_device
from agentic_hil.comstdio import run_com_stdio
from agentic_hil.config import (
    ADOPT_HARDWARE_COMMAND,
    CONFIG_ENV,
    DEFAULT_CONFIG_TEMPLATE,
    OPENOCD_SCRIPT_SEARCH_NAME,
    PROJECT_CONFIG_FILENAME,
    ConfigError,
    absolute_without_symlinks,
    atomic_write_text,
    authoritative_config_target,
    bind_debugger,
    cache_roots,
    config_schema_text,
    debugger_drives_hardware,
    debugger_is_placeholder,
    ensure_safe_state_root,
    is_path_within_frozen,
    load_authoritative_config,
    load_config,
    openocd_script_kind,
    permission_summary,
    project_config_directories,
    project_config_path,
    provisionable_state_root,
    refuse_redirected_parent,
    resolve_stable_directory,
    safe_directory,
    safe_writable_directory,
    secure_atomic_write_bytes,
    secure_atomic_write_text,
    secure_optional_read_bytes,
    secure_optional_read_text,
    secure_remove_file,
    secure_user_file_lock,
    tighten_launcher_write_access,
    tool_owned_user_roots,
    user_file_lock_path,
    vetted_persistent_executable,
    writable_stable_directory,
)
from agentic_hil.configreload import NOT_RELOADED_SECTIONS, PROJECT_CONFIG_RELOAD, RELOADED_SECTIONS, reload_description
from agentic_hil.configstate import config_status, with_config_status
from agentic_hil.configwrite import (
    ACTOR_HUMAN,
    NOT_STARTED,
    PERMISSION_COMMAND_VALUES,
    authoritative_write_target,
    load_config_document,
    permission_surface,
    set_permission,
)
from agentic_hil.coordination import (
    CoordinationError,
    HardwareCoordinator,
    foreign_incident_sentence,
    nothing_standing_result,
    project_resource,
    standing_foreign_incidents,
)
from agentic_hil.device_access import backend_opens_an_stlink, port_access, probe_access
from agentic_hil.devices import config_devices
from agentic_hil.humanize import JSON_FLAG_HELP, PROTOCOL_COMMANDS, render_result, split_by_usb_identity, write_rendered
from agentic_hil.jobstore import JOB_ID_PATTERN
from agentic_hil.junit import detached_junit_refusal, write_refusal_junit_xml
from agentic_hil.knowledge import (
    CONFIG_GRANT_COMMAND,
    CONFIG_REOPEN_COMMAND,
    CONFIG_REVOKE_COMMAND,
    EXCLUSIVE_FLASH_PERMISSIONS,
    REDACTION_UNAVAILABLE_ERROR,
    RUNNING_SERVER_COMPARISON,
    remediation_fields,
)
from agentic_hil.power_supply import supply_secrets
from agentic_hil.reactorrun import run_plan, start_plan_detached
from agentic_hil.redact import redact_sensitive, redact_values
from agentic_hil.report import (
    conclusive_success,
    mask_compact_report,
    overall_success,
    read_report_state,
    repair_report_state,
    report_state_path,
    verbose_report_url,
)
from agentic_hil.runevidence import write_run_evidence
from agentic_hil.runlifecycle import request_run_stop, run_status
from agentic_hil.scpi_adapter import ADAPTER_TOOLS
from agentic_hil.stdio import run_stdio_server
from agentic_hil.test_reactor import (
    DEFAULT_TEST_CONFIG_PATH,
    DebuggerRunner,
    UartRunner,
    flatten_steps,
    load_test_config,
    unconfigured_devices,
)
from agentic_hil.tools import (
    AgenticHILToolService,
    UnprovisionedToolService,
    discover_for_generation,
    generation_locks,
    narrowed_permissions,
    unbound_debugger_error,
)
from agentic_hil.types import AgenticHILConfig, DebuggerConfig, JsonObject, com_port_is_unbound
from agentic_hil.upgrade import CLI_UPGRADE_TOOL, missing_configured_extras, replace_installation

SKILL_NAME = "agentic-hil"
# What `agentic-hil init`'s read of the board is called in the audit record it
# leaves and in any incident it files. Deliberately not `project_config_create`,
# though the two write the same file from the same read: a record that could not
# say which of them touched the bench is the wrong record to hand an operator.
CLI_INIT = "cli_init"
# Earlier releases installed the same skill under these names. Leaving one in
# place would offer the agent two skills for the same job.
LEGACY_SKILL_NAMES = ("agentic-hil-config-setup",)
SKILL_FILE = "SKILL.md"
AGENTIC_HIL_REGISTRATION_START = "<!-- Agentic HIL skill registration start -->"
AGENTIC_HIL_REGISTRATION_END = "<!-- Agentic HIL skill registration end -->"
# Use explicit remediation for a registration this tool does not own.
CONFLICT_NEXT_STEP = (
    "That entry belongs to the operator, and --force does not apply to a foreign entry. Editing the "
    "file yourself or removing the entry is not the resolution either: it hands the hardware gate to "
    "a program the operator did not choose. This conflict is the answer to the request. Report it, "
    "name the file, and stop."
)
# What `agentic-hil uninstall` does, and the whole of the argument for the two
# flags it does not offer. It is the parser's own `description`, so it is what
# `agentic-hil uninstall --help` prints, and it is written once here rather than
# split between the help text and a comment nobody reading the help can see.
UNINSTALL_DESCRIPTION = """Take back the user-wide half of this installation, for every agent it set up or for
the ones --agent names: the agent's skill file, its user-level MCP registration,
and, for Claude Code, the write-refusal rules `init --agent` added. Each half is
taken back only where it is recognisably this tool's own, by the same checks that
refuse to overwrite an operator's file. Everything those checks do not claim is
named on the result and left exactly where it was found.

Two trees are left standing on purpose, and no flag purges them.

A state root is the evidence. It holds every hardware action this bench
performed and any incident record saying a board is in an unknown physical
state until an operator signs for its recovery, and removing a package does not
put that board back. Agentic HIL quarantines a whole bench when a single audit
record cannot be written, so a flag that deleted all of them would contradict
the rule this tool enforces at every hardware call.

A project configuration is operator policy: which permissions are open on which
board. An agent may narrow a permission and may never widen one, which is why
`grant` lives at the operator's shell. A purge followed by a reinstall would put
every permission back to the template's, and that is the one move that turns
that ratchet the wrong way, out of a command an agent can be asked to run.

Both are named on the result, with their paths. Removing them is `rm -rf` at
your own shell, after reading what is in them.

The package is not removed here either, and cannot be: a process cannot delete
the files it is executing out of. The result ends on the removal line for the
manager that owns this installation. Run that line last."""
# Why each of those trees stays, on the result itself, for a reader who never
# opened the help.
_KEPT_TOOL_TREE = (
    "Agentic HIL creates this tree for itself, and what is in it outlives an installation: the audit trail of "
    "every hardware action, any incident still standing over a board that removing a package does not put back, "
    "the project configurations, and the machine-wide device locks. Read it before deleting it, and delete it yourself."
)
_KEPT_CONFIGURATION = (
    "A project configuration is operator policy, and its permissions only ever narrow. Deleting it would "
    "put every permission back to the template's on the next install. Delete it yourself if that is what you want."
)
_LEFT_FOREIGN_ENTRY = (
    "Agentic HIL did not write this, so it stays. Once the package is gone it will name a command that is "
    "gone with it, and whether to edit the file is the operator's decision."
)
_LEFT_UNSAFE_RECORD = (
    "This record's parent resolves to a different location than it names, so the enforcer refuses every write "
    "and removal under it, and the migration wrote a second record beside a usable root rather than touch it. "
    "It names projects, not permissions, so leaving it takes protection off nothing; remove it yourself once "
    "the profile that redirected it is gone."
)


@dataclass(frozen=True)
class SkillAgent:
    id: str
    display_name: str
    aliases: tuple[str, ...]
    default_target_path: str
    registration: str


@dataclass(frozen=True)
class FileSnapshot:
    """Store the exact bytes for rollback. A missing file has raw=None."""

    path: Path
    raw: bytes | None

    @property
    def existed(self) -> bool:
        """Whether the file was there when the snapshot was taken."""
        return self.raw is not None

    @property
    def content(self) -> str | None:
        """The snapshot decoded as UTF-8, or ``None`` when it was absent or its
        bytes are not text. For callers that reason about text (the skill-install
        ownership check), never for restoring, which is byte-exact."""
        if self.raw is None:
            return None
        try:
            return self.raw.decode("utf-8")
        except UnicodeDecodeError:
            return None


@dataclass(frozen=True)
class KnownAgent:
    """Agent name, aliases and skill and registration paths."""

    id: str
    command: str
    display_name: str
    aliases: tuple[str, ...]
    skills_directory: tuple[str, ...]
    registration: str


KNOWN_AGENTS = (
    KnownAgent("opencode", "opencode", "opencode", ("opencode", "open-code"), (".config", "opencode", "skills"), "skills-directory"),
    KnownAgent("claude-code", "claude", "Claude Code", ("claude-code", "claude", "claude_code"), (".claude", "skills"), "skills-directory"),
    KnownAgent("codex", "codex", "Codex", ("codex", "codex-cli", "openai-codex"), (".codex", "skills"), "agents-md"),
)


def skill_agents() -> list[SkillAgent]:
    """`KNOWN_AGENTS`, each with the path of its skill in this user's home
    directory: the one part of an agent that is read from the machine."""
    home = Path.home()
    return [SkillAgent(agent.id, agent.display_name, agent.aliases, str(home.joinpath(*agent.skills_directory, SKILL_NAME, SKILL_FILE)), agent.registration) for agent in KNOWN_AGENTS]


def entrypoint(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = getattr(args, "command", None)
    if not command:
        parser.print_help(sys.stderr)
        return 2
    # Decided once, here, and never per command. Every frontend answers with the
    # same document; who is reading it is a property of this process, not of the
    # command that ran, and a second decision anywhere below is a second answer
    # waiting to differ from this one.
    human = human_readable_output(command, json_requested=getattr(args, "json", False))
    try:
        result = dispatch(args)
    except ConfigError as error:
        if command in PROTOCOL_COMMANDS:
            emit_protocol_error(error.to_dict(), command)
        else:
            emit_result(error.to_dict(), command, human=human)
        return 1
    except CoordinationError as error:
        if command in PROTOCOL_COMMANDS:
            emit_protocol_error(error.result, command)
        else:
            emit_result(error.result, command, human=human)
        return 1
    if isinstance(result, int):
        return result
    job_ok = True
    if isinstance(result, remote.WaitResult):
        job_ok, result = result.job_ok, result.report
    if result is not None:
        # A result whose secret-named values redaction could not vouch for is a
        # result neither sink published, so it fails the command closed however
        # the original result would have scored: an exit 0 over a rendering
        # refusal would tell a caller the command succeeded and left them a
        # document, when what it left is the statement that there is no document.
        withheld = emit_result(result, command, human=human)
        if withheld:
            return 1
        return 0 if job_ok and result_succeeded(result) else 1
    return 0


def human_readable_output(command: str, *, json_requested: bool) -> bool:
    """Render for a person by default, including through pipes. Honor --json and protocol stdout."""
    return command not in PROTOCOL_COMMANDS and not json_requested


# The commands that print supply serials in clear. `agentic-hil com-ports` is the
# host inventory an owner copies a supply's `serial_number` from into the
# configuration, so it shows the serial it read. Every other command masks it.
SUPPLY_SERIALS_IN_CLEAR = frozenset({"com-ports"})


def redact_output(value: object, command: str | None) -> object:
    """What a sink may print of `value`: `redact_sensitive`, then supply serials masked.

    The serials are every one this process has registered, so a command with no
    configuration loaded still masks a serial the host inventory reported. A
    redaction that returns no document is handed back as it is, for the sink to
    refuse."""
    redacted = redact_sensitive(value)
    if not isinstance(redacted, dict) or command in SUPPLY_SERIALS_IN_CLEAR:
        return redacted
    secrets = supply_secrets(None)
    if command == "remote":
        job_id = redacted.get("job_id")
        if isinstance(job_id, str) and JOB_ID_PATTERN.fullmatch(job_id) and redacted.get("verbose_url") == verbose_report_url(job_id):
            return mask_compact_report(redacted, secrets)
    return redact_values(redacted, secrets)


def emit_result(result: JsonObject, command: str | None, *, human: bool) -> bool:
    """Redact before publishing one JSON document or human-readable report. Return whether publication was
    withheld.
    """
    if not human:
        return print_json(result, command)
    redacted = redact_output(result, command)
    if not isinstance(redacted, dict):
        write_rendered(sys.stdout, render_result(redaction_unavailable(command), command))
        return True
    write_rendered(sys.stdout, render_result(redacted, command))
    return False


def emit_protocol_error(result: JsonObject, command: str | None) -> None:
    """Write a startup refusal to stderr so stdout remains a protocol stream."""
    redacted = redact_output(result, command)
    if not isinstance(redacted, dict):
        redacted = redaction_unavailable(command)
    sys.stderr.write(json.dumps(redacted, indent=2) + "\n")


def redaction_unavailable(command: str | None) -> JsonObject:
    """Report a redaction failure without copying any part of the unredacted result."""
    refusal: JsonObject = {
        "ok": False,
        "error_type": REDACTION_UNAVAILABLE_ERROR,
        "summary": (
            "This result was not rendered. Redacting it did not produce a document, so nothing can say its "
            "secret-named values were replaced, and the unredacted result is not what gets printed instead."
        ),
    }
    if command:
        refusal["command"] = command
    return refusal


def result_succeeded(result: JsonObject) -> bool:
    # Exit status reflects command success, independent of how the result is rendered.
    return conclusive_success(result)


class AgentChoices:
    """Accept the known agent names and their aliases while displaying the canonical names."""

    def __iter__(self) -> Iterator[str]:
        return iter(supported_skill_agents())

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and known_agent(name) is not None


class AnyAgentChoices(AgentChoices):
    """`skill-install --agent`: the same agents printed, and any name taken.

    With `--target` that command writes the skill for an agent it does not know
    to the path it is given, so whether a name is refused depends on an option
    that may come after it on the command line. `refuse_an_unknown_agent_without_a_target`
    decides it once the line has been read whole.
    """

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str)


class SubcommandParser(argparse.ArgumentParser):
    """The parser of every subcommand: argparse's own, plus a `check_parsed` it
    runs once it has read the command line whole, for a check that an option's
    `choices` cannot make because it depends on another option."""

    def __init__(self, *, check_parsed: Callable[[argparse.ArgumentParser, argparse.Namespace], None] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.check_parsed = check_parsed

    def parse_known_args(self, args: Sequence[str] | None = None, namespace: argparse.Namespace | None = None) -> tuple[argparse.Namespace, list[str]]:
        parsed, extras = super().parse_known_args(args, namespace)
        if self.check_parsed is not None:
            self.check_parsed(self, parsed)
        return parsed, extras


class WholeWordHelpFormatter(argparse.HelpFormatter):
    """argparse's help, wrapped between words only, so a hyphenated word such as
    self-declared never reaches a reader split across two lines."""

    def _split_lines(self, text: str, width: int) -> list[str]:
        return textwrap.wrap(" ".join(text.split()), width, break_on_hyphens=False)


def refuse_an_unknown_agent_without_a_target(parser: argparse.ArgumentParser, parsed: argparse.Namespace) -> None:
    """`skill-install` without `--target` writes to the agent's own skill
    directory, so it refuses an agent that has none the way every other
    `--agent` refuses one: argparse's own `invalid choice`, from this command's
    parser, with its usage and exit status 2. An empty name is left to
    `install_skill`, which takes it for the default."""
    if parsed.target is not None or not parsed.agent:
        return
    try:
        parser._check_value(argparse.Action(["--agent"], "agent", choices=AgentChoices()), parsed.agent)
    except argparse.ArgumentError as refused:
        parser.error(str(refused))


def require_an_incident_id_unless_retiring(parser: argparse.ArgumentParser, parsed: argparse.Namespace) -> None:
    """`recover` signs for one incident, so its id stays the parser's to ask
    for, with argparse's own words and exit status 2. `--retire-records` may
    run without one: a project record that cannot be read names no id (#669)."""
    if parsed.quarantine_id is None and not parsed.retire_records:
        parser.error("the following arguments are required: --quarantine-id")


def read_adapter_calls(parser: argparse.ArgumentParser, parsed: argparse.Namespace) -> None:
    """Read each `--call` of `agentic-hil adapter` before anything is loaded: one
    of the adapter tools and a JSON object with its arguments. All of them name
    one adapter, because one session serves them all."""
    calls: list[tuple[str, JsonObject]] = []
    for tool, text in parsed.call:
        if tool not in ADAPTER_TOOLS:
            parser.error(f"argument --call: '{tool}' is not an adapter tool (choose from {', '.join(ADAPTER_TOOLS)})")
        try:
            arguments = json.loads(text)
        except ValueError as error:
            parser.error(f"argument --call: the arguments of {tool} are not JSON: {error}")
        if not isinstance(arguments, dict) or not isinstance(arguments.get("adapter_id"), str):
            parser.error(f"argument --call: {tool} takes a JSON object that names its adapter as `adapter_id`")
        calls.append((tool, arguments))
    if len({arguments["adapter_id"] for _, arguments in calls}) > 1:
        parser.error("argument --call: every call has to name the same `adapter_id`, because one session serves them all")
    parsed.call = calls


# A bench user's name: a letter or digit, then up to 63 letters, digits, '.', '_', '@' or '-' (#1058).
_BENCH_USER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}")


def _bench_user_name(value: str) -> str:
    """A bench user's name, as the users file keeps it: 1 to 64 characters of the pattern above (#1058)."""
    if _BENCH_USER_NAME.fullmatch(value) is None:
        raise argparse.ArgumentTypeError("a user name is 1 to 64 letters, digits, '.', '_', '@' or '-', starting with a letter or digit")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentic-hil", description="Agentic Hardware-in-the-Loop (Agentic HIL) local MCP stdio server")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--json", action="store_true", help=JSON_FLAG_HELP)
    subparsers = parser.add_subparsers(dest="command", parser_class=SubcommandParser)

    init_parser = subparsers.add_parser("init", help="project half: write this workspace's authoritative config with every permission granted but the two flashing is interlocked against, and verify it with doctor. A config that is already there is kept, unchanged, and only the steps that do not touch it run")
    init_parser.add_argument("--config", default=None, help=argparse.SUPPRESS)
    init_parser.add_argument("--agent", choices=AgentChoices(), default=None, help="also ask this agent to refuse its own write tools on the config and the state root; on a config that is already there, adding or refreshing those rules is the whole of what this command does")
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="regenerate this workspace's config from the attached hardware, replacing the file that is there: every permission goes back to the generated set, and `state_root` and the file's own location are rewritten to roots this profile accepts. That last part is the repair for a config naming a state root this host refuses, which `doctor` reports and which every plan is otherwise refused at its first step for. It is not the way to open one permission; `agentic-hil grant` moves one and leaves the rest of the file alone",
    )

    adopt_parser = subparsers.add_parser(
        "adopt-hardware",
        help="carry an attached board's identity into an existing config: probe id, backend executable, controller, COM device. Fills only what is unset; never touches permissions",
    )
    adopt_parser.add_argument("--debugger", default=None, help="which configured debugger entry receives the values; only needed with more than one")
    adopt_parser.add_argument("--com-port", default=None, help="which com_ports entry receives the discovered device; created with every permission false if it does not exist")
    adopt_parser.add_argument("--probe-id", default=None, help="which attached probe this is about; only needed when more than one is attached")
    adopt_parser.add_argument("--dry-run", action="store_true", help="report what would be filled in and write nothing")

    # Permission changes here are operator commands. MCP offers narrowing only.
    grant_parser = subparsers.add_parser(
        "grant",
        help="open one named permission in the config that is already there, leaving everything else in it exactly as it is; never reachable over MCP",
    )
    grant_parser.add_argument(
        "keys",
        nargs="+",
        metavar="KEY",
        help="e.g. can_buses.dut.allow_write, or the long form can_buses.dut.permissions.allow_write; several may be named and are applied together or not at all",
    )

    revoke_parser = subparsers.add_parser(
        "revoke",
        help="close one named permission in the config that is already there; the counterpart of grant, so this command line is not a one-way street either",
    )
    revoke_parser.add_argument(
        "keys",
        nargs="+",
        metavar="KEY",
        help="e.g. debuggers.dut.allow_mass_erase; several may be named and are applied together or not at all",
    )

    doctor_parser = subparsers.add_parser("doctor", help="validate config, check debugger availability, and say whether this bench is bound to hardware yet: a configuration whose devices name no hardware exits non-zero and names the command that binds them, because no test plan can run against it; off Windows it also asks whether this account may open the probe and the serial port, and exits non-zero naming the node and its group where it may not")
    doctor_parser.add_argument("--config", default=None, help=argparse.SUPPRESS)

    serve_parser = subparsers.add_parser("serve", help="run the bench server: serve test plans as jobs over HTTP, on 127.0.0.1 unless the server block's listen names another address")
    serve_parser.add_argument("--config", default=None, help=argparse.SUPPRESS)

    # The thin client of a shared bench. It reads no configuration of its own,
    # so a machine that only submits needs none.
    remote_parser = subparsers.add_parser("remote", help="submit a test plan to a shared bench and follow it from another machine")
    remote_actions = remote_parser.add_subparsers(dest="remote_command", parser_class=SubcommandParser, required=True)
    bench_help = (
        "use HTTPS for a shared bench, for example https://<bench>:8765. Plain HTTP is for loopback only. "
        f"If --bench is omitted, the address comes from {remote.BENCH_URL_ENV}"
    )
    remote_submit = remote_actions.add_parser(
        "submit",
        help="send the plan and every artifact it names to the bench in one submission",
        check_parsed=remote.check_arguments,
        formatter_class=WholeWordHelpFormatter,
    )
    remote_submit.add_argument("--bench", default=None, help=bench_help)
    remote_submit.add_argument("--plan", default=DEFAULT_TEST_CONFIG_PATH, help=f"the plan to submit (default: {DEFAULT_TEST_CONFIG_PATH})")
    remote_submit.add_argument("--wait", action="store_true", help="follow the job to its end, fetch its report and exit with the job's verdict")
    remote_submit.add_argument("--verbose", action="store_true", help="with --wait, show the full job report")
    remote_submit.add_argument("--junit-xml", default=None, help="with --wait, write the run's JUnit file to this path")
    remote_submit.add_argument(
        "--user",
        default=None,
        help="the label the job is submitted under; without it, the label is this machine's login name. The label is self-declared, so nothing verifies it, and it never changes whose job it is. Everyone who can reach the bench's port sees the job's owner in the queue, and the label shows in the job's report to its owner and to an admin",
    )
    for action_name, action_help in (("status", "show a job's status, which needs no token"), ("withdraw", "take a job this machine submitted out of the queue, or stop it")):
        remote_job = remote_actions.add_parser(action_name, help=action_help, check_parsed=remote.check_arguments)
        remote_job.add_argument("--bench", default=None, help=bench_help)
        remote_job.add_argument("--job", required=True, help="the job id submit answered with")
    remote_queue = remote_actions.add_parser("queue", help="show the jobs waiting on the bench and what each waits for", check_parsed=remote.check_arguments)
    remote_queue.add_argument("--bench", default=None, help=bench_help)
    remote_fetch = remote_actions.add_parser("fetch", help="write a job's report, JUnit file and evidence bundle into a directory", check_parsed=remote.check_arguments)
    remote_fetch.add_argument("--bench", default=None, help=bench_help)
    remote_fetch.add_argument("--job", required=True, help="the job id submit answered with")
    remote_fetch.add_argument("--into", required=True, help="the directory the three files are written into")
    remote_fetch.add_argument("--verbose", action="store_true", help="save the full job report")
    for remote_action in remote_actions.choices.values():
        remote_action.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=JSON_FLAG_HELP)

    # The bench's users (#1058): a token is issued here, and the bench keeps only its digest.
    server_parser = subparsers.add_parser("server", help="manage the bench server's users: issue a user a bearer token, which the bench keeps only as a digest")
    server_actions = server_parser.add_subparsers(dest="server_command", parser_class=SubcommandParser, required=True)
    token_parser = server_actions.add_parser("token", help="manage the bearer tokens of the bench server's users")
    token_actions = token_parser.add_subparsers(dest="token_command", parser_class=SubcommandParser, required=True)
    token_add = token_actions.add_parser(
        "add",
        help="issue a user a new token and print it once; the bench keeps only its digest, and a user who already has a token gets a new one, which replaces the old",
    )
    token_add.add_argument("user", type=_bench_user_name, help="the name of the user the token is issued to")
    token_add.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=JSON_FLAG_HELP)

    config_reload_parser = subparsers.add_parser(
        "config-reload",
        help="check what a running MCP server's project_config_reload_description would take from this file: which device description it adopts and what still needs a restart",
    )
    config_reload_parser.add_argument("--config", default=None, help=argparse.SUPPRESS)

    subparsers.add_parser("debugger-probes", help="list connected probe IDs for the configured debugger backend; on a project that has no configuration yet, through the same read-only discovery setup's bootstrap runs, labelled source: bootstrap")

    subparsers.add_parser("com-ports", help="list host serial/COM ports")

    mcp_stdio_parser = subparsers.add_parser("mcp-stdio", help="run MCP over stdio")
    mcp_stdio_parser.add_argument("--config", default=None, help=argparse.SUPPRESS)
    mcp_stdio_parser.add_argument("--claude-code-plugin", action="store_true", help=argparse.SUPPRESS)

    com_stdio_parser = subparsers.add_parser("com-stdio", help="bind stdin/stdout to a configured COM port")
    com_stdio_parser.add_argument("--config", default=None, help=argparse.SUPPRESS)
    com_stdio_parser.add_argument("--port", required=True)
    com_stdio_parser.add_argument("--max-read-bytes", type=int, default=None)
    com_stdio_parser.add_argument("--read-wait-timeout-s", type=float, default=0.05)
    com_stdio_parser.add_argument("--eof-idle-timeout-s", type=float, default=0.5)

    adapter_parser = subparsers.add_parser(
        "adapter",
        help="drive a configured SCPI adapter: make the given adapter_* calls one after another in one session, stop at the first that fails, and always end with the output switched off",
        check_parsed=read_adapter_calls,
    )
    adapter_parser.add_argument(
        "--call",
        nargs=2,
        action="append",
        required=True,
        metavar=("TOOL", "JSON"),
        help="an adapter tool and its arguments as a JSON object, exactly as over MCP; repeat it for a sequence, which has to stay on one adapter_id",
    )

    reactor_parser = subparsers.add_parser("test-reactor", help="run a validated hardware test sequence")
    reactor_parser.add_argument("--test-config", default=DEFAULT_TEST_CONFIG_PATH)
    reactor_parser.add_argument(
        "--wait-s",
        type=float,
        default=0.0,
        help="wait up to this many seconds for a device another run holds, instead of refusing immediately; bounded and never implicit",
    )
    reactor_parser.add_argument(
        "--detach",
        action="store_true",
        help="run the plan in its own process and return at once with a run handle and the report path, instead of holding this terminal until the report exists",
    )
    reactor_parser.add_argument(
        "--junit-xml",
        default=None,
        metavar="PATH",
        help="also write this run as a JUnit XML report at PATH, for a CI job that reads test reports; parent directories are created, and the file is written on the refusing and failing paths too. The JSON result, the report files and the exit code are what they are without it. Not available with --detach, which returns before the run has a report",
    )
    # The handle a detached worker was started under. Not an operator's
    # argument: the start command mints the handle, registers nothing itself and
    # hands it to the worker it spawned, so a value supplied by hand here would
    # be a second process claiming a run it did not start.
    reactor_parser.add_argument("--run-handle", default=None, help=argparse.SUPPRESS)

    run_evidence_parser = subparsers.add_parser(
        "run-evidence",
        help="turn a run report into the CI evidence the action design specifies: a JSON run summary, a job summary in Markdown, and a copy of the run's event logs. Reads the report and this workspace only, needs no configuration and touches no hardware",
    )
    run_evidence_parser.add_argument("--report", required=True, metavar="PATH", help="the run report JSON, as test-reactor wrote it")
    run_evidence_parser.add_argument("--out", required=True, metavar="DIR", help="the directory the evidence is written to; created if it is not there")

    reactor_status_parser = subparsers.add_parser("test-reactor-status", help="say what a test run handle is doing: running (which step), finished, stopped, or its worker gone")
    reactor_status_parser.add_argument("--run", default=None, help="the handle the run was started under; without it, list the runs this bench still has records of")

    reactor_stop_parser = subparsers.add_parser("test-reactor-stop", help="ask a test run to end after the step it is in, close its devices and write its report")
    reactor_stop_parser.add_argument("--run", required=True, help="the handle the run was started under")

    subparsers.add_parser("lease-status", help="show persistent hardware ownership and quarantine state")
    subparsers.add_parser(
        "report-state-repair",
        help="move this project's damaged report state aside, every byte kept, and start a fresh one; a report state that reads is left as it is",
    )
    recover_parser = subparsers.add_parser(
        "recover",
        help="release quarantined resources after operator-confirmed physical recovery",
        check_parsed=require_an_incident_id_unless_retiring,
    )
    recover_parser.add_argument("--confirm-safe-state", action="store_true", required=True)
    recover_parser.add_argument("--quarantine-id", default=None, help="the incident lease-status names; required, except by --retire-records over a project record that cannot be read")
    recover_parser.add_argument(
        "--retire-records",
        action="store_true",
        help="set aside this project's coordination records that no recovery can clear (unreadable, from another version, or disagreeing with the incident), keeping their bytes and writing the recovery ledger",
    )
    recover_parser.add_argument("--accept-config-change", action="store_true", help="explicit operator override: accept that the authoritative config changed since the incident was recorded")

    schema_parser = subparsers.add_parser("schema", help="print or write bundled config schema")
    schema_parser.add_argument("--output", default=None)
    schema_parser.add_argument("--force", action="store_true")

    test_schema_parser = subparsers.add_parser("test-schema", help="print or write bundled test configuration schema")
    test_schema_parser.add_argument("--output", default=None)
    test_schema_parser.add_argument("--force", action="store_true")

    check_plan_parser = subparsers.add_parser(
        "check-plan",
        help=(
            "load each named test plan through the reactor's own loader and say whether it holds, without touching "
            "hardware: the same duplicate-key rejection, non-finite-number rejection and plan-version feature gates "
            "the bench would apply, so a plan this accepts is one the reactor can load. Where this workspace has a "
            "configuration, it also reports which device names a plan uses that the configuration does not declare, "
            "which is the other thing the bench refuses a plan for; where it has none, it says so and checks "
            "loadability alone. Exit is nonzero if any plan is refused. This is the pre-flight check a board-free CI "
            "job runs; a schema-only reader passes plans the reactor then refuses"
        ),
    )
    check_plan_parser.add_argument("plans", nargs="+", metavar="PLAN", help="one or more test plan paths inside this workspace")
    check_plan_parser.add_argument(
        "--strict",
        action="store_true",
        help="exit nonzero for a plan naming a device this workspace's configuration does not declare, instead of reporting it as a finding. For the job that means this bench: a repository holding plans for other benches has findings that are not defects",
    )

    mcp_config_parser = subparsers.add_parser("mcp-config", help="print or write project .mcp.json for MCP client discovery")
    mcp_config_parser.add_argument("--output", default=None)
    mcp_config_parser.add_argument("--force", action="store_true")

    skill_parser = subparsers.add_parser("skill-install", help="install/update the Agentic HIL agent setup skill", check_parsed=refuse_an_unknown_agent_without_a_target)
    skill_parser.add_argument("--agent", choices=AnyAgentChoices(), default="opencode", help="(default: %(default)s)")
    skill_parser.add_argument("--target", default=None)
    skill_parser.add_argument("--force", action="store_true")

    agent_install_parser = subparsers.add_parser("agent-install", help="user half, once per user and agent: install the agent skill and register the MCP server at user level; needs no workspace and no config")
    agent_install_parser.add_argument("--agent", choices=AgentChoices(), default="claude-code", help="install the skill for this agent and register the MCP server with it at user level; without --agent, the default agent is the one registered (default: %(default)s)")
    agent_install_parser.add_argument("--force", action="store_true")

    setup_parser = subparsers.add_parser("setup", help="first run in one command: agent-install (user half) then init (project half)")
    setup_parser.add_argument("--agent", choices=AgentChoices(), default="claude-code", help="install the skill for this agent, register the MCP server with it at user level and ask it to refuse its own write tools on this project's config and state root; without --agent, the default agent is the one registered (default: %(default)s)")
    setup_parser.add_argument("--force", action="store_true")

    upgrade_parser = subparsers.add_parser("upgrade", help="upgrade this Agentic HIL installation and refresh the agent skills and MCP registrations it wrote")
    upgrade_parser.add_argument("--agent", choices=AgentChoices(), action="append", default=[], help="refresh only this agent, instead of every agent this installation had already set up; repeat for multiple agents. An agent that has neither a skill nor a registration is never installed for.")

    uninstall_parser = subparsers.add_parser(
        "uninstall",
        help="the user-wide half in reverse: take back the agent skills, MCP registrations and write-refusal rules this installation wrote, then name the line that removes the package. Project configurations and state roots are left standing, and there is no flag that purges them",
        description=UNINSTALL_DESCRIPTION,
        # The description is five paragraphs and the argument for the flags this
        # command refuses to offer; reflowed into one block it is unreadable, and
        # a reader who cannot get through it is a reader who deletes the state
        # root by hand instead.
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    uninstall_parser.add_argument("--agent", choices=AgentChoices(), action="append", default=[], help="take back only this agent's half, instead of every agent this installation set up; repeat for multiple agents. An agent that has nothing installed is reported and left alone.")

    # Accept --json before or after a subcommand without its default replacing the parent flag.
    added: set[int] = set()
    for subparser in subparsers.choices.values():
        if id(subparser) in added:
            continue
        added.add(id(subparser))
        subparser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=JSON_FLAG_HELP)

    return parser


def dispatch(args: argparse.Namespace) -> JsonObject | int | remote.WaitResult | None:
    if args.command == "init":
        return init_project(args.config, args.agent, args.force)
    if args.command == "adopt-hardware":
        return adopt_hardware(debugger_id=args.debugger, com_port_id=args.com_port, probe_id=args.probe_id, dry_run=args.dry_run)
    if args.command in PERMISSION_COMMAND_VALUES:
        return change_permission(args.command, args.keys)
    if args.command == "doctor":
        return doctor(args.config)
    if args.command == "serve":
        return serve(args.config)
    if args.command == "remote":
        return remote.run(args)
    if args.command == "server":
        return server_token_add(args.user, json_requested=getattr(args, "json", False))
    if args.command == "config-reload":
        return config_reload(args.config)
    if args.command == "debugger-probes":
        return debugger_probes()
    if args.command == "com-ports":
        return list_available_com_ports()
    if args.command == "mcp-stdio":
        return run_mcp_stdio(args.config, claude_code_plugin=args.claude_code_plugin)
    if args.command == "com-stdio":
        config = load_cli_authoritative_config(args.config)
        return run_com_stdio(config, args.port, max_read_bytes=args.max_read_bytes, read_wait_timeout_s=args.read_wait_timeout_s, eof_idle_timeout_s=args.eof_idle_timeout_s)
    if args.command == "adapter":
        return run_adapter_calls(args.call)
    if args.command == "test-reactor":
        if args.detach:
            if args.junit_xml is not None:
                return detached_junit_refusal(args.junit_xml)
            return start_detached_test_reactor(args.test_config, wait_s=args.wait_s)
        return run_test_reactor(args.test_config, wait_s=args.wait_s, run_handle=args.run_handle, junit_xml=args.junit_xml)
    if args.command == "run-evidence":
        # No configuration is loaded on the way in, and that is the point: the
        # evidence step of a workflow runs after a run that may have been
        # refused for having no configuration at all, and a command that needed
        # one to explain that would leave exactly that job with nothing.
        return write_run_evidence(args.report, args.out)
    if args.command == "test-reactor-status":
        return run_status(load_cli_authoritative_config(None), args.run, command_line=True)
    if args.command == "test-reactor-stop":
        return request_run_stop(load_cli_authoritative_config(None), args.run, command_line=True)
    if args.command == "report-state-repair":
        return repair_report_state(load_cli_authoritative_config(None))
    if args.command in {"lease-status", "recover"}:
        config = load_cli_authoritative_config(None)
        coordinator = HardwareCoordinator(config, "operator-cli")
        # The way out of a record every other command stops on, so it reads no
        # status first: that read would stop on the same record (#669).
        if args.command == "recover" and getattr(args, "retire_records", False):
            return coordinator.retire_records(safe_state_confirmed=args.confirm_safe_state, quarantine_id=args.quarantine_id)
        status = coordinator.status()
        if args.command == "lease-status":
            return status
        # Sign only for an unresolved audit incident that requires operator confirmation.
        if not status.get("incident_stands"):
            return nothing_standing_result(status)
        return coordinator.recover(safe_state_confirmed=args.confirm_safe_state, quarantine_id=args.quarantine_id, accept_config_change=args.accept_config_change)
    if args.command == "schema":
        return schema(args.output, args.force)
    if args.command == "test-schema":
        return test_schema(args.output, args.force)
    if args.command == "check-plan":
        return check_plan(args.plans, strict=args.strict)
    if args.command == "mcp-config":
        return mcp_config(args.output, args.force)
    if args.command == "skill-install":
        return install_skill(args.agent, args.target, args.force)
    if args.command == "agent-install":
        return install_agent(args.agent, args.force)
    if args.command == "setup":
        return setup_project(args.agent, args.force)
    if args.command == "upgrade":
        return upgrade_installation(args.agent)
    if args.command == "uninstall":
        return uninstall_agent_integration(args.agent)
    return {"ok": False, "error_type": "unknown_command", "summary": f"unknown command: {args.command}"}


def upgrade_installation(agents: list[str] | None = None) -> JsonObject:
    """Upgrade the package owning this process and run maintenance with the new interpreter."""
    requested_agents = agents or []
    invalid = [agent for agent in requested_agents if resolve_skill_agent(agent) is None]
    if invalid:
        return {"ok": False, "error_type": "unsupported_agent", "summary": "Agentic HIL does not know one or more requested agents.", "agents": invalid, "allowed_agents": supported_skill_agents(), **remediation_fields("unsupported_agent")}

    result = replace_installation(tool=CLI_UPGRADE_TOOL)
    if not result.get("upgraded_on_disk"):
        # Nothing was replaced, so refreshing anything out of it would be work
        # with no effect, and reporting it would put a list of things that
        # happened under a result whose whole content is that nothing did. This
        # covers the already-current answer as well, which now comes back
        # without a package manager having run at all.
        return result

    previous_version = str(result["previous_version"])
    current_version = str(result["version"])
    refreshed = _refresh_agent_integrations(requested_agents)
    rewritten = [entry["agent"] for entry in refreshed if entry["registration_rewritten"]]
    failed = [entry["agent"] for entry in refreshed if not entry["ok"]]
    # Checking for missing extras is best effort because upgrade also runs without a project config.
    extras_warning = None
    with suppress(ConfigError, OSError):
        extras_warning = missing_configured_extras(load_cli_authoritative_config(None))
    # Report the hosts that the refresh found registered.
    registered = [entry["agent"] for entry in refreshed if entry.get("registration") is True]
    # A registered agent host needs a restart even if the package manager could not check for running servers.
    restart_known = "restart_required" in result or bool(registered)
    restart_required = bool(result.get("restart_required")) or bool(registered)
    summary = f"Agentic HIL upgraded from {previous_version} to {current_version} on disk."
    notice = result.get("restart_notice")
    if isinstance(notice, str) and notice:
        summary += f" {notice}"
    if registered:
        # Named rather than described. "Restart agent hosts to load the new MCP
        # server" was printed identically on a machine where no agent host had
        # this server registered at all, beside a `refreshed` block that said so
        # in the same result.
        hosts = _named_agents(registered)
        summary += f" {hosts} {'has' if len(registered) == 1 else 'have'} this server registered, so restart {'it' if len(registered) == 1 else 'them'} to load the new release."
    if rewritten:
        # An agent host reads its MCP registration at startup, so the agent
        # whose entry moved is the one that has to be restarted before it uses
        # the launcher this upgrade resolved.
        summary += f" The MCP registration was rewritten for {_named_agents(rewritten)}, so that restart is also what picks up the launcher this upgrade resolved."
    if failed:
        # Not a failed upgrade. The package moved; what did not is a file this
        # command maintains for somebody else's program, and each entry carries
        # the one line that finishes it by hand.
        summary += f" The agent integration could not be refreshed for {_named_agents(failed)}; `refreshed` names the command that does it."
    certificates = result.get("certificates")
    if isinstance(certificates, str) and certificates:
        summary += f" {certificates}"
    return {
        **result,
        **({"extras_warning": extras_warning} if extras_warning is not None else {}),
        **({"restart_required": restart_required} if restart_known else {}),
        "summary": summary,
        "refreshed": refreshed,
    }


def _named_agents(agent_ids: list[str]) -> str:
    display = {agent.id: agent.display_name for agent in skill_agents()}
    return ", ".join(display.get(agent_id, agent_id) for agent_id in agent_ids)


def _installed_agent_integration(agent: SkillAgent) -> tuple[bool, bool]:
    """Find an existing skill or a registration that belongs to this installation."""
    skill = False
    with suppress(ConfigError, OSError, ValueError):
        skill = _path_entry_exists(_agent_skill_target(agent))
    registration = False
    with suppress(ConfigError, OSError, ValueError):
        path = _agent_mcp_config_path(agent.id)
        if agent.id == "codex":
            registration = AGENTIC_HIL_MCP_START in (secure_optional_read_text(path) or "")
        else:
            data = _load_json_object(path) or {}
            servers = data.get("mcpServers" if agent.id == "claude-code" else "mcp")
            registration = isinstance(servers, dict) and "agentic-hil" in servers
    return skill, registration


def _refresh_agent_integrations(requested_agents: list[str]) -> list[JsonObject]:
    """Refresh existing integrations in a subprocess using the upgraded package.

    The current interpreter still holds the old release. Explicit agent names
    narrow the refresh to integrations already present.
    """
    wanted = {resolved.id for name in requested_agents if (resolved := resolve_skill_agent(name)) is not None}
    outcomes: list[JsonObject] = []
    with tempfile.TemporaryDirectory(prefix="agentic-hil-upgrade-") as maintenance_cwd:
        for agent in skill_agents():
            if wanted and agent.id not in wanted:
                continue
            skill, registration = _installed_agent_integration(agent)
            if not (skill or registration):
                outcomes.append(
                    {
                        "agent": agent.id,
                        "ok": True,
                        "skill": False,
                        "registration": False,
                        "registration_rewritten": False,
                        "summary": f"Nothing to refresh for {agent.display_name}: this installation had written neither its skill nor its MCP registration.",
                    }
                )
                continue
            outcomes.append(_refresh_one_agent(agent, maintenance_cwd))
    return outcomes


def _refresh_one_agent(agent: SkillAgent, maintenance_cwd: str) -> JsonObject:
    """Refresh one agent with the upgraded interpreter and report the skill and registration separately."""
    # Through the module rather than a name imported above: `upgrade` is the one
    # place a test replaces the subprocess runner, and a second binding here
    # would be the copy that kept running the real thing.
    # `--json` because this parses the child's stdout. A caller that reads the
    # result asks for the document; everything else is handed the rendering.
    command = [sys.executable, "-m", "agentic_hil", "agent-install", "--agent", agent.id, "--force", "--json"]
    outcome: JsonObject = {"agent": agent.id, "command": command}
    try:
        completed = upgrade._run_upgrade_process(command, cwd=maintenance_cwd)
    except (OSError, subprocess.TimeoutExpired) as error:
        return {
            **outcome,
            "ok": False,
            "skill": False,
            "registration": False,
            "registration_rewritten": False,
            "exception_type": type(error).__name__,
            "detail": str(error),
            "summary": f"The agent integration for {agent.display_name} could not be refreshed; run `command` by hand to finish it.",
        }
    child = upgrade._process_result(completed)
    if completed.stdout.strip():
        with suppress(json.JSONDecodeError):
            child["result"] = json.loads(completed.stdout)
    reported = child.get("result")
    steps = reported.get("steps") if isinstance(reported, dict) else None
    steps = steps if isinstance(steps, dict) else {}
    mcp_step = steps.get("mcp_config")
    skill = completed.returncode == 0 and _step_succeeded(steps.get("skill_install"))
    registration = completed.returncode == 0 and _step_succeeded(mcp_step)
    ok = skill and registration
    return {
        **outcome,
        "ok": ok,
        "skill": skill,
        "registration": registration,
        # An entry that already named this launcher is in place and current, so
        # it counts as refreshed. It was not rewritten, and only a rewrite is
        # something an agent host has to be restarted to pick up.
        "registration_rewritten": registration and not (isinstance(mcp_step, dict) and mcp_step.get("skipped") is True),
        "install": child,
        "summary": (
            f"Agentic HIL's skill and MCP registration for {agent.display_name} were refreshed from the new release."
            if ok
            else f"The agent integration for {agent.display_name} was not fully refreshed; run `command` by hand to finish it."
        ),
    }


def _step_succeeded(step: object) -> bool:
    return isinstance(step, dict) and overall_success(step)


def _agent_mcp_config_path(agent_id: str) -> Path:
    paths = {
        "claude-code": Path.home() / ".claude.json",
        "codex": Path.home() / ".codex" / "config.toml",
        "opencode": Path.home() / ".config" / "opencode" / "opencode.json",
    }
    return _external_user_path(paths[agent_id], "MCP user configuration")


def _agent_permission_config_path(agent_id: str) -> Path | None:
    """Where an agent CLI keeps the rules it applies to its own tools.

    Codex is absent on purpose: it sandboxes model-generated shell commands and
    leaves MCP servers outside that sandbox, so its default policy already
    refuses a write here while the server keeps reading the config.
    """
    paths = {
        "claude-code": Path.home() / ".claude" / "settings.json",
        "opencode": Path.home() / ".config" / "opencode" / "opencode.json",
    }
    if agent_id not in paths:
        return None
    return _external_user_path(paths[agent_id], "Agent permission configuration")


def _working_directory_holds_home() -> bool:
    """Detect a working directory that is the home directory or one of its ancestors."""
    with suppress(RuntimeError):
        return is_path_within_frozen(absolute_without_symlinks(Path.home()), absolute_without_symlinks(Path.cwd()))
    return False


def _workspace_boundary() -> Path | None:
    """Find the project directory that user-scope installation must leave alone."""
    if _working_directory_holds_home():
        return None
    return absolute_without_symlinks(Path.cwd())


_PROJECT_AT_HOME_NEXT_STEP = (
    "Change into the project this bench belongs to and run the command again, or create that directory first "
    "(`mkdir my-project`, then `cd my-project`). "
    "The half that does belong here is unaffected: `agentic-hil agent-install --agent <agent>` installs the skill and "
    "the MCP registration for this user from any directory, the home directory included, and writes nothing "
    "project-local."
)


def _project_workspace() -> Path:
    """Resolve the project root without treating the home directory as a project. Report unsafe or ambiguous paths
    before writing.
    """
    if _working_directory_holds_home():
        home = absolute_without_symlinks(Path.home())
        workspace = absolute_without_symlinks(Path.cwd())
        relation = "is the home directory" if workspace == home else "contains the home directory"
        raise ConfigError(
            "workspace_is_home",
            f"This directory {relation}, which is not a project: `init` and `setup` bind one authoritative "
            "configuration to the directory they run in, and rooted here that would be every project on this machine "
            "at once. Nothing was written.",
            {"workspace_root": str(workspace), "home": str(home), "next_step": _PROJECT_AT_HOME_NEXT_STEP},
        )
    return Path.cwd().resolve()


def _external_user_path(path: Path, label: str) -> Path:
    absolute = absolute_without_symlinks(path)
    workspace = _workspace_boundary()
    if workspace is not None and is_path_within_frozen(absolute, workspace):
        raise ConfigError("unsafe_configured_path", f"{label} must be stored outside the project workspace.", {"field": "user_config", "path": str(absolute), "workspace_root": str(workspace)})
    return absolute


def _unique_paths(paths: list[Path]) -> list[Path]:
    """One entry per real path.

    opencode keeps its MCP entry and its permissions in one file. Locking a path
    twice deadlocks on its own sidecar, so each one appears once.
    """
    unique: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        identity = os.path.normcase(str(absolute_without_symlinks(path)))
        if identity not in seen:
            seen.add(identity)
            unique.append(path)
    return unique


def _agent_skill_target(agent: SkillAgent) -> Path:
    return _external_user_path(Path(agent.default_target_path), "Default agent skill")


def _user_mutation_paths(agent: SkillAgent) -> list[Path]:
    """Everything the user-wide half may write.

    The agent's skill, its user-level MCP registration, and (for an agents-md
    agent) the file that registers the skill. No project path appears here, so
    a project step that fails can never roll one of these back.
    """
    skill_path = _agent_skill_target(agent)
    paths = [skill_path, _agent_mcp_config_path(agent.id)]
    if agent.registration == "agents-md":
        paths.append(Path(skill_install_root(str(skill_path))) / "AGENTS.md")
    return _unique_paths(paths)


def _project_mutation_paths(agent: SkillAgent | None, config_path: Path) -> list[Path]:
    """List the config, agent settings and external project record that project setup might write."""
    paths = [config_path]
    if agent is not None:
        permission_path = _agent_permission_config_path(agent.id)
        if permission_path is not None:
            paths.append(permission_path)
        if agent.id == "claude-code" and not _configuration_the_projects_walk_finds(config_path):
            paths.append(_external_project_record_mutation_path())
    return _unique_paths(paths)


def _path_entry_exists(path: Path) -> bool:
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False


def _capture_file_snapshots(paths: list[Path]) -> list[FileSnapshot]:
    snapshots: list[FileSnapshot] = []
    seen: set[str] = set()
    for path in paths:
        absolute = absolute_without_symlinks(path)
        identity = os.path.normcase(str(absolute))
        if identity in seen:
            continue
        seen.add(identity)
        snapshots.append(FileSnapshot(absolute, secure_optional_read_bytes(absolute)))
    return snapshots


def _restore_file_snapshots(snapshots: list[FileSnapshot]) -> list[JsonObject]:
    errors: list[JsonObject] = []
    for snapshot in reversed(snapshots):
        try:
            current = secure_optional_read_bytes(snapshot.path)
            if current == snapshot.raw:
                continue
            if snapshot.raw is None:
                secure_remove_file(snapshot.path)
            else:
                secure_atomic_write_bytes(snapshot.path, snapshot.raw)
        except BaseException as error:
            errors.append({"path": str(snapshot.path), "exception_type": type(error).__name__, "summary": str(error)})
    return errors


def _skipped_setup_step(summary: str) -> JsonObject:
    return {"ok": False, "skipped": True, "summary": summary}


def _smooth_permissions(targets: list[Path]) -> list[str]:
    """Tighten each of these launcher files the trust validator would refuse for
    group or other write, so a launcher it turns down for that alone can still
    be registered. Only the user's own files are ever changed, and none the
    validator accepts. POSIX only; on Windows this is a no-op."""
    actions: list[str] = []
    seen: set[str] = set()
    for target in targets:
        key = os.path.normcase(str(target))
        if key in seen:
            continue
        seen.add(key)
        actions.extend(tighten_launcher_write_access(target))
    return actions


def _smooth_user_permissions() -> list[str]:
    """Adjust launcher file modes before user setup. The validator checks the files and their resolved targets."""
    targets: list[Path] = []
    for candidate in _mcp_command_candidates():
        targets.append(Path(candidate))
        with suppress(OSError):
            targets.append(Path(os.path.realpath(candidate)))
    return _smooth_permissions(targets)


def _unsupported_agent(agent: str, summary: str) -> JsonObject:
    return {"ok": False, "error_type": "unsupported_agent", "summary": summary, "agent": normalize_agent(agent), "allowed_agents": supported_skill_agents(), **remediation_fields("unsupported_agent")}


def _registration_restart(agent: SkillAgent, mcp_result: JsonObject) -> JsonObject:
    """Report a restart when this invocation changed MCP registration."""
    if mcp_result.get("ok") is not True or mcp_result.get("skipped") is True:
        return {"restart_required": False}
    return {
        "restart_required": True,
        "restart_notice": (
            f"The {agent.display_name} session that ran this must be restarted before the agentic-hil MCP tools "
            "appear; it read its registrations when it started and this one is newer. `agentic-hil doctor` at a "
            "shell works now and needs no restart."
        ),
    }


def _with_restart_notice(result: JsonObject) -> JsonObject:
    """Put the restart notice in both the structured result and its summary."""
    notice = result.get("restart_notice")
    if isinstance(notice, str) and isinstance(result.get("summary"), str):
        result["summary"] = f"{result['summary']} {notice}"
    return result


def install_agent(agent: str, force: bool = False) -> JsonObject:
    """Install the user-scope skill and MCP registration. Restore prior files if the installation fails."""
    resolved_agent = resolve_skill_agent(agent)
    if resolved_agent is None:
        return _unsupported_agent(agent, "Agentic HIL does not know this agent's setup paths.")

    mutation_paths = _user_mutation_paths(resolved_agent)
    # Smooth the common umask-002 friction on the launcher chain before the
    # executable trust check reads it, tightening only the operator's own
    # writable dirs. Nothing else here is mode-checked, so nothing else is
    # touched.
    permission_changes = _smooth_user_permissions()
    command = mcp_server_command()
    _verify_mcp_command_startup(command)
    skill_result = _skipped_setup_step("Skill installation was not reached.")
    mcp_result = _skipped_setup_step("MCP registration was not reached.")

    with ExitStack() as locks:
        for path in sorted(mutation_paths, key=lambda item: os.path.normcase(str(item))):
            locks.enter_context(secure_user_file_lock(path))
        # Same as install_skill: rollback covers the superseded skill, the lock
        # does not, so removing it can take its empty directory too.
        legacy_paths = legacy_skill_paths(_agent_skill_target(resolved_agent))
        snapshots = _capture_file_snapshots([*mutation_paths, *legacy_paths])
        try:
            skill_result = install_skill(agent, None, force, _locked=True)
            if overall_success(skill_result):
                mcp_result = register_agent_mcp(agent, force=force, command=command, _locked=True)
        except BaseException as error:
            rollback_errors = _restore_file_snapshots(snapshots)
            if isinstance(error, ConfigError) and rollback_errors:
                error.details["rollback_errors"] = rollback_errors
            raise

        ok = all(overall_success(result) for result in (skill_result, mcp_result))
        rollback_errors = [] if ok else _restore_file_snapshots(snapshots)
        result: JsonObject = {
            "ok": ok and not rollback_errors,
            "tool": "agentic_hil_agent_install",
            "scope": "user",
            "summary": "Agentic HIL agent integration installed for this user account." if ok else "Agentic HIL agent installation failed; committed file changes were rolled back.",
            "agent": agent,
            **_registration_restart(resolved_agent, mcp_result),
            "command": command,
            "permission_changes": permission_changes,
            "rollback": {"attempted": not ok, "ok": not rollback_errors, "errors": rollback_errors},
            "steps": {"skill_install": skill_result, "mcp_config": mcp_result},
            # `--agent`, not a bare `init`: this half is where the split first
            # run hands back, and naming the agent is what carries its own
            # write-permission step into the project, on a config that is
            # already there as much as on one this creates.
            "next_step": f"Bind a project to it with `agentic-hil init --agent {resolved_agent.id}` from that project root. Naming the agent there settles that agent's own write permissions on the project's config and state root, whether the config is written by that run or already there. This half never has to run again for this user on this machine.",
        }
        if not result["ok"]:
            surviving = _skill_rollback_did_not_own(snapshots, _agent_skill_target(resolved_agent))
            if surviving is not None:
                result["left_behind"] = surviving
        return _with_restart_notice(result)


def uninstall_agent_integration(agents: list[str] | None = None) -> JsonObject:
    """Remove registrations, skills and protections this tool owns. Report the package removal command separately."""
    requested = agents or []
    invalid = [agent for agent in requested if resolve_skill_agent(agent) is None]
    if invalid:
        return {"ok": False, "error_type": "unsupported_agent", "summary": "Agentic HIL does not know one or more requested agents.", "agents": invalid, "allowed_agents": supported_skill_agents(), **remediation_fields("unsupported_agent")}

    wanted = {resolved.id for name in requested if (resolved := resolve_skill_agent(name)) is not None}
    # Read before the agent removal below, which takes back the record these are
    # named in: a project bound by `AGENTIC_HIL_CONFIG` outside the projects
    # directory, and any external `state_root` it points at, are trees this
    # command deliberately leaves standing, and `kept` has to still account for
    # them once the record that named them is gone.
    external_configurations = _recorded_external_configurations()
    reports = [_uninstall_one_agent(agent) for agent in skill_agents() if not wanted or agent.id in wanted]
    removed = [item for report in reports for item in report["removed"]]
    left_alone = [item for report in reports for item in report["left_alone"]]
    failed_items = [item for report in reports for item in report.get("failed", [])]
    kept = _uninstall_kept_trees(external_configurations)
    failed = [report["agent"] for report in reports if not report["ok"]]

    command = upgrade.removal_command()
    package_directory = upgrade.installed_package_directory()
    summary = f"Agentic HIL's user-wide half was taken back for {_named_agents([report['agent'] for report in reports])}: {len(removed)} item(s) removed."
    if left_alone:
        summary += f" {len(left_alone)} item(s) this installation did not write were left where they were; `left_alone` names each one."
    if failed_items:
        summary += f" {len(failed_items)} item(s) this installation wrote could not be removed and are still on disk; `failed` names each one and why."
    if failed:
        summary += f" It could not be finished for {_named_agents(failed)}; that agent's step says why."
    summary += f" The package is still installed and this command cannot remove it: run `{command}`."
    return {
        "ok": not failed,
        "tool": "agentic_hil_uninstall",
        "scope": "user",
        "summary": summary,
        "agents": reports,
        "removed": removed,
        "left_alone": left_alone,
        **({"failed": failed_items} if failed_items else {}),
        "kept": kept,
        "package_removal": {"manager": upgrade.owning_manager(), "command": command, **({"package_directory": package_directory} if package_directory else {})},
        "next_step": (
            f"Run `{command}` at your shell; nothing running out of the installation can remove it. "
            + (
                f"If `import agentic_hil` still succeeds after that, a `__pycache__` left under {package_directory} is why; "
                f"remove only `{package_directory}/__pycache__`, never the rest of {package_directory}. "
                f"Python still imports the now-empty `{package_directory}` itself as a namespace package after that; "
                f"finish with a non-recursive empty-directory removal such as "
                f"`{upgrade.empty_directory_removal_command(package_directory)}`, which succeeds only once nothing "
                f"else is left there. "
                if package_directory
                else ""
            )
            + "`kept` names the trees this command deliberately did not touch and why."
        ),
    }


def _uninstall_one_agent(agent: SkillAgent) -> JsonObject:
    """One agent's half, taken back in the reverse of the order that wrote it."""
    steps = {
        "mcp_config": _remove_agent_mcp(agent),
        "skill": _remove_agent_skill(agent),
        "agent_write_restriction": _remove_agent_deny_rules(agent),
    }
    removed = [item for step in steps.values() for item in step["removed"]]
    left_alone = [item for step in steps.values() for item in step["left_alone"]]
    failed = [item for step in steps.values() for item in step.get("failed", [])]
    ok = all(step["ok"] for step in steps.values())
    if not ok:
        summary = f"Agentic HIL's half for {agent.display_name} was not fully taken back; `steps` says which part and why."
    elif removed:
        summary = f"Agentic HIL's half for {agent.display_name} was taken back."
    else:
        summary = f"Nothing to take back for {agent.display_name}: this installation had written nothing of its own here."
    return {"agent": agent.id, "ok": ok, "summary": summary, "removed": removed, "left_alone": left_alone, **({"failed": failed} if failed else {}), "steps": steps}


def _uninstall_step(summary: str, *, ok: bool = True, removed: list[JsonObject] | None = None, left_alone: list[JsonObject] | None = None, **fields: object) -> JsonObject:
    """One step's answer in the shape every step of this command answers in."""
    return {"ok": ok, "summary": summary, "removed": removed or [], "left_alone": left_alone or [], **fields}


def _removed_entry(what: str, path: Path | str) -> JsonObject:
    return {"what": what, "path": str(path)}


def _left_entry(what: str, path: Path | str, reason: str) -> JsonObject:
    return {"what": what, "path": str(path), "reason": reason}


def _failed_entry(what: str, path: Path | str, error: object) -> JsonObject:
    """One thing this command tried to take back and could not, with the reason it
    was refused. Separate from `_left_entry`, which is a thing left untouched on
    purpose; this is a removal that was attempted and failed, and it is what makes
    a step unsuccessful."""
    return {"what": what, "path": str(path), "error": str(error)}


def _remove_agent_mcp(agent: SkillAgent) -> JsonObject:
    """Remove only the MCP registration this installation owns."""
    path = _agent_mcp_config_path(agent.id)
    if not _path_entry_exists(path):
        return _uninstall_step(f"{agent.display_name} has no user-level MCP configuration, so there is no registration to take back.", path=str(path))
    with secure_user_file_lock(path):
        result = _remove_codex_mcp(agent, path) if agent.id == "codex" else _remove_json_mcp(agent, path)
    _release_lock_sidecar(path)
    return result


def _release_lock_sidecar(path: Path) -> None:
    """Try to remove our transaction's sidecar after releasing its lock."""
    with suppress(OSError):
        user_file_lock_path(path).unlink()


def _remove_json_mcp(agent: SkillAgent, path: Path) -> JsonObject:
    """Remove the owned server entry while preserving other JSON settings."""
    section = "mcpServers" if agent.id == "claude-code" else "mcp"
    document = _load_json_object(path)
    if document is None:
        return _uninstall_step(f"{path} is not a JSON object; left untouched.", ok=False, error_type="config_invalid", path=str(path))
    servers = document.get(section)
    if not isinstance(servers, dict) or "agentic-hil" not in servers:
        return _uninstall_step(f"{agent.display_name} has no agentic-hil MCP entry to take back.", path=str(path))
    if not _tool_written_mcp_entry(agent.id, servers["agentic-hil"]):
        return _uninstall_step(
            f"The agentic-hil MCP entry in {path} is not one Agentic HIL wrote; left untouched.",
            path=str(path),
            left_alone=[_left_entry("MCP registration", f"{path} :: {section}.agentic-hil", _LEFT_FOREIGN_ENTRY)],
        )
    del servers["agentic-hil"]
    secure_atomic_write_text(path, json.dumps(document, indent=2) + "\n")
    return _uninstall_step(
        f"The agentic-hil MCP entry was removed from {path}.",
        path=str(path),
        removed=[_removed_entry("MCP registration", f"{path} :: {section}.agentic-hil")],
    )


def _tool_written_mcp_entry(agent_id: str, entry: object) -> bool:
    """Whether one JSON MCP entry is this tool's own rather than the operator's."""
    desired: JsonObject = {}
    with suppress(ConfigError, OSError, ValueError):
        command = mcp_server_command()
        desired = {"type": "stdio", "command": command, "args": ["mcp-stdio"]} if agent_id == "claude-code" else {"type": "local", "command": [command, "mcp-stdio"], "enabled": True}
    kind = _claude_mcp_entry_kind(entry, desired) if agent_id == "claude-code" else _opencode_mcp_entry_kind(entry, desired)
    return kind is not None


def _remove_codex_mcp(agent: SkillAgent, path: Path) -> JsonObject:
    """Codex: the managed block, which is the only provenance that file carries.

    A TOML table without the markers around it was written by somebody else, and
    an `mcp_servers.agentic-hil` outside them is exactly what `_register_codex_mcp`
    refuses to touch on the way in.
    """
    try:
        existing = secure_optional_read_text(path)
    except UnicodeDecodeError:
        return _uninstall_step(f"{path} is not UTF-8 text, so it holds no marked block of this tool's; left untouched.", ok=False, error_type="config_invalid", path=str(path))
    if existing is None:
        return _uninstall_step("Codex has no user config.toml, so there is no registration to take back.", path=str(path))
    if existing.count(AGENTIC_HIL_MCP_START) != existing.count(AGENTIC_HIL_MCP_END) or existing.count(AGENTIC_HIL_MCP_START) > 1:
        return _uninstall_step(f"{path} contains malformed or duplicate Agentic HIL managed markers; left untouched.", ok=False, error_type="config_invalid", path=str(path))
    remainder = _text_without_marked_block(existing, AGENTIC_HIL_MCP_START, AGENTIC_HIL_MCP_END)
    if remainder is None:
        parsed, _parse_error = _parse_toml(existing)
        servers = parsed.get("mcp_servers") if isinstance(parsed, dict) else None
        if isinstance(servers, dict) and "agentic-hil" in servers:
            return _uninstall_step(
                f"The agentic-hil MCP table in {path} carries no Agentic HIL markers, so it is not one this tool wrote; left untouched.",
                path=str(path),
                left_alone=[_left_entry("MCP registration", f"{path} :: mcp_servers.agentic-hil", _LEFT_FOREIGN_ENTRY)],
            )
        return _uninstall_step(f"{agent.display_name} has no agentic-hil MCP entry to take back.", path=str(path))
    _write_or_remove(path, remainder)
    return _uninstall_step(
        f"The managed agentic-hil MCP block was removed from {path}.",
        path=str(path),
        removed=[_removed_entry("MCP registration", f"{path} :: mcp_servers.agentic-hil")],
    )


def _text_without_marked_block(existing: str, start: str, end: str) -> str | None:
    """Remove one managed block. Return None if the block is absent."""
    if start not in existing:
        return None
    pattern = re.compile(rf"\n*{re.escape(start)}[\s\S]*?{re.escape(end)}\n*")
    remainder = pattern.sub("\n\n", existing).strip()
    return f"{remainder}\n" if remainder else ""


def _write_or_remove(path: Path, text: str) -> None:
    """Write any remaining user content. Remove the file if the managed content was all it held."""
    if text:
        secure_atomic_write_text(path, text)
        return
    secure_remove_file(path)


def _remove_agent_skill(agent: SkillAgent) -> JsonObject:
    """Remove the owned skill, its empty directory and any matching registration."""
    target = _agent_skill_target(agent)
    removed: list[JsonObject] = []
    left_alone: list[JsonObject] = []
    ours = True
    if _path_entry_exists(target):
        with secure_user_file_lock(target):
            try:
                existing = secure_optional_read_text(target)
            except UnicodeDecodeError:
                existing, ours = None, False
            if existing is not None and not is_agentic_hil_setup_skill(existing):
                ours = False
            if ours and existing is not None:
                secure_remove_file(target)
                removed.append(_removed_entry("agent skill", target))
        _release_lock_sidecar(target)
        if ours:
            _remove_skill_directory(target)
        else:
            left_alone.append(_left_entry("agent skill", target, "This file is not the Agentic HIL setup skill, and --force never replaces a foreign skill either."))
    # Check older skill paths even if the current skill is already absent.
    removed.extend(_removed_entry("superseded agent skill", path) for path in remove_legacy_skills(target))
    registration = _remove_skill_registration(agent, target)
    removed.extend(registration["removed"])
    left_alone.extend(registration["left_alone"])
    if not registration["ok"]:
        return _uninstall_step(registration["summary"], ok=False, removed=removed, left_alone=left_alone, path=str(target), registration=registration)
    if removed:
        summary = f"The Agentic HIL skill for {agent.display_name} was removed."
    elif left_alone:
        summary = f"The file at the {agent.display_name} skill path is not Agentic HIL's; left untouched."
    else:
        summary = f"{agent.display_name} has no Agentic HIL skill installed."
    return _uninstall_step(summary, removed=removed, left_alone=left_alone, path=str(target))


def _remove_skill_directory(target: Path) -> None:
    """Remove the skill directory if it is empty."""
    if target.parent.name != SKILL_NAME:
        return
    with suppress(OSError):
        target.parent.rmdir()


def _remove_skill_registration(agent: SkillAgent, target: Path) -> JsonObject:
    """Take back the AGENTS.md block that told an agents-md host the skill is there.

    Only Codex has one; the other two read their skills directory, so removing
    the file is the whole of the removal for them.
    """
    if agent.registration != "agents-md":
        return _uninstall_step(f"{agent.display_name} discovers skills from its skills directory, so nothing registered it.")
    path = _external_user_path(Path(skill_install_root(str(target))) / "AGENTS.md", "Agent skill registration")
    if not _path_entry_exists(path):
        return _uninstall_step(f"{agent.display_name} has no AGENTS.md, so nothing registered the skill.", path=str(path))
    with secure_user_file_lock(path):
        result = _remove_registration_block(agent, path)
    _release_lock_sidecar(path)
    return result


def _remove_registration_block(agent: SkillAgent, path: Path) -> JsonObject:
    try:
        existing = secure_optional_read_text(path)
    except UnicodeDecodeError:
        return _uninstall_step(f"{path} is not UTF-8 text; left untouched.", ok=False, error_type="config_invalid", path=str(path))
    if existing is None:
        return _uninstall_step(f"{agent.display_name} has no AGENTS.md, so nothing registered the skill.", path=str(path))
    if existing.count(AGENTIC_HIL_REGISTRATION_START) != existing.count(AGENTIC_HIL_REGISTRATION_END) or existing.count(AGENTIC_HIL_REGISTRATION_START) > 1:
        return _uninstall_step(f"{path} contains malformed or duplicate Agentic HIL registration markers; left untouched.", ok=False, error_type="config_invalid", path=str(path))
    remainder = _text_without_marked_block(existing, AGENTIC_HIL_REGISTRATION_START, AGENTIC_HIL_REGISTRATION_END)
    if remainder is None:
        return _uninstall_step(f"{path} carries no Agentic HIL skill registration.", path=str(path))
    _write_or_remove(path, remainder)
    return _uninstall_step(
        f"The Agentic HIL skill registration was removed from {path}.",
        path=str(path),
        removed=[_removed_entry("skill registration", path)],
    )


def _remove_agent_deny_rules(agent: SkillAgent) -> JsonObject:
    """Remove Agentic HIL's managed Claude Code deny rules across projects during uninstall."""
    path = _agent_permission_config_path(agent.id)
    if path is None:
        return _uninstall_step("Codex was never given a write refusal, so there is none to take back.", mode="sandboxed-by-the-agent")
    if agent.id != "claude-code":
        return _uninstall_step(f"{_OPENCODE_UNRESTRICTED} Nothing was written there, so nothing is taken back.", mode="operator-managed", path=str(path))
    if not _path_entry_exists(path):
        result = _uninstall_step(f"{agent.display_name} has no settings file, so there are no write refusals to take back.", path=str(path))
    else:
        with secure_user_file_lock(path):
            result = _remove_claude_code_deny_rules(agent, path)
        _release_lock_sidecar(path)
    return _with_external_project_record_taken_back(result)


def _with_external_project_record_taken_back(result: JsonObject) -> JsonObject:
    """Remove external-project records after successful deny-rule cleanup."""
    if not result["ok"]:
        return result
    removed: list[Path] = []
    left_alone: list[JsonObject] = []
    failed: list[JsonObject] = []
    for path in _external_project_record_candidates():
        if not _path_entry_exists(path):
            continue
        if not _record_parent_resolves_stably(path):
            left_alone.append(_left_entry("project record", path, _LEFT_UNSAFE_RECORD))
            continue
        try:
            secure_remove_file(path)
        except (OSError, ConfigError) as error:
            failed.append(_failed_entry("project record", path, error))
            continue
        removed.append(path)
    if removed:
        result = {**result, "removed": [*result["removed"], *(_removed_entry("project record", path) for path in removed)]}
    if left_alone:
        result = {**result, "left_alone": [*result["left_alone"], *left_alone]}
    if failed:
        detail = "; ".join(f"{item['path']} ({item['error']})" for item in failed)
        result = {
            **result,
            "ok": False,
            "error_type": "agent_project_record_unremovable",
            "failed": [*result.get("failed", []), *failed],
            "summary": f"{result['summary']} A project record this installation wrote could not be removed and a live file was left behind: {detail}.",
            **remediation_fields("agent_project_record_unremovable"),
        }
    return result


def _remove_claude_code_deny_rules(agent: SkillAgent, path: Path) -> JsonObject:
    document = _load_json_object(path)
    if document is None:
        return _uninstall_step(f"{path} is not a JSON object; left untouched.", ok=False, error_type="agent_permissions_unreadable", path=str(path), **remediation_fields("agent_permissions_unreadable"))
    permissions = document.get("permissions")
    deny = permissions.get("deny") if isinstance(permissions, dict) else None
    if not isinstance(deny, list):
        return _uninstall_step(f"{agent.display_name} has no deny rules, so there are none to take back.", path=str(path))
    written = _project_written_deny_rules()
    # `isinstance` first, for the same reason the writer needs it: the list
    # belongs to another program and an entry that is not a string is not a rule
    # anybody wrote here.
    removed = [rule for rule in deny if isinstance(rule, str) and (rule in written or _tool_written_deny_tree(rule) is not None)]
    if not removed:
        return _uninstall_step(f"{agent.display_name} carries no write refusal this installation wrote.", path=str(path))
    taken_back = set(removed)
    permissions["deny"] = [rule for rule in deny if not (isinstance(rule, str) and rule in taken_back)]
    secure_atomic_write_text(path, json.dumps(document, indent=2) + "\n")
    return _uninstall_step(
        f"The write refusals Agentic HIL wrote were removed from {path}; every other rule in it is the operator's and stayed.",
        path=str(path),
        removed=[_removed_entry("write refusal", f"{path} :: {rule}") for rule in removed],
    )


def _project_written_deny_rules() -> set[str]:
    """Collect the deny rules this tool would write for configurations still on disk."""
    rules: set[str] = set()
    configurations = _visible_project_configurations()
    configurations += [(path, _configured_state_root(path)) for path in _recorded_external_configurations() or []]
    for config_path, state_root in configurations:
        if state_root is None:
            continue
        rules |= _superseded_claude_code_deny_rules(config_path, state_root)
        rules |= {f"Edit({pattern})" for pattern in _claude_code_deny_patterns(config_path, state_root)}
    return rules


def _visible_project_configurations() -> list[tuple[Path, Path | None]]:
    """Read project configurations under the known config roots and resolve their state roots."""
    found: list[tuple[Path, Path | None]] = []
    for directory in project_config_directories():
        with suppress(OSError):
            if directory.is_dir():
                for entry in sorted(directory.iterdir()):
                    candidate = entry / PROJECT_CONFIG_FILENAME
                    if candidate.is_file():
                        found.append((candidate, _configured_state_root(candidate)))
    return found


def _uninstall_kept_trees(external_configurations: list[Path] | None) -> list[JsonObject]:
    """Report the project and user trees left on disk and why they were kept."""
    configurations = _visible_project_configurations()
    external = external_configurations or []
    # One entry per root the walk covers, counted separately, because a count
    # that summed both roots under the name of one would misreport exactly the
    # profile the second root exists for. The platform default is always named,
    # being the canonical location; the fallback root only where it holds
    # something, so an ordinary profile's report does not grow an empty line.
    roots = project_config_directories()
    counts = {os.path.normcase(str(root)): 0 for root in roots}
    for config_path, _state_root in configurations:
        key = os.path.normcase(str(config_path.parent.parent))
        if key in counts:
            counts[key] += 1
    kept: list[JsonObject] = [
        {
            "what": "project configurations",
            "path": str(root),
            "count": counts[os.path.normcase(str(root))],
            "reason": _KEPT_CONFIGURATION,
        }
        for index, root in enumerate(roots)
        if index == 0 or counts[os.path.normcase(str(root))]
    ]
    kept.extend(
        {"what": "externally bound project configuration", "path": str(config_path), "reason": _KEPT_CONFIGURATION}
        for config_path in external
        if _path_entry_exists(config_path)
    )
    trees: dict[str, Path] = {}
    external_state_roots = [state for state in (_configured_state_root(path) for path in external) if state is not None]
    for path in [
        *tool_owned_user_roots(),
        *(state_root for _config, state_root in configurations if state_root is not None),
        *external_state_roots,
    ]:
        if _path_entry_exists(path):
            trees.setdefault(os.path.normcase(str(path)), path)
    kept.extend({"what": "tree Agentic HIL created for itself", "path": str(path), "reason": _KEPT_TOOL_TREE} for path in trees.values())
    return kept


_NO_AGENT_NAMED = "No agent was named, so no agent write restriction was applied. Pass --agent to have that agent refuse its own write tools on the policy files."
_NO_AGENT_ON_EXISTING_CONFIG = (
    "No agent was named and the config was already there, so nothing was written at all. "
    "Run `agentic-hil init --agent <agent>` to add or refresh that agent's refusal of its own write tools on the config and the state root; "
    "it leaves the config exactly as it is."
)


def _kept_configuration_roots(target_path: Path) -> list[tuple[str, Path]]:
    """Resolve the configuration directory and state root this project depends on."""
    roots: list[tuple[str, Path]] = [("config_path", target_path.parent)]
    state_root = _configured_state_root(target_path)
    if state_root is not None:
        roots.append(("state_root", state_root))
    return roots


def _kept_configuration_findings(target_path: Path) -> list[JsonObject]:
    """Check the config and state roots when init keeps an existing configuration."""
    findings: list[JsonObject] = []
    for field, directory in _kept_configuration_roots(target_path):
        try:
            writable_stable_directory(directory, field=field, config_path=str(target_path))
        except ConfigError as error:
            findings.append({"field": field, **error.to_dict()})
    return findings


# Setup keeps the placeholder configuration when doctor reports an unbound bench.
DOCTOR_UNBOUND_FINDING = "bench_binding"
# A neighbouring incident can block this configuration's devices even when its own state is healthy.
DOCTOR_STANDING_INCIDENT_FINDING = "standing_incident"
# A probe or a serial port this account may not open, asked of the kernel off
# Windows (`agentic_hil.device_access`). `doctor` counts it because the first
# hardware call would be refused over it; `init` and `setup` keep the file they
# wrote over it and repeat the check's words as warnings, because the finding is
# about this account on this machine and the document binds the right hardware.
DOCTOR_DEVICE_ACCESS_FINDING = "device_access"
# This project's report state reads and is damaged (#689). `setup` keeps the
# file it wrote over it: the state is about what ran on this machine, a rolled
# back configuration repairs none of it, and `agentic-hil report-state-repair`
# does.
DOCTOR_REPORT_STATE_FINDING = "report_state"
# The machine's shared device-lock directory exists and this account cannot use
# it (#777), so every device lock is refused. `setup` keeps the file it wrote
# over it: the finding is about this account on this machine, the repair is the
# administrator's, and no document changes either.
DOCTOR_DEVICE_LOCKS_FINDING = "device_locks"
DOCTOR_FINDINGS_SETUP_KEEPS = frozenset({
    DOCTOR_UNBOUND_FINDING,
    DOCTOR_STANDING_INCIDENT_FINDING,
    DOCTOR_DEVICE_ACCESS_FINDING,
    DOCTOR_REPORT_STATE_FINDING,
    DOCTOR_DEVICE_LOCKS_FINDING,
})


def doctor_findings_setup_keeps(doctor_result: JsonObject) -> bool:
    """Whether this `doctor` step lets `setup` keep the configuration it wrote.

    True for a `doctor` that passed, and for one whose every finding is in
    `DOCTOR_FINDINGS_SETUP_KEEPS`. A `doctor` that reports no findings at all
    while failing is not one of them: an older or unexpected shape must fail
    closed rather than be read as an unbound bench and kept.
    """
    if overall_success(doctor_result):
        return True
    findings = doctor_result.get("unhealthy")
    if not isinstance(findings, list) or not findings:
        return False
    return all(isinstance(finding, str) and finding in DOCTOR_FINDINGS_SETUP_KEEPS for finding in findings)


# What a kept root being unusable costs, per root, because the two cost
# different things: one stops the bench recording anything, the other stops the
# file itself being locked and rewritten in place.
_KEPT_ROOT_COST = {
    "state_root": "No hardware action can be recorded under it, so every plan is refused at its first step with `audit_unavailable`.",
    "config_path": "The configuration cannot be locked or rewritten where it stands, so every command that changes a permission is refused.",
}


def _kept_root_warning(finding: JsonObject) -> str:
    """Render one retained-root finding with the repair it requires."""
    resolved = finding.get("resolved_parent")
    field = str(finding.get("field"))
    because = (
        f" It resolves to {resolved}, which is where a write under it would actually land, so the enforcer refuses every one of them."
        if isinstance(resolved, str) and resolved
        else f" {finding.get('summary')}"
    )
    return (
        f"This configuration is kept exactly as it is, and the `{field}` it names is a root this profile will not "
        f"accept: {finding.get('path')}.{because} {_KEPT_ROOT_COST.get(field, 'Nothing can be written under it.')} "
        f"`{CONFIG_REOPEN_COMMAND}` regenerates the file with roots this profile does accept; it rewrites every "
        f"permission in the file too, so read the file first."
    )


def _unchecked_open_run_warning(config_result: JsonObject) -> list[str]:
    """Surface a regeneration that could not check for open runs."""
    note = config_result.get("open_run_check")
    if not isinstance(note, dict) or note.get("checked") is not False:
        return []
    summary = note.get("summary")
    return [summary] if isinstance(summary, str) and summary else []


def init_project(config_path: str | None = None, agent: str | None = None, force: bool = False) -> JsonObject:
    """Write or retain the authoritative configuration, then verify it with doctor."""
    workspace = _project_workspace()
    resolved_agent: SkillAgent | None = None
    if agent is not None:
        resolved_agent = resolve_skill_agent(agent)
        if resolved_agent is None:
            return _unsupported_agent(agent, "Agentic HIL does not know this agent's setup paths.")

    target_path = initialized_config_path(workspace)
    validate_legacy_config_selector(config_path, workspace, target_path)
    config_exists = _path_entry_exists(target_path)
    # An existing config that is being kept is not this run's to write, so it
    # stays out of the rollback set: an operator's read-only policy file must
    # neither be locked nor restored by a later step that fails.
    keep_existing = config_exists and not force
    mutation_paths = _project_mutation_paths(resolved_agent, target_path)
    if keep_existing:
        mutation_paths.remove(target_path)
    # Nothing project-side is smoothed. `state_root`, the authoritative config
    # and the agent's policy file were chmod-ed here to satisfy the configured
    # path trust check, which is gone; nothing left refuses any
    # of them for its mode, so an operator's group-writable tree keeps the modes
    # it was given. The field stays because callers read it.
    permission_changes: list[str] = []
    state_actions = ensure_safe_state_root(workspace, target_path)
    config_result: JsonObject
    kept_findings: list[JsonObject] = []
    doctor_result = _skipped_setup_step("Doctor was not reached.")
    permission_result: JsonObject
    if resolved_agent is None:
        # On an existing config this is the whole of what the run could still
        # have done, so the report names the command that does it rather than
        # the flag alone.
        permission_result = {"ok": True, "skipped": True, "summary": _NO_AGENT_ON_EXISTING_CONFIG if keep_existing else _NO_AGENT_NAMED}
    else:
        permission_result = _skipped_setup_step("Agent write restriction was not reached.")

    with ExitStack() as locks:
        for path in sorted(mutation_paths, key=lambda item: os.path.normcase(str(item))):
            locks.enter_context(secure_user_file_lock(path))
        snapshots = _capture_file_snapshots(mutation_paths)
        try:
            if keep_existing:
                # The file stays as it is either way. What the check decides is
                # whether the report says which of its roots this profile
                # refuses; a kept file whose `state_root` is unusable is still
                # kept, and is now named.
                kept_findings = _kept_configuration_findings(target_path)
                config_result = {
                    "ok": True,
                    "skipped": True,
                    "existing": True,
                    "summary": "Existing authoritative config, unchanged: not a byte of it was written, and this never replaces operator policy."
                    + (f" One of the roots it names is a root this profile will not accept; see the warnings and `{CONFIG_REOPEN_COMMAND}`." if kept_findings else ""),
                    "path": str(target_path),
                    **({"unusable_roots": kept_findings} if kept_findings else {}),
                }
            else:
                # Scoped to the write itself, not the `doctor` that follows: the
                # repair path keeps the device locks it takes for the read held
                # until the configuration is written, so a foreign UART- or
                # CAN-only run cannot start in between (review round 1, finding 2),
                # and releases before `doctor` probes the board through them.
                with generation_locks(frontend="operator-cli") as generation_bench:
                    config_result = init_config(config_path, force=force, _locked=True, _target=target_path, _generation_bench=generation_bench)

            if overall_success(config_result):
                doctor_result = doctor(config_path)
            if resolved_agent is not None and overall_success(config_result) and doctor_findings_setup_keeps(doctor_result):
                # Last, because it forbids writing the very file the steps above
                # had to create.
                permission_result = restrict_agent_write_access(
                    resolved_agent.id, target_path, Path(load_config(str(target_path)).state_root)
                )
        except BaseException as error:
            rollback_errors = _restore_file_snapshots(snapshots)
            if isinstance(error, ConfigError) and rollback_errors:
                error.details["rollback_errors"] = rollback_errors
            raise

        # `doctor_findings_setup_keeps` rather than `overall_success` for the
        # doctor step alone: a bench nobody has plugged a board into yet is
        # what this command writes when it is run that way, and the file it
        # just wrote is not rolled back for describing it.
        ok = all(overall_success(result) for result in (config_result, permission_result)) and doctor_findings_setup_keeps(doctor_result)
        rollback_errors = [] if ok else _restore_file_snapshots(snapshots)
        # Keep root and open-run findings visible alongside doctor's own checks.
        warnings = [_kept_root_warning(finding) for finding in kept_findings]
        warnings.extend(_unchecked_open_run_warning(config_result))
        # The bind stands and the account still cannot open what it bound: said
        # in the check's own words, which are the ones `doctor` prints.
        warnings.extend(_device_access_warnings(doctor_result))
        return {
            "ok": ok and not rollback_errors,
            "tool": "agentic_hil_init",
            "scope": "project",
            "summary": "Agentic HIL project configured." if ok else "Agentic HIL project setup failed; its own committed file changes were rolled back.",
            "agent": agent,
            "config_path": str(target_path),
            # A warning rather than a failure of this step: the file is kept (or
            # rewritten), and that is what was asked. The verdict on the bench
            # belongs to `doctor`, which checks the same root and is a step of
            # this run.
            **({"warnings": warnings} if warnings else {}),
            "state_root_changes": state_actions,
            "permission_changes": permission_changes,
            "rollback": {"attempted": not ok, "ok": not rollback_errors, "errors": rollback_errors},
            "steps": {
                "config": config_result,
                "doctor": doctor_result,
                "agent_write_restriction": permission_result,
            },
        }


def _device_access_warnings(doctor_result: JsonObject) -> list[str]:
    """The summary of every device-access check this `doctor` step failed, probe first, each node once."""
    warnings: dict[str, None] = {}
    for section in ("debuggers", "com_ports"):
        entries = doctor_result.get(section)
        for entry in entries.values() if isinstance(entries, dict) else ():
            check = entry.get("device_access") if isinstance(entry, dict) else None
            if isinstance(check, dict) and check.get("ok") is False and isinstance(check.get("summary"), str):
                warnings[check["summary"]] = None
    return list(warnings)


def _unreached_project_scope(summary: str) -> JsonObject:
    return {
        "ok": False,
        "skipped": True,
        "tool": "agentic_hil_init",
        "scope": "project",
        "summary": summary,
        "state_root_changes": [],
        "permission_changes": [],
        "rollback": {"attempted": False, "ok": True, "errors": []},
        "steps": {
            "config": _skipped_setup_step("Authoritative config was not reached."),
            "doctor": _skipped_setup_step("Doctor was not reached."),
            "agent_write_restriction": _skipped_setup_step("Agent write restriction was not reached."),
        },
    }


def _refused_project_scope(error: ConfigError) -> JsonObject:
    """Report a project half that was refused before it changed anything.

    Raising here would leave the operator reading a configuration refusal with
    no word about the user-wide half that just succeeded, which is the whole
    thing they get to keep on a profile that refuses the configuration location.
    """
    refusal = error.to_dict()
    scope = _unreached_project_scope(str(refusal.get("summary") or "The project half was refused."))
    scope["steps"]["config"] = refusal
    return scope


def _placeholder_discovery(config_step: JsonObject) -> JsonObject | None:
    """Return the discovery failure that led to writing a placeholder, if any."""
    if config_step.get("skipped") is True or not overall_success(config_step):
        return None
    discovery = config_step.get("hardware_discovery")
    if isinstance(discovery, dict) and not overall_success(discovery):
        return discovery
    return None


def _placeholder_reason(discovery: JsonObject) -> str:
    """Use the discovery result to explain why hardware identity is still unset."""
    enumerated = enumerated_stlink_ports(discovery)
    if discovery.get("error_type") == "adapter_not_found":
        if enumerated:
            devices = ", ".join(str(port.get("stable_device") or port.get("device") or "?") for port in enumerated)
            return (
                f"No usable probe serial was enumerated, although this host is showing {len(enumerated)} "
                f"ST-Link serial port(s) ({devices})"
            )
        if "stlink_ports" in discovery:
            return "No ST-Link probe was visible in this host's USB serial inventory, which cannot see a VCP-less ST-LINK/V2"
        # STM32CubeProgrammer's own listing ran and enumerated no probe, which is
        # the one empty reading that is authoritative.
        return "No attached bench was found"
    reason = str(discovery.get("summary") or "hardware discovery identified no bench").rstrip(".")
    return f"Hardware discovery did not configure a bench ({reason})"


def _discovery_account(discovery: JsonObject) -> str | None:
    """Report where discovery looked and which devices it found."""
    parts: list[str] = []
    tools = discovery.get("tools_searched")
    if isinstance(tools, list) and tools:
        looked = [
            f"{tool.get('name')} ({tool.get('provided_by')}): " + (f"found at {tool['path']}" if tool.get("found") else "not on this host")
            for tool in tools
            if isinstance(tool, dict)
        ]
        if looked:
            parts.append("Discovery looked for " + "; ".join(looked) + ".")
    enumerated = enumerated_stlink_ports(discovery)
    if enumerated:
        listed = ", ".join(
            f"{port.get('serial_number') or 'no serial'} on {port.get('stable_device') or port.get('device') or '?'}" for port in enumerated
        )
        parts.append(f"ST-Link serial port(s) on this host: {listed}.")
    elif "stlink_ports" in discovery:
        # The key is present and empty, so the inventory was read and held no
        # ST-Link. Branching on the key rather than on `discovered_by` is what
        # keeps this from claiming an empty inventory for a run that refused
        # before it ever read one, which is the difference between reporting a
        # finding and inventing it.
        parts.append("This host's serial inventory showed no ST-Link serial port.")
    return " ".join(parts) if parts else None


def _placeholder_next_step(discovery: JsonObject) -> str:
    """Choose the next step for the specific discovery failure."""
    summary = discovery.get("summary") or "no attached bench was identified"
    preamble = (
        "This file describes no board yet, because hardware discovery ran without configuring one: "
        f"{summary} (the whole result is under `hardware_discovery`). "
    )
    return preamble + discovery_remedy(discovery)


def setup_project(agent: str, force: bool = False) -> JsonObject:
    """Run user setup first and initialize this project with the installed integration."""
    user_result = install_agent(agent, force)
    if "steps" not in user_result:
        return user_result
    if overall_success(user_result):
        try:
            project_result = init_project(agent=agent)
        except ConfigError as error:
            project_result = _refused_project_scope(error)
    else:
        project_result = _unreached_project_scope("Project setup was not reached; the user-wide half did not complete, and nothing project-local was changed.")

    user_ok = overall_success(user_result)
    ok = user_ok and overall_success(project_result)
    if ok:
        # Base setup's headline on the project configuration result.
        placeholder_discovery = _placeholder_discovery(project_result["steps"]["config"])
        summary = "Agentic HIL project set up." + (
            f" {_placeholder_reason(placeholder_discovery)}, so the project configuration written is the placeholder."
            if placeholder_discovery is not None
            else ""
        )
    elif user_ok:
        summary = "Agentic HIL is installed for this agent under this user account; the project half failed and only its own file changes were rolled back."
    else:
        summary = "Agentic HIL user-wide agent installation failed and was rolled back; nothing project-local was changed."
    rollback_errors = [*user_result["rollback"]["errors"], *project_result["rollback"]["errors"]]
    result: JsonObject = {
        "ok": ok,
        "tool": "agentic_hil_setup",
        "summary": summary,
        "agent": agent,
        # Read off the user-wide half rather than decided again: that half is the
        # one that writes the registration, and a second reading of the same
        # step is a second answer waiting to differ from the first.
        **{key: user_result[key] for key in ("restart_required", "restart_notice") if key in user_result},
        "state_root_changes": project_result["state_root_changes"],
        "permission_changes": [*user_result["permission_changes"], *project_result["permission_changes"]],
        "rollback": {
            "attempted": user_result["rollback"]["attempted"] or project_result["rollback"]["attempted"],
            "ok": not rollback_errors,
            "errors": rollback_errors,
        },
        "scopes": {"user": user_result, "project": project_result},
        "steps": {
            "config": project_result["steps"]["config"],
            "skill_install": user_result["steps"]["skill_install"],
            "mcp_config": user_result["steps"]["mcp_config"],
            "doctor": project_result["steps"]["doctor"],
            "agent_write_restriction": project_result["steps"]["agent_write_restriction"],
        },
    }
    if user_ok and not ok:
        result["next_step"] = (
            "The agent is installed for this user and stays installed; only the project half was rolled back. "
            "Fix what its `config` or `doctor` step reports, then run "
            f"`agentic-hil init --agent {agent}` from this project root. "
            "`agentic-hil agent-install` does not have to run again."
        )
    if "left_behind" in user_result:
        result["left_behind"] = user_result["left_behind"]
    return _with_restart_notice(result)


def _skill_rollback_did_not_own(snapshots: list[FileSnapshot], skill_target: Path) -> JsonObject | None:
    """Report a pre-existing skill restored after installation failed."""
    identity = os.path.normcase(str(absolute_without_symlinks(skill_target)))
    for snapshot in snapshots:
        # `existed`, not the decoded text: a skill that was already there is one
        # rollback restored, and whether its bytes happen to be UTF-8 does not
        # change that it survived.
        if os.path.normcase(str(snapshot.path)) != identity or not snapshot.existed:
            continue
        if not _path_entry_exists(snapshot.path):
            return None
        return {
            "skill": str(snapshot.path),
            "summary": "A skill installed before this setup is still there; setup only takes back what setup wrote.",
            "next_step": (
                f"That skill points hardware work at Agentic HIL tools this setup did not register. "
                f"Either resolve the conflict this refusal names and run setup again, or delete "
                f"{snapshot.path} if you no longer want it."
            ),
        }
    return None


def _existing_config_text(target_path: Path) -> tuple[bytes | None, str | None, str | None]:
    """Read the exact bytes for rollback. Decode separately so even a malformed file can be restored."""
    raw = secure_optional_read_bytes(target_path)
    if raw is None:
        return None, None, None
    try:
        return raw, raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return raw, None, "the file it replaced is not UTF-8 text, so nothing in it could be read"


def _discarded_narrowings(previous_text: str | None, written: JsonObject) -> tuple[list[str], str | None]:
    """Compare the old permission document with the replacement and report reopened permissions."""
    if previous_text is None:
        return [], None
    try:
        previous = yaml.safe_load(previous_text)
    except yaml.YAMLError as error:
        detail = getattr(error, "problem", None) or str(error).splitlines()[0]
        return [], f"the file it replaced was not parseable YAML: {detail}"
    if not isinstance(previous, dict):
        return [], "the file it replaced held no YAML mapping, so it named no permissions to compare"
    granted = permission_surface(written)
    closed = (path for path, permitted in permission_surface(previous).items() if not permitted)
    return sorted(path for path in closed if granted.get(path)), None

def _init_bench_read(workspace: Path, generation_bench: BenchMutex | None = None) -> tuple[JsonObject, JsonObject | None, str | None, JsonObject | None]:
    """Read the board under the existing bench policy. A first installation uses machine device locks until a lease
    can be recorded.
    """
    unchecked: JsonObject | None = None
    try:
        current: AgenticHILConfig | None = load_authoritative_config(workspace)
    except ConfigError as error:
        # An unconfigured project has no state root for a lease. Machine locks still exclude other callers
        # during discovery.
        current, unleased = None, error.error_type
    else:
        unleased = None
        holds, unchecked = _init_open_holds(current)
        if holds is not None:
            return {}, _init_open_run_refusal(current, holds), unleased, unchecked
    discovery, refusal, unaudited = discover_for_generation(
        current,
        None,
        tool=CLI_INIT,
        reason_prefix=CLI_INIT,
        frontend="operator-cli",
        # Held past this read on the repair path so a foreign UART- or CAN-only
        # run cannot start between it and the authoritative write below; the
        # caller owns the bench and releases it once the write is done (review
        # round 1, finding 2).
        generation_bench=generation_bench,
        # This workspace's own profile, and the same one the template is filled
        # from below. On a host with no STM32CubeProgrammer it is what names the
        # board, so a project that ships one is identified with nothing said to
        # the target; where that CLI answers it decides nothing.
        profile=load_project_profile(workspace),
    )
    # `unleased` is this function's own answer and is the more specific of the
    # two: it names why the file could not be loaded at all. `unaudited` is the
    # case where it loaded and nothing can be written under the `state_root` it
    # names, which is the other way a generation reads a board with no lease.
    return discovery, refusal, unleased or unaudited, unchecked


def _init_open_holds(existing: AgenticHILConfig) -> tuple[JsonObject | None, JsonObject | None]:
    """Report devices already held, or a finding when the open-run check could not be made."""
    try:
        return bench_open_holds(existing), None
    except (CoordinationError, ConfigError):
        root = Path(existing.state_root)
        try:
            writable_stable_directory(root, field="state_root", config_path=existing.config_path)
        except ConfigError as refusal:
            return None, _init_open_run_unchecked(root, refusal)
        raise


def _init_open_run_unchecked(root: Path, refusal: ConfigError) -> JsonObject:
    """Turn a failed open-run check into a named finding."""
    resolved = refusal.details.get("resolved_parent")
    because = (
        f" It resolves to {resolved}, which is where a read under it would actually land, so the enforcer refuses it."
        if isinstance(resolved, str) and resolved
        else f" {refusal.summary}"
    )
    return {
        "checked": False,
        "tool": CLI_INIT,
        "field": "state_root",
        "path": str(root),
        **({"resolved_parent": resolved} if isinstance(resolved, str) and resolved else {}),
        "error_type": refusal.error_type,
        "summary": (
            "Whether a bench run is open could not be checked, because that reads the lease record under the "
            f"`state_root` this configuration names, {root}, and that is a root this profile will not accept.{because} "
            "A run records itself under that same root, so there is no run this check could have been protecting, and "
            "replacing that root is what this command does: the configuration was regenerated. If a run is open on "
            "this bench, `agentic-hil lease-status` names it."
        ),
    }


def _init_open_run_refusal(existing: AgenticHILConfig, open_holds: JsonObject) -> JsonObject:
    """Refuse regeneration while another run holds a declared device."""
    return {
        "ok": False,
        "tool": CLI_INIT,
        "error_type": "config_write_in_open_run",
        "summary": (
            "Something on this machine is holding this bench's hardware right now, and those holds were taken under "
            "the policy this configuration states. Regenerating reads the attached probe and replaces that policy, so "
            "nothing was read and nothing was written."
        ),
        "open_holds": open_holds,
        "path": existing.config_path,
        "workspace_root": existing.workspace_root,
        **remediation_fields("config_write_in_open_run"),
        "next_step": (
            "`agentic-hil lease-status` names the holder (which devices are held, which frontend took them and under "
            "which process) and `open_holds` here carries the same. Let the run finish or ask whoever holds it to "
            f"close it, then run `{CONFIG_REOPEN_COMMAND}` again. `agentic-hil adopt-hardware` is the command that "
            "refreshes the hardware and leaves the rest of the file standing."
        ),
        **NOT_STARTED,
        "retry_safe": True,
    }


def _init_lease_note(unleased: str | None) -> JsonObject:
    """Whether the board `init` read was read under a lease, and if not, why not."""
    if unleased is None:
        return {
            "leased": True,
            "tool": CLI_INIT,
            "summary": "The attached probe was read under a hardware lease, and that read is in the audit trail.",
        }
    return {
        "leased": False,
        "reason": unleased,
        "summary": (
            "This workspace had nothing to lease or audit against, so the attached probe was read directly: either no "
            "configuration loaded, or the one that loaded named a state_root nothing can be written under, which is "
            "the condition this command repairs. The machine-wide device locks were held for the read either way. "
            "Every read after this one goes through the lease."
        ),
    }


def init_config(config_path: str | None = None, force: bool = False, *, _locked: bool = False, _target: Path | None = None, _generation_bench: BenchMutex | None = None) -> JsonObject:
    # Asked again rather than taken from the caller: this is the function that
    # writes `workspace_root`, so the one directory a project may not be rooted
    # in is settled here as well as in `init_project`, and a later caller cannot
    # arrive with the check skipped.
    workspace = _project_workspace()
    # Resolve the target once so the preflight, write and report use the same path.
    target_path = _target if _target is not None else initialized_config_path(workspace)
    validate_legacy_config_selector(config_path, workspace, target_path)
    if _path_entry_exists(target_path) and not force:
        return {"ok": False, "error_type": "config_exists", "summary": "Agentic HIL configuration already exists. Use --force to overwrite it.", "path": str(target_path), **remediation_fields("config_exists")}
    if not _locked:
        # `generation_locks` beside the file lock and held across the whole locked
        # pass: on the repair path the read below takes its device locks into this
        # bench and keeps them until the write is done, so a foreign UART- or
        # CAN-only run cannot start between the read and the replacement (review
        # round 1, finding 2). Empty and a no-op on every other path.
        with secure_user_file_lock(target_path), generation_locks(frontend="operator-cli") as generation_bench:
            return init_config(config_path, force, _locked=True, _target=target_path, _generation_bench=generation_bench)
    original_bytes, existing, unreadable_existing = _existing_config_text(target_path)
    # Read the hardware before applying the profile that decides what to record.
    profile = load_project_profile(workspace)
    discovery, refusal, unleased, open_run_unchecked = _init_bench_read(workspace, _generation_bench)
    if refusal is not None:
        # Either the read was refused or it was never reached, and both leave
        # nothing to write a file from. Nothing was written; the refusal is the
        # whole answer.
        return {**refusal, "path": str(target_path)}
    # Choose the state root using the configuration's actual destination.
    try:
        state_root = provisionable_state_root(workspace, target_path)
    except ConfigError as error:
        # Nothing has been written at this point, and nothing will be: a
        # configuration naming a state root this profile refuses is worse than no
        # configuration, because the bench it describes cannot record a single
        # hardware action. The refusal carries the locations that would work.
        return {**error.to_dict(), "summary": f"{error.summary} No configuration was written.", "path": str(target_path)}
    discovered = overall_success(discovery)
    if discovered:
        template = yaml.safe_load(DEFAULT_CONFIG_TEMPLATE)
        assert isinstance(template, dict)
        try:
            # The profile is a hand-written file in the repository and the only
            # untrusted input this template filling has. A value it cannot use is
            # a refusal that names the key, not a traceback out of `init` after
            # the board was already read; nothing has been written at this point.
            configured = apply_discovery_to_template(template, profile if profile is not None else DEFAULT_PROJECT_PROFILE, discovery)
        except ConfigError as error:
            return {**error.to_dict(), "summary": f"{error.summary} No configuration was written.", "path": str(target_path)}
        document = {"workspace_root": str(workspace), "state_root": str(state_root), **configured}
        text = yaml.safe_dump(document, sort_keys=False, allow_unicode=False)
    else:
        # Keep profile values in the placeholder so later adoption only fills unset identity fields.
        try:
            placeholder = DEFAULT_CONFIG_TEMPLATE if profile is None else apply_profile_to_placeholder(DEFAULT_CONFIG_TEMPLATE, profile)
        except ConfigError as error:
            return {**error.to_dict(), "summary": f"{error.summary} No configuration was written.", "path": str(target_path)}
        text = f"workspace_root: {json.dumps(str(workspace))}\nstate_root: {json.dumps(str(state_root))}\n\n{placeholder}"
    safe_directory(target_path.parent)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".agentic-hil-config-validate-", dir=target_path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        load_config(str(temporary_path), str(workspace))
    except ConfigError as error:
        result = error.to_dict()
        result["summary"] = "Agentic HIL starter configuration failed validation; the authoritative file was not changed."
        result["path"] = str(target_path)
        return result
    finally:
        secure_remove_file(temporary_path)

    # Snapshotted as the exact bytes that were there, not as `existing` (the
    # decoded text, which is None for a non-UTF-8 file): a failed final
    # validation below has to put the original back byte-for-byte rather than
    # delete a file it could not decode.
    snapshot = FileSnapshot(target_path, original_bytes)
    try:
        secure_atomic_write_text(target_path, text)
        written = load_authoritative_config(workspace)
    except ConfigError as error:
        rollback_errors = _restore_file_snapshots([snapshot])
        result = error.to_dict()
        result["summary"] = "Agentic HIL starter configuration failed final validation and was rolled back."
        result["path"] = str(target_path)
        if rollback_errors:
            result["rollback_errors"] = rollback_errors
        return result
    available_com_ports = list_available_com_ports()
    # Read back the committed permission values. A profile can override the generated defaults.
    written_document = yaml.safe_load(text) or {}
    narrowed = narrowed_permissions(written_document)
    # Report an enabled flash interlock explicitly, especially mass erase.
    opened = opened_flash_interlocks(written)
    granted_clause = _init_granted_clause(sorted(narrowed), opened)
    discarded, unreadable_previous = _discarded_narrowings(existing, written_document)
    unreadable_previous = unreadable_existing or unreadable_previous
    next_steps = init_next_steps(
        available_com_ports,
        target_path,
        narrowed=sorted(narrowed),
        opened_interlocks=opened,
        drives_hardware=any(debugger_drives_hardware(written, entry) for entry in written.debuggers.values()),
        bound_com_ports={name: port.device for name, port in written.com_ports.items() if not com_port_is_unbound(port)},
    )
    if not discovered:
        # Report which placeholders remain and how to fill them through discovery.
        next_steps.insert(0, _placeholder_next_step(discovery))
    # What was looked for and what was seen, whichever file was written: the
    # evidence behind the sentence above, which a reader who can see the board
    # plugged in had no way to check. Behind the remedy rather than in front of
    # it, because the first step is what to *do* and this is what was found.
    account = _discovery_account(discovery)
    if account is not None:
        next_steps.insert(1 if not discovered else 0, account)
    # A bench bound off the USB serial inventory says so first. The file it wrote
    # carries the same three fields on the debugger entry, so the operator reading
    # this report and the operator reading the configuration a month later are told
    # the same thing about how the board was chosen (#423).
    inventory_caveat = bound_off_incomplete_inventory(discovery)
    if inventory_caveat is not None:
        next_steps.insert(
            0,
            f"{inventory_caveat} The same is recorded in the file under `debuggers.dut.probe_inventory` and "
            "`debuggers.dut.discovered_by`.",
        )
    # First, and before anything about COM ports or OpenOCD scripts: a bench that
    # was narrowed and is open again is the one thing here that changes what this
    # machine may be told to do.
    if discarded:
        next_steps.insert(
            0,
            f"`{CONFIG_REOPEN_COMMAND}` replaced a file that had {len(discarded)} "
            f"{'permission' if len(discarded) == 1 else 'permissions'} set to false, and this one grants "
            f"{'it' if len(discarded) == 1 else 'them'}: {', '.join(discarded)}. Close each one again with "
            f"`{CONFIG_REVOKE_COMMAND} <key>`, which moves one permission and leaves every other setting in the file "
            f"alone (`{CONFIG_GRANT_COMMAND} <key>` is the inverse), or leave them open if the reset is what you "
            "wanted. The rest of the old file is gone the same way: `--force` starts over, and `agentic-hil "
            "adopt-hardware` is the command that refreshes the hardware and keeps everything else.",
        )
    elif unreadable_previous:
        next_steps.insert(
            0,
            f"`{CONFIG_REOPEN_COMMAND}` replaced a file it could not read as a configuration ({unreadable_previous}), "
            "so it cannot say which permissions that file had set to false, and this one grants every permission the "
            "profile did not narrow. Read the `permissions` blocks in the new file and close what this bench should "
            f"not have with `{CONFIG_REVOKE_COMMAND} <key>`.",
        )
    return {
        "ok": True,
        "summary": (
            (
                f"Attached hardware was discovered and configured, {granted_clause}."
                if discovered
                else f"{_placeholder_reason(discovery)}, so the placeholder Agentic HIL project configuration was written, {granted_clause}."
            )
            + (f" {inventory_caveat}" if inventory_caveat is not None else "")
            + (
                f" The file it replaced had {len(discarded)} {'permission' if len(discarded) == 1 else 'permissions'} "
                f"set to false that this one grants, so {'it is' if len(discarded) == 1 else 'they are'} open again: "
                f"{', '.join(discarded)}."
                if discarded
                else f" What the file it replaced had narrowed is not known, because {unreadable_previous}."
                if unreadable_previous
                else ""
            )
        ),
        "path": str(target_path),
        "optional_override": f'{CONFIG_ENV}={target_path}',
        "permissions": permission_summary(written),
        "narrowed_permissions": sorted(narrowed),
        **({"discarded_narrowings": discarded} if discarded else {}),
        **({"discarded_narrowings_unreadable": unreadable_previous} if unreadable_previous else {}),
        "available_com_ports": available_com_ports,
        "hardware_discovery": discovery,
        "hardware_lease": _init_lease_note(unleased),
        # Only when it could not be made. The check passing is the ordinary case
        # and says nothing a reader needs; the check not happening is a promise
        # this result would otherwise be making silently.
        **({"open_run_check": open_run_unchecked} if open_run_unchecked is not None else {}),
        "next_steps": next_steps,
    }


def adopt_hardware(*, debugger_id: str | None = None, com_port_id: str | None = None, probe_id: str | None = None, dry_run: bool = False) -> JsonObject:
    """Fill unset hardware identity from discovery. Apply uses the same validated write path as the MCP tool."""
    config = load_cli_authoritative_config(None)
    return project_config_adopt_hardware(
        Path(config.work_dir),
        config,
        {"apply": not dry_run, "debugger_id": debugger_id, "com_port_id": com_port_id, "probe_id": probe_id},
        frontend="operator-cli",
        actor=ACTOR_HUMAN,
        via="cli:adopt-hardware",
    )


def change_permission(command: str, keys: list[str]) -> JsonObject:
    """Grant or revoke named permissions at the shell. Hold the declared devices and check for a concurrent config
    edit before writing.
    """
    config = load_cli_authoritative_config(None)
    return _change_permission_holding_the_bench(command, keys, config)


def _change_permission_holding_the_bench(command: str, keys: list[str], config: AgenticHILConfig) -> JsonObject:
    workspace = Path(config.work_dir)
    # The holder that is already there: a live session or a quarantine on the
    # project lock, or a run's device holds. Answered first, so a busy bench is a
    # refusal that still validates the key names before it (set_permission decides
    # that order), and so the one holder a device-lock hold cannot see (a project
    # lock with no device under it) is still caught.
    holds = bench_open_holds(config)
    if holds is not None:
        return set_permission(workspace, config, keys, command=command, open_holds=holds)
    # Acquire locks for the same configuration the permission write will validate.
    try:
        fresh, document = _config_and_document_for_hold(workspace, config)
    except ConfigError:
        # The file stopped loading between the CLI's own load and here. Let
        # set_permission read it again and return the structured refusal it owns.
        return set_permission(workspace, config, keys, command=command)
    device_keys = config_devices(fresh).lock_keys
    if not device_keys:
        # No physical device to hold, and so no run to race: the file is the whole
        # of what changes, and its own write lock makes that atomic already. The
        # description CAS still guards against an entry appearing in the gap.
        return set_permission(workspace, fresh, keys, command=command, expect_document=document)
    # Hold every configured device across the check-and-write. `begin_run` and a
    # lease both take these machine-wide device locks, so a run or session that
    # begins now waits or is refused here rather than starting under the old
    # policy, and a run that got in first makes this acquisition fail, which is
    # the "the write is refused" side of the same guarantee.
    bench = BenchMutex(frontend="operator-cli")
    try:
        try:
            bench.acquire(device_keys, wait_s=0)
        except DeviceBusyError as collision:
            return set_permission(workspace, fresh, keys, command=command, open_holds=_holds_from_collision(collision.result), expect_document=document)
        return set_permission(workspace, fresh, keys, command=command, expect_document=document)
    finally:
        bench.release_all()


def _config_and_document_for_hold(workspace: Path, config: AgenticHILConfig) -> tuple[AgenticHILConfig, JsonObject]:
    """Pin a fresh configuration and the exact document used to acquire the hold."""
    target_path = authoritative_write_target(workspace, config)
    _, document = load_config_document(target_path)
    return load_authoritative_config(workspace), document


def _holds_from_collision(busy: JsonObject) -> JsonObject:
    """Convert a mutex collision into the open-holds details carried by the refusal."""
    resource = busy.get("resource")
    holds: JsonObject = {"owner_active": False, "raced_a_run": True}
    if isinstance(resource, str):
        holds["held_devices"] = [resource]
        holds["busy_devices"] = [resource]
    holder = busy.get("holder")
    if isinstance(holder, dict):
        holds["holder"] = holder
    for field in ("held_since", "heartbeat_age_s", "holder_heartbeat_stale"):
        if busy.get(field) is not None:
            holds[field] = busy[field]
    return holds


def bench_open_holds(config: AgenticHILConfig) -> JsonObject | None:
    """Find holds owned by another process, including a live hold whose owner has yet to publish its record."""
    coordinator = HardwareCoordinator(config, "operator-cli")
    try:
        status = coordinator.status()
    finally:
        coordinator.close()
    if not status.get("bench_held"):
        return None
    record = status.get("record") or {}
    busy = list(status.get("device_holds") or [])
    holds: JsonObject = {
        "owner_active": bool(status.get("owner_active")),
        "held_devices": sorted({*(str(item) for item in (record.get("resources") or []) if isinstance(item, str)), *(str(item) for item in (status.get("held_devices") or []) if isinstance(item, str))}),
        "busy_devices": busy,
        # The project record is advisory while somebody holds the lock, so say so
        # rather than presenting a read that could have straddled their write.
        "snapshot_atomic": bool(status.get("snapshot_atomic")),
    }
    for field in ("frontend", "owner_pid", "owner_started_at", "updated_at"):
        if record.get(field) is not None:
            holds[field] = record[field]
    return holds


def initialized_config_path(workspace: Path) -> Path:
    """Where `init` writes. The same rule the agent provisioning path follows, so
    the two cannot disagree about which file is authoritative."""
    return authoritative_config_target(workspace)


def start_detached_test_reactor(test_config_path: str | None = None, *, wait_s: float = 0.0) -> JsonObject:
    """Start a run in its own process and answer at once, for this working directory."""
    return start_plan_detached(load_authoritative_config(Path.cwd()), test_config_path, wait_s=wait_s, command_line=True)


def run_test_reactor(test_config_path: str | None = None, *, wait_s: float = 0.0, run_handle: str | None = None, junit_xml: str | None = None) -> JsonObject:
    """Run the plan to completion and return its report. Success also requires a usable written report."""
    try:
        config = load_authoritative_config(Path.cwd())
    except ConfigError as error:
        # Name the plan the operator asked to run, so the refusal document a CI
        # job captures for a bench with no configuration says which plan it is
        # about. The evidence bundle reads `test_config_path`, and this refusal
        # comes before any configuration exists, so it is the only place that
        # value can be attached to it.
        error.details.setdefault("test_config_path", test_config_path or DEFAULT_TEST_CONFIG_PATH)
        write_refusal_junit_xml(junit_xml, {"tool": "test_reactor_run", **error.to_dict()})
        raise
    return run_plan(
        config,
        test_config_path,
        wait_s=wait_s,
        run_handle=run_handle,
        junit_xml=junit_xml,
        return_failed_report=True,
    )


def opened_flash_interlocks(config: AgenticHILConfig) -> list[str]:
    """Return the dotted paths of flash interlocks enabled in the loaded configuration."""
    return sorted(
        f"debuggers.{name}.permissions.{flag}"
        for name, entry in config.debuggers.items()
        for flag in EXCLUSIVE_FLASH_PERMISSIONS
        if getattr(entry.permissions, flag)
    )


def _init_granted_clause(narrowed: list[str], opened_interlocks: list[str]) -> str:
    """Read the permission summary from the configuration actually written."""
    if opened_interlocks:
        # "probe" counts distinct debuggers, "interlock" counts flags: both
        # interlocks can be open on one probe, so the two do not pluralise
        # together. A dotted path here is always `debuggers.<name>.permissions.<flag>`.
        probes = "those probes" if len({path.split(".")[1] for path in opened_interlocks}) > 1 else "that probe"
        interlocks = "flash interlocks" if len(opened_interlocks) > 1 else "flash interlock"
        base = (
            f"with every other permission granted, but the project profile left the {interlocks} "
            f"{', '.join(opened_interlocks)} true, so flashing is disabled on {probes}"
        )
    else:
        base = "with every permission granted except the two that are false so that flashing works"
    if not narrowed:
        return base
    return f"{base}, and {len(narrowed)} {'permission' if len(narrowed) == 1 else 'permissions'} the project profile set to false"


def init_next_steps(available_com_ports: JsonObject, config_path: Path, *, narrowed: list[str] | None = None, opened_interlocks: list[str] | None = None, drives_hardware: bool = True, bound_com_ports: dict[str, str] | None = None) -> list[str]:
    narrowed = narrowed or []
    opened_interlocks = opened_interlocks or []
    granted_prefix = (
        "Every permission in this file is true, including probing, flashing, resetting, resuming a halted debug "
        "session, and serial and CAN writes"
    )
    if opened_interlocks:
        # A profile opened an interlock, so the fixed "which are false so that
        # flashing works" is wrong twice over: the named flag is true, and
        # flashing is off, not on. Say so and name the flags, `allow_mass_erase`
        # first, rather than let the operator read the standing default.
        probes = "those probes" if len({path.split(".")[1] for path in opened_interlocks}) > 1 else "that probe"
        they_are = "they are" if len(opened_interlocks) > 1 else "it is"
        narrowed_note = f", and the ones your project profile also set to false ({', '.join(narrowed)})" if narrowed else ""
        granted_step = (
            f"{granted_prefix}, but your project profile left {', '.join(opened_interlocks)} true, so flash_firmware "
            f"is refused on {probes} until {they_are} set false again{narrowed_note}. Read the permissions blocks and "
            "decide which of the rest this bench should not have."
        )
    elif narrowed:
        granted_step = (
            f"{granted_prefix}, except allow_raw_debugger_commands and allow_mass_erase, which are false so that "
            f"flashing works, and the ones your project profile set to false ({', '.join(narrowed)}). Read the "
            "permissions blocks and decide which of the rest this bench should not have."
        )
    else:
        granted_step = (
            f"{granted_prefix}, except allow_raw_debugger_commands and allow_mass_erase, which are false so that "
            "flashing works. Read the permissions blocks and decide which of the rest this bench should not have."
        )
    next_steps = [
        f"Review the config at {config_path}. Set {CONFIG_ENV} only when an explicit absolute-path override is needed.",
        "Edit target.name and target.controller for your board.",
    ]
    if drives_hardware:
        next_steps.append("Check interface_cfg and target_cfg on your debuggers entry against your OpenOCD installation.")
    else:
        # The permissions are open and the entry still drives nothing, and those
        # are two different facts. The starter entry names no toolchain, and
        # nothing resolves one for it: an entry nobody has configured stays inert
        # rather than picking up whatever `openocd` happens to be on PATH.
        next_steps.append(
            "Your debuggers entry names no toolchain yet, so it drives no board however its permissions read. Set "
            "`executable` to the absolute path of your OpenOCD, STM32CubeProgrammer or pyOCD binary; for OpenOCD keep "
            "interface_cfg and target_cfg as OpenOCD script names such as `interface/stlink.cfg`, or give them "
            "absolute paths to scripts outside the workspace. `agentic-hil doctor` checks the entry from the moment it "
            "names one."
        )
    next_steps.append(granted_step)
    next_steps.extend([
        "You can also just tell the agent: over MCP it may write false into any permission here and can write no other "
        f"value, so nothing it does through `project_config_set` widens this file. `{CONFIG_REOPEN_COMMAND}` is yours "
        "and regenerates the file with the same defaults again.",
        "Leave allow_raw_debugger_commands and allow_mass_erase alone unless something outside these tools needs the "
        "probe that way: validated flashing and unrestricted debugger access are mutually exclusive policies, so while "
        "either is true on a probe, flash_firmware on that probe is refused. Neither has a tool behind it here, so "
        "turning one on costs you flashing and buys nothing.",
        "If multiple debug probes are connected, give each debuggers entry the full unique id of its own probe; run `agentic-hil debugger-probes` to list them (on an OpenOCD bench the ids come from this host's USB serial inventory, which reaches an ST-Link and no other adapter: for one of those, read the serial off the probe). Test-reactor plan steps then address a board by its name; the MCP tools require exactly one configured probe.",
    ])
    # Confirm an existing port binding without asking the operator to choose it again.
    bound = {name: device for name, device in (bound_com_ports or {}).items() if device}
    confirmed = "".join(f"com_ports.{name} is bound to {device}. " for name, device in bound.items())
    if available_com_ports.get("ok"):
        ports = available_com_ports.get("ports", [])
        others = [port for port in ports if not any(port_names_device(port, device) for device in bound.values())]
        # The ports somebody plugged in first, then the ones the kernel declares
        # whether anything is attached or not: that host lists 32 legacy ports
        # ahead of the one USB port a board is on, and the sample of five never
        # reached it. Both groups stay in the sample and the count, each in the
        # host's order, because on some hosts a legacy port is a real UART.
        identified, plain = split_by_usb_identity(others)
        others = [*identified, *plain]
        devices = ", ".join(str(port.get("device", "")) for port in others[:5])
        suffix = "" if len(others) <= 5 else f", and {len(others) - 5} more"
        if bound and others:
            label = "Other COM ports detected" if len(others) < len(ports) else "Detected COM ports"
            next_steps.append(f"{confirmed}{label}: {devices}{suffix}.")
        elif bound and ports:
            next_steps.append(f"{confirmed}No other COM ports detected.")
        elif ports:
            next_steps.append(f"Detected COM ports: {devices}{suffix}. Add the DUT UART under com_ports if serial feedback is needed.")
        else:
            next_steps.append(f"{confirmed}No host COM ports detected. Connect USB serial hardware and run: agentic-hil com-ports")
    else:
        # Carry the listing error into the matching next step.
        error = str(available_com_ports.get("backend_error") or "")
        failed = f"COM port discovery failed: {error}" if error else "COM port discovery failed"
        stop = "" if failed.endswith(".") else "."
        if available_com_ports.get("error_type") == "com_port_discovery_failed":
            advice = "Run: agentic-hil com-ports again once the USB serial devices have settled."
        else:
            advice = "Run: agentic-hil com-ports after checking the pyserial installation."
        next_steps.append(f"{confirmed}{failed}{stop} {advice}")
    next_steps.extend(
        [
            "For CAN access, add a named bus under can_buses.",
            "Run: agentic-hil doctor",
            "Create or update .mcp.json if your MCP client needs project discovery.",
        ]
    )
    return next_steps


def _printed_document(text: str) -> int:
    """Write a document to stdout and return its command exit code."""
    sys.stdout.write(text)
    if not text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


def schema(output: str | None = None, force: bool = False) -> JsonObject | int:
    """Write the bundled configuration schema unchanged."""
    text = config_schema_text()
    if output is None:
        return _printed_document(text)
    output_path = Path(output)
    if output_path.exists() and not force:
        return {"ok": False, "error_type": "schema_exists", "summary": "Agentic HIL configuration schema already exists. Use --force to overwrite it.", "path": output, **remediation_fields("schema_exists")}
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(text, encoding="utf-8")
    return {"ok": True, "summary": "Agentic HIL configuration schema written.", "path": output}


def test_schema(output: str | None = None, force: bool = False) -> JsonObject | int:
    text = resources.files("agentic_hil").joinpath("schemas", "testconfig.schema.json").read_text(encoding="utf-8")
    if output is None:
        return _printed_document(text)
    output_path = Path(output)
    if output_path.exists() and not force:
        return {"ok": False, "error_type": "schema_exists", "summary": "Agentic HIL test configuration schema already exists. Use --force to overwrite it.", "path": output, **remediation_fields("schema_exists")}
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(text, encoding="utf-8")
    return {"ok": True, "summary": "Agentic HIL test configuration schema written.", "path": output}


test_schema.__test__ = False  # type: ignore[attr-defined] - keep pytest from collecting the CLI helper


def check_plan(plans: list[str], *, strict: bool = False) -> JsonObject:
    """Validate plans through the reactor's loader.

    With no configuration, check plan structure. With --strict, fail for an
    unreadable configuration or a plan that names undeclared devices.
    """
    work_dir = str(Path.cwd())
    config, configuration = _plan_check_configuration(work_dir)
    checked: list[JsonObject] = []
    for plan in plans:
        try:
            loaded = load_test_config(plan, work_dir)
        except ConfigError as error:
            detail = error.to_dict()
            checked.append({"plan": plan, "ok": False, "error_type": detail.get("error_type"), "summary": detail.get("summary")})
        else:
            entry: JsonObject = {"plan": plan, "ok": True, "name": loaded.name, "steps": sum(1 for _ in flatten_steps(loaded.steps))}
            missing = [] if config is None else unconfigured_devices(config, loaded)
            if missing:
                entry["unconfigured_devices"] = missing
                # Give each path its own loader result before summarizing the whole command.
                entry["summary"] = f"Loads, and names {len(missing)} device(s) this workspace's configuration does not declare: {', '.join(missing)}."
            checked.append(entry)
    refused = [entry["plan"] for entry in checked if not entry["ok"]]
    findings = [entry for entry in checked if entry.get("unconfigured_devices")]
    # A broken configuration cannot validate device bindings. Report it separately from no configuration.
    config_unreadable = _configuration_unreadable(configuration)
    ok = not refused and not (strict and findings) and not (strict and config_unreadable)
    return {
        "ok": ok,
        "tool": "check_plan",
        "summary": _check_plan_summary(checked, refused, findings, configuration, strict=strict),
        "strict": strict,
        "configuration": configuration,
        "plans": checked,
    }


def _plan_check_configuration(work_dir: str) -> tuple[AgenticHILConfig | None, JsonObject]:
    """Distinguish a missing configuration from a present configuration that could not load."""
    try:
        config = load_authoritative_config(Path(work_dir))
    except ConfigError as error:
        if error.error_type == "config_file_not_found":
            return None, {
                "ok": False,
                "error_type": error.error_type,
                "summary": f"{error.summary} No device names were compared against a configuration; the plans were checked for loadability only.",
            }
        return None, {
            "ok": False,
            "error_type": error.error_type,
            "summary": (
                f"{error.summary} This workspace has a configuration that could not be loaded, so no device names were "
                "compared; the plans were checked for loadability only."
            ),
        }
    return config, {
        "ok": True,
        "summary": "This workspace's configuration was read, so each plan's device names were compared against what it declares.",
        "debuggers": sorted(config.debuggers),
        "com_ports": sorted(config.com_ports),
        "can_buses": sorted(config.can_buses),
    }


def _configuration_unreadable(configuration: JsonObject) -> bool:
    """Whether a configuration is present and unusable."""
    return not configuration.get("ok", False) and configuration.get("error_type") != "config_file_not_found"


def _check_plan_summary(checked: list[JsonObject], refused: list[object], findings: list[JsonObject], configuration: JsonObject, *, strict: bool) -> str:
    """Summarize what the loader found for this plan."""
    if refused:
        return f"{len(refused)} of {len(checked)} test plan(s) would be refused by the reactor: {', '.join(str(name) for name in refused)}."
    if strict and _configuration_unreadable(configuration):
        return (
            f"Failed: this workspace's configuration could not be loaded ({configuration.get('error_type')}), so --strict "
            f"could not compare the device names of {len(checked)} test plan(s) against it. All {len(checked)} of them "
            "load through the reactor's loader."
        )
    if not findings:
        return f"All {len(checked)} test plan(s) load through the reactor's loader."
    names = ", ".join(sorted({str(name) for entry in findings for name in entry["unconfigured_devices"]}))
    if strict:
        return (
            f"Failed: {len(findings)} of {len(checked)} test plan(s) name device(s) this workspace's configuration does "
            f"not declare ({names}). All {len(checked)} of them load through the reactor's loader, and --strict makes "
            "that finding a failure."
        )
    return (
        f"All {len(checked)} test plan(s) load through the reactor's loader, and {len(findings)} of them name "
        f"device(s) this workspace's configuration does not declare ({names}), which --strict makes a failure."
    )


check_plan.__test__ = False  # type: ignore[attr-defined] - keep pytest from collecting the CLI helper


def _mcp_cache_roots() -> list[Path]:
    # The one cache list, shared with the configured-executable rule in
    # `config.cache_roots`: a root refused for the launcher is refused for the
    # toolchain, and the other way round.
    return [Path(tempfile.gettempdir()), *cache_roots()]


def _vetted_mcp_command(command: str) -> str:
    # The same boundary the user-level files are checked against: from home or
    # above it the launcher a package manager just installed under `~/.local/bin`
    # would otherwise be refused for coming "from the workspace", which is the
    # one thing agent-install is there to register.
    return vetted_persistent_executable(command, workspace=_workspace_boundary(), disallowed_roots=_mcp_cache_roots())


def _mcp_command_candidates() -> list[str]:
    """The console-script locations we consider for the pinned MCP launcher."""
    candidates: list[str] = []
    if found := shutil.which("agentic-hil"):
        candidates.append(found)
    script = Path(sys.executable).parent / ("agentic-hil.exe" if os.name == "nt" else "agentic-hil")
    candidates.append(str(script))
    return list(dict.fromkeys(candidates))


def mcp_server_command() -> str:
    """Return one pinned, persistent console-script path or fail closed."""

    rejected: list[JsonObject] = []
    for candidate in _mcp_command_candidates():
        try:
            return _vetted_mcp_command(candidate)
        except (ConfigError, OSError) as error:
            # Whatever the refusal knew about this candidate travels with it: the
            # component that stopped the walk, its mode and its owner. A caller
            # holding a path and a sentence has to go and stat the chain itself
            # to find out which directory to fix.
            entry: JsonObject = {"path": str(candidate), "reason": str(error)}
            if isinstance(error, ConfigError):
                entry["error_type"] = error.error_type
                entry.update({key: value for key, value in error.details.items() if key not in entry})
            rejected.append(entry)
    raise ConfigError(
        "mcp_command_untrusted",
        "No stable trusted Agentic HIL executable was found. Install it persistently with 'uv tool install agentic-hil' or 'pipx install agentic-hil'.",
        {"rejected_candidates": rejected},
    )


def _verify_mcp_command_startup(command: str) -> None:
    # A source checkout on PYTHONPATH can hide a missing package in the launcher's installation.
    env = child_environment(PYTHON_INSTALL_ENV)
    try:
        probe = subprocess.run(
            [command, "--version"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        reason = str(error)
    else:
        if probe.returncode != 0:
            reason = f"The --version check exited with status {probe.returncode}."
        elif probe.stdout.strip() != __version__:
            reason = f"The --version check did not report the running Agentic HIL version ({__version__})."
        else:
            return
    raise ConfigError(
        "mcp_command_startup_failed",
        "The selected Agentic HIL MCP launcher failed startup verification.",
        {"path": command, "reason": reason},
    )


def mcp_config_text() -> str:
    return json.dumps({"mcpServers": {"agentic-hil": {"command": mcp_server_command(), "args": ["mcp-stdio"]}}}, indent=2) + "\n"


def mcp_config(output: str | None = None, force: bool = False) -> JsonObject | int:
    text = mcp_config_text()
    if output is None:
        return _printed_document(text)
    workspace = absolute_without_symlinks(Path.cwd())
    requested = Path(output).expanduser()
    output_path = absolute_without_symlinks(requested if requested.is_absolute() else workspace / requested)
    if not is_path_within_frozen(output_path, workspace):
        raise ConfigError("unsafe_configured_path", "MCP project configuration output must stay inside the current workspace.", {"path": str(output_path), "workspace_root": str(workspace)})
    if _path_entry_exists(output_path) and not force:
        return {"ok": False, "error_type": "mcp_config_exists", "summary": "MCP configuration already exists. Use --force to overwrite it.", "path": output, **remediation_fields("mcp_config_exists")}
    safe_directory(output_path.parent)
    atomic_write_text(output_path, text, workspace=workspace)
    return {"ok": True, "summary": "Agentic HIL MCP configuration written.", "path": str(output_path)}


AGENTIC_HIL_MCP_START = "# >>> agentic-hil mcp (managed) >>>"
AGENTIC_HIL_MCP_END = "# <<< agentic-hil mcp (managed) <<<"


def _protected_write_globs(config_path: Path, state_root: Path) -> list[str]:
    """The two trees an agent must not write once setup has created them."""
    return [f"{config_path.parent.as_posix()}/**", f"{state_root.as_posix()}/**"]


def _claude_code_deny_patterns(config_path: Path, state_root: Path) -> list[str]:
    """Spell absolute rules in the form Claude Code resolves, including Windows drives."""
    return [f"/{_posix_filesystem_path(path)}/**" for path in (config_path.parent, state_root)]


def _posix_filesystem_path(path: PurePath) -> str:
    """An absolute path in the POSIX form Claude Code normalises to: a Windows
    drive letter becomes a lowercase leading segment, `C:/Users` -> `/c/Users`."""
    posix = path.as_posix()
    drive, colon, rest = posix.partition(":")
    if colon and len(drive) == 1 and drive.isalpha():
        return f"/{drive.lower()}{rest}"
    return posix


def _superseded_claude_code_deny_rules(config_path: Path, state_root: Path) -> set[str]:
    """Recognize earlier rules for the same protected trees so they can be replaced."""
    return {f"{form}({glob})" for form in ("Edit", "Write") for glob in _protected_write_globs(config_path, state_root)}


_DENIED_TREE = re.compile(r"^(?:Edit|Write)\((?P<tree>.+)/\*\*\)$")


def _deny_pattern_spellings(tree: PurePath) -> tuple[str, ...]:
    """Every text this tool has written for one directory.

    The plain POSIX path is what releases up to 0.7.0 wrote; the `//`-anchored
    form is what the host actually resolves against the filesystem root, and what
    is written now. A rule in either spelling is this tool's, and has to stay
    recognisable as this tool's after the tree it names is gone.
    """
    return (tree.as_posix(), f"/{_posix_filesystem_path(tree)}")


def _deny_tree_key(tree: str) -> str:
    """Compare two deny patterns the way the filesystem underneath them compares.

    `os.path.normcase` is the usual spelling of this and would also rewrite the
    separators; these are POSIX texts on both platforms, so only its case half
    applies.
    """
    return tree.lower() if os.name == "nt" else tree


def _tool_written_deny_tree(rule: str) -> str | None:
    """Return the protected tree for a recognized managed rule."""
    match = _DENIED_TREE.match(rule)
    if match is None or ".." in match.group("tree").split("/"):
        return None
    tree = _deny_tree_key(match.group("tree"))
    owned = (_deny_tree_key(spelling) for root in tool_owned_user_roots() for spelling in _deny_pattern_spellings(root))
    return tree if any(tree == root or tree.startswith(f"{root}/") for root in owned) else None


def _protected_trees_still_wanted(config_path: Path, state_root: Path) -> set[str] | None:
    """Keep rules for trees another project still uses. Keep uncertain rules when its configuration cannot be read."""
    wanted = {config_path.parent, state_root}
    for directory in project_config_directories():
        if not directory.is_dir():
            continue
        try:
            entries = list(directory.iterdir())
        except OSError:
            return None
        for entry in entries:
            candidate = entry / PROJECT_CONFIG_FILENAME
            if not candidate.is_file():
                continue  # a leftover directory with no configuration in it asks for nothing
            configured = _configured_state_root(candidate)
            if configured is None:
                return None
            wanted |= {entry, configured}
    recorded = _recorded_external_configurations()
    if recorded is None:
        return None
    own = os.path.normcase(str(absolute_without_symlinks(config_path)))
    for configuration in recorded:
        if os.path.normcase(str(configuration)) == own:
            continue
        configured = _configured_state_root(configuration)
        if configured is None:
            return None
        wanted |= {configuration.parent, configured}
    return {_deny_tree_key(spelling) for tree in wanted for spelling in _deny_pattern_spellings(tree)}


# The record of the projects the walk above cannot find, one file per user. It
# sits beside the projects directory rather than in it, because everything in
# there is one project's own directory and this is a single record about the
# projects that directory does not hold.
EXTERNAL_PROJECT_RECORD_FILENAME = "external-projects.json"


def _external_project_record_candidates() -> tuple[Path, ...]:
    """List external-project record locations in preference order."""
    return tuple(root.parent / EXTERNAL_PROJECT_RECORD_FILENAME for root in project_config_directories())


def _record_parent_resolves_stably(candidate: Path) -> bool:
    """Check that resolving the record parent leaves its location unchanged."""
    try:
        refuse_redirected_parent(absolute_without_symlinks(candidate))
    except (ConfigError, OSError):
        return False
    return True


def _record_is_safe_write_target(candidate: Path) -> bool:
    """Check that the record location is safe to create and can be found again by readers."""
    try:
        resolve_stable_directory(safe_writable_directory(candidate.parent, field="config_path"), field="config_path")
    except (ConfigError, OSError):
        return False
    return True


def _external_project_record_path() -> Path:
    """Find the existing external-project record or the location available for a new one."""
    candidates = _external_project_record_candidates()
    for candidate in candidates:
        with suppress(OSError):
            if candidate.is_file() and _record_is_safe_write_target(candidate):
                return candidate
    for candidate in candidates:
        with suppress(OSError):
            if candidate.is_file():
                return candidate
    return candidates[0]


def _external_project_record_target() -> Path:
    """Choose a safe record destination and the root needed to create it."""
    candidates = _external_project_record_candidates()
    for candidate in candidates:
        with suppress(OSError):
            if candidate.is_file() and _record_is_safe_write_target(candidate):
                return candidate
    failure: ConfigError | None = None
    for candidate in candidates:
        try:
            resolve_stable_directory(safe_writable_directory(candidate.parent, field="config_path"), field="config_path")
        except ConfigError as error:
            failure = error
            continue
        return candidate
    raise failure or ConfigError("unsafe_configured_path", "No trusted location for the record of externally bound projects is available on this profile.", {"field": "config_path"})


def _external_project_record_mutation_path() -> Path:
    """Find the record path that setup must snapshot for rollback."""
    try:
        return _external_project_record_target()
    except ConfigError:
        return _external_project_record_path()


def _configuration_the_projects_walk_finds(config_path: Path) -> bool:
    """Check whether the projects directory already accounts for this configuration."""
    candidate = absolute_without_symlinks(config_path)
    if candidate.name != PROJECT_CONFIG_FILENAME:
        return False
    roots = {os.path.normcase(str(root)) for root in project_config_directories()}
    return os.path.normcase(str(candidate.parent.parent)) in roots


def _external_project_record_read_sources() -> list[Path]:
    """Read alternate locations as well so older records remain visible when the preferred path changes."""
    sources: list[Path] = []
    for candidate in _external_project_record_candidates():
        is_file = False
        with suppress(OSError):
            is_file = candidate.is_file()
        if is_file:
            sources.append(candidate)
    return sources


def _read_record_entries(path: Path) -> list[Path] | None:
    """Read the absolute configuration paths in a managed record. Return None if the record is unrecognized."""
    entries, _ = _read_record(path)
    return entries


# How a record failed to read, in the words its refusal states it (#692).
RECORD_UNOPENABLE = "unopenable"
RECORD_NOT_JSON = "not_json"
RECORD_WRONG_SHAPE = "wrong_shape"
_RECORD_FAILURE_WORDS = {
    RECORD_UNOPENABLE: "could not be opened",
    RECORD_NOT_JSON: "is not JSON",
    RECORD_WRONG_SHAPE: "is not a JSON object whose `configurations` is a list of absolute paths",
}


def _read_record(path: Path) -> tuple[list[Path] | None, str | None]:
    """`_read_record_entries`, with how the read failed when it did."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], None
    except UnicodeDecodeError:
        return None, RECORD_NOT_JSON
    except OSError:
        return None, RECORD_UNOPENABLE
    try:
        document = json.loads(raw)
    except json.JSONDecodeError:
        return None, RECORD_NOT_JSON
    entries = document.get("configurations") if isinstance(document, dict) else None
    if not isinstance(entries, list) or not all(isinstance(entry, str) and Path(entry).is_absolute() for entry in entries):
        return None, RECORD_WRONG_SHAPE
    return [absolute_without_symlinks(Path(entry)) for entry in entries], None


def _unreadable_record_source() -> tuple[Path, str] | None:
    """The first record `_recorded_external_configurations` could not read, and how.

    The union reads every coexisting record and gives up on the first that does
    not read, without saying which. A refusal that named the record this user's
    commands write to instead sent the operator to a healthy file while the
    damaged copy stood beside the other configuration root (#692).
    """
    for source in _external_project_record_read_sources():
        entries, failure = _read_record(source)
        if entries is None:
            return source, failure or RECORD_UNOPENABLE
    return None


def _recorded_external_configurations() -> list[Path] | None:
    """Collect protected configurations outside the projects directory walk."""
    merged: dict[str, Path] = {}
    for source in _external_project_record_read_sources():
        entries = _read_record_entries(source)
        if entries is None:
            return None
        for entry in entries:
            merged.setdefault(os.path.normcase(str(entry)), entry)
    return [path for path in merged.values() if not _configuration_the_projects_walk_finds(path)]


def _record_holds(path: Path, configurations: list[str]) -> bool:
    """Whether a record already names exactly these configurations."""
    entries = _read_record_entries(path)
    if entries is None:
        return False
    return {os.path.normcase(str(entry)) for entry in entries} == {os.path.normcase(entry) for entry in configurations}


def _record_external_configuration(config_path: Path) -> JsonObject | None:
    """Record protection for a configuration outside the projects walk. Reconcile older records under lock."""
    path = _external_project_record_path()
    recorded = _recorded_external_configurations()
    if recorded is None:
        # The record that failed is the one named, and how; the record writes go
        # to is reported apart, because it may be the healthy one (#692).
        unreadable, failure = _unreadable_record_source() or (path, RECORD_UNOPENABLE)
        return {
            "ok": False,
            "error_type": "agent_project_record_unreadable",
            "summary": (
                f"{unreadable} {_RECORD_FAILURE_WORDS[failure]}, so it is not the record of Agentic HIL projects it has "
                "to be; this project could not be recorded and no deny rule was written. Left untouched."
            ),
            "path": str(unreadable),
            "reason": failure,
            "write_path": str(path),
            **remediation_fields("agent_project_record_unreadable"),
        }
    absolute = absolute_without_symlinks(config_path)
    already = any(os.path.normcase(str(entry)) == os.path.normcase(str(absolute)) for entry in recorded)
    document = {"configurations": sorted(str(entry) for entry in ([*recorded] if already else [*recorded, absolute]))}
    try:
        # Selected inside the `try`, because a profile with no usable root at all
        # is the same answer to the caller as a root that refuses the write, and
        # the refusal it raises is the one that names which spelling it compared
        # against. Until it answers, the location this reports is the reader's,
        # which is where the record would have been.
        path = _external_project_record_target()
        if already and _record_holds(path, document["configurations"]):
            return None
        secure_atomic_write_text(path, json.dumps(document, indent=2) + "\n")
    except (OSError, ConfigError) as error:
        if already:
            # Preserve this project's record while reconciling the entries from alternate paths.
            return None
        return {
            "ok": False,
            "error_type": "agent_project_record_unwritable",
            "summary": f"{path} could not be written ({error}), so this project could not be recorded and no deny rule was written.",
            "path": str(path),
            **remediation_fields("agent_project_record_unwritable"),
        }
    return None


def _configured_state_root(config_path: Path) -> Path | None:
    """Return the state root named by a readable project configuration."""
    try:
        document = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    value = document.get("state_root") if isinstance(document, dict) else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        requested = Path(value).expanduser()
    except (OSError, ValueError, RuntimeError):
        return None
    # The loader refuses a relative one, so a document carrying one names no tree
    # that could have produced a rule, and resolving it here against this
    # process's working directory would invent one.
    return absolute_without_symlinks(requested) if requested.is_absolute() else None


def _abandoned_claude_code_deny_rule(rule: str, wanted: set[str] | None) -> bool:
    """Find a managed deny rule no remaining configuration needs."""
    if wanted is None:
        return False
    tree = _tool_written_deny_tree(rule)
    return tree is not None and tree not in wanted


_OPENCODE_UNRESTRICTED = "Agentic HIL writes no write restriction for opencode; whether its file tools may reach the authoritative config and state root is the operator's to set, in ~/.config/opencode/opencode.json."


def _stale_opencode_deny_patterns(config_path: Path, state_root: Path) -> set[str]:
    """Find older absolute edit patterns that can safely be replaced."""
    return set(_protected_write_globs(config_path, state_root))


def restrict_agent_write_access(agent_id: str, config_path: Path, state_root: Path) -> JsonObject:
    """Protect config and state from agent writes while preserving user settings and rules other projects still
    need.
    """
    path = _agent_permission_config_path(agent_id)
    if path is None:
        return {
            "ok": True,
            "mode": "sandboxed-by-the-agent",
            "summary": "Codex sandboxes model-generated shell commands and leaves MCP servers outside that sandbox, so its own policy already refuses this write.",
        }
    document = _load_json_object(path)
    if document is None:
        return {"ok": False, "error_type": "agent_permissions_unreadable", "summary": f"{path} is not a JSON object; left untouched.", "path": str(path), **remediation_fields("agent_permissions_unreadable")}

    removed: list[str] = []
    if agent_id == "claude-code":
        # Documented to merge across scopes rather than override, so adding
        # rules never removes the operator's own.
        permissions = document.setdefault("permissions", {})
        if not isinstance(permissions, dict):
            return {"ok": False, "error_type": "agent_permissions_unreadable", "summary": f"{path} has a non-object permissions entry; left untouched.", "path": str(path), **remediation_fields("agent_permissions_unreadable")}
        deny = permissions.setdefault("deny", [])
        if not isinstance(deny, list):
            return {"ok": False, "error_type": "agent_permissions_unreadable", "summary": f"{path} has a non-list deny entry; left untouched.", "path": str(path), **remediation_fields("agent_permissions_unreadable")}
        if not _configuration_the_projects_walk_finds(config_path):
            unrecorded = _record_external_configuration(config_path)
            if unrecorded is not None:
                return unrecorded
        superseded = _superseded_claude_code_deny_rules(config_path, state_root)
        wanted = _protected_trees_still_wanted(config_path, state_root)
        # `isinstance` first: the list belongs to another program, and an entry
        # that is not a string is not a rule anybody wrote here. Membership of a
        # set is also where an unhashable one raised `TypeError` out of a
        # hand-edited file.
        removed = [rule for rule in deny if isinstance(rule, str) and (rule in superseded or _abandoned_claude_code_deny_rule(rule, wanted))]
        if removed:
            taken_back = set(removed)
            deny = permissions["deny"] = [rule for rule in deny if rule not in taken_back]
        # `Edit`, `//`-anchored, and nothing else. See _claude_code_deny_patterns.
        added = [f"Edit({pattern})" for pattern in _claude_code_deny_patterns(config_path, state_root) if f"Edit({pattern})" not in deny]
        deny.extend(added)
    else:
        # opencode gets no restriction written for it, on purpose. What it does
        # get is the removal of the absolute patterns earlier releases left,
        # which protect nothing. See `_stale_opencode_deny_patterns`.
        added = []
        permission = document.get("permission")
        existing = permission.get("edit") if isinstance(permission, dict) else None
        if isinstance(existing, dict):
            stale = _stale_opencode_deny_patterns(config_path, state_root)
            removed = [pattern for pattern, action in existing.items() if pattern in stale and action == "deny"]
            for pattern in removed:
                del existing[pattern]
    mode = "tool-permissions" if agent_id == "claude-code" else "operator-managed"
    settled = "The agent already refuses to write the policy files." if agent_id == "claude-code" else _OPENCODE_UNRESTRICTED
    if not added and not removed:
        return {"ok": True, "mode": mode, "summary": settled, "path": str(path), "added": [], "removed": []}
    # Not sorted, so an operator's own file comes back in the order they wrote it,
    # which for opencode is also the order its rules are evaluated in.
    secure_atomic_write_text(path, json.dumps(document, indent=2) + "\n")
    # On the agent rather than on `added`: since #206 a claude-code run that takes
    # back a rule for a tree no configuration names any more has nothing left to
    # add, and reading that as the opencode case reported the opposite of what it
    # had just done.
    if agent_id == "claude-code":
        summary = f"{agent_id} will refuse its own write tools on the authoritative config and state root."
        if removed:
            summary += " Deny rules an earlier setup wrote that this one replaces or no longer needs were dropped."
    else:
        summary = f"{_OPENCODE_UNRESTRICTED} The inert deny patterns an earlier setup wrote were dropped."
    return {"ok": True, "mode": mode, "summary": summary, "path": str(path), "added": added, "removed": removed}


def register_agent_mcp(agent: str | None = None, force: bool = False, *, command: str | None = None, _locked: bool = False) -> JsonObject:
    """Register the user-level MCP server for the selected agent."""
    requested = agent or "claude-code"
    resolved = resolve_skill_agent(requested)
    agent_id = resolved.id if resolved else normalize_agent(requested)
    if agent_id not in MCP_CONFIG_WRITERS:
        return {"ok": False, "error_type": "unsupported_agent", "summary": "Agentic HIL does not know this agent's MCP config format.", "agent": agent_id, "allowed_agents": supported_skill_agents(), **remediation_fields("unsupported_agent")}
    command = mcp_server_command() if command is None else _vetted_mcp_command(command)
    if not _locked:
        with secure_user_file_lock(_agent_mcp_config_path(agent_id)):
            return register_agent_mcp(agent, force, command=command, _locked=True)
    return MCP_CONFIG_WRITERS[agent_id](command, force)


def _parse_toml(text: str) -> tuple[dict | None, str | None]:
    if not text.strip():
        return {}, None
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        try:
            import tomli as tomllib  # type: ignore[import-not-found,no-redef]
        except ImportError:
            return None, "Python 3.10 needs the optional 'tomli' package to merge an existing Codex config safely."
    try:
        loaded = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        return None, str(error)
    return loaded if isinstance(loaded, dict) else None, None


def _existing_command_field(entry: object) -> JsonObject:
    """Describe an existing launch command when its registration conflicts with ours."""
    configured = entry.get("command") if isinstance(entry, dict) else None
    if isinstance(configured, str) or (isinstance(configured, list) and all(isinstance(item, str) for item in configured)):
        return {"existing_command": configured}
    return {}


def _register_codex_mcp(command: str, force: bool) -> JsonObject:
    path = _agent_mcp_config_path("codex")
    block = "\n".join(
        [
            AGENTIC_HIL_MCP_START,
            "[mcp_servers.agentic-hil]",
            f"command = {json.dumps(command)}",
            'args = ["mcp-stdio"]',
            "enabled = true",
            AGENTIC_HIL_MCP_END,
        ]
    )
    existing = secure_optional_read_text(path) or ""
    parsed, parse_error = _parse_toml(existing)
    if parsed is None:
        return {"ok": False, "error_type": "agent_mcp_config_invalid", "agent": "codex", "path": str(path), "summary": "Existing Codex config.toml is not valid TOML or cannot be parsed safely; left untouched.", "parse_error": parse_error, **remediation_fields("agent_mcp_config_invalid")}
    start_count = existing.count(AGENTIC_HIL_MCP_START)
    end_count = existing.count(AGENTIC_HIL_MCP_END)
    if start_count != end_count or start_count > 1:
        return {"ok": False, "error_type": "agent_mcp_config_invalid", "agent": "codex", "path": str(path), "summary": "Codex config.toml contains malformed or duplicate Agentic HIL managed markers; left untouched.", **remediation_fields("agent_mcp_config_invalid")}
    has_managed = start_count == 1
    servers = parsed.get("mcp_servers", {})
    entry = servers.get("agentic-hil") if isinstance(servers, dict) else None
    desired_entry = {"command": command, "args": ["mcp-stdio"], "enabled": True}
    if not has_managed and entry is not None:
        return {"ok": False, "error_type": "mcp_config_conflict", "agent": "codex", "format": "codex-toml", "path": str(path), **_existing_command_field(entry), "summary": "An unmanaged Codex agentic-hil MCP entry already exists; left untouched.", "next_step": CONFLICT_NEXT_STEP, **remediation_fields("mcp_config_conflict")}
    if has_managed and not isinstance(entry, dict):
        return {"ok": False, "error_type": "agent_mcp_config_invalid", "agent": "codex", "format": "codex-toml", "path": str(path), "summary": "The Agentic HIL managed markers do not contain an agentic-hil MCP table; left untouched.", **remediation_fields("agent_mcp_config_invalid")}
    if has_managed and entry == desired_entry:
        return {"ok": True, "skipped": True, "agent": "codex", "format": "codex-toml", "path": str(path), "summary": "Codex MCP entry already registered with the trusted launcher."}
    if has_managed:
        pattern = re.compile(re.escape(AGENTIC_HIL_MCP_START) + r"[\s\S]*?" + re.escape(AGENTIC_HIL_MCP_END))
        next_text = pattern.sub(lambda _match: block, existing)
    else:
        trimmed = existing.rstrip()
        separator = "\n\n" if trimmed else ""
        next_text = f"{trimmed}{separator}{block}\n"
    next_parsed, next_parse_error = _parse_toml(next_text)
    if next_parsed is None:
        return {"ok": False, "error_type": "agent_mcp_config_invalid", "agent": "codex", "path": str(path), "summary": "Generated Codex config.toml failed TOML validation; existing config was left untouched.", "parse_error": next_parse_error, **remediation_fields("agent_mcp_config_invalid")}
    secure_atomic_write_text(path, next_text)
    return {"ok": True, "agent": "codex", "format": "codex-toml", "path": str(path), "migrated": has_managed, "summary": "Registered agentic-hil MCP server in the Codex user config.toml."}


def _replaceable_agentic_hil_command(configured: object) -> bool:
    """Recognize a stale launcher owned by this installation before replacing it."""
    if not isinstance(configured, str):
        return False
    path = Path(configured).expanduser()
    if not path.is_absolute():
        return False
    with suppress(OSError, ValueError):
        workspace = _workspace_boundary()
        if workspace is not None and is_path_within_frozen(path, workspace):
            return True
    try:
        _vetted_mcp_command(str(path))
    except (ConfigError, OSError, ValueError):
        return False
    return True


def _claude_mcp_entry_kind(entry: object, desired: JsonObject) -> str | None:
    if entry == desired:
        return "current"
    legacy_entries = (
        {"type": "stdio", "command": "agentic-hil", "args": ["mcp-stdio"]},
        {"command": "uvx", "args": ["--from", "agentic-hil", "agentic-hil", "mcp-stdio"]},
        {"type": "stdio", "command": "uvx", "args": ["--from", "agentic-hil", "agentic-hil", "mcp-stdio"]},
    )
    if entry in legacy_entries:
        return "legacy"
    if (
        isinstance(entry, dict)
        and set(entry) == {"type", "command", "args"}
        and entry.get("type") == "stdio"
        and entry.get("args") == ["mcp-stdio"]
        and _replaceable_agentic_hil_command(entry.get("command"))
    ):
        return "managed"
    return None


def _opencode_mcp_entry_kind(entry: object, desired: JsonObject) -> str | None:
    if entry == desired:
        return "current"
    legacy_commands = (
        ["agentic-hil", "mcp-stdio"],
        ["uvx", "--from", "agentic-hil", "agentic-hil", "mcp-stdio"],
    )
    if entry in ({"type": "local", "command": value, "enabled": True} for value in legacy_commands):
        return "legacy"
    if isinstance(entry, dict) and set(entry) == {"type", "command", "enabled"} and entry.get("type") == "local" and entry.get("enabled") is True:
        configured = entry.get("command")
        if isinstance(configured, list) and len(configured) == 2 and configured[1] == "mcp-stdio" and _replaceable_agentic_hil_command(configured[0]):
            return "managed"
    return None


def _register_opencode_mcp(command: str, force: bool) -> JsonObject:
    path = _agent_mcp_config_path("opencode")
    data = _load_json_object(path)
    if data is None:
        return {"ok": False, "error_type": "agent_mcp_config_invalid", "agent": "opencode", "path": str(path), "summary": "Existing opencode.json is not valid JSON; left untouched.", **remediation_fields("agent_mcp_config_invalid")}
    servers = data.setdefault("mcp", {})
    if not isinstance(servers, dict):
        return {"ok": False, "error_type": "agent_mcp_config_invalid", "agent": "opencode", "path": str(path), "summary": "Existing opencode.json 'mcp' is not an object; left untouched.", **remediation_fields("agent_mcp_config_invalid")}
    desired_entry: JsonObject = {"type": "local", "command": [command, "mcp-stdio"], "enabled": True}
    existing_entry = servers.get("agentic-hil")
    kind = _opencode_mcp_entry_kind(existing_entry, desired_entry) if "agentic-hil" in servers else None
    if "agentic-hil" in servers and kind is None:
        return {"ok": False, "error_type": "mcp_config_conflict", "agent": "opencode", "format": "opencode-json", "path": str(path), **_existing_command_field(existing_entry), "summary": "An unmanaged opencode agentic-hil MCP entry already exists; left untouched.", "next_step": CONFLICT_NEXT_STEP, **remediation_fields("mcp_config_conflict")}
    if kind == "current":
        return {"ok": True, "skipped": True, "agent": "opencode", "format": "opencode-json", "path": str(path), "summary": "opencode MCP entry already registered."}
    data.setdefault("$schema", "https://opencode.ai/config.json")
    servers["agentic-hil"] = desired_entry
    secure_atomic_write_text(path, json.dumps(data, indent=2) + "\n")
    return {"ok": True, "agent": "opencode", "format": "opencode-json", "path": str(path), "migrated": kind in {"legacy", "managed"}, "summary": "Registered agentic-hil MCP server in the opencode user config."}


def _register_claude_mcp(command: str, force: bool) -> JsonObject:
    path = _agent_mcp_config_path("claude-code")
    data = _load_json_object(path)
    if data is None:
        return {"ok": False, "error_type": "agent_mcp_config_invalid", "agent": "claude-code", "path": str(path), "summary": "Existing ~/.claude.json is not valid JSON; left untouched.", **remediation_fields("agent_mcp_config_invalid")}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        return {"ok": False, "error_type": "agent_mcp_config_invalid", "agent": "claude-code", "path": str(path), "summary": "Existing ~/.claude.json 'mcpServers' is not an object; left untouched.", **remediation_fields("agent_mcp_config_invalid")}
    desired_entry: JsonObject = {"type": "stdio", "command": command, "args": ["mcp-stdio"]}
    existing_entry = servers.get("agentic-hil")
    kind = _claude_mcp_entry_kind(existing_entry, desired_entry) if "agentic-hil" in servers else None
    if "agentic-hil" in servers and kind is None:
        return {"ok": False, "error_type": "mcp_config_conflict", "agent": "claude-code", "format": "claude-user", "method": "file", "path": str(path), **_existing_command_field(existing_entry), "summary": "An unmanaged Claude agentic-hil MCP entry already exists; left untouched.", "next_step": CONFLICT_NEXT_STEP, **remediation_fields("mcp_config_conflict")}
    if kind == "current":
        return {"ok": True, "skipped": True, "agent": "claude-code", "format": "claude-user", "method": "file", "path": str(path), "summary": "Claude MCP entry already registered."}
    servers["agentic-hil"] = desired_entry
    secure_atomic_write_text(path, json.dumps(data, indent=2) + "\n")
    return {"ok": True, "agent": "claude-code", "format": "claude-user", "method": "file", "path": str(path), "migrated": kind in {"legacy", "managed"}, "summary": "Registered agentic-hil MCP server in ~/.claude.json (user scope)."}


# The agents `register_agent_mcp` registers with, each by the function that
# writes its MCP config. The check and the dispatch both read this one table, so
# an agent that passes the check is an agent there is a writer for. Its keys are
# the agents of `KNOWN_AGENTS`, which tests/test_agentic_hil.py holds them to.
MCP_CONFIG_WRITERS: dict[str, Callable[[str, bool], JsonObject]] = {
    "opencode": _register_opencode_mcp,
    "claude-code": _register_claude_mcp,
    "codex": _register_codex_mcp,
}


def _load_json_object(path: Path) -> dict | None:
    """Return an empty mapping for a missing file and None for an unreadable or malformed one."""
    try:
        text = secure_optional_read_text(path)
    except UnicodeDecodeError:
        return None
    if text is None:
        return {}

    def unique_object(pairs: list[tuple[str, object]]) -> dict:
        loaded: dict[str, object] = {}
        for key, value in pairs:
            if key in loaded:
                raise ValueError(f"duplicate JSON object key: {key}")
            loaded[key] = value
        return loaded

    try:
        loaded = json.loads(text or "{}", object_pairs_hook=unique_object)
    except (json.JSONDecodeError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _doctor_probe_check(config: AgenticHILConfig, debugger_id: str) -> tuple[JsonObject, JsonObject]:
    """Run debugger_info and the target-support check against one named probe.

    Both use the one service, so the toolchain is resolved once and neither
    check touches the hardware: target support is a question about what this
    host's toolchain resolves, not about what is plugged in.
    """
    service = AgenticHILToolService(bind_debugger(config, debugger_id), frontend="doctor")
    primary_error: BaseException | None = None
    support: JsonObject = {"ok": True, "tool": "debugger_target_support", "status": "undetermined", "undetermined_reason": "the debugger check did not complete."}
    try:
        result = service.call("debugger_info")
        support = _doctor_target_support(service)
    except BaseException as error:
        primary_error = error
        result = {"ok": False, "tool": "debugger_info", "summary": "Debugger check raised an exception.", "backend_error": str(error)}
    try:
        service.close()
    except BaseException as cleanup_error:
        if primary_error is None:
            raise
        primary_error.args = (*primary_error.args, f"Cleanup error: {cleanup_error}")
    if primary_error is not None:
        raise primary_error
    return result, support


def _doctor_target_support(service: AgenticHILToolService) -> JsonObject:
    """Ask the bound backend whether it resolves the configured target type.

    A backend that raises here has told us nothing, so the answer is
    "undetermined" and not a failure. `doctor` going red decides whether
    `setup` rolls back, and a host that simply has no CMSIS pack cache yet
    must not look like a broken configuration.
    """
    try:
        # Broad on purpose: a diagnostic must never become the failure it reports.
        support = service.backend.target_support()
    except Exception as error:
        return {"ok": True, "tool": "debugger_target_support", "status": "undetermined", "undetermined_reason": f"the target-support check raised {type(error).__name__}: {error}"}
    return support if isinstance(support, dict) else {"ok": True, "tool": "debugger_target_support", "status": "undetermined", "undetermined_reason": "the backend returned no target-support report."}


def config_reload(config_path: str | None = None) -> JsonObject:
    """Preview the description an MCP reload would adopt and identify settings that need a restart."""
    try:
        config = load_cli_authoritative_config(config_path)
    except ConfigError as error:
        return {"tool": PROJECT_CONFIG_RELOAD, **error.to_dict(), "scope": "preview"}
    # Both sides of the merge are this file, because that is what a command line
    # has: the reload runs, finds the description it already holds, and reports
    # the split. It is the split that is being asked for.
    _, result = reload_description(config)
    if result.get("ok") is not True:
        return {**result, "scope": "preview"}
    return {
        **result,
        "scope": "preview",
        "summary": (
            "This configuration loads. A running MCP server calling `project_config_reload_description` would take the "
            f"{len(RELOADED_SECTIONS)} device sections below from it and would leave every other section, and every "
            "permission in it, for a restart. Nothing was changed here: a command line reads this file fresh on every "
            "run and has no loaded description to replace."
        ),
        "would_reload": {section: _section_preview(config, section) for section in RELOADED_SECTIONS},
        "next_steps": [
            "Ask the agent to call `project_config_reload_description` if a device below is the one you just wrote.",
            "A permission you changed is not in that call's scope. Restart the MCP server for it: the agent host's "
            "server for this workspace, not this command line.",
            f"Sections a reload leaves alone: {', '.join(section for section, _ in NOT_RELOADED_SECTIONS)}.",
        ],
    }


def _doctor_debugger_scripts(entry: DebuggerConfig) -> JsonObject:
    """Describe the role of each OpenOCD script field."""
    report: JsonObject = {}
    for field, value in (("interface_cfg", entry.interface_cfg), ("target_cfg", entry.target_cfg)):
        kind = openocd_script_kind(value)
        detail: JsonObject = {"value": value, "kind": kind}
        if kind == OPENOCD_SCRIPT_SEARCH_NAME:
            detail["resolved_by"] = "openocd"
            detail["note"] = "An OpenOCD search name, resolved against OpenOCD's own script path when it runs. It does not name a file on this host and does not have to exist here."
        else:
            detail["exists"] = Path(value).is_file()
        report[field] = detail
    return report


def _section_preview(config: AgenticHILConfig, section: str) -> object:
    if section == "target":
        return asdict(config.target)
    return sorted(getattr(config, section))


def _doctor_state_root(config: AgenticHILConfig) -> JsonObject:
    """Check whether the state root can be used before any attempt to drive hardware."""
    root = Path(config.state_root)
    try:
        writable_stable_directory(root, field="state_root", config_path=config.config_path)
    except ConfigError as error:
        refusal = error.to_dict()
        return {
            **refusal,
            "field": "state_root",
            "path": str(root),
            "summary": f"{error.summary} The audit trail, the leases and the reports are all written under this root, so no hardware action can be recorded and every plan is refused at its first step with `audit_unavailable`. `{CONFIG_REOPEN_COMMAND}` rewrites the configuration with a state root this profile accepts.",
        }
    return {"ok": True, "field": "state_root", "path": str(root), "summary": "The configured state root accepts the writes every hardware action is recorded by."}


def _doctor_report_state(config: AgenticHILConfig) -> JsonObject:
    """Check whether the saved report state can be read."""
    path = report_state_path(config)
    try:
        read_report_state(config)
    except ConfigError as error:
        if error.error_type != "report_state_damaged":
            raise
        return {
            **error.to_dict(),
            "path": path,
            "summary": f"{error.summary} It is {path}; `agentic-hil report-state-repair` moves it aside, every byte kept, and starts a fresh one.",
        }
    except (OSError, ValueError):
        # Access to the file, not its content: the hardware call that meets it
        # names the fault, and the write check on the root has already passed.
        pass
    return {"ok": True, "path": path, "summary": "This project's report state reads, or none has been written yet."}


def _doctor_device_locks() -> JsonObject:
    """Report the lock directory and whether this account can use it."""
    try:
        machine = machine_device_lock_root()
    except ConfigError as error:
        return {**error.to_dict(), "ok": False, "root": "machine"}
    if machine is not None:
        return {
            "ok": True,
            "root": "machine",
            "path": str(machine),
            "summary": f"Device locks are taken in the machine directory {machine}, shared by every account in its group.",
        }
    home = Path(os.path.expanduser("~")) / BENCH_ROOT_NAME / DEVICE_LOCK_DIRECTORY_NAME
    summary = f"Device locks are taken in this account's {home}; another account on this machine does not see them."
    if os.name == "nt":
        # On Windows every hold is also a machine-wide named pipe (#885).
        summary = (
            f"Device locks are taken in this account's {home} and, from this version on, also held through a "
            "machine-wide named pipe, so every account and session on this machine sees a hold."
        )
    return {
        "ok": True,
        "root": "home",
        "path": str(home),
        "summary": summary,
    }


def _adopt_reads_board_instruction(config: AgenticHILConfig) -> str:
    """Build the adoption instruction for the configured debugger."""
    debuggers = sorted(config.debuggers)
    if len(debuggers) == 1:
        return (
            f"With the board attached, `{ADOPT_HARDWARE_COMMAND} --debugger {debuggers[0]}` reads it and fills the "
            "identity keys still unset in the declared entries -- `target.controller` among them -- from the attached "
            "hardware, and leaves everything a person has set alone."
        )
    if debuggers:
        return (
            f"With the board attached, name which configured probe it is and run `{ADOPT_HARDWARE_COMMAND} --debugger "
            f"<name>` (this project declares several: {', '.join(debuggers)}); it reads the board and fills the identity "
            "keys still unset in the declared entries, `target.controller` among them, and leaves everything a person "
            "has set alone."
        )
    return (
        "This project declares no debugger, so `adopt-hardware` cannot read the board to fill `target.controller`; set "
        "it by hand to the part the board actually is."
    )


def _bench_binding_next_step(config: AgenticHILConfig, unbound: list[JsonObject], placeholders: list[JsonObject]) -> str:
    """Explain how to bind each unbound device the configuration declares."""
    runners = {"debuggers": DebuggerRunner, "com_ports": UartRunner}
    steps: list[str] = []
    for entry in unbound:
        runner = runners.get(str(entry.get("field")))
        if runner is None:
            continue
        for name in entry.get("entries", []):
            steps.append(runner.entry_fill_step(config, str(name)))
    if not unbound and placeholders:
        steps.append(_adopt_reads_board_instruction(config))
    # And the other way back, for a file that predates the project's own profile:
    # `init --force` rewrites the whole file -- every narrowed permission included
    # -- from the profile and the hardware it finds, which is a bigger hammer than
    # filling the unset identity keys and is named as exactly that.
    steps.append(
        f"Where the file was written before the project had a profile at all, `{CONFIG_REOPEN_COMMAND}` writes it again "
        "from the project profile and the hardware it finds; that one replaces the whole file, every narrowed "
        "permission included."
    )
    return " ".join(steps)


def _doctor_bench_binding(config: AgenticHILConfig) -> JsonObject:
    """Check whether declared devices have usable bindings and report which can still be adopted."""
    unbound: list[JsonObject] = []
    # `debugger_is_placeholder`, not `debugger_drives_hardware`: the second
    # also reads the permissions, and a bench narrowed to nothing is a policy
    # decision rather than an unbound device. The question here is only
    # whether this entry has a toolchain and an identity behind it. Asked of each
    # entry, so a placeholder beside a real probe is still reported.
    placeholder_debuggers = sorted(name for name, entry in config.debuggers.items() if debugger_is_placeholder(entry))
    if placeholder_debuggers:
        unbound.append({
            "field": "debuggers",
            "entries": placeholder_debuggers,
            "summary": (
                f"{len(placeholder_debuggers)} declared debugger(s) name no toolchain, so nothing can flash, reset, "
                "probe or open a debug session on them: " + ", ".join(f"debuggers.{name}.executable" for name in placeholder_debuggers)
            ),
        })
    unbound_ports = sorted(port_id for port_id, port in config.com_ports.items() if com_port_is_unbound(port))
    if unbound_ports:
        unbound.append({
            "field": "com_ports",
            "entries": unbound_ports,
            "summary": (
                f"{len(unbound_ports)} declared COM port(s) name no device, so every plan step and every COM tool call "
                "that opens one is refused `com_port_not_bound`: " + ", ".join(f"com_ports.{port_id}.device" for port_id in unbound_ports)
            ),
        })
    # A controller name is descriptive. Use device identity to decide whether the bench is bound.
    placeholders: list[JsonObject] = []
    if is_unset(config.target.controller, "target", "controller"):
        placeholders.append({
            "field": "target.controller",
            "value": config.target.controller,
            "summary": f"`target.controller` is still the placeholder ({config.target.controller}), so this file does not say what part the bench is. Nothing is refused for it.",
        })
    if not unbound and not placeholders:
        return {"ok": True, "field": "bench_binding", "unbound": [], "placeholders": [], "summary": "Every device this configuration declares names the hardware behind it."}
    # A partially bound bench can still run plans on the devices already bound.
    can_run_a_plan = (
        any(not debugger_is_placeholder(entry) for entry in config.debuggers.values())
        or any(not com_port_is_unbound(port) for port in config.com_ports.values())
        or bool(config.can_buses)
    )
    stated = [*(str(entry["summary"]) for entry in unbound), *(str(entry["summary"]) for entry in placeholders)]
    if not unbound:
        lead = "This configuration still carries what `init` writes when nothing is attached: "
    elif not can_run_a_plan:
        lead = "This configuration describes a bench that is not bound to hardware, so no test plan can run against it yet: "
    else:
        lead = "This configuration describes a bench with a device that is not bound to hardware: "
    return {
        # The verdict is about devices, and only about devices: a placeholder in
        # the description is reported without deciding anything.
        "ok": not unbound,
        "field": "bench_binding",
        "unbound": unbound,
        "placeholders": placeholders,
        "summary": lead + " ".join(stated),
        "next_step": _bench_binding_next_step(config, unbound, placeholders),
    }


@contextmanager
def bench_server(config: AgenticHILConfig, *, settings: httpapi.ServerSettings | None = None) -> Iterator[ThreadingHTTPServer]:
    """Open the configured bench server listener for the lifetime of the context."""
    if settings is None:
        settings = httpapi.load_server_settings(config)
    if settings is None:
        raise httpapi.JobServiceError(
            "server_not_configured",
            f"No server block in {config.config_path}; without one the bench serves no jobs and nothing else changes.",
            {"config_path": config.config_path},
        )
    httpserver.validate_listen_address(settings)
    tls = httpserver.server_tls_context(settings)
    users_path = serverusers.users_file_path(config)
    with httpapi.open_job_service(config, settings) as service, benchview.BenchView(config, settings, activity=service.device_activity) as view:
        server = httpserver.create_http_server(
            settings, service, bench=view, bench_reads=benchview.McpBenchView(view, service), tls=tls,
            users=serverusers.UsersFile(users_path),
        )
        try:
            yield server
        finally:
            server.server_close()


def serve(config_path: str | None = None) -> int:
    """Run the bench server on the configured listener until it is interrupted."""
    config = load_cli_authoritative_config(config_path)
    with bench_server(config) as server:
        warning = httpserver.server_lock_warning()
        try:
            if warning:
                print(f"Warning: {warning}", file=sys.stderr)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def server_token_add(user: str, *, json_requested: bool = False) -> int:
    """Issue `user` a bearer token in the bench's users file, and show the token once, after it is saved (#1058).

    This prints its own document rather than handing one to `emit_result`: redaction would hide the very token
    it exists to show, and the bench keeps only the digest, so this is the one place it is ever shown."""
    config = load_cli_authoritative_config(None)
    token, replaced = serverusers.add_token(config, user)
    if human_readable_output("server", json_requested=json_requested):
        verb = "Replaced the token of" if replaced else "Issued a token to"
        print(f"{verb} {user}. The bench keeps only its SHA-256 digest, so this is the only time the token is shown:")
        print(token)
        print("Give it to the user as AGENTIC_HIL_BENCH_TOKEN, where the client reads it. Any earlier token of this user no longer works.")
    else:
        print(json.dumps({"ok": True, "tool": "server_token_add", "user": user, "replaced": replaced, "token": token}, ensure_ascii=True))
    return 0


def doctor(config_path: str | None = None) -> JsonObject:
    try:
        config = load_cli_authoritative_config(config_path)
    except ConfigError as error:
        result = error.to_dict()
        result["tool"] = "agentic_hil_doctor"
        # Without a configuration too: `init` takes device locks, so an account
        # the machine directory refuses is refused there, and doctor is where
        # that refusal's remediation sends it (#777).
        device_locks_check = _doctor_device_locks()
        if device_locks_check.get("ok") is not True:
            result["device_locks"] = device_locks_check
            result["summary"] = f"{result['summary']} {device_locks_check['summary']}"
        return result
    state_root_check = _doctor_state_root(config)
    binding_check = _doctor_bench_binding(config)
    device_locks_check = _doctor_device_locks()
    # Probe only the configured backends doctor can resolve. Report permission-disabled checks distinctly.
    probed = {name: _doctor_probe_check(config, name) for name, entry in config.debuggers.items() if debugger_drives_hardware(config, entry)}
    checks = {name: result for name, (result, _) in probed.items()}
    target_support = {name: support for name, (_, support) in probed.items()}
    checked = [result for result in checks.values() if result.get("skipped") is not True]
    # Check access to each known device once without using it.
    probe_access_checks = {
        name: verdict
        for name, entry in ((name, config.debuggers[name]) for name in probed)
        if (verdict := probe_access(entry.probe_id, opens_an_stlink=backend_opens_an_stlink(entry.type, entry.interface_cfg))) is not None
    }
    port_access_checks = {
        port_id: verdict
        for port_id, port in config.com_ports.items()
        if not com_port_is_unbound(port) and (verdict := port_access(port.device)) is not None
    }
    denied_access = [check for check in (*probe_access_checks.values(), *port_access_checks.values()) if check.get("ok") is not True]
    debugger_info = next(iter(checks.values()), None) or {
        "ok": True,
        "tool": "debugger_info",
        "skipped": True,
        "summary": "Debugger check skipped: no configured debugger pins a toolchain, so there is nothing to check yet. A generated configuration already grants every permission it can, so what is missing is the toolchain, not a grant: set `debuggers.<name>.executable` to your OpenOCD, STM32CubeProgrammer or pyOCD binary, and for an esptool entry install the `esptool` extra beside Agentic HIL, which that entry finds by itself. For OpenOCD its two scripts are either OpenOCD's own script names, which it resolves itself, or absolute paths outside the workspace.",
    }
    # Only a definite negative is a failure. A target-support check that could
    # not run said nothing about this configuration, and reporting it as broken
    # would make `doctor` red (and `setup` roll back) on any host that has no
    # debugger toolchain installed yet.
    unsupported = sorted(name for name, support in target_support.items() if support.get("ok") is not True)
    undetermined = sorted(name for name, support in target_support.items() if support.get("status") == "undetermined")
    # The state root counts against the verdict, and it is the one check here
    # that decides whether *any* hardware action can happen: a probe that will
    # not answer breaks one debugger, and a state root the enforcer refuses
    # refuses the whole bench before it touches anything. A green doctor over
    # exactly that is what #387 was, and what let nine more commands run.
    state_root_ok = state_root_check.get("ok") is True
    # An unresolved neighbour incident can block this bench's declared devices.
    standing = standing_foreign_incidents(config, project_resource(config)) if state_root_ok else []
    # Only where the root is usable, for the same reason: its file is under it.
    report_state_check = _doctor_report_state(config) if state_root_ok else None
    # And the binding counts the same way, for the same reason: a file that
    # names no hardware refuses the first plan run against it, and a green
    # verdict over that is a newcomer being told to go ahead (#433).
    binding_ok = binding_check.get("ok") is True
    # Name the checks that determine the overall doctor result.
    unhealthy = [
        *(["debuggers"] if any(result.get("ok") is not True for result in checks.values()) else []),
        *(["target_support"] if unsupported else []),
        *([] if state_root_ok else ["state_root"]),
        *([DOCTOR_REPORT_STATE_FINDING] if report_state_check is not None and report_state_check.get("ok") is not True else []),
        *([] if binding_ok else [DOCTOR_UNBOUND_FINDING]),
        *([DOCTOR_STANDING_INCIDENT_FINDING] if standing else []),
        *([DOCTOR_DEVICE_ACCESS_FINDING] if denied_access else []),
        *([] if device_locks_check.get("ok") is True else [DOCTOR_DEVICE_LOCKS_FINDING]),
    ]
    all_ok = not unhealthy
    if not checked:
        summary = "Agentic HIL authoritative configuration loaded; debugger check skipped."
    elif all_ok:
        summary = f"Agentic HIL configuration loaded and {len(checked)} debugger(s) checked."
    else:
        failed = sorted(name for name, result in checks.items() if result.get("ok") is not True)
        parts = []
        if failed:
            parts.append(f"the debugger check failed for: {', '.join(failed)}")
        if unsupported:
            parts.append(f"the configured target_type is not resolvable for: {', '.join(unsupported)}")
        summary = f"Agentic HIL configuration loaded, but {'; and '.join(parts)}." if parts else "Agentic HIL configuration loaded."
    if not state_root_ok:
        # Compact here and complete under `state_root`: the headline has to carry
        # the verdict, the path and the repair, because that is what a person
        # reads before anything else and what a caller that keeps only `summary`
        # is left with. The enforcer's own sentence stays with the check.
        summary = (
            f"{summary} This bench cannot record a hardware action: the configured state_root {state_root_check.get('path')} is a root this "
            f"profile will not accept, so every plan is refused at its first step with `audit_unavailable`. `{CONFIG_REOPEN_COMMAND}` rewrites "
            "the configuration with a state root it does accept."
        )
    if report_state_check is not None and report_state_check.get("ok") is not True:
        summary = f"{summary} {report_state_check['summary']}"
    if device_locks_check.get("ok") is not True:
        # In the headline: every hardware call is refused over it, and the
        # sentence names the directory, what is wrong with it and the fix.
        summary = f"{summary} {device_locks_check['summary']}"
    if "next_step" in binding_check:
        summary = f"{summary} {binding_check['summary']} {binding_check['next_step']}"
    if undetermined:
        summary += f" Target support could not be determined here for: {', '.join(undetermined)}; that is unknown, not broken."
    if standing:
        # In the headline for the same reason the state root and the binding
        # are: a caller that keeps only `summary` is left with it, and what it
        # has to be told is that the next hardware call from this workspace is
        # refused by something no check above this one looks at.
        summary = f"{summary} {foreign_incident_sentence(standing)}"
    for sentence in dict.fromkeys(check["summary"] for check in denied_access):
        # In the headline for the same reason again, one sentence per node (two
        # debugger entries on one probe share it): the node, its group, and
        # whether logging in again is the whole remedy.
        summary = f"{summary} {sentence}"
    # Check for configuration drift again before reporting the verdict.
    status = {**config_status(config), "compare_with_running_server": RUNNING_SERVER_COMPARISON}
    report = with_config_status(
        {
            "ok": all_ok,
            "tool": "agentic_hil_doctor",
            "summary": summary,
        },
        status,
        prominent=True,
    )
    # Not a failure. A configuration whose devices are identified by a name the
    # host can reassign still works, and saying so is exactly why it is named
    # here rather than refused at load: `doctor` is where an operator looks
    # before a bench misbehaves, and the warning says what to run to fix it.
    identity_warnings = config_devices(config).warnings()
    missing_extras = missing_configured_extras(config)
    if missing_extras is not None:
        identity_warnings = [*identity_warnings, f"{missing_extras['summary']} Reinstall with: {missing_extras['reinstall_command']}"]
    if httpapi.load_server_settings(config) is not None and device_locks_check.get("ok") is True:
        server_warning = httpserver.server_lock_warning()
        if server_warning is not None:
            identity_warnings = [*identity_warnings, server_warning]
    if identity_warnings:
        report["warnings"] = identity_warnings
    # Read grants and narrowings from the configuration doctor loaded.
    granted = permission_summary(config)
    return {
        **report,
        "config_path": config.config_path,
        "state_root": state_root_check,
        **({"report_state": report_state_check} if report_state_check is not None else {}),
        # One field a script reads for the whole question, beside the one it
        # already reads for the state root: `bench_binding.ok` is false exactly
        # when this file names a device it does not identify, and `unbound`
        # names each of them with the key to fill in.
        "bench_binding": binding_check,
        # Where this account's device locks live, the machine directory or the
        # home directory, and whether the machine directory can be used (#777).
        "device_locks": device_locks_check,
        # Always present, empty on a healthy bench: which checks decided `ok`.
        # A caller that has to tell "this bench is broken" from "this bench is
        # not bound yet" reads this rather than diffing the sections itself.
        "unhealthy": unhealthy,
        # Always present, empty on a bench nobody else is holding: the
        # unresolved incidents of other projects on the devices this
        # configuration declares, with the resource, the incident id, what it is
        # held for, the owning workspace as a digest, and whether that
        # workspace's own policy would settle it without a signature.
        "standing_incidents": standing,
        **({"missing_extras": missing_extras} if missing_extras is not None else {}),
        "installation": _doctor_installation_report(),
        "mcp": _doctor_mcp_report(),
        "target": {"name": config.target.name, "controller": config.target.controller},
        "debuggers": {
            name: {
                "type": entry.type,
                "probe_id": entry.probe_id,
                "resource_id": entry.resource_id,
                "bound": name == config.debugger_id,
                "permissions": granted["debuggers"][name],
                **({"scripts": _doctor_debugger_scripts(entry)} if entry.type == "openocd" else {}),
                **({"check": checks[name]} if name in checks else {}),
                **({"target_support": target_support[name]} if name in target_support else {}),
                **({"device_access": probe_access_checks[name]} if name in probe_access_checks else {}),
            }
            for name, entry in config.debuggers.items()
        },
        "com_ports": {
            port_id: {
                "device": port.device,
                "baudrate": port.baudrate,
                "encoding": port.encoding,
                **port_identity_fields(config, port_id),
                "permissions": granted["com_ports"][port_id],
                **({"device_access": port_access_checks[port_id]} if port_id in port_access_checks else {}),
            }
            for port_id, port in config.com_ports.items()
        },
        "can_buses": {bus_id: {"adapter": bus.adapter, "channel": bus.channel, "bitrate": bus.bitrate, "fd": bus.fd, "permissions": granted["can_buses"][bus_id]} for bus_id, bus in config.can_buses.items()},
        "debugger": debugger_info,
    }


def _doctor_installation_report() -> JsonObject:
    """Where the code behind the hardware gate is actually loaded from.

    An editable installation copies nothing: it points at a source tree, so the
    code enforcing the policy can change without anyone reinstalling, and the
    operator has no version to hold on to. That is normal while developing this
    package and wrong for a bench, so it is reported rather than refused.
    """
    package_root = str(Path(__file__).resolve().parent)
    report: JsonObject = {"version": __version__, "package_path": package_root, "editable": False}
    try:
        from importlib.metadata import distribution

        origin = distribution("agentic-hil").read_text("direct_url.json")
    except Exception:
        return report
    if not origin:
        return report
    with suppress(ValueError):
        report["editable"] = bool(json.loads(origin).get("dir_info", {}).get("editable"))
    if report["editable"]:
        report["summary"] = (
            f"Agentic HIL runs editable from {package_root}. The code behind the hardware gate is whatever "
            "that directory holds at the time, so reinstall it from a release, a tag or a copied directory "
            "before anyone relies on this bench."
        )
    return report


def _doctor_mcp_report() -> JsonObject:
    """What to register as the MCP server, or why nothing may be registered yet.

    Reporting the bare name would name the one form registration refuses. `PATH`
    decides it afresh every session, so the program behind the hardware gate
    could change without anyone editing the registration. An operator who copies
    what doctor prints must get something registration accepts.
    """
    report: JsonObject = {"transport": "stdio", "args": ["mcp-stdio"]}
    try:
        command = mcp_server_command()
    except (ConfigError, OSError) as error:
        summary = error.summary if isinstance(error, ConfigError) else str(error)
        # The refusal already knows which candidates it looked at, where they
        # were, and what was wrong with each. Passing on the summary alone left
        # an operator with "no trusted executable was found" and no path to act
        # on: a refusal handed over without its reasons, which is the one thing
        # this project's error line does not do.
        details = error.details if isinstance(error, ConfigError) else {}
        rejected = details.get("rejected_candidates")
        return {
            **report,
            "command": None,
            "persistent": False,
            **({"rejected_candidates": rejected} if isinstance(rejected, list) else {}),
            "summary": f"No trusted persistent executable to register yet: {summary}",
        }
    return {
        **report,
        "command": command,
        "persistent": True,
        "summary": "Register this exact path with 'agentic-hil setup --agent <agent>'; a transient runner or a bare PATH name is not a registration.",
    }


def bootstrap_probe_listing() -> JsonObject:
    """List probes for an unconfigured project under bootstrap device locks."""
    listed = enumerate_attached_probes()
    result: JsonObject = {
        "ok": listed["ok"],
        "tool": "debugger_probes_list",
        "source": "bootstrap",
        # Whichever of bootstrap's two enumerations answered, not a fixed one:
        # on a host with no STM32CubeProgrammer the probes come out of the USB
        # serial inventory and the toolchain is OpenOCD, and a listing that said
        # `stlink` there would name a backend this host cannot run.
        "backend": listed.get("backend", BOOTSTRAP_BACKEND),
        **{key: value for key, value in listed.items() if key not in {"ok", "tool", "backend"}},
    }
    if listed["ok"]:
        # Partial enumeration cannot establish that an unlisted probe is absent.
        incomplete = result.get("complete") is False
        result["summary"] = (
            f"{len(listed['probes'])} connected debugger probe(s) read by bootstrap discovery from this host's USB "
            "serial inventory, which is not an authoritative count: it sees an ST-Link only through the virtual COM "
            "port a V2-1 or a V3 publishes, so a standalone ST-LINK/V2 -- or any probe with no VCP -- would not appear "
            "even if attached. This project has no authoritative configuration yet, so the fixed read-only setup "
            "commands answered and no configured debugger backend was involved. Read the ids off the probes or the "
            "adapter vendor's own tool for an authoritative count."
            if incomplete
            else (
                f"{len(listed['probes'])} connected debugger probe(s) detected by bootstrap discovery. This project has no "
                "authoritative configuration yet, so the fixed read-only setup commands answered and no configured "
                "debugger backend was involved."
            )
        )
    result["next_step"] = (
        "Write this project's configuration with `agentic-hil setup --agent <agent>` from its root. After that this "
        "command answers through the configured backend instead."
    )
    return result


def debugger_probes() -> JsonObject:
    """Enumerate probes on configured backends that permit probing. Keep partial inventory failures visible."""
    try:
        config = load_authoritative_config(Path.cwd())
    except ConfigError as error:
        if error.error_type != "config_file_not_found":
            raise
        return bootstrap_probe_listing()
    if config.debugger is not None:
        service = AgenticHILToolService(config)
        try:
            return service.call("debugger_probes_list")
        finally:
            service.close()
    if not config.debuggers:
        # Nothing is switched off here: nothing exists. Answer exactly as the
        # MCP surface does for the same config, so the two do not send an
        # operator hunting for a flag that has no entry to live on.
        return unbound_debugger_error("debugger_probes_list", config)
    granted = [name for name, entry in config.debuggers.items() if config.probe_allowed(entry)]
    if not granted:
        return {
            "ok": False,
            "tool": "debugger_probes_list",
            "error_type": "permission_denied",
            "summary": "No configured debugger grants allow_probe, so probe discovery is disabled by the authoritative config.",
            "configured_debuggers": sorted(config.debuggers),
        }
    results: JsonObject = {}
    picotool_listing: JsonObject | None = None
    for name in granted:
        if config.debuggers[name].type == "picotool" and picotool_listing is not None:
            continue
        service = AgenticHILToolService(bind_debugger(config, name))
        try:
            listing = service.call("debugger_probes_list")
        finally:
            service.close()
        if config.debuggers[name].type == "picotool":
            picotool_listing = listing
            rows = {row["debugger_id"]: {"ok": True, **row} for row in listing.get("probes", [])}
            results.update(rows or {name: listing})
        else:
            results[name] = listing
    failed = sorted(name for name, result in results.items() if not overall_success(result))
    picotool_failed = picotool_listing is not None and not overall_success(picotool_listing)
    # Keep incomplete backend inventories visible even when the child returned success.
    incomplete = sorted(name for name, result in results.items() if result.get("complete") is False)
    aggregate: JsonObject = {
        # `all`, not `any`: one probe answering must not report the run as
        # healthy while another failed, and the CLI exit code is derived from
        # this verdict alone.
        "ok": not failed and not picotool_failed,
        "tool": "debugger_probes_list",
        "debuggers": results,
        "summary": (
            f"Probe discovery failed for: {', '.join(failed)}."
            if failed
            else "The picotool listing did not complete successfully."
            if picotool_failed
            else f"Probe discovery ran for {len(results)} configured debugger(s), but at least one listing is not an "
            f"authoritative count of attached probes (`complete: false`): {', '.join(incomplete)}."
            if incomplete
            else f"Probe discovery ran for {len(results)} configured debugger(s)."
        ),
    }
    containment_results = list(results.values())
    if picotool_listing is not None:
        from agentic_hil.backends.picotool import PICOTOOL_LISTING_NOTICE

        aggregate["picotool_scope"] = PICOTOOL_LISTING_NOTICE
        containment_results.append(picotool_listing)
    # A containment marker on any probe has to reach the top level, or
    # overall_success() reads clean over a nested quarantine. `complete: false`
    # rides up the same way and for a different reason: it scores no verdict at
    # either level, and a caller reading only the aggregate still has to be able
    # to see that a VCP-less probe could sit beside the ones a child saw.
    for marker, unsafe in (("cleanup_required", True), ("quarantined", True), ("audit_ok", False), ("complete", False)):
        if any(result.get(marker) is unsafe for result in containment_results):
            aggregate[marker] = unsafe
    unsafe_effect = next((result.get("side_effect_status") for result in containment_results if result.get("side_effect_status") in {"unknown", "partial"}), None)
    if unsafe_effect is not None:
        aggregate["side_effect_status"] = unsafe_effect
    quarantine_id = next((result.get("quarantine_id") for result in containment_results if result.get("quarantine_id")), None)
    if quarantine_id is not None:
        aggregate["quarantine_id"] = quarantine_id
    return aggregate


def run_adapter_calls(calls: list[tuple[str, JsonObject]]) -> JsonObject:
    """Make the calls in order on one adapter session, up to the first that fails, and end the session whatever
    became of them.
    """
    adapter_id = calls[0][1]["adapter_id"]
    service = AgenticHILToolService(load_cli_authoritative_config(None), frontend="operator-cli")
    results: list[JsonObject] = []
    try:
        try:
            for tool, arguments in calls:
                results.append(service.call(tool, arguments))
                if not overall_success(results[-1]):
                    break
        finally:
            ending = service.call("adapter_output", {"adapter_id": adapter_id, "on": False, "release": True})
    finally:
        service.close()
    called, ended = overall_success(results[-1]), overall_success(ending)
    if called:
        summary = f"Made {len(results)} call(s) on adapter '{adapter_id}'."
    else:
        summary = f"Call {len(results)} of {len(calls)} on adapter '{adapter_id}', `{calls[len(results) - 1][0]}`, failed, and no later call was made."
    return {
        "ok": called and ended,
        "tool": "adapter_calls",
        "adapter_id": adapter_id,
        "summary": f"{summary} {'The session was ended.' if ended else 'Ending the session failed; read `ending`.'}",
        "results": results,
        "ending": ending,
    }


def load_cli_authoritative_config(config_path: str | None = None) -> AgenticHILConfig:
    workspace = Path.cwd().resolve()
    expected_path = Path(os.environ.get(CONFIG_ENV) or project_config_path(workspace)).expanduser().resolve()
    validate_legacy_config_selector(config_path, workspace, expected_path)
    return load_authoritative_config(workspace)


PLUGIN_LAUNCHER = "claude-code-plugin"


def _user_registration_beside_the_plugin(claude_code_plugin: bool) -> Path | None:
    """Find the user registration a Claude Code plugin launch can defer to."""
    if not claude_code_plugin:
        return None
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    try:
        if config_dir:
            path = _external_user_path(Path(config_dir) / ".claude.json", "MCP user configuration")
        else:
            path = _agent_mcp_config_path("claude-code")
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, ConfigError):
        return None
    servers = document.get("mcpServers") if isinstance(document, dict) else None
    registration = servers.get("agentic-hil") if isinstance(servers, dict) else None
    if not isinstance(registration, dict):
        return None
    if "command" in registration:
        command = registration["command"]
        return path if isinstance(command, str) and command and shutil.which(command) else None
    url = registration.get("url")
    return path if isinstance(url, str) and url else None


def _stand_down(registration: Path) -> int:
    """Explain on stderr why the plugin's server does not answer, and exit without taking the handshake."""
    document = {
        "ok": True,
        "deferred": True,
        "launch": PLUGIN_LAUNCHER,
        "registration": str(registration),
        "summary": "A user-level agentic-hil registration serves the tools, so the plugin's server stands down.",
    }
    print(json.dumps(document), file=sys.stderr, flush=True)
    return 0


def run_mcp_stdio(config_path: str | None = None, *, claude_code_plugin: bool = False) -> int:
    """Serve MCP for the current workspace, including discovery when it has no configuration."""
    registration = _user_registration_beside_the_plugin(claude_code_plugin)
    if registration is not None:
        return _stand_down(registration)
    try:
        config = load_cli_authoritative_config(config_path)
    except ConfigError as error:
        if error.error_type != "config_file_not_found":
            raise
        return run_stdio_server(
            None, tools=UnprovisionedToolService(Path.cwd().resolve(), claude_code_plugin=claude_code_plugin)
        )
    if not claude_code_plugin:
        return run_stdio_server(config)
    # Only the plugin's launch carries its marker into the tool service. Every other configured
    # start is served through the same call it has always made.
    return run_stdio_server(config, tools=AgenticHILToolService(config, frontend="mcp", claude_code_plugin=True))


def validate_legacy_config_selector(config_path: str | None, workspace: Path, expected_path: Path) -> None:
    if config_path is None:
        return
    selected = Path(config_path).expanduser()
    selected = (selected if selected.is_absolute() else workspace / selected).resolve()
    if selected != expected_path:
        raise ConfigError(
            "config_invalid",
            f"--config cannot select repository-controlled policy. Set {CONFIG_ENV} to an absolute external config path or remove --config.",
            {"selected_path": str(selected), "authoritative_path": str(expected_path)},
        )


def install_skill(agent: str | None = None, target: str | None = None, force: bool = False, *, _locked: bool = False) -> JsonObject:
    requested_agent = agent or "opencode"
    resolved_agent = resolve_skill_agent(requested_agent)
    if resolved_agent is None and target is None:
        return {"ok": False, "error_type": "unsupported_agent", "summary": "Agentic HIL does not know this agent's default skill directory. Provide --target to install anyway.", "agent": normalize_agent(requested_agent), "allowed_agents": supported_skill_agents(), **remediation_fields("unsupported_agent")}
    agent_id = resolved_agent.id if resolved_agent else normalize_agent(requested_agent)
    agent_name = resolved_agent.display_name if resolved_agent else agent_id
    source_path = bundled_skill_path()
    target_path = absolute_without_symlinks(Path(target or resolved_agent.default_target_path))  # type: ignore[union-attr]
    if target is None:
        target_path = _external_user_path(target_path, "Default agent skill")
    if not _locked:
        mutation_paths = [target_path]
        if resolved_agent is not None and resolved_agent.registration == "agents-md":
            mutation_paths.append(Path(skill_install_root(str(target_path))) / "AGENTS.md")
        with ExitStack() as locks:
            for path in sorted(mutation_paths, key=lambda item: os.path.normcase(str(item))):
                locks.enter_context(secure_user_file_lock(path))
            # The superseded skill is snapshotted for rollback but never locked:
            # its sidecar lock would keep the directory alive after the file goes.
            snapshots = _capture_file_snapshots([*mutation_paths, *legacy_skill_paths(target_path)])
            try:
                result = install_skill(agent, target, force, _locked=True)
            except BaseException as error:
                rollback_errors = _restore_file_snapshots(snapshots)
                if isinstance(error, ConfigError) and rollback_errors:
                    error.details["rollback_errors"] = rollback_errors
                raise
            if overall_success(result):
                return result
            rollback_errors = _restore_file_snapshots(snapshots)
            result["rollback"] = {"attempted": True, "ok": not rollback_errors, "errors": rollback_errors}
            return result
    source_text = source_path.read_text(encoding="utf-8")
    source_version = skill_version(source_text) or __version__
    legacy_note: JsonObject = {}
    removed_legacy = remove_legacy_skills(target_path)
    if removed_legacy:
        legacy_note = {"legacy_skills_removed": removed_legacy}
    existing_text = secure_optional_read_text(target_path)
    if existing_text is not None:
        if existing_text == source_text:
            registration = register_skill(resolved_agent, str(target_path), source_version, requested_agent)
            return {"ok": True, **legacy_note, "summary": f"Agentic HIL {agent_name} skill is already installed.", "agent": agent_id, "requested_agent": requested_agent, "skill": SKILL_NAME, "source_path": str(source_path), "target_path": str(target_path), "version": source_version, "installed": False, "updated": False, "registered": registration.get("ok") is True if registration else False, "registration": registration}
        existing_version = skill_version(existing_text)
        managed_skill = is_agentic_hil_setup_skill(existing_text)
        if not managed_skill:
            return {"ok": False, "error_type": "skill_conflict", "summary": "Target skill file contains unmanaged content and was left untouched; --force never replaces foreign skills.", "next_step": CONFLICT_NEXT_STEP, "agent": agent_id, "requested_agent": requested_agent, "skill": SKILL_NAME, "source_path": str(source_path), "target_path": str(target_path), "existing_version": existing_version, "version": source_version, **remediation_fields("skill_conflict")}
        if existing_version != source_version:
            secure_atomic_write_text(target_path, source_text)
            registration = register_skill(resolved_agent, str(target_path), source_version, requested_agent)
            return {"ok": True, **legacy_note, "summary": f"Agentic HIL {agent_name} skill updated to match the current CLI package.", "agent": agent_id, "requested_agent": requested_agent, "skill": SKILL_NAME, "source_path": str(source_path), "target_path": str(target_path), "previous_version": existing_version, "version": source_version, "installed": False, "updated": True, "registered": registration.get("ok") is True if registration else False, "registration": registration}
        if not force:
            return {"ok": False, "error_type": "skill_exists", "summary": "Managed Agentic HIL skill differs from the packaged copy. Use --force to repair it.", "agent": agent_id, "requested_agent": requested_agent, "skill": SKILL_NAME, "source_path": str(source_path), "target_path": str(target_path), "existing_version": existing_version, "version": source_version, **remediation_fields("skill_exists")}
    secure_atomic_write_text(target_path, source_text)
    registration = register_skill(resolved_agent, str(target_path), source_version, requested_agent)
    return {"ok": True, **legacy_note, "summary": f"Agentic HIL {agent_name} skill installed.", "agent": agent_id, "requested_agent": requested_agent, "skill": SKILL_NAME, "source_path": str(source_path), "target_path": str(target_path), "version": source_version, "installed": True, "updated": False, "registered": registration.get("ok") is True if registration else False, "registration": registration}


def bundled_skill_path() -> Path:
    return resources.files("agentic_hil").joinpath("skills", SKILL_NAME, SKILL_FILE)


def skill_version(text: str) -> str | None:
    match = re.search(r'^  agentic_hil_version: "([^"]+)"\r?$', text, re.MULTILINE)
    return match.group(1) if match else None


def is_agentic_hil_setup_skill(text: str, name: str = SKILL_NAME) -> bool:
    # A Windows checkout converts the packaged skill to CRLF, and refusing to
    # recognise it would report this project's own skill as somebody else's.
    return re.search(rf"^name: {re.escape(name)}\r?$", text, re.MULTILINE) is not None and re.search(r"^  origin: Agentic HIL\r?$", text, re.MULTILINE) is not None


def legacy_skill_paths(target_path: Path) -> list[Path]:
    """Where an earlier release of this skill would sit beside the new one.

    Only paths that are there now. Snapshotting or probing an absent one would
    create its directory chain and make whatever occupies that name a
    precondition of installing under the current one.
    """
    if not (target_path.name == SKILL_FILE and target_path.parent.name == SKILL_NAME):
        return []
    candidates = (target_path.parent.parent / name / SKILL_FILE for name in LEGACY_SKILL_NAMES)
    return [path for path in candidates if path.is_file()]


def remove_legacy_skills(target_path: Path) -> list[str]:
    """Delete skills this project installed under an earlier name.

    Only a file carrying that name's managed frontmatter is removed, so a
    directory the user owns is never touched. The directory goes with it, along
    with the lock sidecar an earlier release left beside the skill.
    """
    removed = []
    for path in legacy_skill_paths(target_path):
        # Plain stat first: reading through the validated path would create the
        # directory chain, which would plant the very directory being removed.
        if not path.is_file():
            continue
        try:
            text = secure_optional_read_text(path)
        except UnicodeDecodeError:
            # Not text this project wrote, so not ours to manage: leave a
            # foreign legacy-named file untouched and keep uninstalling.
            continue
        if text is None or not is_agentic_hil_setup_skill(text, path.parent.name):
            continue
        path.unlink()
        with suppress(OSError):
            # An earlier release locked this file and the sidecar outlives the
            # transaction, so without it the directory can never be empty.
            user_file_lock_path(path).unlink()
        with suppress(OSError):
            path.parent.rmdir()
        removed.append(str(path))
    return removed


def normalize_agent(agent: str) -> str:
    return agent.strip().lower().replace("_", "-")


def known_agent(agent: str) -> KnownAgent | None:
    """The agent in `KNOWN_AGENTS` a name stands for: any of its aliases, in
    any case, with `_` for `-` and blanks around it. It reads nothing from the
    machine, which is what lets parsing ask it."""
    normalized = normalize_agent(agent)
    return next((candidate for candidate in KNOWN_AGENTS if normalized in {normalize_agent(alias) for alias in candidate.aliases}), None)


def resolve_skill_agent(agent: str) -> SkillAgent | None:
    known = known_agent(agent)
    return None if known is None else next((candidate for candidate in skill_agents() if candidate.id == known.id), None)


def supported_skill_agents() -> list[str]:
    return [agent.id for agent in KNOWN_AGENTS]


def register_skill(agent: SkillAgent | None, target_path: str, version: str, requested_agent: str) -> JsonObject | None:
    if agent is None:
        return {"ok": False, "mode": "explicit-target", "summary": "No automatic agent registration is known for this agent. The skill was written to the explicit target path."}
    if agent.registration == "skills-directory":
        return {"ok": True, "mode": "skills-directory", "summary": f"{agent.display_name} discovers installed skills from its skills directory.", "path": str(Path(target_path).parent)}
    registration_path = Path(skill_install_root(target_path)) / "AGENTS.md"
    result = upsert_marked_block(registration_path, codex_registration_block(target_path, version, requested_agent))
    return {"ok": True, "mode": "agents-md", "summary": f"{agent.display_name} registration written to AGENTS.md.", "path": str(registration_path), "updated": result["updated"]}


def skill_install_root(target_path: str) -> str:
    path = Path(target_path)
    if path.name == SKILL_FILE and path.parent.name == SKILL_NAME and path.parent.parent.name == "skills":
        return str(path.parent.parent.parent)
    return str(path.parent)


def codex_registration_block(target_path: str, version: str, requested_agent: str) -> str:
    return f"""{AGENTIC_HIL_REGISTRATION_START}
## Agentic HIL Skill

- Skill path: `{target_path}`
- Agentic HIL version: `{version}`
- Agentic HIL is for embedded firmware development with local hardware-in-the-loop targets.
- Read and follow this skill when a request operates the connected target board through the configured bench - flashing, resetting, probing, debugging, UART or CAN traffic, firmware artifacts, hardware test runs - or sets up Agentic HIL itself: configuration, skill installation, MCP registration.
- Not for designing hardware (PCB layout, schematic capture, EDA, mechanical design) and not for firmware authoring that never touches a board.
- Do not invoke a debugger, serial device, or CAN adapter directly when an Agentic HIL tool covers the request.
- If this version differs from `agentic-hil --version`, run `agentic-hil skill-install --agent {requested_agent}`.
{AGENTIC_HIL_REGISTRATION_END}"""


def upsert_marked_block(file_path: Path, block: str) -> JsonObject:
    existing = secure_optional_read_text(file_path) or ""
    pattern = re.compile(rf"{re.escape(AGENTIC_HIL_REGISTRATION_START)}[\s\S]*?{re.escape(AGENTIC_HIL_REGISTRATION_END)}")
    trimmed = existing.rstrip()
    separator = "\n\n" if trimmed else ""
    # A function replacement, because the block carries the skill's absolute
    # path and re.sub reads backslash escapes in a replacement string: on
    # Windows a second write of a block naming C:\Users\... died on "bad escape
    # \U". Only the second write takes this branch, so skill-install followed by
    # setup hit it and a plain setup did not.
    next_text = pattern.sub(lambda _: block, existing) if pattern.search(existing) else f"{trimmed}{separator}{block}\n"
    if next_text != existing:
        secure_atomic_write_text(file_path, next_text)
        return {"updated": True}
    return {"updated": False}


def print_json(value: JsonObject, command: str | None = None) -> bool:
    """Redact and print JSON. Return whether publication was withheld."""
    redacted = redact_output(value, command)
    if not isinstance(redacted, dict):
        sys.stdout.write(json.dumps(redaction_unavailable(command), indent=2) + "\n")
        return True
    sys.stdout.write(json.dumps(redacted, indent=2) + "\n")
    return False
