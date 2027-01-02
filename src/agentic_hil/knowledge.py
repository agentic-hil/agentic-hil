"""Serve MCP reference resources and render error remedies for CLI and MCP callers."""

from __future__ import annotations

import json
import os
from copy import deepcopy
from dataclasses import dataclass
from functools import cache, lru_cache
from importlib import resources
from pathlib import Path

from agentic_hil._remedies_backends import backends_remedies
from agentic_hil._remedies_operations import operations_remedies
from agentic_hil._remedies_setup import setup_remedies
from agentic_hil._remedy_constants import _PICOTOOL_RELEASES as _PICOTOOL_RELEASES
from agentic_hil._remedy_constants import _PICOTOOL_WINDOWS_FLASH as _PICOTOOL_WINDOWS_FLASH
from agentic_hil._remedy_constants import AUDIT_BROKEN_SCOPE as AUDIT_BROKEN_SCOPE
from agentic_hil._remedy_constants import CAN_ADAPTER_LIBRARY_MISSING_ERROR as CAN_ADAPTER_LIBRARY_MISSING_ERROR
from agentic_hil._remedy_constants import CAN_CHANNEL_NOT_AVAILABLE_ERROR as CAN_CHANNEL_NOT_AVAILABLE_ERROR
from agentic_hil._remedy_constants import CAN_CLASSIC_FRAME_TOO_LARGE_ERROR as CAN_CLASSIC_FRAME_TOO_LARGE_ERROR
from agentic_hil._remedy_constants import CAN_FD_FRAME_LENGTH_INVALID_ERROR as CAN_FD_FRAME_LENGTH_INVALID_ERROR
from agentic_hil._remedy_constants import CAN_FD_REMOTE_FRAME_ERROR as CAN_FD_REMOTE_FRAME_ERROR
from agentic_hil._remedy_constants import CAN_INTERFACE_DOWN_ERROR as CAN_INTERFACE_DOWN_ERROR
from agentic_hil._remedy_constants import CAN_INTERFACE_NOT_FOUND_ERROR as CAN_INTERFACE_NOT_FOUND_ERROR
from agentic_hil._remedy_constants import COM_PORT_BUSY_ERROR as COM_PORT_BUSY_ERROR
from agentic_hil._remedy_constants import CONFIG_RUNNING_SERVER_SCOPE as CONFIG_RUNNING_SERVER_SCOPE
from agentic_hil._remedy_constants import CONFIG_SHAPE_URI as CONFIG_SHAPE_URI
from agentic_hil._remedy_constants import CONFIG_STALE_ERROR as CONFIG_STALE_ERROR
from agentic_hil._remedy_constants import CONFIG_WIDENING_ERROR as CONFIG_WIDENING_ERROR
from agentic_hil._remedy_constants import DISCOVERY_SCOPE as DISCOVERY_SCOPE
from agentic_hil._remedy_constants import EXCLUSIVE_PERMISSION_SCOPE as EXCLUSIVE_PERMISSION_SCOPE
from agentic_hil._remedy_constants import FLASH_CAPTURE_SCOPE as FLASH_CAPTURE_SCOPE
from agentic_hil._remedy_constants import GDB_AUTODETECTED_MISSING_SCOPE as GDB_AUTODETECTED_MISSING_SCOPE
from agentic_hil._remedy_constants import GDB_NOT_CONFIGURED_SCOPE as GDB_NOT_CONFIGURED_SCOPE
from agentic_hil._remedy_constants import LISTEN_ONLY_MODE_ERROR as LISTEN_ONLY_MODE_ERROR
from agentic_hil._remedy_constants import LISTEN_ONLY_UNCONFIRMED_ERROR as LISTEN_ONLY_UNCONFIRMED_ERROR
from agentic_hil._remedy_constants import LISTEN_ONLY_UNSUPPORTED_ERROR as LISTEN_ONLY_UNSUPPORTED_ERROR
from agentic_hil._remedy_constants import PERMISSION_CHANGE_IN_OPEN_RUN as PERMISSION_CHANGE_IN_OPEN_RUN
from agentic_hil._remedy_constants import PLATFORM_PATHS_URI as PLATFORM_PATHS_URI
from agentic_hil._remedy_constants import READ_VALIDATION_NEXT_STEP as READ_VALIDATION_NEXT_STEP
from agentic_hil._remedy_constants import RECOVERY_PHYSICAL_CHECK_ERROR as RECOVERY_PHYSICAL_CHECK_ERROR
from agentic_hil._remedy_constants import REDACTION_UNAVAILABLE_ERROR as REDACTION_UNAVAILABLE_ERROR
from agentic_hil._remedy_constants import RESOURCE_SCHEME as RESOURCE_SCHEME
from agentic_hil._remedy_constants import TARGET_SUPPORT_URI as TARGET_SUPPORT_URI
from agentic_hil._remedy_constants import UNBOUND_DEBUGGER_SCOPE as UNBOUND_DEBUGGER_SCOPE
from agentic_hil._remedy_constants import UNNAMED_PROBE_SCOPE as UNNAMED_PROBE_SCOPE
from agentic_hil._remedy_constants import WHOLE_PLAN_FIELD as WHOLE_PLAN_FIELD
from agentic_hil.types import JsonObject

CONFIG_SCHEMA_URI = f"{RESOURCE_SCHEME}://reference/config-schema"
DEBUGGER_BACKENDS_URI = f"{RESOURCE_SCHEME}://reference/debugger-backends"
ERRORS_URI = f"{RESOURCE_SCHEME}://reference/errors"
LEASE_LIFECYCLE_URI = f"{RESOURCE_SCHEME}://reference/lease-lifecycle"
TEST_PLAN_URI = f"{RESOURCE_SCHEME}://reference/test-plan"
TEST_PLAN_SCHEMA_URI = f"{RESOURCE_SCHEME}://reference/test-plan-schema"

ERROR_URI_PREFIX = f"{ERRORS_URI}/"
DEBUGGER_BACKEND_URI_PREFIX = f"{DEBUGGER_BACKENDS_URI}/"

JSON_MIME = "application/json"
MARKDOWN_MIME = "text/markdown"

BACKENDS = ("openocd", "stlink", "pyocd", "esptool", "picotool", "probe-rs")

# The reactor and MCP plan reference share the default path and schema.
DEFAULT_TEST_CONFIG_PATH = ".agentic-hil/testconfig.yaml"
TEST_CONFIG_SCHEMA_RESOURCE = "schemas/testconfig.schema.json"
# The schema records the first version that supports each step or field.
PLAN_FEATURE_VERSION_KEY = "x-since-version"
# Keep the generic routing key and the version 2 aliases in sync with the reactor.
PLAN_ROUTE_KEYS: tuple[str, ...] = ("device", "debugger", "port_id", "bus_id", "adapter_id")

# Regeneration rewrites the config. Grant and revoke change only the named keys.
CONFIG_REOPEN_COMMAND = "agentic-hil init --force"
CONFIG_GRANT_COMMAND = "agentic-hil grant"
CONFIG_REVOKE_COMMAND = "agentic-hil revoke"

# These flags allow effects outside validated flashing. Either flag makes the
# server refuse flashing and debug sessions. Generated configs default both to
# false so a new bench can flash. See docs/security-design.md.
EXCLUSIVE_FLASH_PERMISSIONS = ("allow_raw_debugger_commands", "allow_mass_erase")

# The receive queue an opening session drains could not be read out. Named here
# beside the rest of the CAN family because the causes table in `agentic_hil.can`
# is keyed by these names, and a key spelled out as a literal in one place and
# named in another is how the refusal and the classifier come to disagree.
CAN_QUEUE_CLEAR_FAILED_ERROR = "can_queue_clear_failed"
# A frame the adapter would not send. Distinct from `can_read_failed` in what it
# leaves behind: a failed read transmitted nothing, while a failed send may have
# put the frame on the wire before it failed, which is why it carries an unknown
# effect rather than a clean refusal.
CAN_SEND_FAILED_ERROR = "can_send_failed"


def recovery_operator_command(quarantine_id: str | None) -> str:
    """The exact line the operator types, with this incident's id in it.

    One spelling, built in one place: a refusal that named the command with a
    placeholder left the reader to find the id, and a refusal that spelled the
    flags differently from the CLI's own parser sent them to a usage error."""
    return f"agentic-hil recover --confirm-safe-state --quarantine-id {quarantine_id or '<id>'}"


# What a refusal one permission caused is called, wherever it is raised. Named
# rather than spelled out at each site because the classification is load
# bearing: it is the error_type this project's own agent instructions key on
# (stop, report it, let the operator decide), so a surface answering a denied
# permission with anything else sends the reader down another path. The test
# reactor answered `test_config_invalid`, which says the plan is at fault, for a
# plan that was valid and a configuration that said no (#444).
PERMISSION_DENIED_ERROR = "permission_denied"

# The dotted path one permission is named by, everywhere a refusal is about one.
# `agentic-hil grant` and `agentic-hil revoke` take exactly this spelling, and
# `project_config_describe` reports it, so a refusal that carries it hands the
# operator something to paste rather than a flag name they have to place in a
# file themselves. The short spelling the two commands also accept
# (`debuggers.dut.allow_reset`) is deliberately not what a refusal prints: it is
# a convenience for somebody typing, and a refusal is read by somebody who does
# not yet know which section the entry is in.
#
# `<name>` stands in where the entry has no name to give, which on this surface
# means an unbound debugger. Half a key is still better than none: it says which
# section and which flag, and leaves one blank.
PERMISSION_KEY_PLACEHOLDER = "<section>.<name>.permissions.<key>"
# The two grants that sit directly on a section instead of under a named
# entry's `permissions:` block. They have no `<section>.<name>` half at all,
# so each of these is the whole key, and it is the spelling `agentic-hil grant`
# takes for them.
ALLOW_ALL_SYMBOLS_PERMISSION = "debug.allow_all_symbols"
ARTIFACT_UPLOAD_PERMISSION = "artifacts.allow_upload"


def permission_key(section: str, name: str | None, key: str) -> str:
    """The dotted path `agentic-hil grant` takes for one entry's permission."""
    return f"{section}.{name or '<name>'}.permissions.{key}"


def permission_denied_summary(summary: str, permission: str) -> str:
    """``summary`` with the key that is closed named in it.

    The sentence a person reads first has to carry the key, not only the
    document's fields: an agent told to name the permission it was refused on
    reads the summary out, and a summary that says "disabled by the
    authoritative config" names nothing anybody can act on (#443).
    """
    return f"{summary} The permission is `{permission}` and it is false."


def permission_granted_summary(summary: str, permission: str) -> str:
    """``summary`` with the key that is *open* named in it.

    The exclusivity half. Saying only that a permission is involved would send
    the reader to the grant, which for these is the one move that keeps the
    action refused, so the value is stated with the key.
    """
    return f"{summary} The permission is `{permission}` and it is true."


def permission_denied_next_step(permission: str | None = None) -> str:
    """What to do about a refusal one permission caused, for either reader.

    Deliberately no verb phrase the caller itself can act on. An earlier wording
    said "ask the operator to change the authoritative config" and a small model
    rewrote the config itself to grant `allow_flash`; a caller refused here once
    diagnosed correctly through the other tools and then flashed the board with
    `st-flash`. So the instruction stays "report it and stop", and what changes
    with the key in hand is that the report can name the permission and the
    operator has the line to paste.

    One text for every surface. The command it names is the operator's, at the
    operator's own shell, and saying so is what keeps naming it from reading as
    a route this caller may take: `agentic-hil grant` is reachable from no tool
    on this server.
    """
    named = f", `{permission}`," if permission else ""
    grant = (
        f" The operator opens exactly that key at their own shell with `{CONFIG_GRANT_COMMAND} {permission}`, which "
        "leaves every other key in the file alone; nothing on this surface opens it."
        if permission
        else ""
    )
    return (
        f"This refusal is the answer to the request. Report it and name the permission that is denied{named} then "
        "stop. You must not enable it: the authoritative configuration belongs to the operator and only the operator "
        "may edit it. You must not carry out the action another way either: a debugger, serial device or CAN adapter "
        f"driven outside Agentic HIL defeats the policy this refusal enforces.{grant}"
    )


def permission_denied_fields(permission: str | None) -> JsonObject:
    """The key a permission refusal is about, and the one move it leaves open.

    Merged into a refusal by every surface that raises one, so the field and the
    sentence never come apart. Empty for a refusal that cannot name a single
    key, because a `permission` field naming the wrong one is worse than none.
    """
    if not permission:
        return {}
    return {"permission": permission, "next_step": permission_denied_next_step(permission)}


# The scope for the test reactor's own reading of an error type that other
# routes answer with too. `cleanup_failed` is also what a debug session says
# when its own teardown fails, and there the move is that session's; a plan
# run's cleanup failure is the run's devices and its recovery, and handing a
# reader the debug session's advice would send them to stop a session that
# belonged to a service that has already closed. Every failed run result names
# this scope, so a type with no scoped entry falls back to its bare one.
TEST_REACTOR_SCOPE = "test_reactor"


def exclusive_permission_fields(blocking: str, debugger_id: str | None) -> JsonObject:
    """The key an exclusivity refusal is about, and the direction it has to move.

    Same `permission` field as every other refusal on this surface, so a caller
    reads one key wherever the answer came from. The advice is the scoped
    entry's, not the unscoped one's, and it is carried on the result rather than
    looked up later: the two cases are one `error_type` and a renderer asking
    the catalogue by error type alone cannot tell them apart.
    """
    key = permission_key("debuggers", debugger_id, blocking)
    return {
        "permission": key,
        "next_step": (
            f"This refusal is the answer to the request. Report it and name `{key}`, which is true and is what blocks "
            f"this, then stop. The operator closes exactly that key from their own shell with `{CONFIG_REVOKE_COMMAND} "
            f"{key}`; no tool on this server is behind that flag, so closing it takes nothing away."
        ),
        **remediation_fields("permission_denied", EXCLUSIVE_PERMISSION_SCOPE, permission=key),
    }


def exclusive_permission_summary(action: str, blocking: str, debugger_id: str | None) -> str:
    """Why an action is refused by a permission that is *granted*, and the fix.

    One text for the four backends that raise it, because a refusal an operator
    meets on their first flash must not read differently depending on which
    programmer their board happens to use.

    It gives the reason rather than restating the rule. "Mutually exclusive
    policies" on its own reads as an arbitrary interlock, and an operator who
    takes it that way reaches for the flag it names, which is the one move that
    keeps flashing refused."""
    entry = permission_key("debuggers", debugger_id, blocking)
    return (
        f"{action} is disabled while {blocking.removeprefix('allow_')} is allowed on this probe: it acts on flash "
        f"outside the path this server validates, so while it is allowed a flash report's claim about what is on the "
        f"device is no longer one this server can stand behind. That is what makes validated flashing and unrestricted "
        f"debugger access mutually exclusive policies, and why a generated configuration leaves both false. Something "
        f"on this bench set `{entry}` to true since. Set it back to false (with `project_config_set`, or by asking "
        "the operator) and this works. Nothing here can set it back to true afterwards, and no tool here is behind "
        "that flag, so nothing becomes unavailable by turning it off."
    )
# Said by `doctor`, which parses the file at the moment it is asked and is
# therefore always current, which is exactly why it cannot speak for a server
# that has been running since before the last edit. It names both ways across,
# because since `project_config_reload_description` a restart is no longer the
# only one, and this is the last place that said it was.
RUNNING_SERVER_COMPARISON = (
    "This is the configuration as it is on disk right now; the command line reads it fresh on every invocation. A "
    "running MCP server does not: it keeps serving what it parsed at startup. Compare the `loaded_digest` here with "
    "`config_status.loaded_digest` in that server's `debugger_info`. If they differ, that server is enforcing an older "
    "configuration. Two things change that, and which one depends on what moved: `project_config_reload_description` "
    "on that server adopts a changed `target`, `debuggers`, `com_ports` or `can_buses` without a restart, and a "
    "restart adopts everything else: every `permissions:` block included, which that call never re-reads in either "
    "direction. `agentic-hil config-reload` previews what that call would take from this file and lists the sections "
    "it would leave for a restart."
)


@dataclass(frozen=True)
class ErrorRemedy:
    """What an error_type means and what the caller does about it.

    ``remediation`` is ordered: the first step is the one that fixes the case
    that actually occurs. ``do_not`` names the wrong fix that looks right, and
    exists because a caller that is only told "no" reaches for the workaround
    the refusal was protecting against.

    ``cli_remediation`` is the same steps in the order a person who typed a
    command reads them, and is set only where the two readers of one refusal
    have different first moves. It is a reordering and never a second text: the
    steps are the same objects, so a step edited once is edited for both, and a
    step added to one ordering and forgotten in the other is caught by the guard
    over this catalogue rather than shipped as advice one reader never sees.
    ``remediation`` stays the ordering an agent over MCP reads, which is who
    most refusals on this surface reach.
    """

    meaning: str
    remediation: tuple[str, ...]
    do_not: tuple[str, ...] = ()
    cli_remediation: tuple[str, ...] = ()

    def as_json(self) -> JsonObject:
        values = _substitutions()
        payload: JsonObject = {"meaning": self.meaning.format(**values), "remediation": [step.format(**values) for step in self.remediation]}
        if self.do_not:
            payload["do_not"] = [step.format(**values) for step in self.do_not]
        return payload


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def safe_user_root() -> str:
    """The per-user root this tool creates for itself on either platform.

    Named in remediation as somewhere a configuration or a ``state_root`` can be
    put when the discovered default cannot be used: a redirected profile
    directory, a roaming share, a location the operator would rather not use.
    """
    return str(_home() / ".agentic-hil")


def safe_state_root_suggestion() -> str:
    return str(Path(safe_user_root()) / "state")


def safe_user_config_suggestion() -> str:
    return str(Path(safe_user_root()) / "projects" / "<name>-<digest>" / "config.yaml")


def _substitutions() -> dict[str, str]:
    return {
        "safe_user_root": safe_user_root(),
        "safe_state_root": safe_state_root_suggestion(),
        "safe_user_config": safe_user_config_suggestion(),
        "reopen_command": CONFIG_REOPEN_COMMAND,
        "grant_command": CONFIG_GRANT_COMMAND,
        "revoke_command": CONFIG_REVOKE_COMMAND,
        "test_plan_reference": TEST_PLAN_URI,
        # The key a `permission_denied` entry is about, which the catalogue
        # cannot know: it is a fact about the refusal in hand, not about this
        # host. The generic shape stands where no refusal is being rendered (the
        # MCP error reference, which serves the entry to a reader who has not
        # met one yet), and `remediation_fields(permission=...)` replaces it with
        # the actual key when a result carries one (#443).
        "permission": PERMISSION_KEY_PLACEHOLDER,
        "reinstall_first_step": reinstall_first_step(),
    }


def _host_locks_running_files() -> bool:
    """Whether this platform refuses to replace the files of a running process.

    The same question `upgrade._host_locks_running_files` asks, spelled again
    here rather than imported: `upgrade` imports this module, so an import the
    other way would be a cycle. A function rather than a constant for the same
    reason it is one there: it is the seam a test replaces to read either side of
    the branch on whichever host the suite happens to run on, and the alternative
    a test reaches for otherwise is writing a platform name into the shared `os`
    module, which this suite has been broken by twice.
    """
    return os.name == "nt"


def reinstall_first_step() -> str:
    """What comes before a reinstall, in the terms of the host it will be run on.

    On a host that refuses to delete a file mapped as a running image, a
    reinstall removes the environment first and that delete fails while the MCP
    server the host started is running out of it: closing the host is not a
    precaution there, it is the difference between a repair and a half-removed
    installation. Everywhere else the old files are unlinked while the processes
    using them keep reading their own copies, so the reinstall goes through with
    a server up and the thing that is true instead is that the server keeps
    answering with the release it imported.

    Both sentences were on one bench at once until now: the Windows one was
    printed as step 1 of the pin refusal on a Linux host, which sent an operator
    to close sessions over a failure their machine does not have. A step whose
    subject is the host has to be chosen by the host, and the catalogue is where
    that choice belongs, because which reader a step is for is part of what the
    step says.
    """
    if _host_locks_running_files():
        return (
            "Close the agent host first. The command below reinstalls the environment, which on this host means "
            "deleting it, and that delete fails while the MCP server the host started is still running out of it. "
            "`agentic-hil upgrade` moves the launcher on PATH out of the manager's way before it runs; a reinstall "
            "typed by hand has nothing of the kind, and the delete it starts with is the step that fails."
        )
    return (
        "The command below can be run with a server up. On this host the old files are unlinked while the process "
        "using them goes on reading its own copy, so nothing fails and nothing is lost. What that process does not "
        "do is pick up the new release: the host that started it still has to be restarted afterwards, and until it "
        "is, that server answers with the release it imported."
    )


# The one thing that fixes a proxy neither the manager's roots nor this machine's
# store trusts. Standing text, which is why it lives here rather than beside its
# one caller: `upgrade.py` attaches it as a case-specific `next_steps` entry on the
# runs whose own words name a trust failure this machine's store did not answer,
# and the same string reaches `installation_broken` and
# `installation_changed_after_failed_upgrade`, whose own catalogue entries say
# nothing about certificates. It is deliberately not a standing `upgrade_failed`
# remediation step: a run that got past the proxy and then failed for a reason of
# its own carries `certificates` too, so an unconditional CA imperative would
# contradict the very result that says the store already worked. The catalogue
# points at these measured steps through its conditional `certificates` clause
# instead.
#
# Named as a step and never performed: it writes to a trust store, which is the
# operator's, and the alternative an impatient reader reaches for is a switch
# that turns verification off, which this project offers nowhere.
INSTALL_THE_PROXY_CA = (
    "Install the proxy's own CA certificate into this machine's certificate store. Until that is done there is "
    "nothing this command can be pointed at that trusts what the proxy presents, and no switch that turns "
    "verification off is a fallback. TROUBLESHOOTING.md section 1 is the rest of it."
)


# Scoped keys fall back to the bare key. Pass the constructor to each table so
# ErrorRemedy and its host-specific formatting can stay here.
ERROR_CATALOGUE: dict[str, ErrorRemedy] = {
    **setup_remedies(ErrorRemedy),
    **operations_remedies(ErrorRemedy),
    **backends_remedies(ErrorRemedy),
}


def remediation_fields(error_type: str | None, scope: str | None = None, *, permission: str | None = None) -> JsonObject:
    """The remediation fields for an error, or an empty object when none is known.

    Merge the result into a failing payload. Empty for every error_type the
    catalogue does not cover, so callers can apply it unconditionally without
    inventing advice for errors nobody has written a fix for.

    ``permission`` is the one substitution the catalogue cannot supply itself:
    the dotted key a `permission_denied` is about is a fact about the refusal in
    hand. Given, it fills the `{permission}` placeholder in that entry's steps,
    so the advice names the key the operator has to move; left out, the generic
    shape stands and the entry still reads (#443).
    """
    remedy = lookup_remedy(error_type, scope)
    if remedy is None or (permission is None and _needs_a_permission_key(remedy)):
        return {}
    values = {**_substitutions(), **({"permission": permission} if permission else {})}
    payload: JsonObject = {"remediation": [step.format(**values) for step in remedy.remediation]}
    if remedy.do_not:
        payload["do_not"] = [step.format(**values) for step in remedy.do_not]
    return payload


