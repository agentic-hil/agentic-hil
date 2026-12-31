from __future__ import annotations

import errno
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agentic_hil.childenv import BACKEND_TOOLCHAIN_ENV, TOOLCHAIN_ENV, child_environment
from agentic_hil.knowledge import remediation_fields
from agentic_hil.process import (
    CHILD_REAP_TIMEOUT_S,
    spawn_managed_process,
    terminate_process_tree,
)
from agentic_hil.redact import redact_stream_text
from agentic_hil.types import JsonObject

# The markers a failure carries when it can prove it never reached the bench:
# no target contact, no side effect, the board where the last call that did
# reach it left it, safe to retry. 0.7.1's `debugger_command_rejected` fix
# introduced this shape for one OpenOCD case; every backend failure that can
# prove its abort point reuses it, because the alternative (quarantining
# hardware a call provably never touched) demands a physical inspection
# nothing justifies. It is the whole of the claim the service layer will act
# on: a result without these fields is not the opposite claim, it is no claim,
# and read-only one-shots quarantine on it rather than infer one.
NOT_CONTACTED: JsonObject = {
    "target_contacted": False,
    "side_effect_committed": False,
    "side_effect_status": "not_started",
    "hardware_state": "unchanged",
    "retry_safe": True,
}

# The markers a failure carries when it cannot place where it stopped: nothing
# about the bench is settled, nothing may be retried on its word, and what it
# held stays held until something settles it. Not the opposite claim to
# NOT_CONTACTED but the absence of one, said out loud: a reading that can prove
# neither reaches for these, so that a layer above, which knows less about the
# server than the reading did, cannot fill the silence with the safe answer.
# Carries no `target_contacted` and no `side_effect_committed`, because an
# unproven contact is not a denied one.
CONTACT_UNPROVEN: JsonObject = {
    "side_effect_status": "unknown",
    "retry_safe": False,
    "target_state": "unknown",
    "hardware_state": "unknown",
    "cleanup_required": True,
}

# The tools whose command drives nothing of its own: whatever addressed the
# target did so while the backend was still opening its session. A backend may
# therefore read "no target answered" as a proven abort point for these, and may
# not for a flash or a reset, whose own command drives the target and can produce
# the same words after it has.
READ_ONLY_TOOLS = frozenset({"probe_target", "debugger_probes_list"})

# What a backend that opens no typed debug session here would need to open one,
# in the words its own configuration uses. On `type: stlink` that is a GDB server
# beside the CLI, which has none: ST-LINK_gdbserver, named or found (#624). Or the
# same in-circuit debugger under OpenOCD, which is its own GDB server: a
# `debuggers.<name>.type` change and the two scripts that come with it. Neither
# is a different probe or a different bench. pyOCD has no entry: it always opens
# sessions, through `pyocd gdbserver`.
DEBUG_SESSION_WAY_OUT: dict[str, str] = {
    "stlink": (
        "name the ST-LINK_gdbserver that STM32CubeCLT installs as `debuggers.<name>.gdb_server_executable` (it is "
        "found by itself beside the configured STM32_Programmer_CLI of the same STM32CubeCLT), or run the same "
        "in-circuit debugger under `type: openocd` with `interface_cfg: interface/stlink.cfg` and the `target_cfg` "
        "for this part"
    ),
}


def debug_session_unsupported(backend_name: str, tool: str) -> JsonObject:
    """Refuse a typed-debug session tool, and say what to change to get one.

    Breakpoints, continue, halt-with-stop-reason and the session lifecycle are
    GDB operations, and STM32CubeProgrammer's CLI is not a GDB server. Sessions
    on that backend run ST-LINK_gdbserver (#624), so this refusal is reached only
    when the debugger entry has none, configured or found. An earlier refusal
    named the backend the bench does not run and stopped there (#342): a caller
    reading it learned that the capability exists somewhere and nothing about
    how to reach it, so the reasonable next move looked like buying a different
    probe, when the probe already plugged in serves sessions either way.

    So the refusal names the configuration changes instead: the GDB server
    beside the CLI, or the same physical probe under `type: openocd` with the
    interface and target scripts that backend reaches a target through. The
    catalogue entry behind `not_supported:<backend>` carries the rest, including
    what each change costs, because a way out that hides its price is a
    different kind of dead end.

    `error_type` stays `not_supported`. It is the project's word for a capability
    this configuration does not have, the service layer reads it as a refusal
    that started nothing, and a new spelling would have moved this branch out of
    those lists for no gain. NOT_CONTACTED for the same reason it is on the
    reset-mode refusal: this returns before anything is spawned.
    """
    way_out = DEBUG_SESSION_WAY_OUT.get(backend_name)
    reach = f" To run them on this bench, {way_out}." if way_out else ""
    return {
        "ok": False,
        "tool": tool,
        "backend": backend_name,
        "error_type": "not_supported",
        "summary": (
            f"Typed debug sessions on the {backend_name} backend run on a GDB server, and this debugger has none "
            f"configured or found, so there is no debug session to set breakpoints, continue, halt or report a stop "
            f"reason through.{reach}"
        ),
        **remediation_fields("not_supported", backend_name),
        **NOT_CONTACTED,
    }