def run_remediation_fields(run_error: object) -> JsonObject:
    """The advice for the error a plan run publishes, whatever that error is.

    Looked up by the published type itself, under `TEST_REACTOR_SCOPE` with the
    bare entry behind it, rather than from a list of the types a run is known to
    fail with: a run passes up whatever its failing step answered, a debug
    session's target type included, and a list would leave every type it did
    not name without the fix its entry already holds. Empty for a value that is
    not a type, and for a type the catalogue has no entry for."""
    if not isinstance(run_error, str) or not run_error:
        return {}
    return remediation_fields(run_error, TEST_REACTOR_SCOPE)


def with_run_remediation(result: JsonObject) -> JsonObject:
    """`result`, a failed run's answer, with the advice for the error it publishes.

    A result that carries advice already keeps it: that advice was chosen where
    more was known than the type, such as the scope a coordinator refusal was
    answered under or the permission key a preflight refusal names. Filled in
    place and returned, so a caller can wrap the answer it is about to hand
    back."""
    if result.get("ok") is False and "remediation" not in result:
        result.update(run_remediation_fields(result.get("error_type")))
    return result


def _needs_a_permission_key(remedy: ErrorRemedy) -> bool:
    """Whether this entry's advice is about one named key and nothing else.

    `permission_denied` is the one error_type two unlike refusals share. Most of
    them are a key that is closed, and the entry tells the operator which key to
    move. A few are not a key at all: a symbol outside `debug.allowed_symbols`,
    a dump over `debug.max_dump_size_bytes`. Handing those the keyed entry would
    tell an operator to grant a permission that has nothing to do with the
    refusal, so an entry whose steps are written around `{permission}` answers
    only for a refusal that supplies one. `catalogue_entry` is unaffected: a
    reader browsing the error reference has met no refusal, and the generic
    shape is what they are there to read.
    """
    return any("{permission}" in step for step in (*remedy.remediation, *remedy.do_not))


def command_line_remediation(error_type: str | None, scope: str | None, steps: list[str]) -> list[str] | None:
    """``steps`` reordered for a person at a shell, or None when nothing moves.

    The catalogue decides this, not the renderer: which reader a step is for is
    part of what the step says, and a rendering layer that reordered advice by
    its own rule would be a second source of truth about it.

    None means "print what the document carries", and it is the answer to three
    different questions on purpose: this error has no separate ordering for a
    person; there is no catalogue entry at all; or the steps in hand are not
    this entry's, because a caller built its own list or added to one. The last
    is what the multiset comparison is for. Reordering a list this entry does
    not account for would drop or duplicate somebody's advice, and the one thing
    a renderer may never do to a refusal is change what it says.
    """
    remedy = lookup_remedy(error_type, scope)
    if remedy is None or not remedy.cli_remediation:
        return None
    values = _substitutions()
    ordered = [step.format(**values) for step in remedy.cli_remediation]
    return ordered if sorted(ordered) == sorted(steps) else None


def lookup_remedy(error_type: str | None, scope: str | None = None) -> ErrorRemedy | None:
    if not error_type:
        return None
    if scope:
        scoped = ERROR_CATALOGUE.get(f"{error_type}:{scope}")
        if scoped is not None:
            return scoped
    return ERROR_CATALOGUE.get(error_type)


def catalogue_entry(key: str) -> JsonObject | None:
    remedy = ERROR_CATALOGUE.get(key)
    if remedy is None:
        return None
    error_type, _, scope = key.partition(":")
    values = _substitutions()
    entry: JsonObject = {"error_type": error_type}
    if scope:
        entry["scope"] = scope
    # `meaning` is substituted like the steps are. What a refusal *means* can turn
    # on the machine as much as what to do about it does (whether the discovered
    # default under %APPDATA% is itself the case being described depends on this
    # host's join state), and a placeholder that reached a reader verbatim would be
    # worse than the flat claim it replaced.
    entry["meaning"] = remedy.meaning.format(**values)
    entry["remediation"] = [step.format(**values) for step in remedy.remediation]
    if remedy.do_not:
        entry["do_not"] = [step.format(**values) for step in remedy.do_not]
    return entry


# ---------------------------------------------------------------------------
# What a quarantine reason asks the operator to verify.
#
# `agentic-hil recover --confirm-safe-state` is a signature: the operator attests
# that the physical bench is in a safe state. A signature over a claim the signer
# cannot judge is worthless, so every reason that can hold a bench carries the
# four facts the signer needs: what was being attempted when confirmation was
# lost, what is still confirmed, what nobody on this host can know any more, and
# what to check on the physical board before signing. These travel with every
# quarantined tool result and with `hardware_lease_status`; this catalogue is the
# one place the texts live.


@dataclass(frozen=True)
class QuarantineReasonGuide:
    """The four facts an operator needs before signing off one quarantine reason.

    ``attempted`` is the action whose outcome was lost, ``confirmed`` what is
    still known to hold, ``unknown`` the exact gap that makes a machine answer
    impossible (the justification for needing a human at all), and
    ``physical_check`` what that human verifies on the bench before running
    `agentic-hil recover --confirm-safe-state`.
    """

    attempted: str
    confirmed: str
    unknown: str
    physical_check: str

    def as_json(self, reason: str) -> JsonObject:
        return {
            "reason": reason,
            "attempted": self.attempted,
            "confirmed": self.confirmed,
            "unknown": self.unknown,
            "physical_check": self.physical_check,
        }


_AUDIT_CONFIRMED = (
    "Everything up to the last committed audit record happened as that record says; the failure is in persisting "
    "evidence, not a report of damage."
)
_AUDIT_UNKNOWN = (
    "Whether the actions since the last committed record reached the device, and in what order: the evidence channel "
    "itself is what broke, so no later record can answer this."
)
_AUDIT_PHYSICAL_CHECK = (
    "Fix the audit destination first (free disk space, permissions on the reports and logs directories under "
    "state_root), read the last committed report with `agentic-hil` `get_last_report`, confirm the board matches what "
    "it describes (firmware, running/halted, wiring), and only then sign."
)


def _audit_guide(attempted: str) -> QuarantineReasonGuide:
    return QuarantineReasonGuide(attempted=attempted, confirmed=_AUDIT_CONFIRMED, unknown=_AUDIT_UNKNOWN, physical_check=_AUDIT_PHYSICAL_CHECK)


_DEBUG_SESSION_PHYSICAL_CHECK = (
    "Check that no leftover debug server (OpenOCD/GDB) process is holding the probe, power-cycle or reset the target "
    "into a defined state by its own controls, confirm the expected firmware banner or LED pattern, then sign."
)
_EXCEPTION_UNKNOWN = (
    "Where the operation stopped: what had already been sent to the device and what had not. An exception carries no "
    "abort point, so the device may hold a partial effect."
)


def _discovery_exception_guide(tool: str) -> QuarantineReasonGuide:
    return QuarantineReasonGuide(
        attempted=f"`{tool}` was reading the attached probe (enumeration plus a HOTPLUG connect) when it was interrupted by an exception.",
        confirmed="The read intended no stimulus: discovery connects without resetting and writes nothing to the target.",
        unknown="Whether a toolchain process is still running and holding the probe, and whether the connect completed or aborted mid-handshake.",
        physical_check="Check for leftover debugger processes holding the probe, unplug/replug the probe if its LED shows a stuck connection, confirm the target still runs its firmware, then sign.",
    )


def _discovery_audit_guide(tool: str) -> QuarantineReasonGuide:
    return _audit_guide(f"`{tool}` read the attached probe and then could not write the audit record of that read.")


def _terminal_audit_guide(tool: str) -> QuarantineReasonGuide:
    return QuarantineReasonGuide(
        attempted=f"`{tool}` read the attached probe, released its leases cleanly, and then could not commit the record saying so.",
        confirmed="The probe read completed and every lock was handed back; the hardware itself finished in the state the read left it.",
        unknown="Nothing about the board: what is missing is the durable record; until it exists, later readers cannot distinguish this from a read that ended badly.",
        physical_check="Restore the audit destination (disk space, permissions under state_root); no board inspection is required beyond confirming the probe is idle, then sign.",
    )


QUARANTINE_REASON_GUIDES: dict[str, QuarantineReasonGuide] = {
    # -- Coordination lifecycle -------------------------------------------------
    "owner_process_exited_without_release": QuarantineReasonGuide(
        attempted="A previous Agentic HIL process held this project's hardware and exited without confirming its cleanup.",
        confirmed="The dead owner can no longer touch the device; its machine-wide device lock died with it.",
        unknown="What its last action was and whether it completed: the process ended without recording a confirmed safe state, so the board may hold a partial flash, an open session's halt, or stale stimulus.",
        physical_check="Confirm no orphaned debugger/serial/CAN process is running, power-cycle or reset the target by its own controls, verify the expected firmware runs, then sign.",
    ),
    "owner_closed_with_active_lease": QuarantineReasonGuide(
        attempted="This Agentic HIL service shut down while a hardware lease was still active.",
        confirmed="The shutdown itself released the machine-wide device lock; no Agentic HIL process is driving the device any more.",
        unknown="The state the interrupted call left the device in: the lease never reported a confirmed safe state.",
        physical_check="Verify the device is idle (no unexpected output on its console, expected firmware running), reset it by its own controls if in doubt, then sign.",
    ),
    "safe_state_unconfirmed": QuarantineReasonGuide(
        attempted="A hardware lease was released without its holder confirming the device reached a safe state.",
        confirmed="The release itself was recorded; the device is no longer being driven.",
        unknown="Whether the device is in the state the last operation intended: the holder explicitly declined to confirm it.",
        physical_check="Inspect the board for the state the last report describes (firmware, run/halt, outputs), drive it to a known state by its own controls, then sign.",
    ),
    "process_reap_unconfirmed": QuarantineReasonGuide(
        attempted="A hardware lease was released, but the toolchain processes it had started could not all be confirmed terminated.",
        confirmed="The lease's own records were committed; the device lock is back.",
        unknown="Whether a leftover child process (debug server, bridge) is still attached to the device and able to act on it.",
        physical_check="List running processes for leftover debugger/bridge children and end them, confirm the probe and port are free, then sign.",
    ),
    "audit_broken": _audit_guide("A hardware lease was released while its audit trail was broken."),
    # Literal keys, not imports from agentic_hil.coordination: this catalogue is
    # a leaf module, and the reason strings are the stable contract persisted in
    # incident records.
    "lease_release_unconfirmed": QuarantineReasonGuide(
        attempted="A clean release could not persist its own record or hand back a lock; the hardware action itself had already completed.",
        confirmed="The device saw nothing after the completed action; this is a host-side persistence fault.",
        unknown="Whether the on-disk coordination state matches memory; retrying the release settles it without touching the board.",
        physical_check="Usually none: this reason is machine-recoverable, and the next hardware call retries the release itself. If it persists, fix the state_root filesystem, then sign.",
    ),
    # -- Machine recovery and dispatch guards ----------------------------------
    "machine_recovery_failed": QuarantineReasonGuide(
        attempted="The service was verifying a recoverable incident (process reap plus probe re-read, possibly a reset into halt) and the verification itself raised.",
        confirmed="The original incident is unchanged; recovery never attested a safe state.",
        unknown="Whether the recovery's own reset or probe read reached the target before failing.",
        physical_check="Treat the board as holding the original incident: reset it by its own controls, confirm the expected firmware state, then sign.",
    ),
    "run_recovery_failed": QuarantineReasonGuide(
        attempted="A run failed, and the recovery action its abort calls (process reap, a reset into halt where the policy and the probe's grants allow it, then a probe re-read) raised instead of finishing.",
        confirmed="The run's own verdict stands and its reports are written. Nothing after the raise touched the device.",
        unknown="How far the recovery got: whether the reset reached the target before it failed, and therefore whether the board is halted, running the code the failed run left on it, or somewhere between.",
        physical_check="Treat the board as the failed run left it. Reset it by its own controls, confirm it holds the firmware you expect, then sign.",
    ),
    "machine_recovery_audit_broken": _audit_guide("Machine recovery verified a safe state but could not persist the attestation record, so the quarantine stands."),
    "unknown_hardware_exception": QuarantineReasonGuide(
        attempted="A hardware tool call raised an exception the service could not classify.",
        confirmed="The exception was contained and reported; no further calls have touched the device since.",
        unknown=_EXCEPTION_UNKNOWN,
        physical_check="Read the failure report for the tool that raised, put the device into a known state by its own controls, confirm it responds normally, then sign.",
    ),
    "hardware_exception_audit_broken": _audit_guide("A hardware tool call failed and the failure report itself could not be persisted."),
    "lease_release_report_audit_broken": _audit_guide("A one-shot debugger call released its lease and the final report of that release could not be persisted."),
    # -- Debugger one-shots and sessions ---------------------------------------
    "debugger_readonly_result_unconfirmed": QuarantineReasonGuide(
        attempted="A read-only probe call (probe discovery or probe_target) named an abort point before the target and still returned a result the host could not settle: an unknown or partial side effect, or cleanup left outstanding.",
        confirmed="The backend's own report says the target was never contacted (`target_contacted: false`), so the board keeps the state the last effectful call left.",
        unknown="Why a call that never reached the target reported an effect at all; a read-only re-read settles it, which is why this reason is machine-recoverable.",
        physical_check="Normally none: the next hardware call re-reads the probe and clears this itself. If the probe stays unreachable, reseat it, then sign.",
    ),
    "debugger_readonly_target_state_unconfirmed": QuarantineReasonGuide(
        attempted="A read-only probe call (probe discovery or probe_target) failed without naming where it stopped: the backend was killed at its deadline, or it reported a failure that does not place the abort point before the target.",
        confirmed="The toolchain child process was reaped, so nothing from this call can still act on the board.",
        unknown="Whether the read reached the target before it stopped. A read on this bench is not passive (an SWD attach halts the core), and a process killed at its deadline never ran the shutdown in its own command string, so the core may be sitting halted with nothing to resume it.",
        physical_check=(
            "Reset the board by its own controls and confirm the firmware runs before signing. "
            "Automatic recovery under `reset_halt` requires a debugger that supports halt and permission to reset and probe. "
            "A re-read alone only confirms that the target answers."
        ),
    ),
    "debugger_result_unconfirmed": QuarantineReasonGuide(
        attempted="flash_firmware or reset_target reported an outcome the host could not confirm.",
        confirmed="The command was issued through the configured toolchain and its output was captured in the log the report names.",
        unknown="Whether the flash or reset reached the target and completed: the firmware on the board and its run state may be either the old or the new one.",
        physical_check=(
            "Check the firmware's version banner or expected behavior. Reflash or reset the board by its own controls "
            "if needed before signing. Automatic recovery under `reset_halt` requires a debugger that supports halt "
            "and permission to reset and probe."
        ),
    ),
    "debugger_call_exception": QuarantineReasonGuide(
        attempted="A debugger call raised an exception instead of returning a result.",
        confirmed="The lease was captured before anything ran; no later call has driven the probe.",
        unknown="Whether the toolchain child process was reaped and what it sent before the exception: a returned result would have proven the child was terminated, an exception proves nothing.",
        physical_check="Check for leftover debugger processes holding the probe, confirm the target's firmware state, then sign.",
    ),
    "debug_session_start_unconfirmed": QuarantineReasonGuide(
        attempted="debug_start_session started a debug server against the target and could not confirm the session's state.",
        confirmed="What the phase fields of the failure report say: `load_phase` records how far startup provably got.",
        unknown="Whether the server halted, reset, or partially loaded firmware onto the target before failing.",
        physical_check=_DEBUG_SESSION_PHYSICAL_CHECK,
    ),
    "debug_session_result_unconfirmed": QuarantineReasonGuide(
        attempted="A debug session command (symbol read, dump) reported an outcome the host could not confirm.",
        confirmed="The session was attached under a lease and every prior command is in the session log.",
        unknown="Whether the failed command changed target state before failing.",
        physical_check=_DEBUG_SESSION_PHYSICAL_CHECK,
    ),
    "debug_breakpoint_cleanup_unconfirmed": QuarantineReasonGuide(
        attempted="Setting or clearing breakpoints could not be confirmed against the backend.",
        confirmed="The session log records every breakpoint command issued.",
        unknown="Whether hardware breakpoints remain armed on the target: firmware run under a leftover breakpoint stops where nobody expects.",
        physical_check="A successful debug_clear_breakpoints reconciled against the backend clears this without an operator; otherwise power-cycle the target so the debug unit forgets its breakpoints, then sign.",
    ),
    "debug_target_state_unconfirmed": QuarantineReasonGuide(
        attempted="debug_continue or debug_halt lost confirmation of whether the target is running or halted.",
        confirmed="The session is still owned; the command sequence up to the failure is in the session log.",
        unknown="Whether the target is currently running or halted.",
        physical_check="A successful debug_halt clears this without an operator only while the session status is not error; if the session is in error, stop it with debug_stop_session before starting another session. Otherwise observe the board (heartbeat LED, console output) to see whether firmware runs, reset it by its own controls, then sign.",
    ),
    "debug_session_cleanup_unconfirmed": QuarantineReasonGuide(
        attempted="debug_stop_session could not confirm the debug server and GDB were torn down.",
        confirmed="The stop was requested and recorded; no new session can start over the remains.",
        unknown="Whether a server process still holds the probe and whether the target was left halted.",
        physical_check=_DEBUG_SESSION_PHYSICAL_CHECK,
    ),
    "debug_audit_broken": _audit_guide("A debug session status read surfaced a broken audit latch: session evidence can no longer be persisted."),
    "debug_coordination_report_audit_broken": _audit_guide("A debugger call completed but its lease-status report could not be persisted."),
    "debug_backend_cleanup_exception": QuarantineReasonGuide(
        attempted="Service shutdown raised while closing the debug backend.",
        confirmed="The shutdown error and any cleanup errors were reported to the caller that closed the service.",
        unknown="Whether the debug server was torn down and the target released.",
        physical_check=_DEBUG_SESSION_PHYSICAL_CHECK,
    ),
    "debug_shutdown_reporting_failed": QuarantineReasonGuide(
        attempted="Service shutdown stopped the debug session but could not report or release it cleanly.",
        confirmed="The backend close itself succeeded; the failure is in the closing report or release.",
        unknown="Whether the recorded state matches the session's real end state.",
        physical_check=_DEBUG_SESSION_PHYSICAL_CHECK,
    ),
    # -- COM ports --------------------------------------------------------------
    "com_open_interrupted": QuarantineReasonGuide(
        attempted="com_session_start was interrupted (for example by Ctrl-C) while opening the serial port.",
        confirmed="No stimulus was written: the session never reached a writable state.",
        unknown="Whether the OS handle was left open and whether the modem lines (DTR/RTS) were left asserted: on a board that wires DTR to reset, that holds the target in reset.",
        physical_check="Confirm no process holds the port, that the target is not held in reset (its firmware runs), then sign.",
    ),
    "com_open_cleanup_unconfirmed": QuarantineReasonGuide(
        attempted="com_session_start failed and could not confirm the partially opened port was closed again.",
        confirmed="No stimulus was written; the failure happened during open or its rollback.",
        unknown="Whether the port handle is still open and holding modem lines.",
        physical_check="Confirm the port is free (no process holds it) and the target is not held in reset, then sign.",
    ),
    "com_write_effect_unconfirmed": QuarantineReasonGuide(
        attempted="com_write raised while writing stimulus to the port.",
        confirmed="Everything before this write is in the COM log; reads are unaffected.",
        unknown="How many of the requested bytes reached the wire: the target may have received a truncated command.",
        physical_check="Check the device console/behavior for a partially applied command, bring the device to a known state by its own controls, then sign.",
    ),
    "serial_write_incomplete": QuarantineReasonGuide(
        attempted="com_write sent a payload of `bytes_requested` bytes, and the line took fewer of them.",
        confirmed="`bytes_written` bytes reached the line and the rest never left the host: every write returned normally, and the COM log records exactly the bytes that were sent. Nothing is quarantined and the session stays usable.",
        unknown="What the target made of a partial message: whether it ignored it, is waiting for the rest, or acted on what arrived.",
        physical_check="No signature is owed and `agentic-hil recover` has nothing to settle. Call `com_read` to see how the target took the partial message, then send the missing bytes or bring the target to a known state by its own protocol before the next command.",
    ),
    "com_buffer_clear_unconfirmed": QuarantineReasonGuide(
        attempted="Clearing the port's receive buffer failed after the OS-level clear had started.",
        confirmed="No stimulus was written; only received bytes were being discarded.",
        unknown="Whether the OS buffer was fully cleared, so a later read may mix old and new bytes.",
        physical_check="Usually none: this reason is machine-recoverable by a re-read. If it persists, close whatever else holds the port, then sign.",
    ),
    "com_cleanup_unconfirmed": QuarantineReasonGuide(
        attempted="Stopping a COM session could not confirm the port was closed and the reader stopped.",
        confirmed="The session is out of service; no further writes are possible through it.",
        unknown="Whether the OS handle and reader thread are really gone, and with them the port's modem-line state.",
        physical_check="Confirm the port is free and the target is not held in reset, then sign.",
    ),
    "com_effect_unconfirmed": QuarantineReasonGuide(
        attempted="A COM call reported a side effect it could not confirm.",
        confirmed="Everything before it is in the COM log.",
        unknown="Whether the unconfirmed stimulus reached the target.",
        physical_check="Check the device behavior against the last confirmed log entries, bring it to a known state, then sign.",
    ),
    "com_reader_audit_broken": _audit_guide("The background COM reader received bytes it could not append to the audit log."),
    "com_write_audit_broken": _audit_guide("A COM write happened (or failed) and its audit entry could not be written."),
    "com_audit_broken": _audit_guide("Stopping a COM session could not write its closing audit entry."),
    "com_report_audit_broken": _audit_guide("A COM call completed but its report could not be persisted."),
    # -- Power supplies (#733) ---------------------------------------------------
    "power_supply_state_unconfirmed": QuarantineReasonGuide(
        attempted="A power supply call was writing a set point, a protection threshold or the output, and lost the supply's answer or failed part-way.",
        confirmed="Every write before the lost one was read back; the result's `last_known_output` is the last state read.",
        unknown="Whether the last write took effect: the supply's set point, protection or output may be the old value or the new one.",
        physical_check="Read the set points and the output state on the supply itself, bring the output to the state the board needs, then sign.",
    ),
    "power_supply_above_limit": QuarantineReasonGuide(
        attempted="A power supply call wrote a set point within the owner's limit, and the supply read it back above that limit.",
        confirmed="The supply answered: the set point it holds is the `read_back_above_limit` value, above the limit the owner set.",
        unknown="Whether the output is on, and with it whether that value already reaches the board: not every supply reads its output state back.",
        physical_check="Switch the output off on the supply itself, bring the set point within the limit by hand, then sign.",
    ),
    "power_supply_report_audit_broken": _audit_guide("A power supply call completed but its report could not be persisted."),
    # -- SCPI adapters (#1229) ---------------------------------------------------
    "adapter_output_unconfirmed": QuarantineReasonGuide(
        attempted="A session with an SCPI adapter that may be driven ended, and the instrument did not confirm that its output is off.",
        confirmed="`OUTP OFF` was sent unless the program was gone or another unit had answered, and the program has ended.",
        unknown="Whether the output is still on, and with it whether the last voltage, current or fault still reaches the board.",
        physical_check="Look at the instrument itself and switch its output off there, confirm the board no longer sees the signal, then sign.",
    ),
    "adapter_report_audit_broken": _audit_guide("An SCPI adapter call completed but its report could not be persisted."),
    # -- CAN buses --------------------------------------------------------------
    "can_open_interrupted": QuarantineReasonGuide(
        attempted="can_session_start was interrupted while opening the adapter.",
        confirmed="No frame was sent: the session never reached a writable state.",
        unknown="Whether the adapter channel was left initialized and participating on the bus.",
        physical_check="Confirm no process holds the adapter and the bus shows normal traffic (no error flood), then sign.",
    ),
    "can_open_cleanup_unconfirmed": QuarantineReasonGuide(
        attempted="can_session_start failed and could not confirm the partially opened adapter was shut down.",
        confirmed="No frame was sent by this session.",
        unknown="Whether the adapter channel is still initialized: a channel brought up at the wrong bitrate disturbs the bus just by listening.",
        physical_check="Confirm the adapter is free and the bus shows normal traffic at the expected bitrate, then sign.",
    ),
    "can_session_setup_cleanup_unconfirmed": QuarantineReasonGuide(
        attempted="CAN session setup failed after the adapter opened, and closing the adapter failed too.",
        confirmed="No frame was sent by this session.",
        unknown="Whether the adapter is still open on the bus.",
        physical_check="Confirm the adapter is free and bus traffic is normal, then sign.",
    ),
    "can_send_effect_unconfirmed": QuarantineReasonGuide(
        attempted="can_send raised while transmitting a frame.",
        confirmed="Every earlier frame is in the CAN log.",
        unknown="Whether the frame reached the bus: receivers may have acted on it.",
        physical_check="Check the devices on the bus for the effect of the possibly-sent frame, bring them to a known state, then sign.",
    ),
    "can_read_effect_unconfirmed": QuarantineReasonGuide(
        attempted="can_read raised while receiving.",
        confirmed="Reading transmits nothing; the bus was not stimulated by this call.",
        unknown="Whether the adapter or its bridge process is still in a defined state.",
        physical_check="Confirm the adapter answers again (or replug it) and the bridge process is gone, then sign.",
    ),
    "can_adapter_cleanup_unconfirmed": QuarantineReasonGuide(
        attempted="Stopping a CAN session could not confirm the adapter was shut down.",
        confirmed="The session is out of service; no further frames can be sent through it.",
        unknown="Whether the adapter still participates on the bus.",
        physical_check="Confirm the adapter is free and bus traffic is normal, then sign.",
    ),
    "can_participant_attach_unconfirmed": QuarantineReasonGuide(
        attempted="Attaching a named CAN participant to the shared broker did not return a confirmed result.",
        confirmed="The attach path sends no CAN frame and the participant session was not admitted for use.",
        unknown="Whether the broker accepted the participant connection before its reply was lost.",
        physical_check="Confirm the broker has no active connection for this participant, the adapter remains under the broker, and bus traffic is normal, then sign.",
    ),
    "can_effect_unconfirmed": QuarantineReasonGuide(
        attempted="A CAN call reported a side effect it could not confirm.",
        confirmed="Everything before it is in the CAN log.",
        unknown="Whether the unconfirmed frame reached the bus.",
        physical_check="Check the devices on the bus against the last confirmed log entries, then sign.",
    ),
    "can_queue_clear_audit_broken": _audit_guide("Clearing the CAN receive queue could not be audited."),
    "can_audit_broken": _audit_guide("Stopping a CAN session could not write its closing audit entry."),
    "can_report_audit_broken": _audit_guide("A CAN call completed but its report could not be persisted."),
    # -- Configuration adoption / generation (both callers of the shared read) --
    "config_adopt_discovery_exception": _discovery_exception_guide("project_config_adopt_hardware"),
    "config_create_discovery_exception": _discovery_exception_guide("project_config_create"),
    "config_adopt_discovery_audit_broken": _discovery_audit_guide("project_config_adopt_hardware"),
    "config_create_discovery_audit_broken": _discovery_audit_guide("project_config_create"),
    "config_adopt_terminal_audit_broken": _terminal_audit_guide("project_config_adopt_hardware"),
    "config_create_terminal_audit_broken": _terminal_audit_guide("project_config_create"),
}

_UNKNOWN_REASON_GUIDE = QuarantineReasonGuide(
    attempted="A hardware operation recorded a quarantine reason this build has no catalogue entry for (it may come from a different Agentic HIL version).",
    confirmed="Only what the incident's own records say; read `hardware_lease_status` and `get_last_report`.",
    unknown="What the recording version meant by this reason; treat the device state as unknown.",
    physical_check="Read the failure report the incident references, verify the device against it on the bench, then sign.",
)


def quarantine_reason_details(reasons: list[str]) -> list[JsonObject]:
    """The signer's view of each reason, in the order the reasons occurred.

    Unknown reasons get the explicit fallback rather than nothing: an incident
    persisted by another version still has to be resolvable at this one's CLI.
    """
    return [QUARANTINE_REASON_GUIDES.get(reason, _UNKNOWN_REASON_GUIDE).as_json(reason) for reason in reasons]


def attach_quarantine_guidance(result: JsonObject) -> JsonObject:
    """Attach the per-reason guidance to a result that names a cleanup reason.

    Applied at reporting time, never persisted: records and audit reports keep
    only the reason strings, so catalogue text can improve between versions
    without stale copies surviving in state files.

    Keyed off the reason rather than off the gate. Since the quarantine narrowed
    to the audit families, most reasons name something a call could not confirm
    without the bench being held for it, and what was attempted, what still
    holds, what stays unknown and what to check on the board is exactly as
    useful then as it was when a person had to sign for it. So a result that
    carries a cleanup reason carries its guidance, blocked or not."""
    if result.get("quarantined") is not True and result.get("cleanup_required") is not True and not result.get("cleanup_reasons"):
        return result
    listed = result.get("cleanup_reasons")
    reasons = [reason for reason in listed if isinstance(reason, str) and reason] if isinstance(listed, list) else []
    if not reasons or "quarantine_guidance" in result:
        return result
    return {**result, "quarantine_guidance": quarantine_reason_details(reasons)}


# Exactly what each backend reads out of a `debuggers.<name>` entry. "required"
# means the backend cannot work without it; "discovered" means it is found
# automatically when unset; "ignored" means the backend never reads it, so
# setting it changes nothing; "refused" means the loader refuses the entry that
# carries it (with an "enum", a value outside it). `"unset": "refused"` marks a
# required field no default or fallback stands in for, so the loader refuses
# the entry without it.
_PROBE_BACKEND_COM_PORT: JsonObject = {
    "status": "refused",
    "note": "Only an esptool entry names a com_ports entry; this backend is identified by its probe, so the key is refused at load. project_config_set does not remove it either, so an entry leaves esptool only in the file, by the operator's hand.",
}
DEBUGGER_FIELD_MATRIX: JsonObject = {
    "probe-rs": {
        "tool": "probe-rs 0.32.x",
        "type": {"status": "required", "value": "probe-rs", "note": "Verified flash, run reset, target probe and USB probe inventory. Typed debugging and symbol reads are unavailable."},
        "executable": {"status": "discovered", "note": "Uses native probe-rs from PATH unless configured explicitly. The executable must report version 0.32.x."},
        "gdb_server_executable": {"status": "ignored"},
        "com_port": _PROBE_BACKEND_COM_PORT,
        "probe_id": {"status": "required", "unset": "refused", "note": "Exact USB probe serial. A live listing supplies the VID and PID. Duplicate or inaccessible matches are refused."},
        "target_type": {"status": "required", "unset": "refused", "note": "Built-in probe-rs chip name, checked with chip info before contact. Set in the authoritative configuration."},
        "interface": {"status": "ignored"},
        "interface_cfg": {"status": "ignored"},
        "target_cfg": {"status": "ignored"},
        "connect_mode": {"status": "optional", "default": "hotplug", "enum": ["hotplug", "under_reset"], "note": "under_reset applies to flashing only and requires a wired reset line."},
        "flash_address": {"status": "conditional", "note": "Required for BIN only. ELF and Intel HEX carry their addresses."},
    },
    "picotool": {
        "tool": "picotool 2.x",
        "type": {"status": "required", "value": "picotool", "note": "Flashes, reboots and probes RP2040 and RP2350 boards through their USB ports. Typed debug is unavailable."},
        "executable": {"status": "discovered", "note": "Uses native picotool on PATH unless configured explicitly. " + _PICOTOOL_RELEASES},
        "gdb_server_executable": {"status": "ignored"},
        "com_port": _PROBE_BACKEND_COM_PORT,
        "probe_id": {"status": "required", "unset": "refused", "note": "The board's USB serial for every device command and its physical lease. For a running application with USB stdio, use the serial from com_ports_list."},
        "target_type": {"status": "optional", "note": "rp2040 or rp2350. A configured family must match the board before flashing. Picotool 2.0.0 leaves the running chip family unknown. " + _PICOTOOL_WINDOWS_FLASH},
        "interface": {"status": "ignored"},
        "interface_cfg": {"status": "ignored"},
        "target_cfg": {"status": "ignored"},
        "connect_mode": {"status": "refused", "default": "hotplug", "enum": ["hotplug"], "note": "The board is reached through USB. under_reset is refused at load."},
        "flash_address": {"status": "conditional", "note": "Required only for BIN. Use a 4 KiB-aligned address in the first XIP flash window, from 0x10000000 up to but excluding 0x11000000."},
    },
    "openocd": {
        "tool": "openocd",
        "type": {"status": "optional", "value": "openocd", "note": "Default. Omit only if no other backend is meant. Settable over MCP behind allow_config_description_write, and switching an entry to this backend has to carry interface_cfg and target_cfg in the same call, because OpenOCD reaches the board through no other route; an entry that does not name them is refused rather than left half switched. Send executable in that call too, or `null` to have OpenOCD discovered on PATH: an executable already in the entry was chosen for the backend the entry is leaving."},
        "executable": {"status": "discovered", "note": "Falls back to `openocd` on PATH, except on the untouched starter entry, which stays inert until somebody names a toolchain in it. An absolute path or a value containing a separator is resolved against workspace_root and must exist."},
        "gdb_server_executable": {"status": "ignored", "note": "OpenOCD is its own GDB server: a typed debug session runs `executable` with a `gdb_port` on a port this server reserves."},
        "com_port": _PROBE_BACKEND_COM_PORT,
        "probe_id": {"status": "optional", "note": "Adapter serial number. OpenOCD 0.12.0 and newer are passed `adapter serial <probe_id>`; an older release is passed the adapter driver's own serial command (`hla_serial`, `st-link serial` or `cmsis_dap_serial`), and a call whose driver has none is refused `not_supported` before OpenOCD is started for it. Required once more than one debugger is configured."},
        "target_type": {"status": "ignored", "note": "OpenOCD selects the target through target_cfg."},
        "interface": {"status": "ignored", "note": "OpenOCD selects the transport through interface_cfg."},
        "interface_cfg": {"status": "required", "default": "interface/stlink.cfg", "note": "OpenOCD script, passed as `-f`. Either an OpenOCD search name such as `interface/stlink.cfg`, which OpenOCD resolves against its own script path and which therefore does not have to exist on this host, or an absolute path to an existing file outside the workspace. A path under the system temporary directory is refused: it is cleared without warning and the configuration would stop describing this bench."},
        "target_cfg": {"status": "required", "default": "target/stm32f4x.cfg", "note": "OpenOCD script, passed as `-f`, a search name or an absolute path outside the workspace like interface_cfg. Must match the MCU family."},
        "connect_mode": {"status": "refused", "default": "hotplug", "enum": ["hotplug"], "note": "OpenOCD reaches the target through the scripts named above, and connecting under reset is a `reset_config` decision inside them that depends on how SRST is wired for this adapter and this part. `under_reset` is therefore refused at load here rather than accepted and ignored; ask for the same effect in interface_cfg or target_cfg."},
        "flash_address": {"status": "conditional", "note": "Required to flash a .bin, which carries no load address; passed as the offset of `program`, which otherwise writes the image from address 0. Not read for .elf or .hex."},
    },
    "stlink": {
        "tool": "STM32_Programmer_CLI (STM32CubeProgrammer)",
        "type": {"status": "required", "value": "stlink", "note": "Settable over MCP behind allow_config_description_write. Switching an entry to this backend needs no other key of this surface: interface defaults to SWD, and interface_cfg and target_cfg are ignored here, so they may stay in the entry. Send executable in the same call, or `null` to have STM32_Programmer_CLI discovered: an executable already in the entry was chosen for the backend the entry is leaving."},
        "executable": {"status": "discovered", "note": "Falls back to STM32_Programmer_CLI on PATH, then the standard STM32CubeProgrammer and STM32CubeIDE install locations."},
        "gdb_server_executable": {"status": "discovered", "note": "The GDB server typed debug sessions run: ST-LINK_gdbserver, which STM32CubeCLT installs beside STM32_Programmer_CLI because the CLI has none. Falls back to the one in the same STM32CubeCLT tree as `executable` (`STLink-gdb-server/bin` beside `STM32CubeProgrammer/bin`), then ST-LINK_gdbserver on PATH, then the STM32CubeCLT installations under C:/ST. Held to the rules `executable` is. Started with `-cp` naming the CLI's directory, `-i <probe_id>`, `-d` for SWD and `-g`, so the connect neither resets nor moves the core. Unset and not found, flashing, probing and reading are unchanged and the debug session tools are refused naming this key."},
        "com_port": _PROBE_BACKEND_COM_PORT,
        "probe_id": {"status": "optional", "note": "ST-Link serial number, passed as `sn=<probe_id>`. Required once more than one debugger is configured."},
        "target_type": {"status": "ignored", "note": "STM32CubeProgrammer identifies the part itself."},
        "interface": {"status": "required", "default": "SWD", "enum": ["SWD", "JTAG"], "note": "Passed as `port=<interface>`."},
        "interface_cfg": {"status": "ignored"},
        "target_cfg": {"status": "ignored"},
        "connect_mode": {"status": "optional", "default": "hotplug", "enum": ["hotplug", "under_reset"], "note": "How the probe attaches for a flash, passed as `mode=HOTPLUG` or `mode=UR` on the connect. `hotplug` connects to the running core and is what a file that does not name this key does. `under_reset` holds the target in reset for the connect, which is the fix for a first flash that fails at erase and succeeds on the retry: a core executing from flash defeats the erase it is left running through. It needs the probe's reset line wired to NRST, because STM32CubeProgrammer pairs UR with a hardware reset. Read by flash_firmware alone: probe_target stays hot plug so it remains the least intrusive call, and reset_target keeps its own NORMAL connect."},
        "flash_address": {"status": "conditional", "note": "Required to flash a .bin, which carries no load address. Not read for .elf or .hex. Pattern: 0x-prefixed hex or decimal, e.g. 0x08000000."},
    },
    "pyocd": {
        "tool": "pyocd",
        "type": {"status": "required", "value": "pyocd", "note": "Settable over MCP behind allow_config_description_write. Switching an entry to this backend needs no other key of this surface, because target_type is not one it writes and pyOCD guesses from the probe's board ID when it is unset; a bench that needs a specific part still has to have target_type in the file. Send executable in the same call, or `null` to have pyocd discovered: an executable already in the entry was chosen for the backend the entry is leaving."},
        "executable": {"status": "discovered", "note": "Falls back to `pyocd` on PATH. Install with `pip install agentic-hil[pyocd]` or `pip install pyocd`. Typed debug sessions run `pyocd gdbserver` from the same executable, on a port this server reserves for the session, with the same `--uid`, `--target` and `-W` every other call carries and pyOCD's semihosting console switched off, so the server opens no port of its own beside the one GDB connects to."},
        "gdb_server_executable": {"status": "ignored", "note": "Typed debug sessions run `pyocd gdbserver` from `executable`."},
        "com_port": _PROBE_BACKEND_COM_PORT,
        "probe_id": {"status": "optional", "note": "Probe unique ID, passed as `--uid`. pyOCD matches it as a case-insensitive substring and strips a leading `<type>:`, so give the full ID. Required once more than one debugger is configured."},
        "target_type": {"status": "required", "note": "Passed as `--target`. Omitted entirely when unset, leaving pyOCD to guess from the probe's board ID. Most vendor parts resolve only after a CMSIS pack is installed."},
        "interface": {"status": "ignored"},
        "interface_cfg": {"status": "ignored"},
        "target_cfg": {"status": "ignored"},
        "connect_mode": {"status": "refused", "default": "hotplug", "enum": ["hotplug"], "note": "Nothing this key could say reaches pyOCD, so `under_reset` is refused at load rather than accepted and ignored. A bench that needs the flash to connect under reset runs it on `type: stlink`. The one connect option this server does pass to pyOCD is not this key's: the typed-debug memory reads with no session open send `--connect attach`, fixed, because it is the only mode pyOCD documents as reaching a running core without halting or resetting it, together with the target pack's DebugCoreStart sequence disabled, because that sequence lets a halted core run at the connect. `probe_target` keeps pyOCD's default connect, attach as well, and disables the same sequence. A typed debug session does not read this key either: whether it resets or attaches is the `mode` of `debug_start_session`, carried out by GDB against `pyocd gdbserver`."},
        "flash_address": {"status": "conditional", "note": "Required to flash a .bin, which carries no load address; passed as `--base-address`. Not read for .elf or .hex."},
    },
    "esptool": {
        "tool": "esptool 5.x (tested with 5.5.0)",
        "type": {"status": "required", "value": "esptool", "note": "Flashes and resets an ESP32-family chip through its ROM bootloader, over the serial line of the board's USB-UART bridge; there is no debug probe in between. Not reachable through project_config_set: the entry needs com_port, which that surface cannot write, so an entry becomes esptool only in the file, by the operator's hand. There are no debug sessions and no symbol reads on this backend: every typed debug tool and debugger_probes_list answer `not_supported`."},
        "executable": {"status": "discovered", "note": "Falls back to the `esptool` console script in the environment this server runs from, which is where `pip install agentic-hil[esptool]` puts it, then to `esptool` on PATH; never the deprecated `esptool.py` shim. Only esptool 5.x is handed a port: `esptool version`, which opens no port, is read first, and any other major version is refused `debugger_not_found` with backend_error_type `esptool_version_unsupported`. Every run gets a private working directory and an empty esptool configuration file, and none of the ESPTOOL_*, ESP_*, IDF_* or colour variables of this server's environment, so nothing left in an operator's shell can add a port, a chip or an option to it."},
        "gdb_server_executable": {"status": "ignored", "note": "esptool has no debug interface to the CPU."},
        "com_port": {"status": "required", "unset": "refused", "note": "The name of the `com_ports` entry for the board's USB-UART bridge, not a device path. That entry's device is passed as `--port` on every call, so esptool never scans the host's ports (its scan resets every board it reaches), and its serial_number, vid and pid are checked against the adapter behind that name before esptool starts, as com_session_start checks them. Its device lock is this debugger's lock, so a flash and a COM session on that line exclude each other: a COM session this server holds on it is refused `device_busy` with `held_by_com_session`, and com_session_stop clears the way. Refused at load when unset, when it names no com_ports entry, when two esptool entries name one, and on every other type. The com_ports entry's baudrate is the session's: esptool connects at 115200 and flashes at 460800, fixed. Not settable through project_config_set."},
        "probe_id": {"status": "refused", "note": "There is no probe between the host and an ESP32. Refused at load, as resource_id is on this entry: a serial number belongs in the com_ports entry's serial_number, and a shared lock name in its resource_id."},
        "target_type": {"status": "optional", "note": "The chip family, spelt as esptool's `--chip` takes it: lowercase letters and digits (`esp32`, `esp32s3`, `esp32c3`); any other shape is refused at load. Unset passes `--chip=auto`, and esptool reads the family off the ROM bootloader. Set, a chip of another family is refused by esptool before anything is written (`target_type_invalid`, backend_error_type `chip_mismatch`). `agentic-hil doctor` puts the name to esptool as `--chip=<name> version`, which opens no port."},
        "interface": {"status": "ignored", "note": "The transport is always the serial line com_port names."},
        "interface_cfg": {"status": "ignored"},
        "target_cfg": {"status": "ignored"},
        "connect_mode": {"status": "refused", "default": "hotplug", "enum": ["hotplug"], "note": "Every call enters the ROM bootloader through the bridge's DTR and RTS lines (`--before=default-reset`), so every connect already resets the chip and `under_reset` would add nothing; it is refused at load. Because of that reset, probe_target needs allow_reset on this backend, although it is a read."},
        "flash_address": {"status": "conditional", "note": "Required to flash a .bin: the flash offset it is written at, 0x-prefixed hexadecimal or plain decimal, at the start of a 4 KiB sector (an ESP-IDF application usually at 0x10000; an image from `esptool merge-bin` at its `--target-offset`, 0x0 unless set). Not read for a .hex, whose records carry their addresses and are checked before the write: complete, no byte written twice, every run of data starting a sector. An .elf is refused rather than read: convert it with `esptool elf2image`, or combine bootloader, partition table and application with `esptool merge-bin`. Every write is verified by esptool against the image, and a flash without reset_after_flash leaves the chip in its ROM bootloader until reset_target runs it."},
    },
}

MULTI_PROBE_RULE = {
    "rule": "probe_id is mandatory for every entry once `debuggers` holds more than one entry.",
    "why": "probe_id is the only field that selects a physical probe. resource_id renames the coordination lease and never substitutes for one; two entries that resolve to one probe would let a plan that says 'flash board_b' flash board_a.",
    "enforced_at": "config load, as error_type `config_invalid`",
    "rejected": [
        "two entries with the same probe_id",
        "one probe_id that is a substring of another when either entry is type pyocd",
        "two entries that resolve to the same coordination resource (same resource_id, or no probe_id and the same executable or type)",
    ],
    "esptool": (
        "An esptool entry has no probe and refuses probe_id. The com_ports entry its com_port names is its identity "
        "instead, so two esptool entries naming one com_ports entry are refused at load as one coordination resource."
    ),
}

FLASH_ADDRESS_RULE = {
    "rule": "flash_address is required only for a .bin artifact, on every backend.",
    "why": ".bin carries no load address. .elf and .hex do, and the field is not read for them.",
    "failure_when_missing": "error_type `invalid_argument` from flash_firmware, before anything reaches the target.",
    "example": "0x08000000 for STM32 internal flash; 0x10000 for an ESP-IDF application on an ESP32.",
    "esptool": (
        "esptool takes the address as a flash offset, which has to start a 4 KiB sector, and writes no .elf at all: "
        "`esptool elf2image` turns one into the .bin it does write."
    ),
}