def reset_init_unsupported(backend_name: str, missing: str) -> JsonObject:
    """Refuse `reset_target(mode="init")` on a backend that cannot run it.

    `init` is not a third spelling of `halt`. On OpenOCD, `reset init` halts the
    core and then runs the target's `reset-init` event script, which is where a
    board's clock tree, wait states and watchdog are set up before anything
    reads memory. Neither STM32CubeProgrammer nor pyOCD has that event, and
    through 0.8.0 both took `init` and sent their plain halt in its place -
    `-halt` and `reset halt`, the same argument each already sends for mode
    `halt` - so the reset-init script never ran and the mode was the same call
    twice under two names. pyOCD then reported `Target reset with mode 'init'.`
    over it, which told a caller that asked for an initialised core that it had
    one. One enum, three values, and the third meant a different
    machine depending on which debugger the project happened to configure;
    nothing shipped said so.

    The capability is OpenOCD's, and a caller that needs it needs an OpenOCD
    debugger rather than a quieter approximation of one. The refusal is
    also cheaper than what it replaces - it returns before the CLI is spawned,
    so it carries NOT_CONTACTED and leaves the board where the last call that
    did reach it left it. `run` and `halt` are unaffected: those two do agree
    across the backends, and a step that only wanted the core stopped names
    `halt` and keeps working.
    """
    return {
        "ok": False,
        "tool": "reset_target",
        "backend": backend_name,
        "error_type": "not_supported",
        "mode": "init",
        **NOT_CONTACTED,
        "summary": (
            f"Reset mode 'init' requires the OpenOCD backend: it runs the target's reset-init event script, and {missing}. "
            "Use mode 'halt' if stopping the core is what this step needs, or configure an openocd debugger to run reset-init."
        ),
        "supported_modes": ["run", "halt"],
    }


# The world a configured executable can be in is not "the file exists or it does
# not". A file can be there, be a regular file, and still not run, and until #479
# that third state left the backend as an exception: `agentic-hil doctor` ended in
# a traceback with zero bytes on stdout, `doctor --json` wrote no document at all,
# and over MCP the same call became a JSON-RPC internal error rather than a
# refusal an agent can read.
#
# These are the errnos that mean exactly that, and the only OSErrors this boundary
# turns into a result. EACCES is what a toolchain unpacked out of an archive
# without its execute bit raises, and what Windows raises as ERROR_ACCESS_DENIED;
# EPERM is the same verdict from a hardened kernel or a `noexec` mount; ENOEXEC is
# the kernel reaching the file and finding neither an ELF header nor a shebang,
# which is also how CPython reports Windows' ERROR_BAD_EXE_FORMAT for a file that
# is not a valid image. Everything else a spawn can raise (a host out of file
# descriptors or out of memory, a path component that is not a directory) says
# nothing about the configured file and keeps raising: reporting it as a broken
# toolchain would send an operator to repair a file that is fine.
EXEC_REFUSED_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.ENOEXEC})
# Which of the two the operator is looking at, because the repairs are different:
# a mode to restore, or an image to replace.
PERMISSION_DENIED_REASON = "permission_denied"
NOT_AN_EXECUTABLE_IMAGE_REASON = "not_an_executable_image"