# A second, later rule than MULTI_PROBE_RULE above, and deliberately not
# merged into it: that one is what config load rejects about the *text* of a
# multi-probe document (two entries naming one probe), and is enforced with
# error_type config_invalid before any tool exists to call. This one is what
# a probe-addressing tool call itself refuses about the *bound* entry once
# several are configured, with error_type not_supported, and it is the one
# place a document with several unnamed debuggers is allowed to load at all:
# discovering the ids is exactly what an operator does before they can
# write one down, which config load cannot ask of them.
# What `agentic-hil init`, `agentic-hil debugger-probes`, `agentic-hil
# adopt-hardware` and `project_config_create` do before any of the entries above
# exists. Stated here rather than only in the per-backend matrix, because it is a
# fact about the host rather than about a configured entry: which of the two
# enumerations answered decides what the generated entry's `type` and
# `executable` will be.
BOOTSTRAP_DISCOVERY_RULE = {
    "rule": (
        "Bootstrap discovery has two enumerations, and the host decides which runs: STM32CubeProgrammer's "
        "STM32_Programmer_CLI where it is installed, and otherwise this host's own USB serial inventory with OpenOCD "
        "as the toolchain."
    ),
    "stm32cubeprogrammer_cli": (
        "`-l st-link-only` lists the probes and a HOTPLUG connect reads the part number off the target. The generated "
        "entry is `type: stlink` with that CLI as its `executable`."
    ),
    "usb_serial_inventory": (
        "A host serial port whose USB vendor is 0483 and whose product is one of the ST-Link ids publishes the probe "
        "serial in its descriptor, which is the string OpenOCD selects the probe by. The toolchain is the "
        "`openocd` on PATH, and the generated entry is `type: openocd` with its interface_cfg and target_cfg. This is "
        "the path on an ordinary Linux workstation, which normally has OpenOCD and not STM32CubeProgrammer."
    ),
    "usb_serial_inventory_is_not_a_complete_count": (
        "This inventory reaches an ST-Link only through the virtual COM port a V2-1 or a V3 publishes, so a standalone "
        "ST-LINK/V2 -- or any probe with no VCP -- can be attached and never appear: `complete: false`, an empty "
        "reading is not proof no probe is connected, and a sole visible one is not proof it is the only one. Exactly "
        "one visible ST-Link is bound anyway, because that is the ordinary OpenOCD-only bench and it has to reach a "
        "working configuration from `agentic-hil init` alone; what the incomplete count buys is a caveat rather than a "
        "refusal. The discovery result and the generated entry carry `discovered_by: usb_serial_inventory`, "
        "`probe_inventory: incomplete` and the sentence naming what this enumeration cannot see, and the `init` and "
        "`project_config_create` reports say it in a step of their own. Where a probe this inventory cannot reach is "
        "attached beside the visible one, name the intended board as probe_id (which `select_probe_id` still checks "
        "against the inventory, so a serial this host cannot see is refused `adapter_not_found` rather than added); "
        "where an authoritative count is what matters, install STM32CubeProgrammer, whose listing reads the serial off "
        "the probe itself. Two or more visible probes stay `ambiguous_hardware`. Only a reading that saw no ST-Link at "
        "all refuses `probe_inventory_incomplete`, because it has nothing to bind and cannot report an absent bench "
        "either: `project_config_create` writes nothing and `agentic-hil init` writes an unbound placeholder."
    ),
    "target_identity_without_the_cli": (
        "The workspace profile's `target.controller` when it names one, which is exact and says nothing to the board; "
        "otherwise a read-only OpenOCD `init`, `targets`, `shutdown` against the probe selected by that serial, which "
        "reports the target script's family rather than the part number. Neither flashes, erases, resets nor halts. A "
        "probe whose target could not be named is still written down, with `target.controller` left at the "
        "placeholder."
    ),
    "reported_as": (
        "`discovered_by` says which enumeration answered (`stm32cubeprogrammer_cli` or `usb_serial_inventory`), "
        "`tools_searched` says which binaries were looked for and where each resolved, and `stlink_ports` lists the "
        "ST-Link serial ports this host is showing."
    ),
    "neither_installed": (
        "error_type `debugger_not_found`, naming both tools. OpenOCD alone is enough and is the smaller install; "
        "STM32CubeProgrammer additionally reads the part number off the target."
    ),
    "ambiguity": (
        "Unchanged either way: more than one attached ST-Link is `ambiguous_hardware`, and a requested probe_id "
        "selects among what was enumerated and never adds to it."
    ),
    "esptool": (
        "Neither enumeration looks for an ESP32, and none of these commands writes an esptool entry: finding one "
        "would mean opening serial ports, and opening the bridge of an ESP32 board resets the chip. The operator writes "
        "the esptool entry and the com_ports entry it names into the file."
    ),
}

UNNAMED_PROBE_RULE = {
    "rule": "Once `debuggers` holds more than one entry, the bound one must carry a probe_id before a probe-addressing tool (flash_firmware, reset_target, probe_target, the typed debug tools) will drive it.",
    "why": "the bound entry's name alone does not prove which physical probe a call reaches once another configured entry could just as easily be meant; probe_id is what pyOCD and ST-Link verify against the attached hardware, and the serial OpenOCD selects the probe by.",
    "enforced_at": "each probe-addressing tool call, as error_type `not_supported`",
    "single_debugger_exemption": (
        "A lone configured debugger does not have to carry a probe_id: it has no other entry to be confused with, so "
        "the rule above would not remove any ambiguity there, only block the bench outright - including the "
        "Nucleo-F446RE + ST-Link + OpenOCD bench this project documents as its supported first path, for which OpenOCD "
        "has no probe listing of its own: debugger_probes_list answers there out of this host's USB serial inventory, "
        "which names an ST-Link and no other adapter, so an OpenOCD entry on any other probe still has no serial it "
        "could be made to carry. And a probe with no serial pyOCD or ST-Link can read either - the debugger analogue "
        "of the CH340-style adapters com_ports already has to tolerate - would have no way to satisfy it at all. The exemption is from being "
        "forced to, not from being able to: probe_id still works, and is still checked against the attached hardware, "
        "with exactly one debugger configured."
    ),
    "what_the_exemption_does_not_cover": (
        "whether the one probe behind an unnamed single debugger is still the physical unit it was last run. Nothing "
        "here, or at the pyOCD/ST-Link/OpenOCD boundary, pins that without a probe_id; the coordination lock has the "
        "same blind spot for the same reason (see devices.DebuggerDevice.identity_warning)."
    ),
    "esptool": (
        "Exempt however many debuggers are configured: an esptool entry names no probe, it names the com_ports entry "
        "of the board's serial line, and that entry's serial_number, vid and pid are checked against the attached "
        "adapter before every call, as com_session_start checks them."
    ),
}


def debugger_backends_document() -> JsonObject:
    return {
        "title": "Required fields per debugger backend",
        "config_path": "debuggers.<name>.<field>",
        "status_legend": {
            "required": "the backend cannot work without it",
            "conditional": "required only in the case named in the note",
            "optional": "read when set, and the backend works without it",
            "discovered": "found automatically when unset",
            "ignored": "never read by this backend",
            "refused": "this backend has no equivalent, so the values it cannot carry out are rejected at load instead of being read and ignored; `enum` lists what it does accept",
        },
        "backends": DEBUGGER_FIELD_MATRIX,
        "bootstrap_discovery": BOOTSTRAP_DISCOVERY_RULE,
        "probe_id_when_multiple_probes": MULTI_PROBE_RULE,
        "probe_id_at_tool_call_time": UNNAMED_PROBE_RULE,
        "flash_address": FLASH_ADDRESS_RULE,
        "permissions": {
            "rule": (
                "Reading a target needs no permission: probing it, listing probes, and opening a debug session are "
                "allowed as configured. Every action that writes or changes state is denied unless "
                "`debuggers.<name>.permissions` grants it. The permissions belong to the operator."
            ),
            "fields": ["allow_flash", "allow_reset", "allow_raw_debugger_commands", "allow_mass_erase"],
            "default": False,
            "esptool": (
                "probe_target is the one read that needs a grant, and only on esptool: esptool reaches the chip by "
                "resetting it into its ROM bootloader, so the probe needs allow_reset."
            ),
            "reading": (
                "What protects a read is exclusivity, not a grant: every device a run declares is locked machine-wide "
                "for the whole run, and a device the description does not name is refused. See MCP resource "
                + LEASE_LIFECYCLE_URI
                + "."
            ),
            "removed_field": {
                "allow_probe": (
                    "Version 1 only. A configuration that sets `version: 2` or higher must not carry it; a "
                    "configuration without a `version` key is still read under version 1, where reading needs it. Both "
                    "COM ports and CAN buses lost `permissions.allow_read` the same way."
                )
            },
            "on_refusal": "error_type `permission_denied`: report it and stop. Never edit the authoritative configuration to grant it, and never carry the action out another way.",
        },
        "full_schema": CONFIG_SCHEMA_URI,
    }


def errors_document() -> JsonObject:
    return {
        "title": "Agentic HIL error types with remediation",
        "lookup": "Key is error_type, optionally scoped by the config field or debugger backend after a colon. A result carries the scoped remediation inline; this is the same content.",
        "single_entry_uri": ERROR_URI_PREFIX + "{error_type}",
        "result_fields": {
            "error_type": "stable machine-readable identifier; branch on this",
            "backend_error_type": "the backend's own finer classification, when it has one",
            "likely_causes": "what may have caused it",
            "remediation": "ordered steps that fix it",
            "do_not": "the wrong fix that looks right",
            "log_path": "raw backend output",
            "report_path": "canonical structured report",
        },
        "entries": [catalogue_entry(key) for key in sorted(ERROR_CATALOGUE)],
    }


def config_schema_text() -> str:
    return resources.files("agentic_hil").joinpath("schemas", "config.schema.json").read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def config_schema_document() -> JsonObject:
    """The shipped schema, parsed once.

    Cached because resolving a key reads it, and a change set resolves many; the
    file is packaged data that cannot change while the process runs. Callers that
    hand a node onward copy it (``config_key_schema`` does), so nothing that
    escapes into a result can write back into the cache."""
    document = json.loads(config_schema_text())
    if not isinstance(document, dict):  # pragma: no cover - the shipped schema is an object
        raise ValueError("The bundled configuration schema is not a JSON object.")
    return document


def plan_schema_text() -> str:
    return resources.files("agentic_hil").joinpath(TEST_CONFIG_SCHEMA_RESOURCE).read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def plan_schema_document() -> JsonObject:
    """The shipped test plan schema, parsed once.

    Cached for the reason the configuration schema is: the reactor validates
    every plan against it and the reference document below is generated from it,
    while the file itself is packaged data that cannot change while the process
    runs. ``test_reactor.test_config_schema`` returns this same object, so the
    document a plan author reads and the schema a plan is refused by are one
    thing. Callers must not mutate it.

    Not named ``test_plan_schema_document``: pytest collects a module-level name
    beginning with ``test_`` the moment a test module imports it, and the test
    that pins this document against the schema does exactly that."""
    document = json.loads(plan_schema_text())
    if not isinstance(document, dict):  # pragma: no cover - the shipped schema is an object
        raise ValueError("The bundled test plan schema is not a JSON object.")
    return document


# ---------------------------------------------------------------------------
# Which configuration keys an agent may set over MCP, and which grant opens each.
#
# Two rights, not one. One right for everything would be a master key: whoever
# set it so an agent could enter a 24-character probe serial would have handed
# over, in the same motion and without being told, the ability for that agent to
# write `allow_flash: false` on a bench somebody else was about to flash.
#
#   description  what the bench IS:    target, probe identity, port parameters
#   permissions  what the bench MAY:   every permission key in the file: each
#                                      permissions: block, and the two grants
#                                      that sit directly on a section,
#                                      artifacts.allow_upload and
#                                      debug.allow_all_symbols
#
# Neither right reaches upward. `allow_config_permissions_write` opens the
# permissions half in one direction only: `configwrite.permission_widening`
# refuses any write that turns a permission on, so the grant that "hands over the
# granting" hands over the taking-away.
#
# The model lives here, beside the error catalogue, for the same reason the
# catalogue does: the refusal a caller reads, the reference it can fetch, and the
# check that enforces the boundary all have to be one set of entries. A rights
# description maintained next to the enforcement is a description that will one
# day describe a boundary that is no longer there.
#
# Value shapes are NOT restated here. They are looked up in the shipped JSON
# schema by `config_key_schema`, so the only statement this module makes is the
# policy one: which key belongs to which right.
CONFIG_DESCRIPTION_RIGHT = "allow_config_description_write"
CONFIG_PERMISSIONS_RIGHT = "allow_config_permissions_write"
CONFIG_WRITE_RIGHT = "allow_config_write"
# Named here rather than imported: `configwrite` imports this module, so the tool
# whose reach the frozen notice below describes cannot be read back from it.
PROJECT_CONFIG_SET_TOOL = "project_config_set"

CONFIG_RIGHTS: dict[str, str] = {
    CONFIG_DESCRIPTION_RIGHT: (
        "Set the description of the bench field-wise: what hardware is there and how it is reached. "
        "Never a permission, so it cannot touch what may be done to the hardware."
    ),
    CONFIG_PERMISSIONS_RIGHT: (
        "Take permissions away, field-wise: every permissions: block, the two section-level grants "
        "`artifacts.allow_upload` and `debug.allow_all_symbols`, and these two keys themselves. Only "
        "false may be written: `project_config_set` turns no permission on, so this grant reduces "
        "authority and never adds any. Setting it false is the last permission change that tool can make."
    ),
}


def permissions_frozen_notice(closed_key: str, frozen: JsonObject, path: str) -> JsonObject:
    """What the call that closes the permissions grant has to say for itself.

    Said in full here, in the result of that call. The `project_config_set`
    description names the freeze beforehand, but a reference an agent could have
    read is not enough on its own: whoever writes
    ``allow_config_permissions_write: false`` loses the way back in the same
    instant, and if the result does not say so, an agent nails the bench shut in
    passing and the operator is in front of a file they have to open by hand:
    the exact state the open generated default exists to end.

    Three things, because three are what a reader needs: what stands frozen now,
    that the agent itself cannot undo it, and the name of the command that can.

    Said about `project_config_set` and about nothing else, because that is the
    whole of what this closes. Regeneration is a different call under a
    different grant and it is creation rather than a permissions write: the
    owner's decision behind the open generated default keeps it out of the
    ratchet deliberately. A notice that claimed the whole file was sealed would
    be describing a rule this project does not have.
    """
    return {
        "closed_key": closed_key,
        "irreversible_by_agent": True,
        "frozen_permissions": {name: bool(value) for name, value in sorted(frozen.items())},
        "reopened_by": CONFIG_REOPEN_COMMAND,
        "summary": (
            f"`{closed_key}` is now false, so this was the last permission change `{PROJECT_CONFIG_SET_TOOL}` can make to "
            f"{path}. Every permission listed in `frozen_permissions` stands as it is: the ones still true stay true, "
            "the ones already false stay false, and no further call to that tool can move any of them."
        ),
        "next_steps": [
            "Report this before anything else. The operator has to know the bench's permissions are now fixed, and "
            "which of them were left granted: `frozen_permissions` is that list, read out of the file as written.",
            f"You cannot undo it with `{PROJECT_CONFIG_SET_TOOL}` and there is no permission that would let you. Do not "
            "call it on a permission again.",
            f"A person opens one permission again with `{CONFIG_GRANT_COMMAND} <key>` in the project root (including "
            f"`{CONFIG_GRANT_COMMAND} permissions.{CONFIG_PERMISSIONS_RIGHT}`, which is what unfreezes this), and it "
            f"changes that key and nothing else in the file. `{CONFIG_REOPEN_COMMAND}` is the other way and a much "
            "larger one: it regenerates the whole file from attached hardware, so everything else in it is rewritten "
            "too. Ask for whichever fits rather than looking for a way around this; both are the operator's call, not "
            "yours.",
        ],
    }


@dataclass(frozen=True)
class ConfigKeyRule:
    """One family of settable keys, and the right that opens it.

    ``fields`` empty means "every field the schema declares for this section
    except its permissions", which is how the decision phrases ``can_buses.<n>.*``
    and ``target.*``. Derived rather than listed, so a field added to the schema
    does not need a second edit here to become settable, and cannot be silently
    forgotten either.
    """

    section: str
    named: bool
    under_permissions: bool
    right: str
    fields: tuple[str, ...] = ()

    @property
    def pattern(self) -> str:
        entry = f"{self.section}.<name>" if self.named else self.section
        return f"{entry}.permissions.<flag>" if self.under_permissions else f"{entry}.<field>"


CONFIG_KEY_RULES: tuple[ConfigKeyRule, ...] = (
    # The description half. `target` and `can_buses` are whole sections in the
    # decision; `debuggers` and `com_ports` are the named subsets, because the
    # rest of those entries stays locked on its own merits, each of them a
    # setting that changes what a call does to the board while describing
    # nothing about the board: `flash_address` decides where an image lands,
    # `resource_id` renames the lock a run takes and can hand one probe's
    # exclusivity to another entry, `timeout_s` decides when a call is abandoned
    # mid-operation, and the COM buffer limits and DTR/RTS lines decide how much
    # of a line is read and what a session holds the target's modem lines at.
    # None of those is what an attached probe hands you either.
    ConfigKeyRule("target", named=False, under_permissions=False, right=CONFIG_DESCRIPTION_RIGHT),
    # `type` used to be on that locked list, and the reason given for it was the
    # same sentence: it changes what a call does to the board. That reason does
    # not survive next to the three fields standing beside it. `executable`,
    # `interface_cfg` and `target_cfg` between them already decide which binary
    # runs with which scripts, so an operator who grants description-write has
    # handed over what reaches this board whichever way `type` reads; and which
    # debug stack a bench runs is a description of that bench, learned the way
    # every other description here is learned, from the hardware in front of
    # somebody. Leaving it out cost exactly what the split exists to prevent: a
    # bench that had to switch from CubeProgrammer to OpenOCD left MCP and
    # edited its own configuration by hand (#343).
    #
    # What keeps the switch honest is validation rather than a lock. `type` is
    # the one description key whose value decides which *other* fields the entry
    # needs, so a change that names a backend the entry is not equipped for is
    # refused naming exactly what is missing, and the call lands a whole entry
    # or changes nothing.
    #
    # `gdb_server_executable` is `executable` again for the one backend whose
    # CLI has no GDB server: which program runs for a debug session on this
    # probe, a fact about the bench like the CLI beside it (#624).
    #
    # `connect_mode` joins them under the same right. It is not a
    # permission and it widens nothing: the two values it takes are both a flash
    # this configuration already allows, and the difference between them is
    # whether the target is held in reset while the probe attaches. What it
    # describes is a property of this board, that its core runs from flash on
    # power-up and defeats an erase it is left running through, and a bench
    # learns that from a first flash that failed and a retry that worked. Behind
    # the permissions grant it would sit with the keys that decide authority,
    # where nobody could set it without also being able to grant themselves
    # flashing.
    ConfigKeyRule("debuggers", named=True, under_permissions=False, right=CONFIG_DESCRIPTION_RIGHT, fields=("type", "probe_id", "executable", "gdb_server_executable", "interface_cfg", "target_cfg", "connect_mode")),
    # `serial_number` is in the description half for the same reason `probe_id`
    # is: it is what an attached board hands you, and it says which unit this
    # entry is rather than what may be done to it. `vid`/`pid` come off the same
    # enumeration record and say which *kind* of device it is, which is what
    # makes the serial mean a unit at all. `identity_source` is in it because it
    # is decided by those three and by nothing else (it grants nothing, and a
    # value disagreeing with them is refused at load), and because
    # `adopt-hardware` has to be able to write it: whether an adapter publishes a
    # serial number at all is a fact only a read of the hardware settles, and
    # version 3 requires the file to state it.
    ConfigKeyRule("com_ports", named=True, under_permissions=False, right=CONFIG_DESCRIPTION_RIGHT, fields=("device", "baudrate", "serial_number", "vid", "pid", "identity_source")),
    ConfigKeyRule("can_buses", named=True, under_permissions=False, right=CONFIG_DESCRIPTION_RIGHT),
    # And the one description key the `debug` section carries. Which GDB reads
    # this bench's images is the same class of fact as
    # `debuggers.<name>.executable`: a toolchain on this host, named in the file
    # because only this host knows where it is. It grants nothing, every tool
    # that reads it is gated by the debug permissions beside it, and a bench
    # whose GDB lives off PATH had no sanctioned way to say so: generation
    # writes `null` whenever the generating shell had none, adoption carried
    # probe identity only, and this surface refused the key. What was left was
    # hand-editing the authoritative file, the move the doctrine tells agents
    # never to make and tells operators they should not need (#355).
    #
    # `debug` is therefore the one section with a key on each side of the split,
    # which is why both of its rules name their fields explicitly: a dotted key
    # resolves against the rule whose fields contain it, so `gdb_executable`
    # lands on the description right and `allow_all_symbols` on the permissions
    # right, out of one model rather than two.
    ConfigKeyRule("debug", named=False, under_permissions=False, right=CONFIG_DESCRIPTION_RIGHT, fields=("gdb_executable",)),
    # The permissions half, every block of it.
    ConfigKeyRule("permissions", named=False, under_permissions=False, right=CONFIG_PERMISSIONS_RIGHT),
    ConfigKeyRule("debuggers", named=True, under_permissions=True, right=CONFIG_PERMISSIONS_RIGHT),
    ConfigKeyRule("com_ports", named=True, under_permissions=True, right=CONFIG_PERMISSIONS_RIGHT),
    ConfigKeyRule("can_buses", named=True, under_permissions=True, right=CONFIG_PERMISSIONS_RIGHT),
    # A bench supply's two grants, and nothing else of the entry. Its limits, its
    # port, its serial and the boards it powers are the owner's and are written in
    # the file by hand: no rule names them, so no call can set one, and a
    # description reload never re-reads the section. The description of the
    # `com_ports` entry it names is the owner's too, although the com_ports rule
    # above names its fields: `project_config_set` refuses an agent those keys on
    # that entry and adoption carries nothing into it (`power_supply_ports`).
    ConfigKeyRule("power_supplies", named=True, under_permissions=True, right=CONFIG_PERMISSIONS_RIGHT),
    # An SCPI adapter's one grant, for the same reason: its program, arguments,
    # identity, limits and listed names are the owner's.
    ConfigKeyRule("adapters", named=True, under_permissions=True, right=CONFIG_PERMISSIONS_RIGHT),
    # And the two grants the schema puts directly on a fixed section instead of
    # inside a `permissions` block. A generation writes both true like every
    # other permission, so leaving them out of the key model left two things a
    # generated bench grants that an operator could only take back by opening the
    # YAML: the one thing the ratchet exists to stop. Only the grant of each
    # section is settable; `debug.allowed_symbols` and `artifacts.allowed_roots`
    # are lists, and this surface writes scalars.
    ConfigKeyRule("debug", named=False, under_permissions=False, right=CONFIG_PERMISSIONS_RIGHT, fields=("allow_all_symbols",)),
    ConfigKeyRule("artifacts", named=False, under_permissions=False, right=CONFIG_PERMISSIONS_RIGHT, fields=("allow_upload",)),
)

# Sections whose entries are named by the operator and may be added.
CONFIG_NAMED_SECTIONS = ("debuggers", "com_ports", "can_buses", "power_supplies", "adapters")


@dataclass(frozen=True)
class ResolvedConfigKey:
    """A dotted key resolved against the model above."""

    key: str
    section: str
    entry: str | None
    field: str
    under_permissions: bool
    right: str
    pattern: str

    @property
    def path(self) -> tuple[str, ...]:
        parts: list[str] = [self.section]
        if self.entry is not None:
            parts.append(self.entry)
        if self.under_permissions:
            parts.append("permissions")
        parts.append(self.field)
        return tuple(parts)


def _dereference(schema: JsonObject, node: object) -> JsonObject:
    if not isinstance(node, dict):
        return {}
    reference = node.get("$ref")
    if not isinstance(reference, str) or not reference.startswith("#/"):
        return node
    resolved: object = schema
    for part in reference[2:].split("/"):
        if not isinstance(resolved, dict):
            return {}
        resolved = resolved.get(part)
    return _dereference(schema, resolved)


def _section_entry_schema(schema: JsonObject, rule: ConfigKeyRule) -> JsonObject:
    """The schema node holding one entry's own properties."""
    section = _dereference(schema, (schema.get("properties") or {}).get(rule.section))
    if rule.named:
        section = _dereference(schema, section.get("additionalProperties"))
    if rule.under_permissions:
        section = _dereference(schema, (section.get("properties") or {}).get("permissions"))
    return section


def _writes_a_scalar(schema: JsonObject, node: object) -> bool:
    """Whether this schema node holds a value one ``project_config_set`` can carry.

    An object or an array is a subtree, and a subtree set through this surface is
    content the agent authored rather than a value an operator chose, which is
    the one thing the key model exists to prevent. The rules below used to keep
    that promise by hand, listing ``fields`` explicitly wherever a section had
    grown a list; a section that grew one later simply became settable, silently.
    Reading it off the schema is the same promise made structurally."""
    declared = _dereference(schema, node).get("type")
    kinds = set(declared if isinstance(declared, list) else [declared])
    return not kinds & {"object", "array"}


@cache
def config_rule_fields(rule: ConfigKeyRule) -> tuple[str, ...]:
    """The field names this rule covers, read out of the shipped schema.

    An explicit subset is returned as written. A rule that names none covers
    everything the schema declares for that node except ``permissions`` (which
    belongs to the other right), except keys the schema marks deprecated
    (``allow_probe`` and ``allow_read`` exist only for version 1 files and are
    refused outright in a version 2 one) and except values that are not
    scalars, because this surface sets one value at a time and a subtree is not
    one. ``can_buses.<name>.shares`` is the standing example: participant views
    are an operator's structure, edited in the file, not a key an agent sets."""
    if rule.fields:
        return rule.fields
    schema = config_schema_document()
    properties = _section_entry_schema(schema, rule).get("properties")
    if not isinstance(properties, dict):
        return ()
    return tuple(
        sorted(
            name
            for name, node in properties.items()
            if name != "permissions"
            and not (isinstance(node, dict) and node.get("deprecated") is True)
            and _writes_a_scalar(schema, node)
        )
    )


def config_key_schema(rule: ConfigKeyRule, field: str) -> JsonObject | None:
    """The shipped schema's own node for one settable key.

    This is the whole answer to "what may I put here": type, enum, pattern,
    minimum, default. Nothing about a value shape is written down twice, so the
    reference, the refusal and the check cannot drift from the file the loader
    validates against."""
    schema = config_schema_document()
    properties = _section_entry_schema(schema, rule).get("properties")
    if not isinstance(properties, dict) or field not in properties:
        return None
    # A copy, because this node travels into tool results and reference tables,
    # and the schema behind it is cached for the life of the process.
    return deepcopy(_dereference(schema, properties[field]))


def resolve_config_key(key: str) -> ResolvedConfigKey | None:
    """Resolve a dotted key, or None when nothing settable is spelled that way.

    Entry names may contain dots (the schema allows ``[A-Za-z0-9_.-]+``), so the
    key is read from the right: field names are a closed set and contain no dot,
    which makes the last component (or the last ``.permissions.<flag>`` pair)
    the only possible reading. ``debuggers.a.b.probe_id`` is therefore the entry
    named ``a.b``, unambiguously, and an entry named ``a.probe_id`` is still
    reachable as ``debuggers.a.probe_id.probe_id``."""
    for rule in CONFIG_KEY_RULES:
        prefix = f"{rule.section}."
        if not key.startswith(prefix):
            continue
        remainder = key[len(prefix) :]
        if rule.named:
            separator = ".permissions." if rule.under_permissions else "."
            entry, found, field = remainder.rpartition(separator)
            if not found or not entry:
                continue
        elif rule.under_permissions:  # pragma: no cover - no unnamed permissions block exists
            continue
        else:
            entry, field = None, remainder
        if field not in config_rule_fields(rule):
            continue
        return ResolvedConfigKey(key, rule.section, entry, field, rule.under_permissions, rule.right, rule.pattern)
    return None


def config_key_catalogue() -> list[JsonObject]:
    """Every settable key pattern, with its right and its value shape.

    One list, read by the reference document and by the rights-aware answer a
    caller gets from ``project_config_describe``."""
    catalogue: list[JsonObject] = []
    for rule in CONFIG_KEY_RULES:
        for field in config_rule_fields(rule):
            entry = f"{rule.section}.<name>" if rule.named else rule.section
            key = f"{entry}.permissions.{field}" if rule.under_permissions else f"{entry}.{field}"
            catalogue.append({"key": key, "right": rule.right, "value_schema": config_key_schema(rule, field) or {}})
    return catalogue


def config_permission_keys() -> tuple[str, ...]:
    """Every key that names a permission, by pattern.

    The complement of this set is the description half, and both halves come out
    of the one model above rather than out of two lists."""
    return tuple(str(entry["key"]) for entry in config_key_catalogue() if entry["right"] == CONFIG_PERMISSIONS_RIGHT)


# ---------------------------------------------------------------------------
# The shape of a configuration, as prose a caller can write from.
#
# `config-schema` already serves the shipped JSON Schema byte for byte. A schema
# says what is *valid*; it does not say what the sections are for, which of them
# a bench actually needs, or what a real one looks like filled in. Without that,
# the write path below is operable only by guessing (write, be refused, guess
# the next key), and every guess costs a round trip.
#
# So this document explains, and takes every value shape from the schema at read
# time. Two descriptions of one permission boundary drift, and the configuration
# is the permission boundary.

# What the schema cannot say about a section: why it is there, and which other
# resource already answers the per-field questions in depth. Keyed by section and
# merged with the schema's own description rather than replacing it. Where the
# schema says nothing about a field, this document says nothing either, because
# the alternative is a second description of the same field.
_SECTION_PURPOSE: dict[str, str] = {
    "version": "Which rules the file is read under. Versions 1, 2 and 3 all load, so no file already on disk has to move. A new file should say `3`.",
    "workspace_root": "The project this configuration authorizes, and nothing else. A server started elsewhere refuses it.",
    "state_root": "Where leases, quarantine incidents and canonical reports live. Outside `workspace_root`, so repository content cannot forge them.",
    "permissions": "What may be done to this project beside its hardware: to this file itself, and to a quarantine incident on this bench.",
    "provenance": "Who wrote this file and who last changed it. A note to a reader; nothing reads it as policy.",
    "target": f"What board this is. Names in reports; `controller` is what a human recognises. Which field actually selects a target per backend, and known-good values: {TARGET_SUPPORT_URI}.",
    "debuggers": f"The debug probes. The entry name is the routing key a test plan addresses. `type` names the debug stack that drives the entry and is settable like the rest of the description, but only as a whole switch: a change to it has to arrive with whatever the backend it names requires, or it is refused naming what is missing. An ESP32 has no probe: its `type: esptool` entry names the `com_ports` entry of the board's USB-UART bridge as `com_port`, and is written into the file by the operator. Which of these fields each backend requires, discovers, ignores or refuses, `type` and `connect_mode` included: {DEBUGGER_BACKENDS_URI}.",
    "debug": (
        "Typed GDB session settings: which GDB reads this bench's images, which symbols may be read and how much. "
        "`gdb_executable` is the description half of this section and is settable behind "
        f"`{CONFIG_DESCRIPTION_RIGHT}`; `allow_all_symbols` is a grant and belongs to the other right."
    ),
    "artifacts": "Which firmware files may be flashed, from where, and how large.",
    "com_ports": "The serial lines. `device` is how a port is opened and `serial_number` is which board it is. Name both, because a kernel name like `/dev/ttyACM0` or `COM7` is an enumeration order and moves when another adapter is attached. `vid`/`pid` name which kind of adapter it is, which is what makes a serial mean a unit at all and is the only identity an adapter that publishes no serial can have. From `version: 3` on an entry must say which of them identifies it: a `serial_number`, a `resource_id` or a `/dev/serial/by-id/...` device name, or else an explicit `identity_source` (`vid_pid` for an adapter publishing USB ids but no serial, `device` for one publishing neither). Reading needs no permission; `assert_dtr`/`assert_rts` decide whether a session holds DTR and RTS asserted. On Linux the open itself was measured to pulse DTR once with `assert_dtr: false` (an FT232R: 239 to 943 microseconds per open), so a board that wires DTR to reset can still see the open.",
    "can_buses": (
        "The CAN buses. `listen_only: true` is how a bus is observed without sending ACK bits, and it is enforced per "
        "adapter rather than assumed: `peak` sets the mode and reads it back from the driver, `socketcan` reads the "
        "kernel's control mode because only `ip link` can set it, and `process` requires the bridge to confirm it. An "
        "adapter that cannot be held to it refuses the session instead of listening anyway. `can_buses_list` reports "
        "`listen_only_enforcement` per bus."
    ),
    "power_supplies": (
        "The bench power supplies. Each entry names its model as `type`, the `com_ports` entry it is reached through "
        "as `com_port`, which no other entry may then use, and the debuggers whose boards it powers as `powers`. The "
        "voltage and current limits, the serial and both grants (`allow_set`, `allow_output`) belong to the owner of "
        "this file: they are written here by hand, `project_config_set` can only take a grant away, and a running "
        "server adopts a changed supply, a lowered limit included, only when it restarts. Read from `version: 2` on."
    ),
    "adapters": (
        "The SCPI adapters: signal sources that stimulate an input of the board, each driven through a local program "
        "over stdin and stdout. Each entry names the program as `executable` and `args`, the instrument as `identity`, "
        "the `limits` per quantity and the `ranges` and `faults` a call may name. All of it, and the grant "
        "(`allow_drive`), belongs to the owner of this file: it is written here by hand, `project_config_set` can only "
        "take the grant away, and a running server adopts a change only when it restarts. Read from `version: 2` on."
    ),
    "validation": "How strictly a firmware artifact is checked before it is accepted.",
    "reports": "Where structured reports are written, relative to `state_root`.",
    "logs": "Where raw backend output is written, relative to `state_root`.",
    "recovery": "How far the owning process may clear its own hardware quarantine before an operator is required.",
}

CONFIG_WORKED_EXAMPLE = """version: 3

# Absolute, and this file is stored outside it.
workspace_root: "C:/Users/dana/work/thermostat-fw"
state_root: "C:/Users/dana/.agentic-hil/state"

permissions:
  # Generated true; still true, so the agent may enter what it discovers about
  # the bench and take a permission away when the operator asks for it.
  allow_config_description_write: true
  allow_config_permissions_write: true
  # Taken back: this bench is not to be regenerated from hardware discovery.
  allow_config_write: false
  # Also still true: the agent may clear an incident that names no hardware
  # contact with no argument, and may clear one that needs somebody at the board
  # only by relaying an operator_statement a person gave it, never invented.
  allow_recover: true

target:
  name: "thermostat-dut"
  controller: "stm32f446re"

debuggers:
  dut:
    type: "openocd"
    executable: null            # resolved from PATH when this file is loaded
    probe_id: "066AFF495451885087171450"
    # Spelled as paths here, so this bench names the exact scripts it runs
    # rather than whatever OPENOCD_SCRIPTS and the per-user script directories
    # resolve on the day. A path is checked as one: absolute, outside
    # workspace_root, an existing file, and never under the system temporary
    # directory. The other spelling is `interface/stlink.cfg`, OpenOCD's own
    # search name, which the installed OpenOCD resolves and this file does not
    # promise a location for.
    interface_cfg: "C:/tools/openocd/share/openocd/scripts/interface/stlink.cfg"
    target_cfg: "C:/tools/openocd/share/openocd/scripts/target/stm32f4x.cfg"
    timeout_s: 60
    permissions:
      allow_flash: true
      allow_reset: true
      # Both generated false: while either is true, flashing on this probe is
      # refused, and there is no tool here that either one enables.
      allow_raw_debugger_commands: false
      allow_mass_erase: false

com_ports:
  dut_uart:
    device: "COM7"              # the ST-Link virtual COM port: how it is opened
    # Which board it is. Version 3 requires this, a resource_id, or a
    # /dev/serial/by-id/... device name: COM7 is an enumeration order, so it can
    # come to mean the other adapter. An adapter that publishes no serial says so
    # instead, with identity_source: vid_pid, or identity_source: device when it
    # publishes nothing at all. `agentic-hil adopt-hardware` writes it.
    serial_number: "066AFF495451885087171450"
    vid: 1155                   # the type, which is what makes the serial mean a unit
    pid: 14155
    baudrate: 115200
    assert_dtr: false           # this board wires DTR to reset
    assert_rts: false
    permissions:
      allow_write: true

can_buses: {}

artifacts:
  allowed_roots: ["build"]
  allowed_extensions: [".elf", ".hex", ".bin"]
  allow_upload: false

recovery:
  auto_recover: "reset_halt"
  max_attempts: 3
"""


def _schema_type_label(node: JsonObject) -> str:
    declared = node.get("type")
    alternatives = node.get("oneOf") if isinstance(node.get("oneOf"), list) else None
    if isinstance(declared, list):
        label = " or ".join(str(item) for item in declared)
    elif isinstance(declared, str):
        label = declared
    elif alternatives:
        # A key written two ways, a CAN identifier as an integer or as a
        # hexadecimal string, declares no `type` of its own. Reading it as
        # "any" would publish the one field shape a caller cannot guess as the
        # one field shape nobody constrained.
        label = " or ".join(_schema_type_label(member) for member in alternatives if isinstance(member, dict))
    else:
        label = "any"
    enum = node.get("enum")
    if isinstance(enum, list) and enum:
        label += ", one of " + ", ".join(f"`{json.dumps(item)}`" for item in enum)
    pattern = node.get("pattern")
    if isinstance(pattern, str):
        label += f", matching `{pattern}`"
    for bound in ("minimum", "exclusiveMinimum", "maximum", "minLength"):
        if bound in node:
            label += f", {bound} {node[bound]}"
    return label


def _schema_field_rows(schema: JsonObject, node: JsonObject) -> list[str]:
    properties = node.get("properties")
    if not isinstance(properties, dict):
        return []
    required = {str(item) for item in node.get("required", []) if isinstance(item, str)}
    rows: list[str] = []
    for name, raw in properties.items():
        field = _dereference(schema, raw)
        default = f"`{json.dumps(field['default'])}`" if "default" in field else ("**required**" if name in required else "-")
        description = str(field.get("description", "")).replace("\n", " ").replace("|", "\\|")
        if field.get("deprecated") is True:
            description = "**Deprecated.** " + description
        # The value shape needs the same escape the description gets, and for the
        # same reason: a `pattern` with an alternation in it (a CAN identifier
        # written decimal-or-hexadecimal, `flash_address`) carries a pipe, and a
        # pipe splits the row it is written in whether or not it sits in backticks.
        shape = _schema_type_label(field).replace("|", "\\|")
        rows.append(f"| `{name}` | {shape} | {default} | {description} |")
    return rows


def _config_section_documents(schema: JsonObject) -> list[str]:
    properties = schema.get("properties")
    if not isinstance(properties, dict):  # pragma: no cover - the shipped schema has properties
        return []
    required = {str(item) for item in schema.get("required", []) if isinstance(item, str)}
    blocks: list[str] = []
    for name, raw in properties.items():
        node = _dereference(schema, raw)
        purpose = _SECTION_PURPOSE.get(name, "")
        schema_description = str(node.get("description", "")).replace("\n", " ")
        heading = f"### `{name}`" + (" (required)" if name in required else "")
        lines = [heading, ""]
        if purpose:
            lines.append(purpose)
        if schema_description and schema_description != purpose:
            lines.append("")
            lines.append(schema_description)
        entry_node = node
        if name in CONFIG_NAMED_SECTIONS:
            entry_node = _dereference(schema, node.get("additionalProperties"))
            lines += ["", f"A mapping of operator-chosen names to entries. Each `{name}.<name>` entry takes:"]
        rows = _schema_field_rows(schema, entry_node)
        if rows:
            lines += ["", "| Field | Value shape | Default | Meaning |", "|---|---|---|---|", *rows]
        elif name not in CONFIG_NAMED_SECTIONS:
            lines += ["", f"Value shape: {_schema_type_label(node)}."]
        blocks.append("\n".join(lines))
    return blocks


def _config_write_key_rows() -> list[str]:
    return [f"| `{entry['key']}` | `{entry['right']}` | {_schema_type_label(dict(entry['value_schema']))} |" for entry in config_key_catalogue()]