@dataclass(frozen=True)
class CompletedCommand:
    stdout: str
    stderr: str
    returncode: int | None
    timed_out: bool
    not_found: bool
    # None for every command that reached a process, so a caller reads the same
    # object it always did unless the spawn itself was refused.
    not_executable_reason: str | None = None
    spawn_error: str = ""

    @property
    def not_executable(self) -> bool:
        return self.not_executable_reason is not None


def spawn_command(
    command: list[str], cwd: str, timeout_seconds: float, env: dict[str, str] | None = None, *, close_stdin: bool = False,
) -> CompletedCommand:
    """Run `command` to completion and hand back what it printed.

    By default the child gets platform and toolchain settings. An explicit
    `env` supplies the entire child environment.
    """
    try:
        stdin = {"stdin": subprocess.DEVNULL} if close_stdin else {}
        child = spawn_managed_process(
            command,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_environment(BACKEND_TOOLCHAIN_ENV) if env is None else env,
            **stdin,
        )
    except FileNotFoundError:
        return CompletedCommand(stdout="", stderr="", returncode=None, timed_out=False, not_found=True)
    except OSError as error:
        # Ordered after FileNotFoundError, which is an OSError carrying ENOENT:
        # a file that is not there keeps the refusal and the wording it has had
        # since long before this branch existed.
        if error.errno not in EXEC_REFUSED_ERRNOS:
            raise
        return CompletedCommand(
            stdout="",
            stderr="",
            returncode=None,
            timed_out=False,
            not_found=False,
            not_executable_reason=(NOT_AN_EXECUTABLE_IMAGE_REASON if error.errno == errno.ENOEXEC else PERMISSION_DENIED_REASON),
            spawn_error=str(error),
        )
    try:
        stdout, stderr = child.communicate(timeout=max(0.0, timeout_seconds))
        terminate_process_tree(child, CHILD_REAP_TIMEOUT_S)
        timed_out = False
    except subprocess.TimeoutExpired:
        try:
            terminate_process_tree(child, CHILD_REAP_TIMEOUT_S)
            stdout, stderr = child.communicate(timeout=CHILD_REAP_TIMEOUT_S)
            timed_out = True
        except (KeyboardInterrupt, SystemExit):
            # Preserve the interrupt after the best-effort reap above ran, rather
            # than masking it as a generic cleanup RuntimeError.
            raise
        except BaseException as cleanup_error:
            raise RuntimeError(f"Timed-out command cleanup remains unconfirmed: {cleanup_error}") from cleanup_error
    except BaseException as primary_error:
        try:
            terminate_process_tree(child, CHILD_REAP_TIMEOUT_S)
        except BaseException as cleanup_error:
            if isinstance(primary_error, (KeyboardInterrupt, SystemExit)):
                primary_error.args = (*primary_error.args, f"Cleanup error: {cleanup_error}")
                raise primary_error from cleanup_error
            raise RuntimeError(f"Command failed and cleanup remains unconfirmed: {cleanup_error}") from primary_error
        raise
    return CompletedCommand(
        stdout=decode_output(stdout),
        stderr=decode_output(stderr),
        returncode=child.returncode,
        timed_out=timed_out,
        not_found=False,
    )


def spawn_discovery_command(command: list[str], cwd: str, timeout_seconds: float) -> CompletedCommand:
    """Run a discovery read with the platform and toolchain settings it needs."""
    return spawn_command(command, cwd, timeout_seconds, env=child_environment(TOOLCHAIN_ENV))


NOT_EXECUTABLE_LIKELY_CAUSES: dict[str, list[str]] = {
    PERMISSION_DENIED_REASON: [
        "the file was unpacked or copied out of an archive that did not carry its execute bit",
        "the file's owner or group withholds execute permission from the user this server runs as",
        "the filesystem the file lives on is mounted noexec",
    ],
    NOT_AN_EXECUTABLE_IMAGE_REASON: [
        "the file is a script whose first line is not a shebang",
        "the file is a binary built for a different architecture than this host",
        "the configured path names an archive or an installer rather than the binary it unpacks",
    ],
}