def config_shape_document() -> str:
    """The explanatory, rights-aware view of the configuration.

    Every value shape in it is read out of the shipped schema when this is
    called, so the two cannot disagree. What is written here is what a schema
    cannot carry: what a section is for, which ones a bench needs, a filled-in
    example, and how the file is changed over this connection."""
    schema = config_schema_document()
    sections = "\n\n".join(_config_section_documents(schema))
    keys = "\n".join(_config_write_key_rows())
    rights = "\n".join(f"| `permissions.{name}` | {purpose} |" for name, purpose in CONFIG_RIGHTS.items())
    return f"""# The shape of an Agentic HIL configuration, and how to change it

`{CONFIG_SCHEMA_URI}` serves the JSON Schema this file is validated against. A schema says what is **valid**; it does not say what a section is for, which ones a bench actually needs, or what a real one looks like filled in. This document is that, and it takes every value shape from the same schema at read time: there is no second list of types anywhere.

## Where the file is

One authoritative file per project, **outside** the workspace, so repository content can never rewrite policy. The server discovers it; `AGENTIC_HIL_CONFIG` may override the location with an absolute path. `{PLATFORM_PATHS_URI}` has the location rules.

`workspace_root` and `state_root` are the only two required keys. Everything else has a default, and a configuration that names only those two is valid: it just describes a bench with no hardware on it.

## The sections

{sections}

## A worked example

A Nucleo-F446RE on ST-Link, flashed through OpenOCD, talking over the probe's own virtual COM port. It was generated with every permission true but the two that refuse flashing while they are true; what you see beyond those is what the operator asked an agent to take back afterwards (no regeneration of this file from hardware discovery):

```yaml
{CONFIG_WORKED_EXAMPLE}```

`probe_id` is the value nobody can guess and nobody enjoys transcribing: `debugger_probes_list` reads it off the attached probe, and `project_config_set` enters it.

## Changing it over MCP

These calls are the only door. The file itself is protected by deny rules `agentic-hil setup` writes into the host, so an agent's own file tools cannot touch it: that is the precondition for this door, not a contradiction of it.

| Call | Does |
|---|---|
| `project_config_describe` | answers, for **this** configuration in **this** state, which keys you may change right now, which you may not, and which grant would open a locked one. Needs no permission; reading is free. |
| `project_config_set` | sets named keys, field-wise, after checking each value against the schema. |
| `project_config_adopt_hardware` | reads the attached probe and fills in the identity keys that are still unset, through `project_config_set`. Supplies no value of its own. |
| `project_config_create` | regenerates the whole file from hardware discovery when `permissions.allow_config_write` is set. It authors no permission value of its own, but it is a generation and not a narrowing: see below. |
| `project_config_reload_description` | makes a changed **description** the one this running server answers out of, without a restart. Re-reads nothing else. See "Picking up a changed description without a restart". |

### Permissions move one way: through `project_config_set`

A configuration is **generated with every permission true** (flashing, reset, COM and CAN writes, and all three `permissions.allow_config_*` grants) **except `allow_raw_debugger_commands` and `allow_mass_erase`, which are generated false**. Both of those act on flash outside the path this server validates (a raw debugger command writes whatever it is given, a mass erase clears whatever a flash has just written), so once either is allowed, a flash report's claim about what is on the device is no longer one this server can stand behind. That is the mutual exclusion between validated flashing and unrestricted debugger access: while either of those is true, `flash_firmware` on that probe is refused. Neither has a tool behind it here, so setting one true withholds flashing rather than granting anything, and leaving them false costs nothing and is what makes the bench flashable. The bench is workable from the moment the file exists, flashing included, and nobody has to open an editor to make it so.

What holds instead of a closed start is the direction of the one call that writes a permission field-wise:

```text
Generation                  every permission true, but the two flashing is interlocked against
Through project_config_set  write false into a permission
                            never true, not even into one you set to false yourself
Last move there             permissions.{CONFIG_PERMISSIONS_RIGHT}: false
After that                  no permission changes through project_config_set at all
Reopened by a person        `{CONFIG_GRANT_COMMAND} <key>`: one named permission, nothing else in the file
```

A change that would turn any permission on is refused as `{CONFIG_WIDENING_ERROR}`, and the check reads the permissions present in the document before and after the write rather than the keys the request named, so there is no spelling of it that gets through. Report the refusal and stop; granting is the operator's.

Closing `permissions.{CONFIG_PERMISSIONS_RIGHT}` freezes the permissions for this call: after it, no permission here can be changed again through `project_config_set`. That call says so in its own result: which permissions stand frozen, that you cannot undo it, and the commands a person reopens it with. Do not make that call in passing.

### What the ratchet does not cover

The two commands a person has are a separate door, and it is honest to say so rather than to promise more than holds:

* `{CONFIG_GRANT_COMMAND} <key>` at a person's shell opens one named permission in the file as it stands and changes nothing else in it; `{CONFIG_REVOKE_COMMAND} <key>` closes one again. That is the surgical reopen path, it is the operator's, and it is the one to name when a permission is what is missing, with the key. Neither is an MCP tool.
* `{CONFIG_REOPEN_COMMAND}` at the same shell rewrites this whole file from attached hardware at the generated defaults. That is the wide reopen path and it is also the operator's; ask for it only when the bench itself has to be rebuilt.
* `project_config_create` over MCP is the same generation under `permissions.allow_config_write`. Entries already in the file keep the permissions this server loaded for them; an entry the discovery finds for the first time arrives at the generated defaults; an entry the discovery no longer finds is dropped; and if the configuration has been deleted in the meantime, the file that comes back is at those same defaults. Its result names what it wrote.
* **"This server loaded" is literal, and it is the sharpest edge of that door.** A server parses the configuration once, at startup, and does not reload. A permission narrowed with `project_config_set` is on disk and is *not* in what the server holds, so a `project_config_create` in that same session writes the older, wider value back. A narrowing binds this path only once the server has been restarted onto the narrowed file, the same restart a `config_stale` result asks for, and that includes closing `permissions.allow_config_write` itself, which is checked against the loaded configuration like every other permission this server enforces. What closes the door for good is an operator setting it false in the file and the server being restarted onto it.
* Anything a person does at the command line, including editing the file, is theirs. Nothing here binds them.

So the claim is exactly this and no larger: **the MCP permission-write path can only narrow.** An operator who wants the whole file to stop moving from the agent side sets `permissions.allow_config_write` to false as well. That closes the regeneration door, and like every other permission here it can be closed from this surface and not reopened from it, taking effect for a running server once it is restarted onto the closed file.

### The two rights

| Grant | Opens |
|---|---|
{rights}

The split is the point. Somebody who opens the file so an agent can enter a probe serial has not, in the same motion and without being told, handed over that agent's ability to narrow the bench underneath somebody else's work.

### Which keys, and what may go in them

| Key | Grant that opens it | Value shape (from the schema) |
|---|---|---|
{keys}

`<name>` is an entry name you choose. A `debuggers`/`com_ports`/`can_buses` entry that does not exist yet is created by setting a key under it, always with every permission false, written by the server. A generation grants; a write only ever takes away, and adding an entry is a write, so a device named this way arrives closed and `{CONFIG_GRANT_COMMAND} <key>` at a person's shell is what opens it, one permission at a time.

Entry names may contain dots. Keys are therefore read from the right: the field name is the last component, so `debuggers.a.b.probe_id` is the entry named `a.b`.

### The call

```json
{{"name": "project_config_set", "arguments": {{"changes": [
  {{"key": "debuggers.dut.probe_id", "value": "066AFF495451885087171450"}},
  {{"key": "com_ports.dut_uart.device", "value": "COM7"}}
]}}}}
```

Every change in one call is applied together or not at all. The changed document is validated on a temporary file before it replaces the real one, so a change that would make the configuration unloadable leaves the working file exactly as it was.

The write is recorded in `provenance`: `last_modified_by`, `last_modified_via`, `last_modified_at`, the keys that moved, and a running `modification_count`.

## What deliberately cannot be done

| Not possible | Why |
|---|---|
| writing the file with your own file tools | `setup` writes host deny rules against exactly that. One door, audited, locked by a grant inside the file. |
| sending a whole document, or a whole `debuggers.dut` subtree | the agent does not author this file. `value` accepts a string, number, boolean or null and nothing else, so no subtree (and no `permissions:` block inside one) can arrive as a value. |
| turning any permission on through `project_config_set`, with any grant | refused as `{CONFIG_WIDENING_ERROR}`, both for a value other than `false` and for a document that would end up granting more than it did. The permissions actually present in the document are compared before and after the change, so it holds whatever the key was called and whichever grant the caller holds. Regenerating the file is the other door and a different grant. See "What the ratchet does not cover". |
| reaching a permission with only the description grant | refused twice over: the key does not resolve to the description grant, and the same before/after comparison catches a permission that moved without `{CONFIG_PERMISSIONS_RIGHT}`. |
| changing anything while a run is open | a run holds devices under the policy this file states. Changing the policy underneath it is refused; close the run with `bench_run_stop` first. |
| deleting a key, an entry, or the file | nothing on this surface removes configuration. Regenerating one costs an operator their settings. |
| `version`, `workspace_root`, `state_root`, `validation`, `recovery`, and every key of `artifacts` and `debug` except the two grants below | not settable over MCP at all. These decide where trusted state lives, which files may be flashed and how far the machine may recover itself. They are an operator's to write. |
| widening `artifacts.allow_upload` or `debug.allow_all_symbols` | those two are the exception to the row above: a generation grants them like every other permission, so `{CONFIG_PERMISSIONS_RIGHT}` reaches them and `false` is the only value that may be written into either. Their list and path neighbours (`artifacts.allowed_roots`, `debug.allowed_symbols`, `upload_directory`) stay operator-only, so narrowing here is the scalar grant and nothing else. |

A refused write names the grant that is missing and the key in this file that carries it. If the answer is `permission_denied`, that **is** the answer: report it and stop. The configuration belongs to the operator.

## A board plugged in after this file was written

`agentic-hil setup` discovers hardware once. Run with nothing attached, it writes placeholders (`probe_id: null`, `executable: null`, `controller: "unknown-controller"`, no `com_ports` entry), and that is the common case, because installing the tool and connecting the board are two separate moments.

`project_config_adopt_hardware` is the way back in. It reads what is attached and fills in what the file has nothing for.

```json
{{"name": "project_config_adopt_hardware", "arguments": {{"apply": true}}}}
```

| Property | Rule |
|---|---|
| what it carries | `debuggers.<name>.probe_id`, `debuggers.<name>.executable`, `target.controller`, `com_ports.<name>.device`. Identity, and only identity: what an attached probe hands you. |
| where the values come from | hardware discovery on this machine. The arguments *select* (`probe_id`, `debugger_id`, `com_port_id`) and never supply, so nothing of yours can reach the file through it. |
| what counts as unset | absent, `null`, empty, or exactly the placeholder the shipped skeleton writes. Anything else is a value somebody chose: it comes back under `kept`, with what the hardware says beside it, and is not replaced. |
| what it writes through | `project_config_set`, so the same grants, the same schema check, the same validate-before-replace, the same `provenance` record. Without `apply` it writes nothing at all. |
| permissions | it cannot name one. `permissions_changed` in the result is the file's own before/after answer, not a claim. |
| more than one probe attached | `ambiguous_hardware`, listing every attached serial. Name one as `probe_id`. It never chooses a board. |
| nothing attached, or no port carrying the probe's serial | said as such, with the host's serial ports listed, rather than guessed. |
| a probe already named, and a different one attached | `hardware_mismatch`, and nothing is planned. The keys describe one board between them, so carrying only the unset ones would leave a `probe_id` naming one Nucleo beside another's controller and COM port. |
| the board is busy | reading a probe takes the same machine-wide lock every hardware call takes, so a board another server, run or terminal is holding answers `device_busy` and nothing is read. |
| version 1 configurations | reading a probe there still needs `allow_probe` on the entry, and this is a probe read: `permission_denied` if it is false, exactly as `probe_target` answers. |
| refused | `permission_denied` on `{CONFIG_DESCRIPTION_RIGHT}` still returns the plan. Report the keys and values it names and let the operator run `agentic-hil adopt-hardware`. |

## Picking up a changed description without a restart

A server parses this file once and enforces that document until it exits. That rule is about the **permissions**: they were taken as a whole, and a document that turned up underneath a running server may not widen them. It used to hold the **description** hostage too: a board plugged in and written down after the server started was invisible to it, and the only way across was a restart of the agent's MCP server.

`project_config_reload_description` is the way across. It takes no arguments.

```json
{{"name": "project_config_reload_description", "arguments": {{}}}}
```

| Property | Rule |
|---|---|
| what it re-reads | `target`, `debuggers`, `com_ports`, `can_buses` (minus each entry's `permissions:` block). That is the whole list. |
| what it does not | **every permission, in either direction.** Not narrowed, not compared, not adopted. The grants in force after a reload are byte for byte the ones parsed at startup. |
| a device that is new to this server | arrives with **no grant at all**. It can be probed and read (from `version: 2` on, reading needs no grant; exclusivity is what protects it), and flashing, reset, mass erase and COM/CAN writes are denied on it until an operator restarts the server onto the file that grants them. |
| a device renamed on disk | the new name is a device this server has never seen, so it arrives closed, and the old name is gone. Renaming an entry costs its grants until a restart. |
| which board is bound | the name this server already drives, wherever it still exists. A second entry appearing does not repoint a bound server; a bench that configured no debugger at all binds the first one that appears, because there is exactly one board it could mean. |
| refused while | a run, a COM/CAN session or a debug session holds this bench (`config_reload_in_open_run`), or an incident on it is unresolved (`resource_quarantined`). Both because a held name has to keep meaning the same physical board. |
| refused when | the file is missing, unreadable, or does not load: `config_file_not_found`, `config_unreadable`, `config_invalid`, the same three states `config_status` reports. Nothing changes on any of them. |
| what it writes | nothing. It reads the file, so no grant gates it; a bench whose `permissions.{CONFIG_DESCRIPTION_RIGHT}` is false can still pick up a board somebody plugged in. |

### What still needs a restart, by name

These are refused by name rather than quietly skipped, because each of them is either a permission wearing a description key's clothes or a section that mixes the two, and guessing one into the description half would make this a general reload:

| Not re-read | Why |
|---|---|
| `permissions`, and every `<section>.<entry>.permissions` | the grants. The whole point. |
| `version` | decides which permission model the file is read under. Moving 1 → 2 makes every read on this bench free, which is a permission change. |
| `workspace_root`, `state_root` | what this server is bound to and where its trusted state lives. A reload may not rebind a running server or orphan its leases. |
| `debug` | `allow_all_symbols` is a grant and `allowed_symbols` is an allowlist over what may be read out of a target. |
| `artifacts` | `allow_upload` is a grant and `allowed_roots` decides which files may be flashed. |
| `validation` | decides which artifacts are accepted at all. |
| `recovery` | decides whether this machine may drive a physical reset on its own. |
| `reports`, `logs` | operator-owned paths; a running server's audit trail may not move underneath it. |

### After a reload

`config_status` compares the file against the effective description. If the file also changed a section this reload does not take, `restart_required_for` names those values and the status stays changed until a restart. When permissions differ from the ones being enforced, the status carries `permissions_source`, which says the grants came from the document parsed at startup. The reload's result lists changed grants under `permission_differences` and other deferred values under `restart_required_for`.

At a shell the same operation is `agentic-hil config-reload`, which loads this file the way a server does and reports what a running server's reload would take from it and what it would leave: the pre-flight for asking an agent to make the call.

## Getting from "board attached" to a valid change

1. `project_config_describe`: what may this caller change right now.
2. `project_config_adopt_hardware`: what is attached, and which keys it would fill in. Nothing is written yet.
3. The same call with `{{"apply": true}}`, or `project_config_set` for a key it left alone.
4. `project_config_reload_description`: make what was just written the description this server answers out of. The write's `reload_required` is about that, and this is what clears it for the four device sections. A permission the write changed still waits for a restart.
"""


LEASE_LIFECYCLE_DOCUMENT = """# Device exclusivity, hardware leases, and the quarantine lifecycle

Two different things guard the hardware, and they live in two different places.

**Exclusivity** is machine-wide and keyed on the physical device. It is what replaced the read permission: reading needs no grant, because whoever holds a board cannot be disturbed and whoever reads while no run holds it disturbs nobody.

**The lease** is per configuration, lives under `state_root`, and records what a call did and whether the hardware was left in a confirmed state. It survives process exit; that is what makes an abandoned incident visible instead of forgotten.

A third thing *describes* the hardware contact and guards nothing. Every tool in `tools/list` carries MCP `annotations` (`title`, `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) set from what the tool demonstrably does, on the same line this document already draws for hardware contact. `project_config_reload_description`, `com_read`, `can_read`, `bench_run_status` and `project_config_describe` change nothing and say so; `flash_firmware` and `debug_start_session` (whose `load` mode programs flash, which is why it needs `allow_flash`) are declared destructive; `probe_target` is deliberately *not* read-only, because an SWD attach halts the core. They exist so a host can tell a harmless call from an irreversible one instead of judging by the tool's name. They are hints in the protocol's sense and this server enforces nothing by them: what a call may do is decided by the configuration's permissions and by the exclusivity below, exactly as before. A `readOnlyHint: true` is not a grant, and a `destructiveHint: false` is not a promise that a call will be allowed.

## Device exclusivity

| Property | Rule |
|---|---|
| what is locked | the physical device: `physical:<resource_id>`, `probe:<serial>`, `probe-exe:<executable>`, `com:serial:<serial_number>`, `com:<device>`, `can:<adapter>:<channel>` |
| case | a name for hardware (`resource_id`, a probe serial, a port's `serial_number`, a CAN channel) folds case on every platform, because `0669FF` and `0669ff` are one unit wherever the bench runs. A host path (a debugger executable, a serial device) folds the way its own filesystem does, so `COM7` and `com7` are one port on Windows while `/dev/ttyACM0` and `/dev/ttyacm0` are two on Linux. Two entries whose `resource_id` values differ only in case are refused at config load rather than merged |
| a serial port's identity | `com_ports.<name>.serial_number` is the adapter's USB serial and is what the lock follows; `device` is only how the port is opened. Without it the key falls back to the device name, which is an enumeration order (attaching a second adapter can hand one entry another board), so an entry that names neither a `serial_number` nor a `resource_id` carries an `identity_warning` saying so, and from `version: 3` on that warning is a property of the file instead: such an entry must declare what identifies it with `identity_source` or the configuration is refused at load, naming `agentic-hil adopt-hardware`. `vid`/`pid` sit beside the serial and name the device *type* rather than a unit, so they are never a lock key: a USB serial is unique only within its vendor, so a serial matching under a foreign vid/pid is refused too, and an adapter that publishes no serial at all is compared on the type alone, which separates a CH340 from an ST-Link and not one CH340 from another, and `identity_source: vid_pid` says exactly that. An entry that *does* name hardware is opened on one ground only: the attached device is `confirmed` to be the board it names. A port that has come to be a different board is refused with `com_port_identity_mismatch`; a port whose identity cannot be checked at all (no serial backend, not enumerated exactly once, no serial reported, or no USB ids reported where the entry names them) is refused with `com_port_identity_unverified`, because a check that could not run does not prove the name still leads to its board. Both refuse before the port is opened and are retry-safe. An entry that names no hardware is opened as `not_declared`, unverified by design |
| where | `~/.agentic-hil/device-locks`, one agreed place per account, never under `state_root`: a lock kept per configuration is not a bench lock. On Linux, where an administrator created `/var/lib/agentic-hil/device-locks` for the group `agentic-hil`, every account keeps its device locks there instead, so two accounts on one board see each other's hold. One that exists and cannot be used refuses every device lock with `device_lock_root_unusable` rather than falling back to the home directory. On Windows each device lock is also a named pipe, `\\\\.\\pipe\\agentic-hil-<digest>` with the digest of its `<digest>.lock`, which every account and session of the machine sees with no setup: another account's run is refused with `device_busy` naming the holder's pid as the kernel reports it. The file stays beside it, so an older version in the same account is still kept out, and `reclaimed_from` still comes from the file alone |
| how long | the whole run, from the declaration to its end; the lease each call takes borrows that hold |
| what may be touched | only what the test description declares; anything else is refused with `undeclared_device` |
| contention | refused with `device_busy`, naming the holder; waiting happens only when the caller asked for it with `wait_s`, and stays bounded |
| a crashed owner | the operating system drops the lock when the process dies, so the device is free immediately: no quarantine, no `recover`, no waiting |

A call outside a declared run still takes the device for the length of the call, so a lone observation is refused while a run holds the board and works when none does.

## Declaring a run over MCP

A single call needs no declaration. A *sequence* does: without one, `flash_firmware`, `reset_target` and `com_read` are three runs, each holding its device only for its own duration, and between them the board is free for anything else on this machine.

```json
{"name": "bench_run_start", "arguments": {
  "devices": [{"kind": "debugger", "id": "dut"}, {"kind": "uart", "id": "dut_uart"}],
  "label": "boot-smoke"
}}
```

| Tool | Does |
|---|---|
| `bench_run_start` | resolves every named device, then takes the whole set at once; holds it until the run ends |
| `bench_run_stop` | releases the run's devices; safe to call when no run is open |
| `bench_run_status` | whether a run is open here, what it declared, and since when |

`kind` is one of `debugger`, `uart`, `can`, `power_supply`, `adapter`. `id` is the name of the config entry; for `debugger` it may be omitted when the project configures exactly one. The DUT is not a kind: it is what the devices drive, not something that drives.

A written test plan needs no declaration around it. `test_reactor_run` drives the same reactor `agentic-hil test-reactor` drives, and there the plan *is* the declaration: every device it names is taken before its first step and held past its last, and a step reaching for one the plan did not name is refused with `undeclared_device` exactly as a call inside a `bench_run_start` would be. Asked for while this session's own `bench_run_start` is open, a plan is refused as `run_already_active` naming `bench_run_stop` as the way out: a plan is a run of its own, and one run per owner is the rule.

What the declaration buys, and what it costs:

- **Held for the run.** Every call inside the run borrows the run's hold instead of taking its own, so no gap opens between two steps.
- **Nothing else may be touched.** A call reaching for a device the run did not declare is refused with `undeclared_device`. Declare everything the sequence touches, up front.
- **All or nothing.** A declared device already held fails `bench_run_start` immediately with `device_busy` naming the holder. Nothing is left half-acquired: if the third of four is busy, the first two were already given back before the refusal returned.
- **Fixed order.** Devices are taken sorted by lock key, never in the order they were declared, so two runs reaching for an overlapping set cannot each hold what the other needs next.

### If a run is never closed

Nothing times a run out, and that is deliberate: dropping a device that may be mid-operation is exactly the silent failure exclusivity exists to prevent. A run therefore holds its devices until one of these happens.

| Event | What frees the devices |
|---|---|
| `bench_run_stop` | the run releases them itself |
| the client disconnects | stdin reaches EOF, the server shuts its service down, and an open run is released on the way out |
| the server process dies | the operating system drops the advisory lock it held; the next owner takes the device and its result carries `reclaimed` with reason `owner_process_exited_without_release` |

So an abandoned run costs nothing beyond the life of the server process. While it lasts, a contender's `device_busy` refusal carries `heartbeat_age_s` and, past four heartbeat intervals, `holder_heartbeat_stale: true`. An idle holder is visible rather than merely obstructive. A refusal that carries no `holder` carries no heartbeat either: the device is held by an owner whose record does not name it yet, so wait for it, bounded by `wait_s`, rather than reading it as a hang. On Windows a contender in another account reads the holder off its named pipe rather than a file: the answer is the heartbeat, a holder that keeps the pipe and says nothing within a few seconds is `holder_heartbeat_stale: true`, and a pipe that closes before it answers is a hold whose owner is not named yet, as above. Call `bench_run_status` if you are unsure whether you still hold the bench, and `bench_run_stop` to be sure you do not.

One case is outside this: a server process left running with its stdin never closed, by a host that leaked the pipe. It sees no disconnect and holds the run. Ending that process is the answer; never delete a lock file under `~/.agentic-hil/device-locks` or `/var/lib/agentic-hil/device-locks`. On Windows the hold is a named pipe as well, which no file operation removes and which goes only with its process, so ending the process is the answer there too.

### Two config entries, one board

The lock is keyed on the hardware, not on the name of the config entry. Two entries that describe one physical unit (a debug probe and its virtual COM port sharing a `resource_id`, or the same serial device configured twice) resolve to one lock key and are taken once. Declaring both is not an error and does not double-lock anything.

One serial device written down two ways is one port as well. An entry that names it through a link such as `/dev/serial/by-id/...` is also held under the node the link leads to, looked up each time the port is taken, and on Windows an entry naming `\\\\.\\COM7` is also held under `COM7`. A workspace that wrote the other spelling is refused with `device_busy`, naming the holder.

The one identity that is *not* hardware-derived: a debugger entry with neither `resource_id` nor `probe_id` falls back to the backend toolchain. Two boards driven by the same backend would then share one lock, and one board reached through two backends would take two. `bench_run_start` returns a `warnings` entry when a declared device is in that state; the fix is a `probe_id`, or a `resource_id` shared by every entry naming that unit.

Reading can still perturb a target: an SWD attach halts the core, a CAN controller outside `listen_only` sends dominant ACK bits, opening a serial port raises DTR on boards that wire it to reset. That is why the passive modes stay available: `can_buses.<name>.listen_only: true` is how a target is observed provably undisturbed, and `com_ports.<name>.assert_dtr: false` / `assert_rts: false` keep both lines released for the session. They are no longer a precondition for access. For CAN that is the way to prove a reading did not touch anything; a serial open is not proved untouched by them: on Linux, measured with an FT232R over 65 opens, the open itself asserted DTR once for 239 to 943 microseconds with `assert_dtr: false` before releasing it for the rest of the session and at close, so a board that wires DTR to reset sees that pulse.

What `listen_only: true` is worth is what the adapter can be held to, and that differs by adapter, so it is enforced rather than assumed.

| adapter | how the mode is obtained | what backs the claim |
|---|---|---|
| `peak` | set through PCAN's `BusState.PASSIVE`, re-asserted once the channel is initialized | `PCAN_LISTEN_ONLY` is read back from the driver; a channel that does not read back listen-only is closed and the session refused |
| `socketcan` | not obtainable from this process: the mode belongs to the kernel's CAN device and only `ip link` sets it | the control mode is read before the socket is created; an interface not already in listen-only refuses the session |
| `process` | sent to the bridge in its `open` request | the bridge's `open` result must answer `listen_only: true`; forwarding alone confirms nothing |

An adapter that cannot be held to it refuses with `can_listen_only_unsupported` (before the bus is touched, `retry_safe`) or `can_listen_only_unconfirmed` (asked, not confirmed, adapter closed again). Neither downgrades to listening anyway. `can_buses_list` reports `listen_only` and `listen_only_enforcement` per bus, so the scope is readable before a session is started.

What none of this proves is what the silicon does. The claim reaches as far as the driver's or the kernel's own report of its mode; the bench proof is a single sender with no other participant reporting its frame unacknowledged, and that stays with the operator.

## Lease states

`lease_state` appears in every hardware result.

| lease_state | Meaning | Continue? |
|---|---|---|
| `null` | the call took no lease | yes |
| `active` | held by this owner | yes |
| `released` | returned cleanly | yes |
| `cleanup_required` | released without a confirmed safe state | no |
| `quarantined` | blocked for this project until recovery | no |
| `stale` | the owner is gone and the state was not settled | no |

## Continue only when all of these hold

```text
ok == true
target_ok      != false
audit_ok       != false
cleanup_ok     != false
cleanup_required != true
quarantined      != true
lease_state      in {null, active, released}
side_effect_status not in {unknown, partial}
hardware_state     != unknown
```

`agentic_hil.report.overall_success()` is exactly this predicate. Do not re-derive it from `ok` alone.

## What quarantines, and what merely refuses

An incident answers one question, "is the physical state of the hardware unknown?", never the weaker "did something go wrong?". A failure that can prove it never reached the hardware refuses with a named error and `retry_safe: true`, leaves no incident record, and keeps the bench in service; the board is exactly as the last call that did reach it left it.

A *standing* quarantine answers a narrower one still: "is the missing proof one that cannot come back on its own?". Only a broken audit trail qualifies, because no reset writes a report that was never written. A target's state comes back with the next reset into halt and an answering probe; a serial handle's and a CAN adapter's with their own next open, which the operating system refuses by itself if the handle is really stuck. So the peripheral cleanup reasons record their event and open no incident at all, and every other incident is open only for the length of the call that raised it: the recovery action runs, and whatever it did not settle stands down at the end of the call with a `no_standing_state` line in the recovery ledger. Nothing is lost from the record; what goes is the hold.

| Failure | Outcome |
|---|---|
| toolchain executable not found (OpenOCD, pyOCD, STM32CubeProgrammer CLI, the debug server, GDB) | refusal: no process ever existed |
| OpenOCD rejected the command before `init`, or a `-f` script failed to load, or the adapter could not be opened, or no target answered, with the init-stage marker absent | refusal: `init` never completed, so nothing was brought under debug control |
| pyOCD found no probe / could not open it, refused the configured `target_type`, or reported its connect sequence failed | refusal: no core came under debug control |
| ST-Link probe absent (`no ST-LINK detected`) or no target behind it (`No STM32 target found`) | refusal: the channel carried nothing |
| `probe_target` / `debugger_probes_list` failed and the backend named no abort point (a timeout that killed it mid-call (`timeout`), an exit whose output does not carry the confirmation the tool asks for (`target_state_unconfirmed`)) | **incident** (`debugger_readonly_target_state_unconfirmed`): being read-only is not being passive, an SWD attach halts the core, and a killed process never ran its own `shutdown`. Settled by a verified reset-into-halt, never by a re-read. The `error_type` is its own, never `target_not_detected`: that one is the backend's report that the adapter was reached and nothing answered, which is a row above and refuses |
| COM port could not be opened and the handle is verifiably closed | refusal: the port never carried a byte of the session |
| CAN adapter never initialized on SocketCAN (python-can `CanInitializationError`) | refusal: `SocketcanBus()` only creates and binds a socket; the controller is brought up out of band |
| CAN adapter never initialized on PCAN (`PcanCanInitializationError`) | **recorded event** (`can_open_cleanup_unconfirmed`): python-can raises it from four `SetValue` calls that run after `PCANBasic.Initialize` succeeded, and the class carries no phase marker, so an initialized channel that is already ACKing on the bus looks the same. The refusal names it and carries its guidance; the bus is not held for it, because the next `can_session_start` is what settles an adapter either way |
| a direct CAN read failed | refusal: `recv()` transmits nothing |
| a peripheral cleanup that did not confirm (a serial handle or reader that would not close, a CAN adapter that would not shut down) | recorded event with the same reason and the same guidance, and no incident: the next open is the proof, and a handle that is really stuck makes it fail through the operating system |
| anything else whose abort point cannot be proven (an unconfirmed flash or reset, an exception mid-call, an owner that died holding a lease) | incident for the length of the call: the recovery action runs, and what it does not settle stands down rather than standing |
| a broken audit trail (`*_audit_broken`) | **standing quarantine**; that is the feature, and it is the only one left. No reset writes a report that was never written |

Between the two sits the self-resolving class: a reason the next hardware call can settle itself under `recovery.auto_recover` (a read-only re-read, or a verified reset-into-halt) is cleared by the machine, without an operator, and attested in the ledger as `recovery_action_verified`.

## What a justified quarantine tells the signer

`recover --confirm-safe-state` is a signature, so every result naming a `cleanup_reason`, and `hardware_lease_status`, carry `quarantine_guidance`: one entry per reason with `attempted` (what was being done when confirmation was lost), `confirmed` (what still holds), `unknown` (the exact gap that makes a machine answer impossible), and `physical_check` (what to verify on the physical board before signing). An incident recorded by another version gets an explicit fallback entry rather than silence. Guidance follows the reason and not the gate: what a call could not confirm is worth reading whether or not anything is being held for it.

## When a call is refused with `resource_quarantined`

This is the audit halt, and since it narrowed to that it is the only refusal of its kind: the evidence chain for this bench could not be written or read, and no hardware action rebuilds it.

1. Stop every effect. Do not retry around it, and never delete state under `state_root`.
2. Read `hardware_lease_status` (CLI: `agentic-hil lease-status`). It reports `cleanup_reasons`, `quarantine_guidance`, `auto_recoverable`, `auto_recover_policy`, and the current `quarantine_id`.
3. Branch on `auto_recoverable`.

| Field | Value | Do |
|---|---|---|
| `auto_recoverable` | `true` | Retry the hardware call **once**. The running owner reaps its leftover debugger processes, verifies the safe state under the bench policy, and proceeds. |
| `auto_recovery_attempted` in the refusal | `true` | That already ran and did not confirm the safe state. Do not retry again; go to the operator path. |
| `auto_recoverable` | `false` | Operator path. |

## Operator path

The operator performs the `physical_check` each `quarantine_guidance` entry names, confirms the bench matches, then:

```bash
agentic-hil lease-status
agentic-hil recover --confirm-safe-state --quarantine-id <quarantine_id>
```

Both flags are mandatory. `--quarantine-id` must be the id `lease-status` reports right now; a stale id returns `quarantine_changed`, which means the incident moved and has to be re-read.

### `--accept-config-change`

`recover` compares the SHA-256 of the authoritative configuration against the one recorded when the incident was raised. If they differ it refuses with:

```json
{"error_type": "config_changed", "recorded_config_sha256": "...", "current_config_sha256": "..."}
```

The recorded config is what defined the resources, permissions, and limits under which the incident happened; recovering against a different one would clear an incident nobody assessed. The operator reviews the delta between the two configs and reruns with `--accept-config-change` to state explicitly that the change is understood and accepted. The `hardware_recover` MCP tool takes the same override as `accept_config_change: true`, for the agent that has just shown the operator both digests and been told to go ahead; the refusal names both spellings. Either way the override is recorded in the recovery audit log as `config_change_accepted`, beside `recorded_config_sha256` and `current_config_sha256`.

## `recovery.auto_recover` policy

Set in the authoritative configuration; decides how far the owning process may go on its own.

| Value | Owner may | Use when |
|---|---|---|
| `off` | nothing; only an operator clears a quarantine | any bench where a machine decision is unacceptable |
| `readonly` | reap this owner's debugger processes and re-read the probe; nothing physical | peripherals react to a reset |
| `reset_halt` (default) | additionally drive a reset-into-halt and read it back, which settles every reason except the audit-broken families | default bench |

`reset_halt` degrades to `readonly` when the bound debugger lacks `allow_reset`. `recovery.max_attempts` (default 3, range 1-10) caps machine attempts per incident before the owner defers to an operator.

## Recovery outcomes

| error_type | Meaning |
|---|---|
| `operator_confirmation_required` | `--confirm-safe-state` was not given |
| `quarantine_id_required` | `--quarantine-id` was not given |
| `resource_not_quarantined` | nothing to recover; a bench whose incident does not stand answers `ok: true` with `nothing_to_recover: true` instead, because nothing went wrong |
| `quarantine_changed` | the incident or a resource marker moved; re-read `lease-status` |
| `config_changed` | see `--accept-config-change` above; over MCP, `accept_config_change: true` |
| `resource_busy` | a live owner still holds project resources; stop it first |
| `recovery_audit_failed` | the audit could not be persisted, so the quarantine stands |
"""