def not_executable_refusal(backend_name: str, executable_path: str, completed: CompletedCommand, *, subject: str = "debugger executable") -> JsonObject:
    """Refuse a configured executable that is there and that this host will not run.

    The counterpart of every backend's `*_NOT_FOUND` constant, and deliberately
    shaped like it: a caller that already reads one of those reads this the same
    way. What it may not be is the same refusal. "Install the toolchain" and
    "this toolchain is installed and its execute bit is missing" are different
    repairs, and an operator told the first while looking at the second goes and
    installs a second copy of what they already have (#479). So the error_type is
    its own, `not_executable_reason` says which of the two failing modes this is,
    and the operating system's own sentence travels with it as the evidence the
    classification was read out of.

    The configured path is in the result because a bench has more than one entry
    and a refusal that does not name the file leaves the operator to guess which
    one it meant. NOT_CONTACTED for the reason the missing-file refusal carries
    it: the spawn was refused, so no process ever existed that could have touched
    the board, and the service layer must not quarantine hardware over a call
    that never started.
    """
    reason = completed.not_executable_reason or PERMISSION_DENIED_REASON
    refused = (
        "this host refuses to execute it (permission denied)"
        if reason == PERMISSION_DENIED_REASON
        else "this host cannot run it as a program (exec format error)"
    )
    return {
        "ok": False,
        "backend": backend_name,
        "error_type": "debugger_not_executable",
        "not_executable_reason": reason,
        "executable": executable_path,
        "summary": f"The configured {subject} is present and will not run: {executable_path} exists and {refused}.",
        "spawn_error": completed.spawn_error,
        "likely_causes": list(NOT_EXECUTABLE_LIKELY_CAUSES[reason]),
        **remediation_fields("debugger_not_executable"),
        **NOT_CONTACTED,
    }


def decode_output(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def invocation(executable_path: str) -> list[str]:
    suffix = Path(executable_path).suffix.lower()
    if suffix == ".py":
        return [sys.executable, executable_path]
    return [executable_path]


def which(executable: str) -> str | None:
    found = shutil.which(executable)
    if found:
        return found
    if os.name != "nt" and Path(executable).exists() and Path(executable).is_file():
        return str(Path(executable).resolve())
    return None


def command_for_log(args: list[str]) -> str:
    return " ".join(f'"{escape_command_log_arg(arg)}"' if re.search(r'[\s"\\]', arg) else arg for arg in args)


def escape_command_log_arg(arg: str) -> str:
    return arg.replace("\\", "\\\\").replace('"', '\\"')


def contains_any(value: str, needles: list[str]) -> bool:
    return any(needle in value for needle in needles)


def contains_failure_text(output: str) -> bool:
    return contains_any(output.lower(), ["error:", "failed", "failure", "mismatch"])


def failure_text_lines(output: str) -> list[str]:
    """The lines of a capture that carry the words a failure is read out of.

    The same predicate `contains_failure_text` answers over a whole transcript,
    asked line by line, so a caller that keeps such lines and a caller that
    classifies on them are looking at exactly the same words.

    Verbatim and in capture order, with nothing summarised away, for the reason
    `programmer_output_fields` gives: the line is the evidence, and a shortened
    or reworded copy of it is a second account of the run that nobody can check
    against the first. Order is the order the streams were captured in, not a
    reconstruction of the order the tool wrote them: stdout and stderr are read
    as two separate pipes, so their interleaving is not recoverable from the
    capture and no caller should read one into it.
    """
    return [line for line in output.splitlines() if contains_failure_text(line)]


class FlashOutput:
    """Programmer output for matching verdicts, paired with the original lines."""

    def __init__(self, completed: CompletedCommand, image_path: str, *other_spellings: str) -> None:
        path = Path(image_path)
        spellings = {image_path, path.as_posix(), path.name, *other_spellings} - {""}
        originals = f"{completed.stdout}\n{completed.stderr}"
        # Match longer spellings first so a basename cannot leave the directory
        # in the verdict text. Preserve line boundaries and the surrounding
        # diagnostic, including a failure verdict printed next to the path.
        pattern = re.compile("|".join(map(re.escape, sorted(spellings, key=len, reverse=True))), re.IGNORECASE)
        self.text = pattern.sub(lambda match: re.sub(r"\S+", " ", match[0]), originals) if spellings else originals
        self.lines = list(zip(originals.splitlines(), self.text.splitlines(), strict=True))

    def matching_lines(self, matches: Callable[[str], bool]) -> list[str]:
        return [original for original, evaluated in self.lines if matches(evaluated)]

    def failure_fields(self, backend_error_type: str, classify: Callable[[str], str]) -> JsonObject:
        if backend_error_type == "unknown_debugger_error":
            lines = self.matching_lines(contains_failure_text)
        else:
            lines = self.matching_lines(lambda line: classify(line) == backend_error_type)
            if not lines and backend_error_type == "verify_failed":
                # The verify rules can take the phase and its failure from
                # separate lines. The failure wording is the diagnostic.
                lines = self.matching_lines(lambda line: contains_any(line.lower(), ["failed", "mismatch", "error"]))
        return {"backend_error": redact_stream_text(lines[0])} if lines else {}


# The words that make a line a report of a failure rather than a mention of one.
# Deliberately the same two every backend's reset and flash rules already match
# on, so anchoring changes where a rule looks and nothing about what it looks for.
FAILURE_WORDS = ["failed", "error"]


def reports_reset_failure(output: str) -> bool:
    """Whether a line that reports a failure is a line that names a reset.

    The rule this replaces asked whether the word "reset" and a failure word both
    appeared *somewhere* in the transcript, which is true of nearly every failure
    on a tool that mentions resets while it is working. STM32CubeProgrammer opens
    every action with a banner carrying `Reset mode  : Software reset`, OpenOCD
    warns on nearly every `reset halt` that it is only resetting the core, and
    pyOCD logs `Resetting target` beside whatever it does next. Each of those is
    a tool saying what it is doing, and none of them is a tool saying a reset
    failed, so a failure reported lines away was answered with the reset line and
    its wiring (#333, and #327 before it on one backend).

    A reset failure is a reset named where the failure is reported: one line
    carrying both. That keeps every genuine reset failure classified, because a
    tool reporting a failed operation names the operation it failed at: `Error:
    failed to reset the target`, `Error: Unable to reset target` and `E Error
    attempting to reset target` all put the two words on one line. And it stops
    an informational reset line elsewhere in the transcript from deciding what
    the failing line meant.
    """
    return any("reset" in line and contains_any(line, FAILURE_WORDS) for line in output.lower().splitlines())


def programmer_output_fields(completed: CompletedCommand) -> JsonObject:
    """The tool's own words about the run that failed, for the result to carry.

    A failure carries its diagnosis, and for a debugger failure the diagnosis is
    a line the tool wrote. Until #334 only the erase refusal carried one and
    every other classified failure named a log file by path instead, so a result
    relayed to a person held the classification, the summary and the likely
    causes, and not the sentence all three were derived from.

    Nested under `programmer_output` with the process's own return code, in the
    shape `stdout` and `stderr` are captured everywhere else in this project
    (#327). The human rendering prints a member under either of those names as a
    literal block rather than as one flattened row (#314), and the stream
    redaction covers them by key name at any depth (#317), so both surfaces come
    for free at any nesting.

    Nothing is summarised away and nothing is cut here. The machine document
    carries the capture whole, exactly as the log file the same result names by
    path holds it, and the renderer's caps decide how much of it a person reads;
    truncating at capture time would put a shorter transcript in the report than
    in the log, and leave nobody able to tell which one was short.
    """
    return {"programmer_output": {"returncode": completed.returncode, "stdout": completed.stdout, "stderr": completed.stderr}}


def find_esptool() -> str | None:
    """The esptool console script installed beside this interpreter, else the one on PATH.

    `pip install agentic-hil[esptool]`, `pipx install agentic-hil[esptool]` and
    `uv tool install agentic-hil[esptool]` all put esptool's console script into
    the same environment as this package, and only the first of the three puts
    that environment on PATH: an MCP server started by an agent through the
    absolute path its registration names runs with a PATH that has never heard of
    the tool environment it lives in. So the environment this interpreter runs in
    is asked first, and PATH after it.

    `sys.executable` is deliberately not resolved: inside a virtual environment it
    is a link to the base interpreter, whose own scripts directory is exactly the
    one that does not hold this environment's esptool. Two places, because the
    interpreter sits in the scripts directory of a virtual environment on both
    platforms but beside it, in the prefix, on a Windows installation that is not
    one.
    """
    names = ["esptool.exe", "esptool"] if os.name == "nt" else ["esptool"]
    scripts = [Path(sys.executable).parent, Path(sys.prefix) / ("Scripts" if os.name == "nt" else "bin")]
    for directory in dict.fromkeys(scripts):
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return str(candidate)
    return which("esptool")


def find_stm32_programmer_cli() -> str | None:
    for candidate in ["STM32_Programmer_CLI", "STM32_Programmer_CLI.exe"]:
        found = which(candidate)
        if found:
            return found
    for candidate in common_stm32_programmer_paths():
        if Path(candidate).is_file():
            return candidate
    return None


def common_stm32_programmer_paths() -> list[str]:
    candidates: list[str] = []
    for env_name in ["ProgramFiles", "ProgramFiles(x86)"]:
        root = os.environ.get(env_name)
        if root:
            candidates.append(str(Path(root) / "STMicroelectronics" / "STM32Cube" / "STM32CubeProgrammer" / "bin" / "STM32_Programmer_CLI.exe"))
    candidates.extend(cube_ide_bundled_programmer_paths(Path("C:/ST")))
    candidates.extend(cube_clt_programmer_paths(Path("C:/ST")))
    return candidates


def cube_ide_bundled_programmer_paths(root: Path) -> list[str]:
    candidates: list[str] = []
    try:
        cube_ide_dirs = [item for item in root.iterdir() if item.name.startswith("STM32CubeIDE_")]
    except OSError:
        return candidates
    for cube_ide_dir in cube_ide_dirs:
        plugin_root = cube_ide_dir / "STM32CubeIDE" / "plugins"
        if not plugin_root.exists():
            continue
        try:
            plugin_dirs = [item for item in plugin_root.iterdir() if item.name.startswith("com.st.stm32cube.ide.mcu.externaltools.cubeprogrammer.win32_")]
        except OSError:
            continue
        for plugin_dir in plugin_dirs:
            candidates.append(str(plugin_dir / "tools" / "bin" / "STM32_Programmer_CLI.exe"))
    return sorted(candidates, reverse=True)


def cube_clt_programmer_paths(root: Path) -> list[str]:
    try:
        installations = [item for item in root.iterdir() if item.name.startswith("STM32CubeCLT_")]
    except OSError:
        return []
    candidates = [item / "STM32CubeProgrammer" / "bin" / "STM32_Programmer_CLI.exe" for item in installations]
    return [str(candidate) for candidate in sorted(candidates, reverse=True) if candidate.is_file()]


# STM32_Programmer_CLI has no GDB server; typed debug sessions on the stlink
# backend run ST-LINK_gdbserver, which STM32CubeCLT installs beside the CLI:
# `<tree>/STM32CubeProgrammer/bin/STM32_Programmer_CLI` and
# `<tree>/STLink-gdb-server/bin/ST-LINK_gdbserver`. The server is started with
# the CLI's directory as `-cp`, so the one from the same tree is preferred over
# any other on the host (#624).
def st_link_gdb_server_beside(cli: str | None) -> str | None:
    if not cli:
        return None
    given = Path(cli)
    for programmer in dict.fromkeys([given, given.resolve()]):
        if programmer.parent.name != "bin" or programmer.parent.parent.name != "STM32CubeProgrammer":
            continue
        suffix = ".exe" if programmer.suffix.lower() == ".exe" else ""
        server = programmer.parent.parent.parent / "STLink-gdb-server" / "bin" / f"ST-LINK_gdbserver{suffix}"
        if server.is_file():
            return str(server)
    return None


def cube_clt_gdb_server_paths(root: Path) -> list[str]:
    try:
        installations = [item for item in root.iterdir() if item.name.startswith("STM32CubeCLT_")]
    except OSError:
        return []
    candidates = [item / "STLink-gdb-server" / "bin" / "ST-LINK_gdbserver.exe" for item in installations]
    return [str(candidate) for candidate in sorted(candidates, reverse=True) if candidate.is_file()]


def host_st_link_gdb_server() -> str | None:
    """ST-LINK_gdbserver anywhere on this host: PATH first, then the STM32CubeCLT installations."""
    for candidate in ["ST-LINK_gdbserver", "ST-LINK_gdbserver.exe"]:
        found = which(candidate)
        if found:
            return found
    installed = cube_clt_gdb_server_paths(Path("C:/ST"))
    return installed[0] if installed else None


def find_st_link_gdb_server(cli: str | None) -> str | None:
    return st_link_gdb_server_beside(cli) or host_st_link_gdb_server()