PLATFORM_PATHS_DOCUMENT = """# Where each file lives, and which command touches it

Agentic HIL keeps three things outside the workspace: the authoritative configuration, `state_root`, and the machine-wide device locks. This is where each of them goes on each platform, and how to move the first two when the default location does not suit the machine.

## What is checked about a path, and what is not

A configured path is opened component by component without following links, and every component of the chain is held open while the operation runs (on Windows without `FILE_SHARE_DELETE`, which blocks a rename or a delete of any of them for the duration). So a path is refused when it *is not what it claims to be*: a symlinked component, a file where a directory is needed, a final object that is not a single-link regular file. That refusal carries `error_type: unsafe_configured_path` and names the component that stopped the walk.

What is **not** asked is who else on this machine could write the path. A Windows ACL walk and a POSIX mode/sticky-bit walk over every ancestor used to ask exactly that, and both were removed in 0.8.0. Two reasons, and the second is the one that decides it:

- A multi-user guarantee was never a requirement of this project. The check only ever defended against a *different account on the same machine*.
- It could not have held one anyway. The operator owns these objects and holds FullControl on them, so every ordinary process of that user can rewrite the configuration with a text editor, whatever any ACL says.

What replaces it is detection rather than prevention, and it was already there:

- **The digest.** Every tool result carries `config_status`, which says whether the configuration on disk is still byte-for-byte the one this server loaded. Platform-neutral, one SHA-256, and it can lock nobody out. `debugger_info`, `project_config_describe` and `agentic-hil doctor` carry it in every answer, so "this is the configuration in force" is a positive statement rather than an absence.
- **The audit trail.** Every hardware action records the digest of the configuration it ran under.
- **The file-level deny rules.** `agentic-hil setup --agent <agent>` writes rules into the agent's own configuration that refuse that agent's file tools on the authoritative configuration. That is a different mechanism and it is untouched: it is the one place an agent is kept away from the policy file.

The honest loss: detection comes after the fact. Prevention here was largely imagined, because the same user is always allowed to write.

## Which command touches which of these

User scope is per user, per machine: all of it under the invoking user's home, invisible to other OS users on the host.

| Command | Scope | Touches |
|---|---|---|
| `agentic-hil agent-install --agent <agent>` | user, once per user and agent | the agent's skill directory and its user-level MCP config, both under the home directory; checks that a persistent executable exists to register |
| `agentic-hil init [--agent <agent>]` | project, once per workspace | the authoritative configuration and `state_root`, then `doctor` |
| `agentic-hil setup --agent <agent>` | both, in order | both of the above |

Each half owns its rollback set. A project step that fails leaves the installed skill and the MCP registration standing, and `agentic-hil init` alone is what re-runs.

The executable that check accepts is one owned by you or by root, executable, and writable by nobody else, and it reads group write as another writer only when the group is not your own user-private group (its name is your account's, its gid is your primary gid, and it has no other member), so the group-writable console script a default Debian or Ubuntu `umask 0002` produces registers as it stands, while world write, a foreign group, and ownership by another account are refused with the failing condition and the path element it failed on named under `rejected_candidates` in `agentic-hil doctor`.

## Where things go

| Item | Windows | POSIX |
|---|---|---|
| authoritative configuration | `%APPDATA%\\agentic-hil\\projects\\<name>-<digest>\\config.yaml`, else `%USERPROFILE%\\.agentic-hil\\projects\\<name>-<digest>\\config.yaml` | `$XDG_CONFIG_HOME/agentic-hil/projects/<name>-<digest>/config.yaml`, else `~/.agentic-hil/projects/<name>-<digest>/config.yaml` |
| `state_root` | `%LOCALAPPDATA%\\agentic-hil`, else `%USERPROFILE%\\.agentic-hil\\state` | `$XDG_STATE_HOME/agentic-hil`, else `~/.agentic-hil/state` |
| record of configurations bound by `AGENTIC_HIL_CONFIG` | `%APPDATA%\\agentic-hil\\external-projects.json`, and `%USERPROFILE%\\.agentic-hil\\external-projects.json` | `$XDG_CONFIG_HOME/agentic-hil/external-projects.json`, and `~/.agentic-hil/external-projects.json` |
| device locks | `%USERPROFILE%\\.agentic-hil\\device-locks`, fixed, and each hold is also a named pipe in the machine's pipe namespace, shared across accounts and sessions with no setup | `~/.agentic-hil/device-locks`, fixed; on Linux `/var/lib/agentic-hil/device-locks` instead, for every account, where an administrator created it |

Two roots wherever a row names two, best first: the platform default, then `~/.agentic-hil`, which is the walk `agentic-hil init` runs and the root every path refusal already recommends. `else` is meant literally, the second root is taken when the first cannot be written, checked as a write rather than as merely existing, which is what a redirected profile or a packaged host does to the default. The configuration adds one rule on top of that order, that an existing file wins over it: a configuration already written under the fallback is this workspace's authoritative one, every later load finds it there, and `init --force` rewrites it where it is rather than generating a second beside the default. The record is the row spelled `and`, because both of its files can hold entries at once; the `AGENTIC_HIL_CONFIG` bullet below says how they are read and which one a write lands in.

The device lock directory is not configurable and has no environment override. It is the one place every process on this machine agrees to look for who holds a board, and an override is how two sessions stop seeing each other, which is the failure it exists to prevent. The home directory is chosen because every process of one user reaches it without having to agree on a configuration first. On Windows every lock taken there is also a named pipe that every account and session of the machine sees, with no setup and no administrator, so two accounts on one board see each other's hold. The pipe's name is the lock's digest when the directory is the one under the profile the operating system names for the process's own account; a process whose `HOME` or `USERPROFILE` moves its directory elsewhere keeps its locks and its pipe names there, apart from every other account, as its files always were.

## Choosing another location

`AGENTIC_HIL_CONFIG` and a freely chosen `state_root` are not debug switches. They are how a project binds to a configuration and a state directory the discovered defaults do not cover: a redirected profile directory, a roaming share, a volume the operator would rather keep this off.

```text
AGENTIC_HIL_CONFIG=C:\\Users\\<user>\\.agentic-hil\\projects\\<name>-<digest>\\config.yaml

# inside that config.yaml
state_root: C:\\Users\\<user>\\.agentic-hil\\state
```

Using them costs nothing else: `state_root` has no fixed location beyond being absolute and not overlapping `workspace_root`, and a configuration selected by `AGENTIC_HIL_CONFIG` is read exactly like a discovered one: same schema, same validation, same permissions. Nothing about a project is second class for having taken this route.

The one rule that does not bend: set `AGENTIC_HIL_CONFIG` in the host's user-level, managed, or parent-process environment, **never** in a repository-controlled file (`.vscode/mcp.json`, `.mcp.json`, `.codex/config.toml`, `opencode.json`). An agent that can edit the file that selects the configuration can select a configuration it wrote.

Rules that hold on both platforms:

- `AGENTIC_HIL_CONFIG` is optional and must be an absolute path to the configuration file.
- `agentic-hil init --agent <agent>` writes the location of a configuration bound this way into `external-projects.json` beside the projects directory, and it holds nothing but locations. Two spellings exist, one beside each projects root (the platform default and `~/.agentic-hil`), and both may hold a record at once: an unpackaged host leaves one beside the default, a virtualized profile writes beside the fallback. Readers union both, so no project goes missing whichever file holds it; a write lands in the one root the profile can actually write (checked as a write, not merely as existing) and converges the union into it, while an unwritable record is read but never targeted. `agentic-hil uninstall` removes what it can and reports a record it cannot remove under `left_alone` with the reason, rather than aborting after the deny rules are already taken back. The write refusals that run leaves in the agent's own settings are refreshed on every later run, and a project whose configuration the projects directory does not hold would otherwise be read there as a bench that is gone, so its rule would be taken back while the bench still wanted it. A recorded configuration that cannot be read leaves that question open and no rule is taken back at all; `agentic-hil uninstall` takes the record back together with the rules it explains.
- `workspace_root` and `state_root` are both mandatory and absolute, and must not overlap in either direction.
- The discovered default configuration path is derived from the workspace path, so it is canonical per workspace; a config found elsewhere is only accepted through `AGENTIC_HIL_CONFIG`.
- Whether an agent may write the configuration is decided by the configuration, in `permissions.allow_config_write`, and by nothing else. There is no second state store: what holds is what a person reads in the file. A workspace with no configuration lets an agent generate one, and a configuration deleted out of band lets it generate a fresh one: the generated skeleton again, at the generated defaults, so the round trip discards every narrowing the operator had asked for and produces the file `agentic-hil init` would have written.
"""


TARGET_SUPPORT_DOCUMENT = """# Selecting the target: which field, which value, where it comes from

Which field names the target depends on the backend. Setting the wrong one is silent, because each backend ignores the fields it does not read.

| Backend | Field that names the target | Values come from |
|---|---|---|
| `openocd` | `target_cfg` (plus `interface_cfg`) | OpenOCD's bundled scripts, e.g. `target/stm32f4x.cfg`, `interface/stlink.cfg` |
| `stlink` | none; STM32CubeProgrammer identifies the part itself | not applicable |
| `pyocd` | `target_type` | pyOCD's built-in list plus every installed CMSIS device-family pack |
| `esptool` | `target_type`, optional; unset, esptool reads the chip family off the ROM bootloader | esptool's own `--chip` list: `esp32`, `esp32s3`, `esp32c3`, ... |
| `probe-rs` | `target_type`, required. The server checks the built-in registry with `chip info` before contact. | The probe-rs registry name, for example `STM32F446RETx`. |
| `picotool` | `target_type`, optional. A configured family must match before flashing. Picotool 2.0.0 leaves the running chip family unknown. With picotool below 2.3.0 on Windows, use `reset_target` mode `halt` to enter BOOTSEL before flashing a running RP2040. | `rp2040`, `rp2350`. Recognized picotool releases are 2.0.0, 2.1.0, 2.1.1, 2.2.0, 2.2.0-a4, 2.3.0 and 2.3.1. |

## Known-good values, STM32 Nucleo-F446RE with the on-board ST-Link

```yaml
# openocd
interface_cfg: interface/stlink.cfg
target_cfg: target/stm32f4x.cfg

# pyocd
target_type: stm32f446retx   # also accepted: stm32f446re

# stlink
interface: SWD
```

The two OpenOCD values above are search names: OpenOCD resolves them against its own script path, so they name no file on this host and the configuration accepts them without one. Give an absolute path instead when this bench should run exactly the script files it names; a path is then checked as a path, and must exist, live outside the workspace, and not be under the system temporary directory.

`flash_address: "0x08000000"` is required only to flash a `.bin`, on every backend.

## Known-good values, ESP32 development board through esptool

An ESP32 board has no debug probe. esptool resets the chip into its ROM bootloader through the DTR and RTS lines of the board's USB-UART bridge and flashes it over the same serial line, so the debugger entry names the `com_ports` entry of that bridge, and that entry says which board it is:

```yaml
com_ports:
  esp:
    device: /dev/ttyUSB0        # COM5 on Windows
    vid: "1a86"                 # a CH340 bridge, which publishes no serial number
    pid: "7523"
    identity_source: vid_pid
    baudrate: 115200
    assert_dtr: false           # DTR and RTS drive the chip's reset and boot pins:
    assert_rts: false           # released, the application runs while a session listens
debuggers:
  esp32:
    type: esptool
    com_port: esp               # the com_ports entry above, by name
    target_type: esp32          # optional; unset, esptool detects the chip
    flash_address: "0x10000"    # where an ESP-IDF application goes
    permissions:
      allow_flash: true
      allow_reset: true         # probe_target resets the chip as well
```

`flash_address` is the flash offset a `.bin` is written at and has to start a 4 KiB sector. A `.hex` carries its addresses; an `.elf` is refused, because esptool writes images: `esptool elf2image` makes one. `agentic-hil adopt-hardware` and `project_config_create` never write these entries, because finding the board would mean opening serial ports, and opening an ESP32 board's bridge resets the chip. The operator writes them into the file. Adoption refuses an esptool entry before it reads any probe, and a regeneration does not carry one over: `project_config_create` lists it under `dropped_entries`, `agentic-hil init --force` rewrites the whole file without it, and either way it is written again by hand.

The bridge's serial line is the board's console as well. esptool and a COM session on it take turns: a flash or a reset while this server holds a session on the port is refused with `device_busy` and `held_by_com_session`, and `com_session_stop` clears the way. Keep `assert_dtr` and `assert_rts` false on that entry: a session then leaves the lines released and the application running, where a session that asserts them can reset the chip on open or hold it in its bootloader, depending on the order the driver moves the two lines in.

Those lines have to reach the chip's EN and IO0 through an auto-reset circuit, as the two transistors on Espressif's ESP32-DevKitC wire them. A board whose bootloader is entered by holding a FLASH or BOOT button while RST is pressed answers every call with `target_not_detected` and esptool's `No serial data received.`, or `Invalid head of packet` while its application is printing: it can be flashed only while somebody presses the buttons, and no reset from here starts its application.

## pyOCD target types mostly come from CMSIS packs

Most vendor parts, including the whole STM32F4 family, are not built into pyOCD. They exist only after a device-family pack is installed, and `pyocd list --targets` says so in its Source column:

```text
$ pyocd list --targets
  Name             Vendor              Part Number     Families                    Source
  stm32f446re      STMicroelectronics  STM32F446RE     STM32F4 Series, STM32F446   pack
  stm32f446retx    STMicroelectronics  STM32F446RETx   STM32F4 Series, STM32F446   pack
```

Without the pack the same value is simply unknown. pyOCD refuses with `Target type <name> not recognized`, which surfaces as `error_type: target_type_invalid` with `backend_error_type` from pyOCD and the install command in `install_commands`.

Install it as a deliberate host setup step, not in passing:

```bash
pyocd pack find stm32f446        # what packs offer this part; GLOB, so shorten to widen
pyocd pack install stm32f446retx # downloads the pack from the vendor index
pyocd pack show                  # what is installed now
```

## Nothing downloads a pack for you

`pyocd pack install` fetches a device-family pack over the network from the vendor index. Agentic HIL never runs it, never runs it for you as part of another call, and has no setting that would. It names the command; a person runs it, knowing what is being fetched and from where.

That rule exists because of what happened without it: an agent looking for the right `target_type` found nothing about packs anywhere, escalated through pyOCD's installed sources and `cmsis_pack_manager`'s internals, and ended up fetching a `.pdsc` from a vendor site by hand (twice) without anyone confirming the download. Do not reconstruct a pack from hand-downloaded `.pdsc` files. `pyocd pack install` is the one supported route.

## Where installed packs live

Two locations exist and they are not the same one.

| What | Where | Set by |
|---|---|---|
| packs installed by `pyocd pack install` | `cmsis-pack-manager`'s data directory: `%LOCALAPPDATA%\\cmsis-pack-manager\\cmsis-pack-manager` on Windows, `~/.local/share/cmsis-pack-manager` on Linux, `~/Library/Application Support/cmsis-pack-manager` on macOS | not configurable through an environment variable; `pyocd pack show` reports what is there |
| a CMSIS-Toolbox pack root | `CMSIS_PACK_ROOT`, defaulting to `%LOCALAPPDATA%\\Arm\\Packs` on Windows and `~/.cache/arm/packs` on POSIX | read by pyOCD only for its `cbuild-run` support |

So `CMSIS_PACK_ROOT` does **not** relocate the cache `pyocd pack install` writes to. A pack outside either location is passed explicitly with pyOCD's `pack` session option, which Agentic HIL does not configure.

These are host setup commands for the toolchain, not hardware actions. They do not replace the Agentic HIL tools: probing, flashing, resetting, and reading the target still go through the tools, never through `pyocd`, `openocd`, `st-flash`, or a Makefile target that calls one.

## `doctor` asks before the flash does

`agentic-hil doctor` reports `debuggers.<name>.target_support` for every checked debugger, so a missing pack is found at setup rather than at the first flash.

| `status` | Means | `doctor` |
|---|---|---|
| `supported` | the backend resolves the configured `target_type`; `source` says `builtin` or `pack`, or that esptool's `--chip` list holds it | green |
| `unsupported` | the backend enumerated its target types and this one is not among them, so no flash can work | **red**, with `install_commands` on pyOCD, and `close_matches` and `supported_chips` on esptool |
| `undetermined` | this host could not answer: no toolchain installed, the enumeration failed or could not be read | green, and `undetermined_reason` says why |
| `not_configured` | no `target_type` is set, so pyOCD would guess from the probe's board ID, and esptool asks the ROM bootloader | green |
| `not_applicable` | this backend has no target type: OpenOCD uses `target_cfg`, STM32CubeProgrammer identifies the part itself | green |

The line between `unsupported` and `undetermined` is deliberate. `unsupported` is a fact about this host; `undetermined` says nothing about the configuration and must not be read as one. A bench with no debugger toolchain installed yet stays green: `agentic-hil setup` rolls back on a red `doctor`, so conflating the two would break installation on exactly the fresh machine the check is meant to help.

`undetermined` is also not a pass. It means the question was asked and went unanswered, and the `doctor` summary says so.

## A green run can depend on a pack nobody recorded

If `target_type` resolves on one machine and not on another, the difference is the installed pack, not the configuration. `pyocd pack show` reports what the working machine actually has.
"""


# Two plans that load. Constants rather than lines inside the document below,
# because the test that pins this reference parses them back out and puts them
# through the reactor's own schema validation and version gate: an example a
# reader cannot run is worse than none, and this is a document meant to be
# copied from.
PLAN_MINIMAL_EXAMPLE = r"""version: 6
name: boot-smoke
steps:
  - {device: dut, action: flash, image_path: build/app.elf, reset_after_flash: true}
  - {device: dut_uart, action: uart_open}
  - {device: dut_uart, action: uart_expect, text: "boot complete", timeout_s: 10}
"""

PLAN_COMPARATOR_EXAMPLE = r"""version: 6
name: capture-in-range
steps:
  - {device: dut_uart, action: uart_open}
  - {device: dut_uart, action: uart_write, text: "capture\n"}
  - {device: dut_uart, action: uart_read, comparator: {pattern: "temp=(\\d+)C", range: {min: 20, max: 30}}, timeout_s: 5}
  - {device: dut_can, action: can_open}
  - {device: dut_can, action: can_read, comparator: {id: "0x201", equals: "01 FF"}, timeout_s: 5}
  - {device: dut, action: debug_start, image_path: build/app.elf, mode: attach}
  - {device: dut, action: read_symbol, symbol: capture_count, size_bytes: 4, comparator: {range: {min: 1, max: 8}}}
"""


def _plan_names(names: object) -> str:
    spelled = [f"`{item}`" for item in names if isinstance(item, str)]
    if len(spelled) < 2:
        return "".join(spelled)
    return " and ".join([", ".join(spelled[:-1]), spelled[-1]])


def _plan_version_enum(schema: JsonObject) -> list[int]:
    node = _dereference(schema, (schema.get("properties") or {}).get("version"))
    return [item for item in node.get("enum", []) if isinstance(item, int)]


def _plan_step_entries(schema: JsonObject) -> list[tuple[str, JsonObject]]:
    """Every step the format admits, as (action, its schema entry), in schema order.

    Read out of the one list the validator reads, the `oneOf` under
    `steps.items`, so a step added to the format appears in this document
    without anybody writing it down a second time."""
    steps = _dereference(schema, (schema.get("$defs") or {}).get("steps"))
    items = _dereference(schema, steps.get("items"))
    entries: list[tuple[str, JsonObject]] = []
    for member in items.get("oneOf", []):
        node = _dereference(schema, member)
        action = _dereference(schema, (node.get("properties") or {}).get("action")).get("const")
        if isinstance(action, str):
            entries.append((action, node))
    return entries


def _plan_feature_version(schema: JsonObject, node: object) -> int | None:
    """Which plan version a node belongs to, read the way the version gate reads it.

    A marker written on the step or key itself wins over the definition a `$ref`
    points at, which is the precedence `reject_newer_features_in_steps` applies:
    `can_read`'s own `timeout_s` arrived in version 3 while the definition it
    borrows its shape from is as old as the format."""
    if not isinstance(node, dict):
        return None
    merged = {**_dereference(schema, node), **node}
    since = merged.get(PLAN_FEATURE_VERSION_KEY)
    return since if isinstance(since, int) else None


def _plan_exclusive_names(node: JsonObject) -> list[str]:
    """The keys a `oneOf` of the shape "this one, and not that one" names."""
    names: list[str] = []
    for member in node.get("oneOf", []):
        if not isinstance(member, dict) or "not" not in member:
            return []
        names += [str(item) for item in member.get("required", [])]
    return list(dict.fromkeys(names))


def _plan_choice_names(node: JsonObject) -> list[str]:
    """The keys an `anyOf` of bare `required` branches names: at least one of them."""
    names: list[str] = []
    for member in node.get("anyOf", []):
        if not isinstance(member, dict) or set(member) != {"required"}:
            return []
        names += [str(item) for item in member.get("required", [])]
    return list(dict.fromkeys(names))


def _plan_constraint_notes(schema: JsonObject, node: JsonObject) -> list[str]:
    """What a step or a comparator may not spell, read off the schema's own combinators.

    Every one of these is refused before the run starts, so a plan author reads
    them here rather than off a red bench."""
    notes: list[str] = []
    exclusive = _plan_exclusive_names(node)
    if exclusive:
        notes.append(f"Exactly one of {_plan_names(exclusive)}. Both, or neither, is refused.")
    choice = [name for name in _plan_choice_names(node) if name not in PLAN_ROUTE_KEYS]
    if choice:
        notes.append(f"At least one of {_plan_names(choice)}.")
    for key, needs in (node.get("dependentRequired") or {}).items():
        notes.append(f"`{key}:` is written only beside {_plan_names(needs)}.")
    for key, member in (node.get("dependentSchemas") or {}).items():
        if not isinstance(member, dict):
            continue
        if member.get("required"):
            narrowed = [
                f"`{name}` is then `{_schema_type_label(_dereference(schema, raw))}`"
                for name, raw in (member.get("properties") or {}).items()
            ]
            notes.append(f"`{key}:` requires {_plan_names(member['required'])}" + ("; " + ", ".join(narrowed) if narrowed else "") + ".")
        refused = member.get("not") if isinstance(member.get("not"), dict) else {}
        if refused.get("required"):
            notes.append(f"`{key}:` is refused beside {_plan_names(refused['required'])}.")
    return notes


def _plan_routing(node: JsonObject) -> str:
    """Which key this step names its device with, and whether it has to."""
    present = [name for name in (node.get("properties") or {}) if name in PLAN_ROUTE_KEYS]
    if not present:
        return "nothing: the reactor runs this step itself"
    spelled = " or ".join(f"`{name}:`" for name in present)
    required = [name for name in _plan_choice_names(node) if name in PLAN_ROUTE_KEYS]
    return spelled if required else spelled + ", which a plan may omit while the project configures exactly one probe"


def _plan_version_rows(schema: JsonObject) -> list[str]:
    """What each format version added, taken from the markers the version gate reads."""
    steps_by_version: dict[int, list[str]] = {}
    keys_by_version: dict[int, dict[str, list[str]]] = {}
    for action, node in _plan_step_entries(schema):
        since = _plan_feature_version(schema, node)
        if since is not None:
            steps_by_version.setdefault(since, []).append(action)
        for name, raw in (node.get("properties") or {}).items():
            key_since = _plan_feature_version(schema, raw)
            if key_since is not None:
                keys_by_version.setdefault(key_since, {}).setdefault(name, []).append(action)
    rows: list[str] = []
    for version in _plan_version_enum(schema):
        steps = steps_by_version.get(version, [])
        added = [f"the {_plan_names(steps)} step{'s' if len(steps) > 1 else ''}"] if steps else []
        for name, actions in keys_by_version.get(version, {}).items():
            # A key that arrived on nothing but the steps this same version
            # introduced is not a second entry: the step already says when it
            # became writable.
            if set(actions) <= set(steps):
                continue
            where = _plan_names(actions) if len(actions) < 4 else f"all {len(actions)} steps that name a device"
            added.append(f"`{name}:` on {where}")
        rows.append(f"| `{version}` | {'; '.join(added) or 'the baseline: every step and key this table does not mark as newer'} |")
    return rows


def _plan_step_index_rows(schema: JsonObject) -> list[str]:
    baseline = min(_plan_version_enum(schema), default=2)
    return [
        f"| `{action}` | `{_plan_feature_version(schema, node) or baseline}` | {_plan_routing(node)} |"
        for action, node in _plan_step_entries(schema)
    ]


def _plan_merged_node(schema: JsonObject, raw: object) -> JsonObject:
    """One schema node with its `$ref` folded in and what is written locally on top.

    The precedence the reactor's own `resolve_schema_node` applies. Following
    the reference alone would drop exactly the keys this format writes beside
    one: `can_read`'s `wait_timeout_s` borrows the shape of a timeout and says
    for itself what it is a timeout on."""
    if not isinstance(raw, dict):
        return {}
    merged = {**_dereference(schema, raw), **raw}
    # Dropped, so a second dereference downstream does not resolve back to the
    # bare definition and undo the merge.
    merged.pop("$ref", None)
    return merged


def _plan_field_table(schema: JsonObject, node: JsonObject, skip: set[str]) -> list[str]:
    """The value shapes of one step or comparator, minus the keys said elsewhere."""
    properties = {name: _plan_merged_node(schema, raw) for name, raw in (node.get("properties") or {}).items() if name not in skip}
    rows = _schema_field_rows(schema, {**node, "properties": properties})
    return ["", "| Key | Value shape | Default | Meaning |", "|---|---|---|---|", *rows] if rows else []


def _plan_step_documents(schema: JsonObject) -> list[str]:
    baseline = min(_plan_version_enum(schema), default=2)
    blocks: list[str] = []
    for action, node in _plan_step_entries(schema):
        since = _plan_feature_version(schema, node) or baseline
        lines = [f"### `{action}`", "", f"Version {since} on. Routes with {_plan_routing(node)}."]
        description = str(node.get("description", "")).replace("\n", " ")
        if description:
            lines += ["", description]
        notes = _plan_constraint_notes(schema, node)
        if notes:
            lines += ["", *[f"* {note}" for note in notes]]
        lines += _plan_field_table(schema, node, {"action", *PLAN_ROUTE_KEYS})
        blocks.append("\n".join(lines))
    return blocks


def _plan_comparator_documents(schema: JsonObject) -> list[str]:
    """One block per comparator family, keyed on the definition each step points at.

    Which family a step carries is read from that step's own `comparator`
    reference, so a family added for a new medium documents itself against the
    steps that actually use it."""
    users: dict[str, list[str]] = {}
    for action, node in _plan_step_entries(schema):
        raw = (node.get("properties") or {}).get("comparator")
        reference = raw.get("$ref") if isinstance(raw, dict) else None
        if isinstance(reference, str):
            users.setdefault(reference.rsplit("/", 1)[-1], []).append(action)
    blocks: list[str] = []
    for name, actions in users.items():
        node = _dereference(schema, (schema.get("$defs") or {}).get(name))
        since = _plan_feature_version(schema, node) or min(_plan_version_enum(schema), default=2)
        lines = [f"### The comparator on {_plan_names(actions)}", "", f"Version {since} on."]
        description = str(node.get("description", "")).replace("\n", " ")
        if description:
            lines += ["", description]
        notes = _plan_constraint_notes(schema, node)
        if notes:
            lines += ["", *[f"* {note}" for note in notes]]
        lines += _plan_field_table(schema, node, set())
        blocks.append("\n".join(lines))
    return blocks


def plan_format_document() -> str:
    """What a plan author needs, generated from the schema the reactor validates against.

    Every step, key, default, version marker and combinator rule below is read
    out of that schema when this is called. What is written here by hand is what
    a schema cannot carry: where the file goes, how its path resolves, which
    refusal each mistake earns, and two plans that run.

    Not named ``test_plan_document`` for the reason ``plan_schema_document``
    is not."""
    schema = plan_schema_document()
    versions = _plan_version_enum(schema)
    steps_node = _dereference(schema, (schema.get("$defs") or {}).get("steps"))
    return f"""# How to write an Agentic HIL test plan

`{TEST_PLAN_SCHEMA_URI}` serves the JSON Schema every plan is validated against. A schema says what is **valid**; it does not say where the file goes, how its path resolves, which version admits which step, or what a comparator claims. This document is that, and it reads every step, key, default and version marker out of that same schema. There is no second list of the format anywhere.

A plan is run with the `test_reactor_run` tool, or by an operator with `agentic-hil test-reactor`. Both drive one reactor: the same preflight before the first hardware action, the same devices locked for the whole plan, the same permission judged per step, the same report.

## Where the plan is, and how its path resolves

| | |
|---|---|
| Default | `{DEFAULT_TEST_CONFIG_PATH}`, relative to `workspace_root` |
| Named instead | `test_config_path` on `test_reactor_run`, `--test-config` on the command line |
| A relative path | resolved against `workspace_root`, never against the process's working directory |
| An absolute path | taken as written |
| Either way | it has to resolve **inside** `workspace_root`, symlinks followed |
| Format | YAML or JSON, one mapping at the root, duplicate keys refused |

`workspace_root` is the authoritative configuration's binding of this project, and it is what makes a plan path mean the same thing to the tool, to the command line and to a detached worker. It is not something a plan can move: `{CONFIG_SHAPE_URI}` has where that file lives and how it changes.

Every mistake here is a refusal before the first hardware action, and each has its own `error_type` (`{ERRORS_URI}` has the fixes):

| What is wrong | `error_type` |
|---|---|
| The path resolves outside `workspace_root` | `test_config_invalid` |
| Nothing is at that path | `test_config_not_found` |
| It is there and will not open | `test_config_unreadable` |
| It is not valid YAML or JSON, or its root is not a mapping | `test_config_invalid` |
| It does not match the schema | `test_config_invalid`, with the field path of the step |
| It uses a step or key newer than its own `version:` | `test_config_invalid`, naming the version that introduced it |

## The document

Two keys are required: `version:` and `steps:`. `name:` is optional and defaults to the file's own stem; it is what the report calls the run. Nothing else may be written at the root. `steps:` holds {steps_node.get("minItems", 1)} to {steps_node.get("maxItems", 128)} steps, executed in order and stopped at the first one that fails.

## The versions

`version:` is one of {", ".join(f"`{version}`" for version in versions)}. A plan is held to what its own version contains, so a plan reaching for a newer step or key is refused by name rather than running here and failing on an older install for no stated reason. Nothing is removed by a later version: a plan written against an older one keeps loading and behaving exactly as it did.

| Version | What it adds |
|---|---|
{chr(10).join(_plan_version_rows(schema))}

## The steps

Every step names its `action:` and the configured entry it drives. From version 3 on that entry is named with one key, `device:`, and the authoritative configuration is what knows whether the name belongs to its `debuggers`, `com_ports`, `can_buses` or `adapters` section. The version 2 keys `debugger:`, `port_id:` and `bus_id:`, and `adapter_id:` from version 9 on, stay valid as readable aliases; a step writes one or the other, never both.

A step naming a device the configuration does not declare, or one the run did not lock, is refused before anything is touched. So is a step whose permission the device's entry does not grant: `{ERRORS_URI}/permission_denied` has what to do with that, and the answer is never to edit the configuration.

| Step | Since | Routes with |
|---|---|---|
{chr(10).join(_plan_step_index_rows(schema))}

{chr(10).join(chr(10).join(("", block)) for block in _plan_step_documents(schema)).strip()}

## The comparators

A feedback step without a comparator is a plain read: it answers with whatever the session has, and claims nothing. With one, the step reads until its claim is met or its timeout passes, and a claim that goes unmet fails with what the device did say (the tail of the output, the last frames, or the value that was read), so a wrong claim and a silent board read differently.

{chr(10).join(chr(10).join(("", block)) for block in _plan_comparator_documents(schema)).strip()}

## A plan that runs

Flash, watch the board come up, and stop. `dut` and `dut_uart` are entry names from the authoritative configuration, not fixed words.

```yaml
{PLAN_MINIMAL_EXAMPLE}```

## The same bench, claiming what it read

Stimulus and three claims: a number captured out of a serial line and held to a range, a CAN frame required by identifier and payload, and a symbol in target memory read through the debug session and held to bounds.

```yaml
{PLAN_COMPARATOR_EXAMPLE}```

`uart_write` needs `permissions.allow_write` on that port, `can_send` needs it on the bus and is refused outright on one configured `listen_only: true`, and every symbol a plan reads has to be in `debug.allowed_symbols` unless the configuration sets `debug.allow_all_symbols`. All three are decided at preflight, with nothing opened.
"""


def _resource_descriptor(uri: str, name: str, title: str, description: str, mime_type: str) -> JsonObject:
    return {"uri": uri, "name": name, "title": title, "description": description, "mimeType": mime_type}


MCP_RESOURCES: list[JsonObject] = [
    _resource_descriptor(
        DEBUGGER_BACKENDS_URI,
        "debugger-backends",
        "Required fields per debugger backend",
        "Which of type, executable, gdb_server_executable, com_port, probe_id, target_type, interface, interface_cfg, target_cfg, connect_mode and flash_address each of openocd, stlink, pyocd, esptool, picotool and probe-rs requires, discovers, ignores, or refuses. Includes when probe_id and flash_address are required, which backend can connect under reset, how esptool uses a com_ports entry, how picotool selects a Pico board by USB serial, and how bootstrap discovery chooses a backend.",
        JSON_MIME,
    ),
    _resource_descriptor(
        ERRORS_URI,
        "errors",
        "Error types with remediation",
        "Every error_type that carries a concrete fix, with its meaning, ordered remediation steps, and the wrong fix to avoid. Identical to the remediation a failing result carries inline.",
        JSON_MIME,
    ),
    _resource_descriptor(
        CONFIG_SCHEMA_URI,
        "config-schema",
        "Authoritative configuration JSON Schema",
        "The bundled JSON Schema for the authoritative project configuration: every field, type, enum, default, and per-device permission.",
        JSON_MIME,
    ),
    _resource_descriptor(
        CONFIG_SHAPE_URI,
        "config-shape",
        "What a configuration looks like, and how to change it over MCP",
        "Which sections a configuration has and what each is for, which are required, and a worked Nucleo-F446RE example; then how to change one field-wise over MCP, the two grants that open the description and the permissions halves, which key each grant opens, and what deliberately cannot be done. Value shapes are read from the shipped schema, not restated.",
        MARKDOWN_MIME,
    ),
    _resource_descriptor(
        LEASE_LIFECYCLE_URI,
        "lease-lifecycle",
        "Device exclusivity, lease and quarantine lifecycle",
        "Which device a run locks and for how long, what device_busy and undeclared_device mean, why a crashed run needs no recovery; then lease states, the predicate that decides whether to continue, the auto-recovery branch, and the operator recovery path including --confirm-safe-state, --quarantine-id and --accept-config-change.",
        MARKDOWN_MIME,
    ),
    _resource_descriptor(
        PLATFORM_PATHS_URI,
        "platform-paths",
        "Where each file lives on each platform",
        "Where the authoritative configuration, state_root and the machine-wide device locks go on Windows and POSIX, which command touches which of them, what is and is not checked about a configured path, and how AGENTIC_HIL_CONFIG plus a chosen state_root bind a project to another location.",
        MARKDOWN_MIME,
    ),
    _resource_descriptor(
        TARGET_SUPPORT_URI,
        "target-support",
        "Target selection and target support",
        "Which field names the target per backend, known-good values for the Nucleo-F446RE, how pyOCD target types are provided by CMSIS packs, how to find and install the right one and where installed packs live, and what doctor's target_support statuses mean, including why 'undetermined' is not a failure.",
        MARKDOWN_MIME,
    ),
    _resource_descriptor(
        TEST_PLAN_URI,
        "test-plan",
        "How to write a test plan the reactor runs",
        f"Where a plan lives ({DEFAULT_TEST_CONFIG_PATH}), how test_config_path and workspace_root resolve it, and which refusal each mistake earns; which format version admits which step; every step with the entry it routes to and its required and optional keys; the comparator families with their rules; and two plans that run. Generated from the shipped plan schema, not restated.",
        MARKDOWN_MIME,
    ),
    _resource_descriptor(
        TEST_PLAN_SCHEMA_URI,
        "test-plan-schema",
        "Test plan JSON Schema",
        "The bundled JSON Schema every test plan is validated against: every step, key, type, enum, default, and the x-since-version markers the format's version gate reads.",
        JSON_MIME,
    ),
]

MCP_RESOURCE_TEMPLATES: list[JsonObject] = [
    {
        "uriTemplate": ERROR_URI_PREFIX + "{error_type}",
        "name": "error",
        "title": "Remediation for one error type",
        "description": "The catalogue entry for a single error_type, e.g. agentic-hil://reference/errors/unsafe_configured_path. Append ':<scope>' for a backend- or field-specific entry, e.g. .../target_not_detected:pyocd.",
        "mimeType": JSON_MIME,
    },
    {
        "uriTemplate": DEBUGGER_BACKEND_URI_PREFIX + "{backend}",
        "name": "debugger-backend",
        "title": "Required fields for one debugger backend",
        "description": "The field matrix for a single backend: openocd, stlink, pyocd, esptool, picotool or probe-rs.",
        "mimeType": JSON_MIME,
    },
]


def _json_content(uri: str, payload: JsonObject) -> JsonObject:
    # These reference documents are declared application/json and are read by an
    # agent, which parses them; the Markdown resources are the ones written to be
    # read. Serialize compactly for the same reason the tool result text block is.
    return {"uri": uri, "mimeType": JSON_MIME, "text": json.dumps(payload, separators=(",", ":"), ensure_ascii=False)}


def _markdown_content(uri: str, text: str) -> JsonObject:
    return {"uri": uri, "mimeType": MARKDOWN_MIME, "text": text}


def read_resource(uri: str) -> JsonObject | None:
    """The contents entry for a resource URI, or None when nothing serves it."""
    if uri == DEBUGGER_BACKENDS_URI:
        return _json_content(uri, debugger_backends_document())
    if uri == ERRORS_URI:
        return _json_content(uri, errors_document())
    if uri == CONFIG_SCHEMA_URI:
        return {"uri": uri, "mimeType": JSON_MIME, "text": config_schema_text()}
    if uri == CONFIG_SHAPE_URI:
        return _markdown_content(uri, config_shape_document())
    if uri == LEASE_LIFECYCLE_URI:
        return _markdown_content(uri, LEASE_LIFECYCLE_DOCUMENT)
    if uri == PLATFORM_PATHS_URI:
        return _markdown_content(uri, PLATFORM_PATHS_DOCUMENT)
    if uri == TARGET_SUPPORT_URI:
        return _markdown_content(uri, TARGET_SUPPORT_DOCUMENT)
    if uri == TEST_PLAN_URI:
        return _markdown_content(uri, plan_format_document())
    if uri == TEST_PLAN_SCHEMA_URI:
        return {"uri": uri, "mimeType": JSON_MIME, "text": plan_schema_text()}
    if uri.startswith(ERROR_URI_PREFIX):
        entry = catalogue_entry(uri[len(ERROR_URI_PREFIX) :])
        return None if entry is None else _json_content(uri, entry)
    if uri.startswith(DEBUGGER_BACKEND_URI_PREFIX):
        backend = uri[len(DEBUGGER_BACKEND_URI_PREFIX) :]
        matrix = DEBUGGER_FIELD_MATRIX.get(backend)
        if matrix is None:
            return None
        return _json_content(
            uri,
            {
                "backend": backend,
                "config_path": "debuggers.<name>.<field>",
                "fields": matrix,
                "probe_id_when_multiple_probes": MULTI_PROBE_RULE,
                "probe_id_at_tool_call_time": UNNAMED_PROBE_RULE,
                "flash_address": FLASH_ADDRESS_RULE,
            },
        )
    return None
