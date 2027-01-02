from __future__ import annotations

import errno
import hashlib
import importlib
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any, BinaryIO, NoReturn

import yaml
from jsonschema import Draft202012Validator, SchemaError
from yaml.constructor import ConstructorError
from yaml.resolver import BaseResolver

from agentic_hil import __version__
from agentic_hil.knowledge import (
    CONFIG_NAMED_SECTIONS,
    EXCLUSIVE_FLASH_PERMISSIONS,
    remediation_fields,
    safe_state_root_suggestion,
    safe_user_root,
)
from agentic_hil.types import (
    COM_PORT_IDENTITY_SOURCES,
    DEFAULT_ALLOWED_NETWORKS,
    IDENTIFIED_COM_PORT_CONFIG_VERSION,
    LEGACY_CONFIG_VERSION,
    READ_FREE_CONFIG_VERSION,
    SUPPORTED_CONFIG_VERSIONS,
    AgenticHILConfig,
    ArtifactsConfig,
    CanBusConfig,
    CanFilterConfig,
    CanShareConfig,
    ComPortConfig,
    DebuggerConfig,
    DebuggerPermissions,
    DebugInterfaceConfig,
    IoPermissions,
    JsonObject,
    LogsConfig,
    PowerSupplyConfig,
    ProjectPermissions,
    RecoveryConfig,
    ReportsConfig,
    ServerConfig,
    ServerLimitsConfig,
    TargetConfig,
    ValidationConfig,
    com_port_carries_hardware_identity,
    com_port_identity_source,
    com_port_is_unbound,
    fold_device_path,
    fold_hardware_id,
)


def _identity_module(name: str) -> Any:
    """The POSIX ``pwd``/``grp`` database module, or None where there is none."""
    with suppress(ImportError):
        return importlib.import_module(name)
    return None


# The passwd and group databases, resolved once and held as module attributes so
# the answer stays the same for a whole process and so a test can put a fake
# database in front of the rule below on any host, Windows included, where the
# real modules do not exist and the walk that reads them never runs.
grp = _identity_module("grp")
pwd = _identity_module("pwd")

CONFIG_ENV = "AGENTIC_HIL_CONFIG"
CONFIG_DIGEST_ALGORITHM = "sha256"
CONFIG_SCHEMA_ID = "https://agentic-hil.local/schemas/config.schema.json"
CONFIG_SCHEMA_RESOURCE = "schemas/config.schema.json"
GDB_AUTODETECT_CANDIDATES = ["arm-none-eabi-gdb", "gdb-multiarch", "gdb"]
# When each configuration field arrived, for the fields a release added to a
# section that already existed. The keys are schema locations with the name of a
# named entry collapsed to `*`, because what a release adds it adds to every
# entry of that section rather than to one bench's debugger.
#
# This is the only thing that separates the two causes of an unknown-field
# refusal. A key nobody ever wrote is a typo; a key this schema knows arrived in
# a release newer than the one running is a file a newer Agentic HIL wrote, and
# the operator's move is `agentic-hil upgrade` rather than an hour spent looking
# for a misspelling. Nothing else can tell them apart: an installation cannot
# recognise a field it has never heard of, so the table has to be written when
# the field is, which is why it starts with the three keys 0.21.3 added and why
# a release that adds a field adds its line here.
FIELDS_INTRODUCED_IN: dict[str, dict[str, str]] = {
    "debuggers.*": {
        "discovered_by": "0.21.3",
        "probe_inventory": "0.21.3",
        "probe_inventory_note": "0.21.3",
    },
}
_PATH_LOCKS: dict[str, tuple[threading.Lock, int]] = {}
_PATH_LOCKS_GUARD = threading.Lock()


class ConfigError(Exception):
    def __init__(self, error_type: str, summary: str, details: JsonObject | None = None):
        super().__init__(summary)
        self.error_type = error_type
        self.summary = summary
        self.details = details or {}

    def to_dict(self) -> JsonObject:
        # Every CLI and tool path serializes a ConfigError here, so this is the
        # one place a concrete fix has to be attached. It comes from the same
        # catalogue the MCP reference serves, scoped by the config field the
        # error already names, so the fix in the refusal and the fix a caller
        # looks up cannot drift apart. Error types the catalogue does not cover
        # contribute nothing: no result grows advice nobody wrote.
        field = self.details.get("field")
        remediation = remediation_fields(self.error_type, field if isinstance(field, str) else None)
        return {"ok": False, "error_type": self.error_type, "summary": self.summary, **self.details, **remediation}


class UniqueKeyLoader(yaml.SafeLoader):
    pass


def construct_unique_mapping(loader: UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False) -> JsonObject:
    loader.flatten_mapping(node)
    result: JsonObject = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found a non-string mapping key",
                key_node.start_mark,
            )
        try:
            duplicate = key in result
        except TypeError as error:
            raise ConstructorError("while constructing a mapping", node.start_mark, "found an unhashable key", key_node.start_mark) from error
        if duplicate:
            raise ConstructorError("while constructing a mapping", node.start_mark, f"found duplicate key {key!r}", key_node.start_mark)
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueKeyLoader.add_constructor(BaseResolver.DEFAULT_MAPPING_TAG, construct_unique_mapping)


def config_digest(data: bytes) -> str:
    """A fingerprint of the exact bytes a configuration was parsed from.

    The content and nothing else. A modification time is the cheaper comparison
    and it is wrong in both directions here: a file rewritten with the same
    bytes (a `git checkout`, an editor's save-on-close, a re-run of `init`) did
    not change the policy and must not be reported as if it had, and two writes
    inside one timestamp tick are invisible to it, on filesystems whose
    granularity is a whole second or two. A hash answers the only question that
    matters, which is whether the document in force is still the document on
    disk."""
    return f"{CONFIG_DIGEST_ALGORITHM}:{hashlib.sha256(data).hexdigest()}"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def config_schema_text() -> str:
    return resources.files("agentic_hil").joinpath(CONFIG_SCHEMA_RESOURCE).read_text(encoding="utf-8")


def config_schema() -> JsonObject:
    return json.loads(config_schema_text())


def validate_config_schema(raw: JsonObject, config_path: str | None = None) -> None:
    reject_nonfinite_numbers(raw, "config_invalid", config_path)
    schema = config_schema()
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as error:
        details: JsonObject = {"schema": CONFIG_SCHEMA_RESOURCE, "schema_error": str(error)}
        if config_path is not None:
            details["path"] = config_path
        raise ConfigError("config_schema_invalid", "Bundled Agentic HIL configuration schema is invalid.", details) from error

    errors = sorted(Draft202012Validator(schema).iter_errors(raw), key=lambda item: list(item.absolute_path))
    if errors:
        # The whole document travels with the error, because the one fact that
        # tells a file from a newer release apart from a typo is written in the
        # file itself and a `ValidationError` carries only the subtree it failed
        # on.
        raise_config_validation_error(errors[0], config_path, raw)


@dataclass(frozen=True)
class ValidatedDocument:
    """Everything a configuration document decides about itself.

    What ``load_config`` establishes before it looks at the machine: the checks
    that are a pure function of the document, kept together so the loader reads
    in one place and a reader of this class can see what a file alone decides."""

    config_version: int
    workspace_root: str
    target: TargetConfig
    debuggers: dict[str, DebuggerConfig]
    com_ports: dict[str, ComPortConfig]
    can_buses: dict[str, CanBusConfig]
    power_supplies: dict[str, PowerSupplyConfig]
    server: ServerConfig | None = None


def validate_config_document(raw: Any, config_path: str) -> ValidatedDocument:
    """Every load-blocking check that is a pure function of the document.

    The startup loader's first half. A schema-valid file can still be a file no
    server can load (``workspace_root: relative``, two debuggers resolving to
    one probe, a ``resource_id`` spelled in two cases), and each of those is
    decidable from the text with no question put to the machine.

    Excluded, deliberately: everything that asks the machine rather than the
    document. Whether ``workspace_root`` exists, whether ``state_root`` can be
    created, the executables on disk. Those depend on the host and belong to
    ``load_config``.
    """
    if not isinstance(raw, dict):
        raise ConfigError("config_invalid", "Agentic HIL configuration root must be a mapping.", {"path": config_path})
    # A supply's serials are registered before any refusal below can repeat one,
    # so every later output point can strip them, a refusal of this very
    # document included. Imported here: power_supply imports this module.
    from agentic_hil.power_supply import (
        power_supply_config,
        register_config_secrets,
        reject_legacy_power_supplies,
        validate_supply_ports,
    )

    register_config_secrets(raw)
    reject_bridge_args(raw, config_path)
    reject_removed_sections(raw, config_path)
    reject_removed_keys(raw, config_path)
    reject_empty_allowed_roots(raw, config_path)
    config_version = configured_version(raw, config_path)
    reject_legacy_power_supplies(raw, config_path, config_version)
    reject_read_permissions(raw, config_path, config_version)
    validate_config_schema(raw, config_path)
    server = server_config(raw.get("server"), config_path)

    workspace_value = str(raw["workspace_root"])
    workspace_requested = Path(workspace_value).expanduser()
    if not workspace_requested.is_absolute():
        raise ConfigError(
            "config_invalid",
            "workspace_root must be an absolute path.",
            {"path": config_path, "field": "workspace_root", "value": workspace_value},
        )
    workspace = workspace_requested.resolve()
    # Lexical only: whether the directory is there and can be created is the
    # machine's answer and belongs to load_config.
    validated_state_root_paths(str(raw["state_root"]), workspace, config_path)

    target = target_config(mapping(raw.get("target"), "target"))
    debuggers = {name: named_debugger_config(name, value, target) for name, value in mapping(raw.get("debuggers"), "debuggers").items()}
    com_ports = {name: com_port_config(name, value) for name, value in mapping(raw.get("com_ports"), "com_ports").items()}
    can_buses = {name: can_bus_config(name, value) for name, value in mapping(raw.get("can_buses"), "can_buses").items()}
    power_supplies = {
        name: power_supply_config(name, value, config_path)
        for name, value in mapping(raw.get("power_supplies"), "power_supplies").items()
    }
    # Before every check that can repeat a resource_id: the port of a supply may
    # not carry a serial in its resource_id, and that refusal names the field
    # without its value.
    validate_supply_ports(power_supplies, debuggers, com_ports, can_buses, config_path)
    # An esptool debugger is identified by the `com_ports` entry it names, so the
    # port is attached to it here, once both sections are parsed and before any
    # check below reads its identity off it.
    debuggers = resolve_esptool_ports(debuggers, com_ports)
    # Before validate_debuggers, so a pair of debuggers differing only in the
    # case of their resource_id is named as the case collision it is instead of
    # as two probes that happen to resolve to one resource.
    validate_resource_ids(debuggers, com_ports, can_buses)
    validate_debuggers(debuggers)
    # After parsing rather than on the raw mapping, unlike the version 2 read
    # permission ratchet: what identifies a port is decided by normalised values
    # (`vid: "0483"` and `vid: 1155` are one fact), so the check reads the parsed
    # entry and cannot disagree with what the server goes on to use.
    validate_com_port_identity_declarations(com_ports, config_path)
    reject_unidentified_com_ports(com_ports, config_path, config_version)
    return ValidatedDocument(
        config_version=config_version,
        workspace_root=str(workspace),
        target=target,
        debuggers=debuggers,
        com_ports=com_ports,
        can_buses=can_buses,
        power_supplies=power_supplies,
        server=server,
    )


def server_config(raw: Any, config_path: str) -> ServerConfig | None:
    """Parse the bench server's settings without DNS or listener operations."""
    if raw is None:
        return None
    job_root = str(raw["job_root"])
    if not Path(job_root).is_absolute():
        raise ConfigError("config_invalid", "server.job_root must be an absolute path.",
                          {"path": config_path, "field": "server.job_root", "value": job_root})
    listen = raw.get("listen", "127.0.0.1:8765")
    match = re.fullmatch(r"(?:\[[^\[\]\s]+\]|[^:\[\]\s]+):([0-9]+)", listen)
    if match is None or not 1 <= int(match[1]) <= 65535:
        raise ConfigError("config_invalid", "server.listen must be host:port with a port in 1..65535.",
                          {"path": config_path, "field": "server.listen", "value": listen})
    # The source addresses the listener answers: IPv4 networks in CIDR form,
    # read as written and nothing resolved. Loopback is answered beside them.
    networks: list[str] = []
    for value in raw.get("allowed_networks", DEFAULT_ALLOWED_NETWORKS):
        try:
            networks.append(str(ipaddress.IPv4Network(str(value), strict=True)))
        except ValueError as error:
            raise ConfigError("config_invalid", "server.allowed_networks takes IPv4 networks in CIDR form, such as 192.168.0.0/16, with no host bits set.",
                              {"path": config_path, "field": "server.allowed_networks", "value": str(value)}) from error
    # The certificate and key are named here and read by the listener at startup, never by this parse.
    tls = raw.get("tls", {})
    return ServerConfig(
        job_root=job_root,
        listen=listen,
        hostnames=tuple(raw.get("hostnames", ())),
        allowed_origins=tuple(raw.get("allowed_origins", ())),
        retention_days=raw.get("retention_days", 14),
        limits=ServerLimitsConfig(**raw.get("limits", {})),
        allowed_networks=tuple(networks),
        tls_cert_file=tls.get("cert_file"),
        tls_key_file=tls.get("key_file"),
        public_url=raw.get("public_url"),
    )


def load_config(config_path: str | None = None, work_dir: str | None = None) -> AgenticHILConfig:
    """Parse one config file. Production entrypoints must use load_authoritative_config."""
    if config_path is None:
        return load_authoritative_config(work_dir or Path.cwd())
    config_file = absolute_without_symlinks(Path(config_path).expanduser())
    resolved_config_path = str(config_file)

    loaded_bytes = b""
    try:
        loaded_bytes = safe_read_bytes(config_file)
        loaded = yaml.load(loaded_bytes.decode("utf-8"), Loader=UniqueKeyLoader)
    except FileNotFoundError as error:
        raise ConfigError(
            "config_file_not_found",
            "Agentic HIL configuration file could not be found.",
            {"path": resolved_config_path},
        ) from error
    except ConfigError as error:
        try:
            is_directory = stat.S_ISDIR(os.lstat(config_file).st_mode)
        except OSError:
            is_directory = False
        if is_directory:
            raise ConfigError(
                "config_unreadable",
                "Agentic HIL configuration file could not be read.",
                {"path": resolved_config_path},
            ) from error
        raise
    except OSError as error:
        raise ConfigError(
            "config_unreadable",
            "Agentic HIL configuration file could not be read.",
            {"path": resolved_config_path, "backend_error": str(error)},
        ) from error
    except UnicodeDecodeError as error:
        raise ConfigError(
            "config_unreadable",
            "Agentic HIL configuration file is not UTF-8 text and cannot be read as a configuration.",
            {"path": resolved_config_path, "backend_error": str(error)},
        ) from error
    except yaml.YAMLError as error:
        details: JsonObject = {"path": resolved_config_path}
        mark = getattr(error, "problem_mark", None)
        if mark is not None:
            details.update({"line": mark.line + 1, "column": mark.column + 1})
        raise ConfigError(
            "config_invalid",
            "Agentic HIL configuration file is not valid YAML.",
            details,
        ) from error

    raw: Any = loaded or {}
    document = validate_config_document(raw, resolved_config_path)

    workspace = Path(document.workspace_root)
    if not workspace.is_dir():
        raise ConfigError(
            "config_invalid",
            "workspace_root must be an existing directory.",
            {"path": resolved_config_path, "field": "workspace_root", "value": str(raw["workspace_root"])},
        )
    if work_dir is not None and workspace != Path(work_dir).resolve():
        raise ConfigError(
            "config_invalid",
            "Configured workspace_root does not match the requested work directory.",
            {"workspace_root": str(workspace), "expected_workspace": str(Path(work_dir).resolve())},
        )
    state_root = validated_state_root(str(raw["state_root"]), workspace, resolved_config_path)
    config = assembled_config(raw, document, resolved_config_path, state_root, config_digest(loaded_bytes))
    if not any(entry.type == "probe-rs" for entry in config.debuggers.values()):
        return config
    # Pin the native executable when the probe-rs entry is loaded, including
    # callers of load_config that don't go through server startup.
    debuggers = {
        name: pin_one_debugger(config, entry, f"debuggers.{name}") if entry.type == "probe-rs" else entry
        for name, entry in config.debuggers.items()
    }
    return replace(config, debuggers=debuggers, debugger=debuggers.get(config.debugger_id) if config.debugger_id else None)


def assembled_config(raw: Any, document: ValidatedDocument, resolved_config_path: str, state_root: Path, digest: str) -> AgenticHILConfig:
    """The document and its already-validated roots as one ``AgenticHILConfig``.

    Split out of ``load_config`` so the assembly of the object is one step with a
    name. Assembles and validates nothing on its own; every check is either
    behind it in the document validation or ahead of it in the pinning.
    """
    debug_raw = mapping(raw.get("debug"), "debug")
    artifacts_raw = mapping(raw.get("artifacts"), "artifacts")
    validation_raw = mapping(raw.get("validation"), "validation")
    reports_raw = mapping(raw.get("reports"), "reports")
    logs_raw = mapping(raw.get("logs"), "logs")
    recovery_raw = mapping(raw.get("recovery"), "recovery")
    permissions_raw = mapping(raw.get("permissions"), "permissions")

    workspace = Path(document.workspace_root)
    target = document.target
    debuggers = document.debuggers
    # One configured probe has no ambiguity to resolve, so bind it and let the
    # single-board path stay free of a name it could only get wrong once.
    single = next(iter(debuggers.items())) if len(debuggers) == 1 else (None, None)
    # Auto-binding the only configured probe must honour its target override
    # exactly as bind_debugger() does, or the override would work on every
    # multi-probe project and be silently dropped on single-probe ones.
    if single[1] is not None and single[1].target is not None:
        target = single[1].target

    return AgenticHILConfig(
        config_path=resolved_config_path,
        work_dir=str(workspace),
        workspace_root=str(workspace),
        state_root=str(state_root),
        target=target,
        debuggers=debuggers,
        debug=debug_interface_config(debug_raw),
        artifacts=artifacts_config(artifacts_raw),
        com_ports=document.com_ports,
        can_buses=document.can_buses,
        power_supplies=document.power_supplies,
        validation=validation_config(validation_raw),
        reports=reports_config(reports_raw),
        logs=logs_config(logs_raw),
        recovery=recovery_config(recovery_raw),
        server=document.server,
        debugger_id=single[0],
        debugger=single[1],
        config_version=document.config_version,
        permissions=project_permissions(permissions_raw),
        config_digest=digest,
        # One document, parsed once: the description and the permissions in this
        # object came out of the same bytes, so both digests are that one. They
        # come apart only later, and only through a description reload.
        permissions_digest=digest,
        loaded_at=utc_now(),
    )


def bind_debugger(config: AgenticHILConfig, debugger_id: str) -> AgenticHILConfig:
    """Return the config bound to one named probe.

    Everything downstream (the backend, the coordination resource, the audit
    report) acts on a single probe. Resolving the name here once means a wrong
    or unknown name fails before any hardware is touched."""
    debugger = config.debuggers.get(debugger_id)
    if debugger is None:
        raise ConfigError(
            "config_invalid",
            "Unknown debugger name.",
            {"field": "debugger_id", "value": debugger_id, "configured_debuggers": sorted(config.debuggers)},
        )
    # A probe's own target overrides the project target for everything that
    # runs on it. Applying it here rather than at one call site means every
    # consumer of config.target sees the board it is actually driving.
    bound = replace(config, debugger_id=debugger_id, debugger=debugger, target=debugger.target or config.target)
    # A reload may have left non-description values waiting for restart. Keep
    # that status attached when binding the same effective configuration to a
    # debugger-specific service.
    from agentic_hil.configstate import copy_pending_description_restarts

    copy_pending_description_restarts(config, bound)
    return bound


def load_authoritative_config(expected_workspace: str | Path | None = None, *, config_path: str | None = None) -> AgenticHILConfig:
    expected = Path(expected_workspace or Path.cwd()).resolve()
    config_path = config_path or os.environ.get(CONFIG_ENV)
    if config_path:
        requested = Path(config_path).expanduser()
        if not requested.is_absolute():
            raise ConfigError(
                "config_invalid",
                f"{CONFIG_ENV} must contain an absolute path.",
                {"path": config_path, "environment_variable": CONFIG_ENV},
            )
    else:
        requested = project_config_path(expected)
    requested = absolute_without_symlinks(requested)
    resolved = requested.resolve()
    # Asked of the stat rather than of `is_file()`, which answers False for a
    # directory, a socket or a path it could not stat exactly as it does for
    # nothing at all. Only the genuinely absent path is "no configuration", the
    # one state that starts the unprovisioned server and that `check-plan`
    # tolerates as the board-free case; everything else that exists at the
    # path is a configuration location that could not be read, the same answer
    # `load_config` gives for it, so a directory left there by a bind mount or
    # by hand is refused instead of being read as an invitation to generate.
    try:
        state = os.stat(resolved)
    except (FileNotFoundError, NotADirectoryError) as error:
        raise ConfigError("config_file_not_found", "Agentic HIL configuration file could not be found.", {"path": str(resolved)}) from error
    except OSError as error:
        raise ConfigError(
            "config_unreadable",
            "Agentic HIL configuration file could not be read.",
            {"path": str(resolved), "backend_error": str(error)},
        ) from error
    if not stat.S_ISREG(state.st_mode):
        raise ConfigError("config_unreadable", "Agentic HIL configuration file could not be read.", {"path": str(resolved)})
    if os.lstat(resolved).st_nlink != 1:
        raise ConfigError(
            "config_invalid",
            "The authoritative config must be a single-link regular file.",
            {"path": str(resolved)},
        )
    config = load_config(str(requested))
    workspace = Path(config.work_dir)
    if is_path_within_frozen(requested, workspace) or is_path_within(resolved, workspace):
        raise ConfigError(
            "config_invalid",
            "The authoritative config must be stored outside the workspace.",
            {"path": str(resolved), "workspace_root": config.workspace_root},
        )
    if workspace != expected:
        raise ConfigError(
            "config_invalid",
            "The authoritative config is bound to a different workspace.",
            {"path": str(resolved), "workspace_root": config.workspace_root, "expected_workspace": str(expected)},
        )
    if not config_path and resolved != project_config_path(workspace):
        raise ConfigError(
            "config_invalid",
            "The automatically discovered config is not canonical for this workspace.",
            {"path": str(resolved), "expected_path": str(project_config_path(workspace)), "workspace_root": config.workspace_root},
        )
    return validate_pinned_probe_ownership(pin_configured_paths(pin_configured_executables(config, probe_rs_pinned=True)))


def validate_pinned_probe_ownership(config: AgenticHILConfig) -> AgenticHILConfig:
    # Re-run the probe rules on the pinned config. Pinning rewrites executables
    # and script paths, not probe_id or resource_id, so today this cannot find
    # anything validate_debuggers did not already reject at parse time: it is
    # here so that a future pinning step which does touch those fields cannot
    # quietly hand two names one probe.
    validate_debuggers(config.debuggers, after_pinning=True)
    return config


def probe_selector_key(debugger: DebuggerConfig) -> str | None:
    """The configured probe selector as the backend will actually read it.

    pyOCD strips an optional ``<type>:`` prefix from ``--uid`` before matching,
    so ``stlink:0669FF`` and ``0669FF`` are one selector wearing two spellings.
    Comparison is case-insensitive because pyOCD lowercases both sides."""
    if debugger.probe_id is None:
        return None
    selector = debugger.probe_id
    if debugger.type == "pyocd" and ":" in selector:
        selector = selector.split(":", 1)[1]
    return selector.lower()


def validate_resource_ids(
    debuggers: dict[str, DebuggerConfig],
    com_ports: dict[str, ComPortConfig],
    can_buses: dict[str, CanBusConfig],
) -> None:
    """Entries may share a resource_id; they may not spell one two ways.

    Sharing is the feature. An identical ``resource_id`` on a debugger and on a
    COM port is how an operator says an ST-Link and its virtual COM port are one
    unit, and those entries collapse to one lock exactly as intended.

    Values that differ only in case are the opposite situation and cannot be
    resolved from the text: either it is a typo for one unit, or the operator
    is distinguishing two units by case alone. A lock key folds an opaque
    hardware id on every platform (``types.fold_hardware_id``), so the second
    reading would quietly become the first: two boards sharing one lock,
    serialised against each other with nothing anywhere saying why. Refuse the
    pair and let the operator say which they meant: identical if it is one unit,
    distinct by more than case if it is two.

    Pinning cannot introduce such a pair (it rewrites executables and script
    paths, never resource_id), so unlike validate_debuggers this runs once."""
    first_spelling: dict[str, tuple[str, str]] = {}
    entries: list[tuple[str, str | None]] = [(f"debuggers.{name}", entry.resource_id) for name, entry in debuggers.items()]
    entries += [(f"com_ports.{name}", entry.resource_id) for name, entry in com_ports.items()]
    entries += [(f"can_buses.{name}", entry.resource_id) for name, entry in can_buses.items()]
    for field, resource_id in entries:
        if not resource_id:
            continue
        folded = fold_hardware_id(resource_id)
        seen = first_spelling.get(folded)
        if seen is None:
            first_spelling[folded] = (field, resource_id)
        elif seen[1] != resource_id:
            raise ConfigError(
                "config_invalid",
                "Two entries spell one resource_id in two cases. A resource_id names hardware, so its lock key folds case on every platform and these two would share one lock: make them identical if they are one physical unit, or distinct by more than case if they are two.",
                {"field": f"{field}.resource_id", "resource_id": resource_id, "other_entry": seen[0], "other_resource_id": seen[1]},
            )


def validate_debuggers(debuggers: dict[str, DebuggerConfig], *, after_pinning: bool = False) -> None:
    """Each configured debugger must name a distinct physical probe.

    Two names pointing at one probe is how a plan that says "flash board_b"
    silently flashes board_a. Names are the only routing the operator has, so a
    collision fails closed instead of picking a board for them.

    This runs at config load and therefore may not touch hardware: `doctor`,
    `mcp-stdio` and every test load a config with no probe attached. It rejects
    what is decidable from the text alone. Whether a selector actually resolves
    to exactly one connected probe is enforced at the hardware boundary, where
    enumeration is possible. See PyOCDBackend._resolve_probe_selector."""
    # probe_id decides the hardware, so it is checked on its own. The identity
    # pass below cannot stand in for this: debugger_resource_identity() prefers
    # resource_id and never looks at probe_id in that branch, so two entries
    # naming one probe serial under different lease aliases would both pass.
    probe_owner: dict[str, str] = {}
    for name, debugger in debuggers.items():
        probe_key = probe_selector_key(debugger)
        if probe_key is None:
            continue
        if probe_key in probe_owner:
            raise ConfigError(
                "config_invalid",
                "Two configured debuggers name the same probe_id, so both drive one physical probe; a distinct resource_id only renames the lease and cannot make them different boards.",
                {"field": f"debuggers.{name}.probe_id", "probe_id": debugger.probe_id, "other_debugger": probe_owner[probe_key]},
            )
        # pyOCD matches --uid as a case-insensitive SUBSTRING of a probe's
        # unique ID, so one selector containing another is not two probes: the
        # shorter one selects whatever the longer one selects, and more.
        for other_key, other_name in probe_owner.items():
            if debugger.type != "pyocd" and debuggers[other_name].type != "pyocd":
                continue
            if probe_key in other_key or other_key in probe_key:
                raise ConfigError(
                    "config_invalid",
                    "One configured probe_id contains the other, and pyOCD matches --uid as a case-insensitive substring of a probe's unique ID, so the shorter selector also selects the board the longer one names. Give each debugger the full unique ID of its own probe.",
                    {"field": f"debuggers.{name}.probe_id", "probe_id": debugger.probe_id, "other_debugger": other_name},
                )
        probe_owner[probe_key] = name
    resource_owner: dict[str, str] = {}
    for name, debugger in debuggers.items():
        identity = debugger_resource_identity(debugger)
        if identity in resource_owner:
            stage = " after executable pinning" if after_pinning else ""
            # An esptool entry has no probe_id to give: the port it names is its
            # identity, so two of them on one line are told to name two lines.
            remedy = (
                "give each esptool debugger a com_ports entry of its own, because the serial line is the only thing that says which board esptool reaches"
                if "esptool" in {debugger.type, debuggers[resource_owner[identity]].type}
                else "give each debugger the probe_id of its own probe so boards cannot silently share a probe"
            )
            raise ConfigError(
                "config_invalid",
                f"Two configured debuggers resolve to the same coordination resource{stage}; {remedy}.",
                {"field": f"debuggers.{name}", "resource": identity, "other_debugger": resource_owner[identity]},
            )
        resource_owner[identity] = name


PROJECT_CONFIG_FILENAME = "config.yaml"


def project_config_directory() -> Path:
    if os.name == "nt":
        config_root = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        config_root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return (config_root / "agentic-hil" / "projects").resolve()


def project_config_directories() -> tuple[Path, ...]:
    """Every root a per-workspace configuration may live under, best first.

    The platform default, then ``~/.agentic-hil/projects``, which is the same
    pair and the same order ``provisionable_state_root`` walks and the location
    every path refusal already names as a safe answer. It grew the second entry
    for the reason `state_root` grew one: inside an MSIX AppContainer the
    platform default is virtualized, and the lock write under it is refused by
    the enforcer's resolve-identity check, so a stock installation dead-ended on
    ``agentic-hil init`` with ``AGENTIC_HIL_CONFIG`` as the only manual lever
    (#354).

    Naming only. Nothing here is created, opened or validated, because half the
    callers are asking which configurations exist rather than where to write one.
    ``authoritative_config_target`` is what picks a usable root out of these.
    """
    default = project_config_directory()
    fallback = absolute_without_symlinks(Path(safe_user_root()) / "projects")
    if os.path.normcase(str(default)) == os.path.normcase(str(fallback)):
        return (default,)
    return (default, fallback)


def project_config_leaf(workspace: str | Path) -> str:
    """The per-workspace directory name, which no root changes."""
    resolved = Path(workspace).resolve()
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", resolved.name).strip(".-") or "workspace"
    identity = os.path.normcase(str(resolved))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:10]
    return f"{safe_name}-{digest}"


def project_config_candidates(workspace: str | Path) -> tuple[Path, ...]:
    leaf = project_config_leaf(workspace)
    return tuple(root / leaf / PROJECT_CONFIG_FILENAME for root in project_config_directories())


def project_config_path(workspace: str | Path) -> Path:
    """Where this workspace's configuration is, or where it would go.

    An existing file wins over the preference order, so a bench that had to be
    generated under the fallback root is found again by every later load; where
    none exists the answer is the platform default, exactly as before. Two files
    is a deterministic preference rather than an ambiguity: the default one is
    canonical and the other is not, and `load_authoritative_config` says so.
    """
    candidates = project_config_candidates(workspace)
    for candidate in candidates:
        with suppress(OSError):
            if candidate.is_file():
                return candidate
    return candidates[0]


def tool_owned_user_roots() -> tuple[Path, ...]:
    """Every per-user tree this tool creates for itself, named rather than opened.

    ``project_config_directory`` and ``user_state_root`` answer where *this*
    process writes. This answers what belongs to Agentic HIL whatever the
    environment said when a directory was created, which is the question a path
    written by an earlier run has to be measured against: both the location the
    environment selects now and the one a profile with that variable unset falls
    back to, plus ``~/.agentic-hil``, the root every path refusal recommends and
    the machine-wide device locks live under.

    Only this platform's layouts are listed. A Windows profile never wrote an
    XDG path and a POSIX one never wrote an AppData path, so carrying the other
    system's answers would widen the claim without ever recognising anything.

    It creates nothing and validates nothing, deliberately. It is asked about
    directories that may well have been deleted, which is the whole point of
    having it.
    """
    home = Path(os.path.expanduser("~"))
    if os.name == "nt":
        bases: list[str | Path | None] = [os.environ.get("APPDATA"), home / "AppData" / "Roaming", os.environ.get("LOCALAPPDATA"), home / "AppData" / "Local"]
    else:
        bases = [os.environ.get("XDG_CONFIG_HOME"), home / ".config", os.environ.get("XDG_STATE_HOME"), home / ".local" / "state"]
    candidates = [Path(base).expanduser() / "agentic-hil" for base in bases if base] + [Path(safe_user_root())]
    roots: dict[str, Path] = {}
    for candidate in candidates:
        absolute = absolute_without_symlinks(candidate)
        roots.setdefault(os.path.normcase(str(absolute)), absolute)
    return tuple(roots.values())


def user_state_root() -> Path:
    if os.name == "nt":
        value = os.environ.get("LOCALAPPDATA")
        root = Path(value) if value is not None else Path.home() / "AppData" / "Local"
    else:
        value = os.environ.get("XDG_STATE_HOME")
        root = Path(value) if value is not None else Path.home() / ".local" / "state"
    root = root.expanduser()
    if not root.is_absolute():
        raise ConfigError("config_invalid", "Agentic HIL state root environment path must be absolute.", {"path": str(root)})
    return safe_directory(root / "agentic-hil")


def ensure_safe_state_root(workspace: Path, config_target: Path | None = None) -> list[str]:
    """Create the state directory this command will write, or fail here first.

    ``init`` runs this before it writes anything, so a state root that cannot be
    created (a component that is a file, a symlinked chain, a device that is not
    there) is reported while nothing has been changed, instead of at the first
    lease of the first run. It changes no permissions on anything that already
    exists, and returns the list of changes it made for the caller to report:
    always empty, kept as a list because the caller publishes the field.

    The root it creates is the one the file will name, asked of
    ``provisionable_state_root`` with the same ``config_target`` the write uses.
    It used to create the platform default unconditionally, which on a redirected
    profile meant the command created one root, wrote a second into the
    configuration and pre-flighted neither of the two the run would meet."""
    provisionable_state_root(workspace, config_target)
    return []


def tighten_launcher_write_access(target: str | Path) -> list[str]:
    """Remove group/other write from the current user's own launcher file, and
    only where the executable trust check would refuse the file for it.

    That check reads one mode: the launcher's own, since #143 no ancestor's, and
    it accepts group write through the owner's user-private group, so the
    ``-rwxrwxr-x`` script and ``drwxrwxr-x`` directories a default Debian or
    Ubuntu ``umask 0002`` produces are registered as they stand. A chmod beyond
    what the check refuses prevents no refusal and only changes an operator's
    filesystem, so this reads the same rule, ``untrusted_write_access``, and
    changes nothing it accepts. A directory, a symlink and a file owned by
    anybody else are never changed. Returns the changes made. POSIX only; on
    Windows the ACL model differs and this is a no-op."""
    if os.name == "nt":
        return []
    path = Path(os.path.abspath(os.path.expanduser(str(target))))
    try:
        info = os.lstat(path)
    except OSError:
        return []
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or untrusted_write_access(info) is None:
        return []
    with suppress(OSError):
        os.chmod(path, stat.S_IMODE(info.st_mode) & ~0o022)
        return [f"removed group/other write on {path}"]
    return []


def project_state_directory(config: AgenticHILConfig) -> Path:
    identity = "\0".join(
        [
            os.path.normcase(str(Path(config.config_path).resolve())),
            os.path.normcase(str(Path(config.work_dir).resolve())),
        ]
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return derived_state_directory(config.state_root, "projects", digest)


def validated_state_root_paths(value: str, workspace: Path, config_path: str) -> Path:
    """What the two configured roots say about each other, from the text alone.

    Split from ``validated_state_root`` so ``validate_config_document`` can run it
    without creating a directory: the answer is the same on every host, which is
    what makes it safe to run from a document-only check."""
    requested = Path(value).expanduser()
    if not requested.is_absolute():
        raise ConfigError("config_invalid", "state_root must be an absolute path.", {"path": config_path, "field": "state_root", "value": value})
    lexical = absolute_without_symlinks(requested)
    if is_path_within_frozen(lexical, workspace) or is_path_within_frozen(workspace, lexical):
        raise ConfigError("config_invalid", "state_root and workspace_root must not overlap.", {"path": config_path, "field": "state_root", "state_root": str(lexical), "workspace_root": str(workspace)})
    return lexical


def validated_state_root(value: str, workspace: Path, config_path: str) -> Path:
    """The configured state_root, created and openable.

    Reachability and writability, which is function rather than trust: a server
    that cannot create this directory fails later, at the first lease or report,
    somewhere with much less context than here. Who else on the machine could
    write it is not asked: the operator's own processes always can, so an answer
    to that question never bound anything."""
    lexical = validated_state_root_paths(value, workspace, config_path)
    return safe_writable_directory(lexical, field="state_root", config_path=config_path)


def derived_state_directory(state_root: str | Path, *parts: str) -> Path:
    """Create/reopen a directory derived from the already-validated state_root.

    Every component is opened without following a link, so a symlinked component
    is refused rather than traversed; that is the same rule ``safe_directory``
    applies to any configured directory and it is about what the path *is*, not
    about who else holds rights on it."""
    base = absolute_without_symlinks(Path(state_root))
    return safe_directory(base.joinpath(*parts))


def pin_configured_paths(config: AgenticHILConfig) -> AgenticHILConfig:
    allowed_roots = [configured_workspace_path(config, root, f"artifacts.allowed_roots[{index}]") for index, root in enumerate(config.artifacts.allowed_roots)]
    upload_directory = configured_workspace_path(config, config.artifacts.upload_directory, "artifacts.upload_directory")
    reports_directory = configured_workspace_path(config, config.reports.directory, "reports.directory")
    logs_directory = configured_workspace_path(config, config.logs.directory, "logs.directory")
    return replace(
        config,
        artifacts=replace(config.artifacts, allowed_roots=allowed_roots, upload_directory=upload_directory),
        reports=replace(config.reports, directory=reports_directory),
        logs=replace(config.logs, directory=logs_directory),
    )


def configured_workspace_path(config: AgenticHILConfig, value: str, field: str) -> str:
    workspace = Path(config.work_dir)
    requested = Path(value)
    lexical = absolute_without_symlinks(requested if requested.is_absolute() else workspace / requested)
    resolved = lexical.resolve()
    if not is_path_within_frozen(lexical, workspace) or not is_path_within(resolved, workspace):
        raise ConfigError(
            "config_invalid",
            "Configured artifact and output paths must remain inside the workspace.",
            {"field": field, "path": str(lexical), "workspace_root": config.workspace_root},
        )
    return str(lexical)


def pin_one_debugger(config: AgenticHILConfig, debugger: DebuggerConfig, field_prefix: str) -> DebuggerConfig:
    # Two rules, and between them "this entry is exempt from validation" and
    # "nothing can drive this entry" are the same set.
    #
    # The shipped OpenOCD skeleton is the one entry pinning does not go looking
    # for a toolchain for: autodetection used to resolve `openocd` off PATH for
    # it as well, so on any host with OpenOCD installed `agentic-hil init` left
    # behind an entry that granted everything, had a real program behind it, and
    # drove a board while `doctor` skipped it, because the skip keyed on it being
    # the starter entry. It stays inert until somebody names an executable in it.
    starter = debugger_is_starter_entry(debugger)
    configured = debugger.executable
    if configured is None and not starter:
        configured = host_debugger_executable(debugger.type)
    # Everything else resolves as it always did, including the entry an operator
    # has typed but not yet given an executable: that is the documented first
    # edit of `init`, plug the board in, adopt. What changed is when the answer
    # is read: whether this entry drives hardware is decided from the *pinned*
    # executable, so an entry that acquired a toolchain here is validated whole
    # rather than staying classified by what it looked like before.
    pinned = replace(
        debugger,
        executable=configured_executable(config, configured, f"{field_prefix}.executable"),
    )
    if debugger.type == "stlink":
        pinned = replace(pinned, gdb_server_executable=pinned_st_link_gdb_server(config, pinned, field_prefix))
    # And whether the scripts are validated is decided by the same predicate
    # `doctor` uses, so the set that is checked and the set that was validated
    # stay one set. Not by the mutation grants: under version 2 reading needs no
    # grant at all, so an entry with allow_probe, allow_flash and allow_reset all
    # false still runs `probe_target`: a real OpenOCD, started on scripts nothing
    # had looked at, resolved out of OPENOCD_SCRIPTS and the per-user script
    # directories. "Nothing can drive this entry" has to mean nothing, reads
    # included, before validation may be skipped.
    return pinned_debugger_scripts(config, pinned, field_prefix)


def host_debugger_executable(debugger_type: str) -> str | None:
    """The toolchain this host has for a debugger type, or None.

    What pinning fills an entry that names no executable with: the vendor
    install locations first where a type has them, then the type's program on
    PATH. One name for every lookup on the host, so the test suite can hide a
    toolchain a developer has installed the way it hides the other host tools,
    and a placeholder entry stays a placeholder on every machine.
    """
    if debugger_type == "stlink":
        from agentic_hil.backends.common import find_stm32_programmer_cli

        found = find_stm32_programmer_cli()
        if found is not None:
            return found
    if debugger_type == "esptool":
        from agentic_hil.backends.common import find_esptool

        found = find_esptool()
        if found is not None:
            return found
    candidates = {
        "openocd": ["openocd"],
        "stlink": ["STM32_Programmer_CLI", "STM32_Programmer_CLI.exe"],
        "pyocd": ["pyocd"],
        # The console script esptool 5 installs. Never `esptool.py`: that
        # name is the deprecated shim of the same package, and on PATH it is
        # just as likely to be a stray copy of the 4.x script.
        "esptool": ["esptool"],
        "picotool": ["picotool", "picotool.exe"],
        "probe-rs": ["probe-rs", "probe-rs.exe"],
    }[debugger_type]
    for candidate in candidates:
        found = shutil.which(candidate)
        if found is not None:
            return found
    return None


def pinned_st_link_gdb_server(config: AgenticHILConfig, debugger: DebuggerConfig, field_prefix: str) -> str | None:
    """The GDB server typed debug sessions on this stlink entry run, held to the rules `executable` is.

    A value somebody wrote is pinned or refused at load, naming the field. An
    unset one is looked for beside the pinned CLI, then on this host; what is
    found is held to the same rules, and nothing found is None: flashing,
    probing and reading need no GDB server, so the entry stays usable for them
    and only a session is refused. A disabled CLI finds nothing, because the
    server is started with the CLI's directory as `-cp`.
    """
    field = f"{field_prefix}.gdb_server_executable"
    if debugger.gdb_server_executable is not None:
        return configured_executable(config, debugger.gdb_server_executable, field)
    if debugger.executable is None or executable_is_disabled(debugger.executable):
        return None
    from agentic_hil.backends.common import find_st_link_gdb_server

    found = find_st_link_gdb_server(debugger.executable)
    return None if found is None else configured_executable(config, found, field)


def pinned_debugger_scripts(config: AgenticHILConfig, debugger: DebuggerConfig, field_prefix: str) -> DebuggerConfig:
    """This entry's OpenOCD scripts, validated whenever anything can drive it.

    Split out of ``pin_one_debugger`` because the answer depends on the
    permissions the entry is read under, and those are not fixed for the life of
    a configuration object: a description reload keeps the file's entries and the
    permissions parsed at startup, a pairing neither load validated. Whoever
    changes which permissions apply to an entry has to ask this again, so it has
    to be callable on its own.

    Idempotent: a search name is kept as written and an already-validated
    absolute path resolves to itself, so running it a second time over the same
    entry changes nothing.
    """
    if debugger_drives_hardware(config, debugger) and debugger.type == "openocd":
        return replace(
            debugger,
            interface_cfg=configured_openocd_script(config, debugger.interface_cfg, f"{field_prefix}.interface_cfg"),
            target_cfg=configured_openocd_script(config, debugger.target_cfg, f"{field_prefix}.target_cfg"),
        )
    return debugger


def revalidate_permission_dependent_pinning(config: AgenticHILConfig) -> AgenticHILConfig:
    """Re-run the validations whose outcome depends on the permissions in force.

    Pinning skips an OpenOCD entry's script check when nothing this configuration
    permits can drive it, so what was checked at load belongs to the permissions
    the *loaded document* carried. Composing a configuration out of two documents
    breaks that: a version 1 file whose grants are all false is exempt from the
    check when it is loaded, and drivable again the moment wider permissions from
    another document are put behind it. Running this on the object that is about
    to be enforced is what keeps "this entry is exempt from validation" and
    "nothing can drive this entry" one set: the rule ``pin_one_debugger``
    states and the only one that makes the exemption safe.

    Raises ``ConfigError`` exactly as loading would, so a composition that cannot
    pass is refused rather than enforced."""
    debuggers = {name: pinned_debugger_scripts(config, entry, f"debuggers.{name}") for name, entry in config.debuggers.items()}
    return replace(
        config,
        debuggers=debuggers,
        # The binding must follow the revalidated entry, or the backend would run
        # on the object whose scripts were never checked.
        debugger=None if config.debugger_id is None else debuggers.get(config.debugger_id),
    )


def pin_configured_executables(config: AgenticHILConfig, *, probe_rs_pinned: bool = False) -> AgenticHILConfig:
    gdb_configured = config.debug.gdb_executable
    gdb_executable = configured_executable(
        config,
        gdb_configured,
        "debug.gdb_executable",
        candidates=GDB_AUTODETECT_CANDIDATES,
    )
    # The document named nothing and autodetection found something: the pinned
    # path is one nobody wrote. The disabled placeholder is not that state, it
    # is autodetection finding nothing, so it does not count, and a value the
    # document did name never can. This is the one bit `resolve_gdb_executable`
    # cannot recover from the pinned path alone, which is absolute either way.
    gdb_autodetected = gdb_configured is None and gdb_executable is not None and not executable_is_disabled(gdb_executable)
    can_buses = {
        name: replace(
            bus,
            executable=configured_executable(
                config,
                bus.executable,
                f"can_buses.{name}.executable",
                workspace_relative=True,
                required=bus.adapter == "process",
            ),
        )
        for name, bus in config.can_buses.items()
    }
    # Every named debugger MUST be pinned and validated: a named entry could
    # otherwise point a backend at an unvalidated executable. An entry whose
    # toolchain does not resolve is not a load failure: a generated
    # configuration grants everything it can, so that would refuse to
    # load on any host that has not installed the backend yet. It becomes the
    # placeholder instead: `doctor` says the check was skipped and names why, and
    # the entry drives nothing until it has a toolchain.
    debuggers = {
        name: named if probe_rs_pinned and named.type == "probe-rs" else pin_one_debugger(config, named, f"debuggers.{name}")
        for name, named in config.debuggers.items()
    }
    return replace(
        config,
        debuggers=debuggers,
        # Re-point the binding at the pinned entry; leaving the pre-pin object
        # bound would run the backend on the unvalidated executable.
        debugger=None if config.debugger_id is None else debuggers[config.debugger_id],
        debug=replace(config.debug, gdb_executable=gdb_executable, gdb_executable_autodetected=gdb_autodetected),
        can_buses=can_buses,
    )


def configured_executable(
    config: AgenticHILConfig,
    executable: str | None,
    field: str,
    *,
    workspace_relative: bool = False,
    candidates: list[str] | None = None,
    required: bool = False,
) -> str | None:
    if executable is None:
        for candidate in candidates or []:
            found = shutil.which(candidate)
            if found is not None:
                executable = found
                break
        if executable is None:
            if required:
                raise ConfigError(
                    "config_invalid",
                    "The config enables hardware access but its executable could not be resolved at startup.",
                    {"field": field},
                )
            return disabled_executable_path(config, field)
    requested = Path(executable)
    has_path_separator = "/" in executable or "\\" in executable
    if requested.is_absolute() or has_path_separator or workspace_relative:
        resolved = Path(resolve_work_path(config, executable))
    else:
        found = shutil.which(executable)
        if found is None:
            raise ConfigError(
                "config_invalid",
                "Configured executable could not be resolved at startup.",
                {"field": field, "value": executable},
            )
        resolved = Path(found).resolve()
    if is_path_within(resolved, Path(config.work_dir)):
        raise ConfigError(
            "config_invalid",
            "Configured executables must be stored outside the workspace.",
            {"field": field, "path": str(resolved), "workspace_root": config.workspace_root},
        )
    # Measured on the resolved path, whichever way the value arrived: the
    # absolute spelling, a bare name PATH resolved, a link followed to its
    # target, or a candidate autodetection filled in. That path is what is
    # pinned and what the backend starts, and the objection is to where that
    # program is. Asked before the file-shape check for the same reason the
    # scripts ask it first: "not an existing file" is the wrong sentence for a
    # program that is right there and will not be after the next sweep.
    refuse_ephemeral_executable(config, resolved, field)
    if not resolved.is_file() or os.lstat(resolved).st_nlink != 1:
        raise ConfigError(
            "config_invalid",
            "Configured executable must be an existing single-link regular file.",
            {"field": field, "path": str(resolved)},
        )
    return str(resolved)


# What pinning writes in place of an executable that resolved to nothing and did
# not have to. The name is the record: a path with this prefix is not a toolchain
# somebody configured, and `executable_is_disabled` is how a later reader (a
# `doctor` run, `debugger_is_placeholder`) knows the difference on a config that
# has already been pinned.
DISABLED_EXECUTABLE_PREFIX = ".agentic-hil-disabled-"


def disabled_executable_path(config: AgenticHILConfig, field: str) -> str:
    safe_field = re.sub(r"[^A-Za-z0-9_.-]", "_", field)
    return str(Path(config.config_path).parent / f"{DISABLED_EXECUTABLE_PREFIX}{safe_field}")


def executable_is_disabled(executable: str) -> bool:
    """Whether this is the placeholder pinning writes rather than a real toolchain."""
    return Path(executable).name.startswith(DISABLED_EXECUTABLE_PREFIX)


# The two things an OpenOCD script field can hold, and they are not the same
# kind of statement. `interface/stlink.cfg` is a *search name*: OpenOCD resolves
# it against its own script tree, and which tree that is belongs to the OpenOCD
# that runs, not to this file. A path is this configuration's own promise about
# this host, and it is held to the rule every other configured file is held to.
OPENOCD_SCRIPT_SEARCH_NAME = "search_name"
OPENOCD_SCRIPT_PATH = "path"


def openocd_script_kind(value: str) -> str:
    """Whether this script value is an OpenOCD search name or a path on this host.

    A search name is what the generated configuration writes and what OpenOCD's
    own documentation shows: a forward-slash name with nothing in it that
    navigates. Everything else is a path (a leading `.` or `~`, a backslash, a
    drive letter, a leading slash), because everything else is a claim about
    where a file is, and only this host can answer that.
    """
    if not value or value.startswith(("~", ".", "/", "\\")) or "\\" in value:
        return OPENOCD_SCRIPT_PATH
    if re.match(r"^[A-Za-z]:", value):
        return OPENOCD_SCRIPT_PATH
    if any(not component or component.startswith((".", "~")) for component in value.split("/")):
        return OPENOCD_SCRIPT_PATH
    return OPENOCD_SCRIPT_SEARCH_NAME


def temporary_roots() -> tuple[Path, ...]:
    """Every directory this platform calls temporary storage.

    ``tempfile.gettempdir()`` is one of them and not all of them: it answers out
    of ``TMPDIR``/``TEMP``/``TMP`` when the environment names one, so a bench
    measured only against it would be measured against whatever root the process
    that happened to load the configuration inherited. The platform's own fixed
    locations are listed beside it, POSIX and Windows each with its own, so the
    same rule holds wherever the config is read.
    """
    roots = [Path(tempfile.gettempdir())]
    if os.name == "nt":
        for variable in ("TEMP", "TMP"):
            named = os.environ.get(variable)
            if named:
                roots.append(Path(named))
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            roots.append(Path(local_app_data) / "Temp")
        roots.append(Path(os.environ.get("SYSTEMROOT") or "C:/Windows") / "Temp")
    else:
        roots.extend([Path("/tmp"), Path("/var/tmp")])
    unique: dict[str, Path] = {}
    for root in roots:
        unique.setdefault(str(root), root)
    return tuple(unique.values())


def cache_roots() -> tuple[Path, ...]:
    """Every package-manager cache root a pinned program is refused from.

    One list for the two things that get pinned: the MCP launcher is measured
    against exactly these roots (plus the temporary directory, which
    ``temporary_roots`` holds) and ``docs/mcp-hosts.md`` says why, a cache is
    not an installation boundary. The debugger toolchain is the thing that
    reaches the board, so it is held to the same boundary from the same list,
    and a root added for one is added for both.
    """
    roots = [Path.home() / ".cache", Path.home() / "Library" / "Caches"]
    for variable in ("UV_CACHE_DIR", "XDG_CACHE_HOME"):
        if value := os.environ.get(variable):
            roots.append(Path(value).expanduser())
    if local_app_data := os.environ.get("LOCALAPPDATA"):
        roots.append(Path(local_app_data) / "uv" / "cache")
    unique: dict[str, Path] = {}
    for root in roots:
        unique.setdefault(str(root), root)
    return tuple(unique.values())


TEMPORARY_STORAGE_REFUSAL = "Configured debugger files must not live in system temporary storage: it is cleared without warning, so the configuration would stop describing this bench."
CACHE_STORAGE_REFUSAL = "Configured debugger files must not live in a package manager cache: a cache is not an installation boundary and is pruned without warning, so the configuration would stop describing this bench."


def _disqualifying_root(config: AgenticHILConfig, candidate: Path, roots: tuple[Path, ...]) -> Path | None:
    """The first of ``roots`` that ``candidate`` is under and the configuration is not.

    The exemption is per root. A configuration that lives under a root itself
    is already as ephemeral, or as far from an installation boundary, as the
    field could make it, so the field is not what is wrong with it and naming
    it would name the wrong thing. That says nothing about the other roots: a
    configuration in temporary storage is still refused for a program in a
    cache it does not share.
    """
    config_file = Path(config.config_path) if config.config_path else None
    for root in roots:
        if not is_path_within(candidate, root):
            continue
        if config_file is not None and is_path_within(config_file, root):
            continue
        return root
    return None


def refuse_temporary_debugger_script(config: AgenticHILConfig, value: str, field: str) -> None:
    """Refuse a script in temporary storage, whichever way the field spells it.

    Asked before the search-name/path split and so of both spellings, because
    the objection is to where the file is and not to how the value reads. A
    search name never answers yes, because OpenOCD resolves it against its
    script tree and never against ``/tmp``, and that is the honest answer for
    it rather than an exemption.

    This is its own refusal because it is its own defect. An install that could
    not find a script tree once answered by writing one under ``/tmp`` and
    pointing the authoritative configuration at it: valid that afternoon, and
    describing nothing after the next reboot. "Not an existing file" would be
    the wrong sentence for it, since the file was right there.
    """
    candidate = Path(value)
    if not candidate.is_absolute():
        return
    root = _disqualifying_root(config, candidate, temporary_roots())
    if root is not None:
        raise ConfigError(
            "config_invalid",
            TEMPORARY_STORAGE_REFUSAL,
            {"field": field, "path": str(candidate), "temporary_root": str(root)},
        )


def refuse_ephemeral_executable(config: AgenticHILConfig, resolved: Path, field: str) -> None:
    """Refuse a pinned program in temporary storage or in a package-manager cache.

    The sentence the script refusal makes is true of the program the debugger
    starts, and more so: a toolchain under ``/tmp`` describes this bench until
    the next reboot, and on POSIX the swept name in a sticky world-writable
    directory is then free for any local account to create, to be started as
    the operator with every grant the entry carries. So the temporary half is
    the script refusal itself, same message, same details. The cache half is
    the boundary the MCP launcher is already held to, from the same list.
    """
    root = _disqualifying_root(config, resolved, temporary_roots())
    if root is not None:
        raise ConfigError(
            "config_invalid",
            TEMPORARY_STORAGE_REFUSAL,
            {"field": field, "path": str(resolved), "temporary_root": str(root)},
        )
    root = _disqualifying_root(config, resolved, cache_roots())
    if root is not None:
        raise ConfigError(
            "config_invalid",
            CACHE_STORAGE_REFUSAL,
            {"field": field, "path": str(resolved), "cache_root": str(root)},
        )


def configured_openocd_script(config: AgenticHILConfig, value: str, field: str) -> str:
    """One OpenOCD script field, validated for what it actually is.

    Scoped to the OpenOCD backend on purpose: it is the only one that reads
    these fields, and the only one whose tool resolves a name of its own. Every
    other configured file, this backend's paths included, goes through
    ``configured_external_file`` unchanged.
    """
    refuse_temporary_debugger_script(config, value, field)
    if openocd_script_kind(value) == OPENOCD_SCRIPT_SEARCH_NAME:
        # Left exactly as written. Resolving it here would put this process's
        # idea of OpenOCD's script path into the config, and the OpenOCD that
        # runs is the authority on that; it is passed through to `-f` and the
        # tool answers for it.
        return value
    return configured_external_file(config, value, field)


def configured_external_file(config: AgenticHILConfig, value: str, field: str) -> str:
    requested = Path(value)
    if not requested.is_absolute():
        raise ConfigError(
            "config_invalid",
            "Configured debugger files must use absolute paths.",
            {"field": field, "value": value},
        )
    resolved = requested.resolve()
    if is_path_within(resolved, Path(config.work_dir)):
        raise ConfigError(
            "config_invalid",
            "Configured debugger files must be stored outside the workspace.",
            {"field": field, "path": str(resolved), "workspace_root": config.workspace_root},
        )
    if not resolved.is_file() or os.lstat(resolved).st_nlink != 1:
        raise ConfigError(
            "config_invalid",
            "Configured debugger file must be an existing single-link regular file.",
            {"field": field, "path": str(resolved)},
        )
    return str(resolved)


def is_path_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def is_path_within_frozen(path: Path, root: Path) -> bool:
    try:
        absolute_without_symlinks(path).relative_to(absolute_without_symlinks(root))
        return True
    except ValueError:
        return False


def absolute_without_symlinks(path: Path) -> Path:
    return Path(os.path.abspath(path))


def configured_work_path(config: AgenticHILConfig, requested_path: str) -> Path:
    requested = Path(requested_path)
    return absolute_without_symlinks(requested if requested.is_absolute() else Path(config.work_dir) / requested)


def safe_configured_directory(config: AgenticHILConfig, requested_path: str, field: str) -> str:
    directory = configured_work_path(config, requested_path)
    if not is_path_within_frozen(directory, Path(config.work_dir)):
        raise ConfigError(
            "unsafe_configured_path",
            "Configured output directory contains a symlink or leaves the workspace.",
            {"field": field, "path": str(directory)},
        )
    if os.name != "nt":
        descriptor = _open_directory_fd(directory, create=True)
        os.close(descriptor)
    else:
        handles = _windows_hold_directory_chain(directory, create=True)
        _close_windows_handles(handles)
    return str(directory)


def safe_directory(directory: str | Path) -> Path:
    path = absolute_without_symlinks(Path(directory))
    if os.name != "nt":
        descriptor = _open_directory_fd(path, create=True)
        os.close(descriptor)
    else:
        handles = _windows_hold_directory_chain(path, create=True)
        _close_windows_handles(handles)
    return path


# The private entry a write check creates and removes. Named so that one left
# behind by a killed process is recognisable as this and not as project state.
WRITE_PROBE_PREFIX = ".agentic-hil-write-probe-"


def safe_writable_directory(directory: str | Path, *, field: str, config_path: str | None = None) -> Path:
    """``safe_directory``, plus proof that this process can create inside it.

    ``safe_directory`` opens read-only and lets an existing directory through
    untouched: ``mkdir`` is suppressed on ``FileExistsError`` on POSIX and
    skipped entirely on Windows, and the Windows handle asks for list and
    read-attribute access only. So a directory that already exists and cannot be
    written loads clean and fails at the first lease, report or log write,
    somewhere with far less context than here. Reachability was the half that was
    actually being checked; this is the other half.

    A created-and-removed private entry rather than a mode or ACL inspection,
    because what the next write needs is the filesystem's own answer: a POSIX
    mode says nothing about an ACL or a read-only mount, and a Windows ACL that
    reads as writable can still be denied by a deny ACE or a filter driver. The
    entry is a directory rather than a file so that ``mkdir``/``rmdir`` prove
    create *and* delete rights in the one round trip, and it is created through
    the same no-symlink walk as everything else here.

    The reachability walk is inside the same ``try`` as the probe, because a
    caller choosing between locations cannot act on two different kinds of
    answer about one directory. It used to be on the line above: a directory that
    existed and refused the probe came back as this refusal and was skipped for
    the next candidate, and one that could not be created at all, an unreadable
    projects directory, a mode of 0500 with the leaf absent, a read-only mount,
    left as the raw ``OSError`` the walk raises. ``EACCES``, ``EPERM`` and
    ``EROFS`` are not among the two error numbers the walk converts, so
    ``authoritative_config_target`` and ``provisionable_state_root``, which
    select on ``ConfigError``, lost the candidate loop to it and the CLI
    entrypoint, which catches ``ConfigError`` and ``CoordinationError``, let it
    reach the interpreter. ``agentic-hil init`` answered with a traceback and no
    file on exactly the profile the fallback root exists for (#478). Both halves
    are the same statement, that this location cannot hold what is about to be
    written, so both leave as the same refusal.

    The path is spelled before the walk rather than taken from it, so the
    refusal names the directory whether or not the walk got far enough to reach
    it. ``absolute_without_symlinks`` touches nothing.
    """
    path = absolute_without_symlinks(Path(directory))
    probe = f"{WRITE_PROBE_PREFIX}{os.getpid()}"
    try:
        safe_directory(path)
        if os.name != "nt":
            descriptor = _open_directory_fd(path, create=True)
            try:
                # A leftover from a killed run holding this pid: removing it
                # first keeps the mkdir below the decisive call rather than
                # letting a stale entry answer for this process's rights.
                with suppress(OSError):
                    os.rmdir(probe, dir_fd=descriptor)
                os.mkdir(probe, mode=0o700, dir_fd=descriptor)
                os.rmdir(probe, dir_fd=descriptor)
            finally:
                os.close(descriptor)
        else:
            # The held chain pins every component against rename for the
            # duration, so the plain path cannot be redirected under the probe.
            handles = _windows_hold_directory_chain(path, create=True)
            try:
                with suppress(OSError):
                    (path / probe).rmdir()
                (path / probe).mkdir()
                (path / probe).rmdir()
            finally:
                _close_windows_handles(handles)
    except OSError as error:
        raise ConfigError(
            "unsafe_configured_path",
            "Configured directory exists and cannot be written by this process.",
            {"field": field, "path": str(path), "backend_error": str(error), **({"config_path": config_path} if config_path else {})},
        ) from error
    return path


def resolve_stable_directory(directory: Path, *, field: str, config_path: str | None = None) -> Path:
    """``directory``, proven to be the spelling every later write will accept.

    ``safe_file_path`` refuses any file whose parent does not resolve to itself,
    and that is the enforcer every write in this package passes through. A
    directory can pass ``safe_writable_directory`` and still fail it: an MSIX
    AppContainer virtualizes ``%APPDATA%``/``%LOCALAPPDATA%``, so
    ``C:\\Users\\<u>\\AppData\\Local\\agentic-hil`` opens, creates and writes
    exactly as it reads while resolving onto the package's ``LocalCache`` tree.
    Nothing in the chain looks unusual on the way past: no reparse point, no
    symlink, link count one, and ``samestat`` holds, because the indirection
    lives in name resolution alone.

    The directory itself is what is asked, not each descendant, because
    redirection is a property of the tree: a root that resolves to itself is
    outside a redirected one, and a root that does not takes every path under it
    with it.

    The refusal carries ``resolved_parent`` beside ``path`` because those two
    spellings are the whole finding, and the resolved one is the answer: it is
    the spelling that works.
    """
    try:
        resolved = directory.resolve()
    except OSError as error:
        raise ConfigError(
            "unsafe_configured_path",
            "Configured directory could not be resolved to a real location.",
            {"field": field, "path": str(directory), "backend_error": str(error), **({"config_path": config_path} if config_path else {})},
        ) from error
    if resolved != directory:
        raise ConfigError(
            "unsafe_configured_path",
            "Configured directory resolves to a different location, so every write under it would be refused.",
            {"field": field, "path": str(directory), "resolved_parent": str(resolved), **({"config_path": config_path} if config_path else {})},
        )
    return directory


def writable_stable_directory(directory: str | Path, *, field: str, config_path: str | None = None) -> Path:
    """The whole rule a configured root is held to before anything is written.

    ``safe_writable_directory`` asks whether this process can create inside the
    directory and ``resolve_stable_directory`` asks whether it is the spelling
    every later write will accept, and a root has to pass both: one of them alone
    is what wrote a ``state_root`` that opened, created and wrote exactly as it
    read while resolving onto a package's private tree (#353, #387).

    Stated once and called from every place that has to ask it, because the three
    that ask are asking the same question about one host at three different
    moments: ``provisionable_state_root`` before it writes a root down,
    ``agentic-hil init`` about a file it is keeping, and ``doctor`` about the file
    a bench is running under. A copy of the pair in any of them is a copy that can
    drift from the enforcer, and drifting from the enforcer is exactly how a bench
    came to be reported healthy and refuse every plan at its first step (#399).
    """
    path = Path(directory)
    return resolve_stable_directory(safe_writable_directory(path, field=field, config_path=config_path), field=field, config_path=config_path)


def secure_optional_read_bytes(file_path: str | Path) -> bytes | None:
    """Read a user file as bytes, or return None when it is absent.

    The directory chain, the file type and the link count are validated while the
    opened descriptor/handle pins the object, so the bytes returned are the bytes
    of the object that was named and not of one substituted mid-read.

    Bytes rather than text, because a caller that needs both a digest of a file
    and the document inside it must take one snapshot and answer out of it; the
    digest is over the exact bytes and a second read can straddle an edit.

    ``None`` means absent, and it means absent from a tree this enforcer accepts.
    A parent that resolves somewhere other than it names is refused instead, for a
    file that is there and for one that is not, on every platform (#361). That is
    the one answer this function may not give per platform, because every caller
    turns it into an action: a snapshot that will be restored, a document reported
    as the workspace having no configuration, a write about to replace what is
    there, a removal reported as done. Under a redirected parent none of those
    conclusions holds. The file may well exist in the tree the name resolves into,
    the spelling that reached this call cannot establish that it does not, and
    every write through that spelling is refused anyway; answering ``None`` would
    hand the caller an absence the tree never asserted.

    The refusal is also the only half of the choice that can be made uniform. The
    read is already refused for a present file on Windows, and making absence
    uniformly ``None`` would either have to drop that refusal, weakening the
    platform the redirection is real on, or leave the same parent answering
    ``None`` for a missing file and refusing a present one.

    Asked after the chain is walked rather than before, because that is when the
    question has an answer: an uncreated directory resolves to the spelling it was
    named by, and the redirect only takes hold once it is there.
    """
    path = absolute_without_symlinks(Path(file_path))
    safe_directory(path.parent)
    refuse_redirected_parent(path)
    try:
        with safe_open_binary(path) as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def secure_optional_read_text(file_path: str | Path, *, encoding: str = "utf-8") -> str | None:
    """The same read, decoded. Raises ``UnicodeDecodeError`` on bytes that are not
    text in ``encoding``; callers that answer for a file somebody else wrote have
    to normalize that rather than let it out as an internal error."""
    raw = secure_optional_read_bytes(file_path)
    return None if raw is None else raw.decode(encoding)


def secure_atomic_write_text(file_path: str | Path, text: str, *, encoding: str = "utf-8") -> None:
    """Atomically replace one user file with owner-only content."""
    path = absolute_without_symlinks(Path(file_path))
    safe_directory(path.parent)
    # Refuse an existing alias before atomic replacement. Merely replacing a
    # hardlink would hide that a caller selected the wrong object. Bytes, because
    # the refusal is the guarded open and not the decode: reading this as text
    # made a file that is not UTF-8 unwritable rather than replaceable, so
    # `agentic-hil init --force` over a truncated or UTF-16 configuration failed
    # with a decode error on the one command whose job is to replace it.
    secure_optional_read_bytes(path)
    atomic_write_text(path, text, encoding=encoding)
    written = secure_optional_read_text(path, encoding=encoding)
    if written is None:
        raise ConfigError("unsafe_configured_path", "User configuration file disappeared after replacement.", {"field": "user_config", "path": str(path)})


def secure_atomic_write_bytes(file_path: str | Path, data: bytes) -> None:
    """Atomically replace one user file with exact owner-only bytes.

    The byte twin of ``secure_atomic_write_text``, for a rollback that has to put
    the original back exactly: bytes that are not UTF-8 text included, which a
    text write cannot express and which ``agentic-hil init --force`` must restore
    rather than delete when a regenerated file fails its final validation."""
    path = absolute_without_symlinks(Path(file_path))
    safe_directory(path.parent)
    # Refuse an existing alias before atomic replacement, exactly as the text
    # writer does; the guarded read is over bytes so a non-UTF-8 original is
    # replaceable rather than unreadable.
    secure_optional_read_bytes(path)
    atomic_write_bytes(path, data)
    if secure_optional_read_bytes(path) is None:
        raise ConfigError("unsafe_configured_path", "User configuration file disappeared after replacement.", {"field": "user_config", "path": str(path)})


def secure_remove_file(file_path: str | Path) -> None:
    """Remove a single-link regular file, primarily for transaction rollback."""
    path = absolute_without_symlinks(Path(file_path))
    safe_directory(path.parent)
    # Bytes, not text: a rollback may remove a file whose bytes are not UTF-8, and
    # deciding whether it is there must not raise a decode error on the way.
    if secure_optional_read_bytes(path) is None:
        return
    if os.name == "nt":
        handles = _windows_hold_directory_chain(path.parent)
        try:
            safe_file_path(path)
            path.unlink()
        finally:
            _close_windows_handles(handles)
        return
    parent_descriptor = _open_directory_fd(path.parent)
    try:
        opened = os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise ConfigError("unsafe_configured_path", "Rollback target must be a single-link regular file.", {"field": "user_config", "path": str(path)})
        os.unlink(path.name, dir_fd=parent_descriptor)
        os.fsync(parent_descriptor)
    finally:
        os.close(parent_descriptor)


def user_file_lock_path(file_path: str | Path) -> Path:
    """The sidecar a locked transaction leaves beside its file.

    It outlives the transaction, so anything that cleans up a directory this
    tool wrote has to know the name.
    """
    path = Path(file_path)
    return path.with_name(f".{path.name}.agentic-hil.lock")


@contextmanager
def secure_user_file_lock(file_path: str | Path) -> Iterator[None]:
    """Cross-process sidecar lock for a trusted user-file transaction."""
    path = absolute_without_symlinks(Path(file_path))
    safe_directory(path.parent)
    lock_path = user_file_lock_path(path)
    secure_optional_read_text(lock_path)
    with safe_file_lock(lock_path):
        # Validate the object created/opened by safe_file_lock before trusting the
        # lock: it must still be the single-link regular file that was opened.
        # Windows opens this sidecar without read sharing, so reopening it there
        # fails even though the lock itself is valid, and ``safe_file_lock`` has
        # already validated the handle it holds, so nothing is left to re-check.
        if os.name != "nt":
            secure_optional_read_text(lock_path)
        yield


# The skeleton every generated configuration starts from: `agentic-hil init` on
# the CLI and the one-time agent provisioning path over MCP write the same file.
# It lives here rather than beside either caller because a second skeleton is a
# second set of defaults, and defaults are the thing this file exists to keep
# honest.
#
# Every permission in it is true but the two that refuse flashing while they are
# true. The previous skeleton granted
# nothing and left opening it as hand work on YAML, which cost this project's
# owner a working day; the property that survives is not the closed start but the
# direction of travel: an agent may write `false` into a permission and never
# `true`, so the bench an operator receives is workable and narrowing it is what
# an agent does on request. `project_config_set` enforces that from the document
# rather than from the request.
DEFAULT_CONFIG_TEMPLATE = """# Version 3, which is two things.
#
# From version 2: reading a device needs no permission. Every device a test plan
# names is locked machine-wide for the whole run and a device the plan does not
# name is refused, so an observation from outside cannot reach into a run, and a
# reader while no run holds the board disturbs nobody. Writing and
# state-changing operations are unchanged. A config
# written without this key is read under version 1, where reading still needs
# allow_probe / allow_read.
#
# And version 3's own rule: every com_ports entry below must say which hardware
# it is. A `serial_number`, a `resource_id` or a `/dev/serial/by-id/...` device
# name is one; an entry with none of those must declare `identity_source`:
# `vid_pid` for an adapter that publishes USB ids but no serial number, `device`
# to state deliberately that a kernel name like COM7 or /dev/ttyACM0 is all this
# port has. That name is an enumeration order rather than a board, so attaching a
# second adapter can hand one entry the other's port; under this version the file
# has to have said so. `agentic-hil adopt-hardware` fills it in from the
# attached board. Versions 1 and 2 are unchanged and still load.
version: 3

# What may be done to this project, beside its hardware. All start true, so an
# agent can describe the bench, regenerate it from hardware discovery, clear an
# incident nothing physical was part of, narrow any permission here on your
# say-so, and lift this installation onto the current release, without you
# opening YAML first.
#
# Over MCP an agent can only ever narrow. `project_config_set` writes `false`
# into a permission and no other value, so every one of these can go from true to
# false and none of them back through that call.
# allow_config_permissions_write is therefore the last one it can close: after
# that it cannot change any permission again. Regenerating is yours:
# `agentic-hil init --force` writes this file again at the defaults below.
#
# allow_recover is not about this file. It lets an agent clear a quarantine over
# MCP, and a quarantine is the audit halt: every other incident ends with the
# call that raised it, so on a bench with nothing standing the tool answers
# nothing_to_recover and this grant decides nothing. Reasons that name no hardware contact (a dead owner that never reached
# the board, a host-side persistence fault) clear with no argument. Confirming
# that a board is still and holds the firmware you expect is a statement about
# the physical world, and no agent may make it; but it may relay one, so a
# physical reason clears over MCP only when the agent passes back an
# operator_statement you actually gave it, recorded as your word relayed by the
# agent. The audit-broken family keeps `agentic-hil recover
# --confirm-safe-state` as its only route, and so does any case with nobody to
# ask; a statement is never invented.
# allow_upgrade is the odd one out: it is not about this file but about the
# package. The tool it opens takes no version and can only lift to the newest
# release, so it is no way around anything you close here.
permissions:
  allow_config_write: true
  allow_config_description_write: true
  allow_config_permissions_write: true
  allow_recover: true
  allow_upgrade: true

target:
  name: "example-target"
  controller: "unknown-controller"

# Every debug probe is a named entry, and each carries its own permissions,
# scoped to that probe alone: narrowing one board does not narrow a second that
# shares this file. Test-reactor plan steps address a probe by that name. The MCP
# tools drive one probe: with exactly one entry it is bound automatically, and
# with several they refuse rather than pick a board, so multi-board work runs
# through `agentic-hil test-reactor`.
debuggers:
  dut:
    type: "openocd"
    executable: null
    probe_id: null
    target_type: null
    # OpenOCD's own script names: OpenOCD resolves these against its script
    # path when it runs, so they name no file on this machine and nothing here
    # asks them to. Replace either with an absolute path to a script file when
    # this bench should run exactly that file; a path must exist, must be
    # outside workspace_root, and must not be under the system temporary
    # directory, which is cleared without warning.
    interface_cfg: "interface/stlink.cfg"
    target_cfg: "target/stm32f4x.cfg"
    timeout_s: 60
    permissions:
      allow_flash: true
      allow_reset: true
      # A debug session may open and inspect a halted target under the same
      # reads-need-no-grant rule that covers probing; this is the separate grant
      # that lets debug_continue lift it off that halt. True here for the same
      # reason allow_flash and allow_reset are: a freshly generated bench is a
      # workable one.
      allow_debug_execution: true
      # These two are the exception to the open default above, and they are false
      # so that flashing works. Validated flashing and unrestricted debugger
      # access are mutually exclusive policies: while either of these is true,
      # flash_firmware on this probe is refused and so is a debug session. When
      # they shipped true the two rules collided and a freshly generated bench
      # could not flash at all.
      #
      # Nothing is withheld by this. Neither flag grants a tool (there is no MCP
      # call for raw debugger commands and none for mass erase), so turning
      # either on subtracts flashing and adds nothing. A mass erase also cannot
      # be taken back: whatever was on the board is gone and no later setting
      # returns it. Set one true only if something outside these tools needs the
      # probe for that, and expect to give up flashing through them while it is.
      allow_raw_debugger_commands: false
      allow_mass_erase: false

debug:
  gdb_executable: null
  allowed_symbols: []
  allow_all_symbols: true
  max_dump_size_bytes: 1048576

artifacts:
  # "." is the whole workspace, recursively: firmware may be flashed from any
  # directory under workspace_root. Build layouts differ per toolchain
  # (cmake-build-debug, .pio/build/<env>, out, Debug, zephyr/build), and
  # enumerating them here restricts a project against its own operator, not
  # against an attacker: containment in workspace_root, the extension list and
  # the format check are what actually refuse a foreign artifact, and none of
  # them depends on this list. Name directories instead of "." to narrow it.
  # A configuration that omits this key keeps the older ["build"].
  allowed_roots:
    - "."
  upload_directory: ".agentic-hil/artifacts"
  allowed_extensions:
    - ".elf"
    - ".hex"
    - ".bin"
  max_upload_size_mb: 64
  allow_upload: true

com_ports: {}

can_buses: {}

validation:
  require_existing_file: true
  require_allowed_root: true
  require_allowed_extension: true
  compute_sha256: true
  inspect_known_formats: true

reports:
  directory: ".agentic-hil/reports"

logs:
  directory: ".agentic-hil/logs"

# How far this bench lets the owning process clear its own hardware
# quarantines. "off" always defers to the operator. "readonly" may reap
# leftover debugger processes and re-read the probe, which touches nothing
# physical. "reset_halt" may additionally drive a reset-into-halt, which is
# what settles an unconfirmed flash or reset without a person. Set
# "readonly" instead if anything on this bench reacts to a target reset.
recovery:
  auto_recover: "reset_halt"
  max_attempts: 3
"""


# ---------------------------------------------------------------------------
# One-time agent provisioning of a project configuration.
#
# An agent that finds no configuration may generate one, and the file it
# generates is workable: every permission true but the two that refuse flashing
# while they are true. The ratchet did
# not disappear with the closed start, it turned around. It used to be "an agent
# enables itself up to observation and never up to modification"; it is now "an
# agent can only ever reduce its own authority", because nothing on this surface
# writes `true` into a permission. Both are the same statement about direction,
# and only the second one hands an operator a bench they can use.
#
# The ratchet lives in the configuration itself, and there is no second state
# store anywhere. Two states, both readable from the one file a human inspects:
# no configuration for the workspace, and the agent may generate one; a
# configuration exists, and its own permissions.allow_config_write decides
# whether the agent may write it.
#
# Deleting the configuration out of band therefore lets an agent generate a fresh
# one. Under the closed default that was a downgrade; under this one it restores
# what a generation grants, and the honest thing to say about it is that an agent
# with a shell was never held back by the file's contents: the deny rules
# `setup` writes into the agent host are what keep its own file tools off this
# path, and they are untouched. What the generation still cannot do is produce
# content of its own choosing: it is this fixed skeleton filled from hardware
# discovery, so what comes back is what an operator would have got from
# `agentic-hil init`, minus whatever they had narrowed. Nothing on the MCP
# surface deletes or moves a configuration.
#
# An external record was tried and removed. It could not be a place the same OS
# user cannot write (that needs a second principal, the compromise 0018 refused),
# so against an agent with a shell it was a second thing to delete rather than
# a boundary, while it moved part of the effective policy out of the file an
# operator reads and blocked an operator who deliberately deletes a
# configuration to start over.
# Every permission a generated configuration decides, per section. The write
# class of decision 0018, plus the project-scoped grants below. The list has to
# be complete in either direction, because a flag missing from it is one the
# skeleton alone decides.
GENERATED_WRITE_PERMISSIONS = {
    "debuggers": ("allow_flash", "allow_reset", "allow_debug_execution", "allow_raw_debugger_commands", "allow_mass_erase"),
    "com_ports": ("allow_write",),
    "can_buses": ("allow_write",),
}


def generated_permissions(section: str) -> dict[str, bool]:
    """What a generation writes for one section's permissions, by name.

    Open for everything that can actually do something, and false for the
    `EXCLUSIVE_FLASH_PERMISSIONS` pair, which cannot: neither has an MCP tool
    behind it, so every read of either is a deny site, and leaving them true only
    withheld flashing.

    Every generation path goes through here: the skeleton above states the same
    values in YAML, and `bootstrap` and `grant_every_permission` ask this rather
    than each deciding for itself. That is deliberate: the defect this closes was
    three paths that agreed by coincidence until one of them was edited."""
    return {flag: flag not in EXCLUSIVE_FLASH_PERMISSIONS for flag in GENERATED_WRITE_PERMISSIONS.get(section, ())}
# Every project-scoped grant. A generated configuration writes every one true and
# a regenerated one carries every one over: whichever list is short is the one
# that hands out a grant nobody set or drops one somebody did. Three of them are
# about this file; `allow_recover` is about this bench's incidents and
# `allow_upgrade` about the installation serving it: both here because they are
# scoped to the project rather than to a device.
GENERATED_PROJECT_PERMISSIONS = ("allow_config_write", "allow_config_description_write", "allow_config_permissions_write", "allow_recover", "allow_upgrade")
# The two grants the schema puts directly on a fixed section rather than inside a
# `permissions` block. A generation writes both true, so they belong in every
# list that claims to say what a generated configuration grants, and in the key
# model, or an operator could take them back only by opening the file.
GENERATED_SECTION_PERMISSIONS = {"debug": ("allow_all_symbols",), "artifacts": ("allow_upload",)}


def permission_summary(config: AgenticHILConfig) -> JsonObject:
    """Every grant a loaded configuration holds, by name.

    Read off the parsed policy rather than off a document, which is what makes
    it the answer when there is no document left to read: a server whose
    configuration was removed underneath it still enforces what it loaded, and
    this is the only shape in which an operator can be shown what that is.

    Complete, including the two section-level grants: a summary that leaves a
    grant out is one an operator reads as "not granted".

    The version 1 read grants are in it whenever they decide anything.
    ``GENERATED_*_PERMISSIONS`` name what a *generation* writes, and a generated
    file is version 2, where there is no read permission at all; a version 1 file
    still gates probing and COM/CAN reads on ``allow_probe``/``allow_read``, so a
    summary built from the generation lists alone silently dropped every read
    grant a legacy bench runs under, including from ``configreload``'s
    permission comparison, which then reported two documents as agreeing while
    one of them granted a read the other refused. They are omitted under version
    2 rather than reported false, because there the key is refused by the schema
    and `false` beside a free read would be the same lie the other way."""
    read_grants = () if config.read_free else ("allow_probe",)
    io_read_grants = () if config.read_free else ("allow_read",)
    return {
        **{name: bool(getattr(config.permissions, name, False)) for name in GENERATED_PROJECT_PERMISSIONS},
        "debuggers": {name: {flag: bool(getattr(entry.permissions, flag)) for flag in (*read_grants, *GENERATED_WRITE_PERMISSIONS["debuggers"])} for name, entry in config.debuggers.items()},
        "com_ports": {name: {flag: bool(getattr(entry.permissions, flag)) for flag in (*io_read_grants, *GENERATED_WRITE_PERMISSIONS["com_ports"])} for name, entry in config.com_ports.items()},
        "can_buses": {name: {flag: bool(getattr(entry.permissions, flag)) for flag in (*io_read_grants, *GENERATED_WRITE_PERMISSIONS["can_buses"])} for name, entry in config.can_buses.items()},
        "debug": {"allow_all_symbols": bool(config.debug.allow_all_symbols)},
        "artifacts": {"allow_upload": bool(config.artifacts.allow_upload)},
    }


def authoritative_config_target(workspace: Path) -> Path:
    """Where this workspace's authoritative configuration belongs.

    The operator's ``AGENTIC_HIL_CONFIG`` wins when it is set, because that is
    the one location a running server actually reads. Otherwise the first
    candidate root that can actually hold the file: the platform default, and
    then ``~/.agentic-hil/projects``, on the same terms and in the same order
    ``provisionable_state_root`` walks its own. A root that already holds this
    workspace's configuration is taken before either, so a regeneration lands
    where the file already is.

    Applied here rather than in ``project_config_path`` because this is the
    creating caller and the only one entitled to make a directory: the tests are
    that the per-workspace directory can be created, can be written, and is the
    spelling it resolves to, which is what the lock and the file write will each
    ask for in turn. Never inside the workspace, where repository content could
    rewrite policy."""
    configured = os.environ.get(CONFIG_ENV)
    if configured:
        requested = Path(configured).expanduser()
        if not requested.is_absolute():
            raise ConfigError("config_invalid", f"{CONFIG_ENV} must contain an absolute path.", {"path": configured, "environment_variable": CONFIG_ENV})
        return _config_target_outside_workspace(absolute_without_symlinks(requested), workspace)
    candidates = [_config_target_outside_workspace(candidate, workspace) for candidate in project_config_candidates(workspace)]
    # Two passes, and the order between them is the whole of it. An existing file
    # wins over every candidate root, including one earlier in the preference
    # order that could be created now: a configuration already written under the
    # fallback is this workspace's authoritative file, and answering with a path
    # beside it would have `project_config_set` refuse every write as "not this
    # workspace's authoritative file" and `init --force` generate a second one
    # somewhere else. Interleaving the two questions per candidate is exactly
    # that bug, which is why they are separated here.
    for target in candidates:
        with suppress(OSError):
            if target.is_file():
                return target
    failure: ConfigError | None = None
    for target in candidates:
        try:
            writable_stable_directory(target.parent, field="config_path")
        except ConfigError as error:
            failure = error
            continue
        return target
    raise failure or ConfigError("unsafe_configured_path", "No trusted configuration location is available on this profile.", {"field": "config_path"})


def _config_target_outside_workspace(target: Path, workspace: Path) -> Path:
    if is_path_within_frozen(target, workspace):
        raise ConfigError("config_invalid", "The authoritative config must be stored outside the workspace.", {"path": str(target), "workspace_root": str(workspace)})
    return target


def provisionable_state_root(workspace: Path, config_target: Path | None = None) -> Path:
    """A ``state_root`` this profile actually accepts, or the actionable refusal.

    The documented default lands under ``%LOCALAPPDATA%``/``$XDG_STATE_HOME``,
    and on a stock Windows 11 profile that inherits AppData's app-capability ACE
    and is rejected. Inside an MSIX AppContainer the same default is writable and
    resolves onto the package's private tree, which the enforcer refuses just as
    firmly and far later. A generated configuration that named either would be
    written and then refused, so the trusted fallback under ``~/.agentic-hil``,
    the same location every refusal already recommends, is tried next. When
    neither passes, the caller gets the same
    ``unsafe_configured_path`` refusal, carrying the same remediation, that the
    CLI returns.

    ``config_target`` is where the same command is putting the configuration
    file, from ``authoritative_config_target``. A file that had to fall back to
    ``~/.agentic-hil`` names a state root under that same root, because the two
    walks are answering one question about one profile: a command that moved the
    configuration and left ``state_root`` on the platform default wrote a file
    the host it was generated on cannot run a plan under, generated cleanly,
    reported healthy by ``doctor``, and refused at the first step of every plan
    with ``audit_unavailable`` (#387). This reorders the preference and removes
    nothing, so a profile whose platform default works keeps it, and one where
    only the configuration root is redirected still gets a state root that
    passes every check below."""
    candidates: list[Path] = []
    failure: ConfigError | None = None
    try:
        candidates.append(user_state_root())
    except ConfigError as error:
        failure = error
    fallback = absolute_without_symlinks(Path(safe_state_root_suggestion()))
    if not any(os.path.normcase(str(item)) == os.path.normcase(str(fallback)) for item in candidates):
        candidates.append(fallback)
    if config_target is not None and is_path_within_frozen(config_target, absolute_without_symlinks(Path(safe_user_root()))):
        candidates = [fallback, *(item for item in candidates if os.path.normcase(str(item)) != os.path.normcase(str(fallback)))]
    for candidate in candidates:
        if is_path_within_frozen(candidate, workspace) or is_path_within_frozen(workspace, candidate):
            failure = ConfigError(
                "config_invalid",
                "state_root and workspace_root must not overlap.",
                {"field": "state_root", "state_root": str(candidate), "workspace_root": str(workspace)},
            )
            continue
        try:
            # Every test a later write will apply, applied here. That is
            # `validated_state_root`'s, writability included, and it is also
            # `safe_file_path`'s resolve-identity check, which is the enforcer
            # each report, log and lease under this root actually meets.
            # Selecting on any weaker test is what this function exists to stop:
            # a candidate that opens and cannot be written, or one that resolves
            # somewhere else, would be written down and then refused, and the
            # second of those refuses the whole bench with `audit_unavailable`
            # on a `state_root` nothing in the generated file can repair (#353).
            return writable_stable_directory(candidate, field="state_root")
        except ConfigError as error:
            failure = error
    raise failure or ConfigError("unsafe_configured_path", "No trusted state_root location is available on this profile.", {"field": "state_root"})


def grant_every_permission(document: JsonObject) -> JsonObject:
    """Set every permission in a generated document to its generated value.

    Which is true for all but the `EXCLUSIVE_FLASH_PERMISSIONS` pair. See
    `generated_permissions`, which is where that is decided for every path that
    generates. This function used to write `True` across the board and so had its
    own opinion; that is what let the skeleton be corrected without the two paths
    that bypass it changing at all.

    The name is kept, and so is the property it is named for: a generation decides
    the permission state *completely* rather than half. Whatever a workspace
    profile asked for, whatever a template edit forgot, the answer here is the
    same one, and it is the same one for `agentic-hil init` and for
    `project_config_create`.

    Nothing about it hands an agent something it can keep widening. This writes
    one fixed answer that no caller supplies any part of, so calling it again
    yields the same document; the direction that still holds is the other one,
    enforced in `configwrite.project_config_set`, where an agent may write
    `false` into a permission and never `true`. The pair it now writes false is
    the one an agent could not have set true through that path either."""
    for section in GENERATED_WRITE_PERMISSIONS:
        entries = document.get(section)
        if not isinstance(entries, dict):
            continue
        for entry in entries.values():
            if isinstance(entry, dict):
                entry["permissions"] = generated_permissions(section)
    for section, grants in GENERATED_SECTION_PERMISSIONS.items():
        node = document.get(section)
        if isinstance(node, dict):
            node.update(dict.fromkeys(grants, True))
    document["permissions"] = dict.fromkeys(GENERATED_PROJECT_PERMISSIONS, True)
    return document


def carry_over_permissions(document: JsonObject, existing: AgenticHILConfig) -> list[str]:
    """Give a regenerated document exactly the grants ``existing`` holds.

    Regeneration refreshes what the hardware is, never what it may do. Every
    permission is copied from ``existing`` by name, so a narrowing survives a call
    taken to refresh a probe id and no permission that configuration does not hold
    appears; a device the regenerated document does not contain is returned to the
    caller rather than dropped in silence.

    ``existing`` is the configuration its caller is bound to, which on the MCP
    path is the one that server parsed at startup, not a fresh read of the file.
    Servers do not reload, by decision, so a `project_config_set` narrowing made
    since startup is on disk and not in this object, and a regeneration in that
    same session puts the loaded grant back. That is accepted: regeneration is
    creation and belongs to the operator, and the ratchet it is not
    bound by is the MCP *write* path. Restarting the server onto the narrowed file
    is what makes the narrowing bind here too, and it is the same restart a
    `config_stale` result already asks for.

    So this is not a promise that regeneration cannot widen. It is that the values
    written come from a configuration rather than from the caller: nothing an
    agent sends decides a permission here, and every entry already known keeps
    what its loaded configuration says."""
    sources: dict[str, dict[str, Any]] = {
        "debuggers": dict(existing.debuggers),
        "com_ports": dict(existing.com_ports),
        "can_buses": dict(existing.can_buses),
        # Never generated: a supply is declared by hand, so a regenerated document
        # carries none, and each one is named here instead of vanishing.
        "power_supplies": dict(existing.power_supplies),
    }
    for section, flags in GENERATED_WRITE_PERMISSIONS.items():
        entries = document.get(section)
        if not isinstance(entries, dict):
            continue
        for name, entry in entries.items():
            previous = sources[section].get(name)
            if not isinstance(entry, dict) or previous is None:
                continue
            granted = previous.permissions
            entry["permissions"] = {flag: bool(getattr(granted, flag, False)) for flag in flags}
    artifacts = document.get("artifacts")
    if isinstance(artifacts, dict):
        artifacts["allow_upload"] = existing.artifacts.allow_upload
        # Where firmware may be flashed from belongs to the operator exactly as a
        # grant does. The skeleton names the whole workspace, so a regeneration
        # that kept the skeleton's value would widen a file that had narrowed it,
        # silently, on a path a person opened for a hardware refresh. Config
        # load pins these to absolute paths; write them back as they were read.
        artifacts["allowed_roots"] = [display_path(existing, root) for root in existing.artifacts.allowed_roots]
        # And which formats may reach a backend, for the same reason and more
        # sharply: with the roots naming the whole workspace, the extension list
        # is one of the checks that still refuse a foreign artifact. A bench
        # narrowed to [".bin"] would come back out of a hardware refresh
        # accepting .elf and .hex again: three format parsers where its owner
        # had permitted one.
        #
        # upload_directory and max_upload_size_mb are deliberately not here.
        # They place a directory and size a payload rather than say what may be
        # flashed, and regeneration re-derives placement from the environment on
        # purpose: state_root above is recomputed the same way. debug carries
        # allowed_symbols and leaves max_dump_size_bytes beside it alone; this
        # is that line, in the section next to it.
        artifacts["allowed_extensions"] = list(existing.artifacts.allowed_extensions)
    debug = document.get("debug")
    if isinstance(debug, dict):
        debug["allow_all_symbols"] = existing.debug.allow_all_symbols
        debug["allowed_symbols"] = list(existing.debug.allowed_symbols)
    document["permissions"] = {name: bool(getattr(existing.permissions, name, False)) for name in GENERATED_PROJECT_PERMISSIONS}
    return sorted(f"{section}.{name}" for section, entries in sources.items() for name in entries if name not in (document.get(section) or {}))


def write_generated_config(target_path: Path, workspace: Path, text: str) -> None:
    """Validate generated configuration text, then make it the authoritative file.

    Validation runs on a temporary file in the target directory first, so a
    document that would not load never replaces one that does."""
    safe_directory(target_path.parent)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".agentic-hil-config-validate-", dir=target_path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        load_config(str(temporary_path), str(workspace))
    finally:
        secure_remove_file(temporary_path)
    secure_atomic_write_text(target_path, text)


def owner_display_name(uid: int) -> str:
    """The owning account's name, or its numeric id where nothing knows it.

    A refusal that says "owned by another user" tells a person that something is
    wrong and not which account to go and look at. Where the passwd database can
    name the owner it is named; where it cannot (no such module, no such entry,
    a database that errors) the number is still worth more than the phrase it
    replaces.
    """
    if pwd is not None:
        with suppress(KeyError, OSError, TypeError, ValueError):
            return str(pwd.getpwuid(uid).pw_name)
    return f"uid {uid}"


def group_display_name(gid: int) -> str:
    """The owning group's name, or its numeric id where nothing knows it."""
    if grp is not None:
        with suppress(KeyError, OSError, TypeError, ValueError):
            return str(grp.getgrgid(gid).gr_name)
    return f"gid {gid}"


def is_user_private_group(uid: int, gid: int) -> bool:
    """Whether ``gid`` is the private group of the user who owns ``uid``.

    Debian and Ubuntu give every account a group of its own: same name as the
    account, the account's primary gid, and no other member. They also ship
    ``umask 0002``, so everything such a user writes is group-writable by that
    group, which is the default state of a home directory, of ``~/.local/bin``,
    and of the console script ``uv tool install`` or ``pipx install`` puts there.
    Write access through a group whose only member is the file's own owner is
    write access for exactly one principal, the owner, so it admits nobody the
    owner's own write bit did not already admit, and reading it as a second
    writer refused the installation this project's own installer produces.

    All of these conditions have to hold, because each one alone is satisfiable
    by a group that really does hold other people: the group carries the owner's
    name, it is the owner's primary group, it lists no supplementary member but
    the owner, and no other account names it as its own primary group. A group
    merely named after somebody, the owner's primary group with a second account
    added to it as a supplementary or as a login group, and any other group stay
    foreign, and group write through them stays refused.

    The last condition is the one ``gr_mem`` cannot answer: that member list
    holds only *supplementary* members, so an account whose *primary* gid is this
    group never appears in it. Two accounts sharing gid 1000 as their login
    group, with an empty ``gr_mem``, would otherwise pass -- and a ``0775``
    launcher the first writes would be writable by the second. So the passwd
    database is enumerated and any second account with this primary gid refuses
    the group, exactly as a named supplementary member does.

    False wherever the passwd and group databases are unavailable (Windows,
    which never reaches this) or cannot answer for these ids: an identity
    nothing could confirm leaves the old refusal standing rather than widening
    it on a guess. That extends to an enumeration that does not come back
    complete -- one whose passwd source declines ``getpwall`` and so cannot even
    list the owner it just resolved: membership that cannot be established is
    refused rather than assumed empty.
    """
    if pwd is None or grp is None:
        return False
    try:
        owner = pwd.getpwuid(uid)
        group = grp.getgrgid(gid)
    except (KeyError, OSError, TypeError, ValueError):
        return False
    if group.gr_name != owner.pw_name or group.gr_gid != owner.pw_gid:
        return False
    if [member for member in (group.gr_mem or []) if member != owner.pw_name]:
        return False
    try:
        accounts = list(pwd.getpwall())
    except (AttributeError, OSError, KeyError, TypeError, ValueError):
        return False
    if not any(account.pw_uid == uid for account in accounts):
        # The owner is a real account -- getpwuid answered for it above -- so an
        # enumeration that does not contain it did not enumerate completely (an
        # NSS source that declines getpwall). Membership cannot be established,
        # so fail closed rather than read the absence as "no other member".
        return False
    return not any(account.pw_gid == gid and account.pw_uid != uid for account in accounts)


def untrusted_write_access(info: os.stat_result) -> str | None:
    """Who other than the owner may write this object, named, or None.

    One rule, stated once, for every path element whose mode this file reads, so
    the executable and any other element cannot drift into two answers. World
    write is somebody else by definition and is refused whatever the group says.
    Group write is refused only where the group is not the owner's own private
    group, which is the whole of the Debian and Ubuntu relaxation.
    """
    mode = stat.S_IMODE(info.st_mode)
    if mode & stat.S_IWOTH:
        return "world-writable"
    if mode & stat.S_IWGRP and not is_user_private_group(info.st_uid, info.st_gid):
        return f"group-writable by group {group_display_name(info.st_gid)}, which is not your private group"
    return None


def untrusted_launcher_file(info: os.stat_result, *, trusted_uids: frozenset[int]) -> str | None:
    """Why a POSIX MCP launcher's executable cannot be trusted, or None.

    Three refusals and one requirement, each named separately, because a caller
    told only that the file is untrusted has to go and stat it to find out which
    of them to fix: owned by an account that is neither root nor this user,
    writable by the world, writable by a group that is not the owner's private
    group, and, last, not executable at all.

    ``info`` is a stat of an already-opened file and ``trusted_uids`` is supplied
    by the caller, so this stays answerable on hosts with no ``os.geteuid``.
    """
    if info.st_uid not in trusted_uids:
        return f"owned by {owner_display_name(info.st_uid)}"
    reason = untrusted_write_access(info)
    if reason is not None:
        return reason
    if not stat.S_IMODE(info.st_mode) & 0o111:
        return "not executable"
    return None


def untrusted_launcher_directory(info: os.stat_result, *, final: bool, trusted_uids: frozenset[int]) -> str | None:
    """Why a POSIX MCP launcher's ancestor directory cannot be trusted, or None.

    Who *else* may write the directory is deliberately not asked. Until this
    change the walk refused every ancestor carrying group or other write, which
    is the ordinary state of a home directory on a distribution that combines
    ``umask 002`` with per-user groups: ``~`` and ``~/.local`` at ``0775`` were
    enough to have `mcp-config` reject every candidate and then recommend the
    user-level tool installer that had produced exactly that layout. The rule
    could only ever defend against a different account on the same machine
    (never a guarantee of this project), and it could not defend against the
    operator's own processes, which own these directories and can rewrite them
    regardless of their mode. Windows dropped the equivalent ACL walk in 0.8.0
    and holds the chain open instead; this is that line, on POSIX.

    What remains is about identity rather than permissions: the launcher's own
    parent must belong to root or to this user, because a directory owned by a
    third account can have the validated file renamed out from under it between
    the check and the registration, and no mode expresses that. The passed
    ``info`` is a stat of an already-opened directory descriptor, and
    ``trusted_uids`` is supplied by the caller so this stays answerable on hosts
    that have no ``os.geteuid``.

    No ancestor mode is read here, so the private-group rule that
    ``untrusted_write_access`` applies to the executable has nothing to relax on
    a directory: a group-writable ``~`` or ``~/.local/bin``, private group or
    not, is already accepted. The one answer this gives names the account that
    owns the component, because "another user" tells a person that something is
    wrong and not whose directory to go and look at.
    """
    if final and info.st_uid not in trusted_uids:
        return f"owned by {owner_display_name(info.st_uid)}"
    return None


def vetted_persistent_executable(
    executable: str | Path,
    *,
    workspace: str | Path | None,
    disallowed_roots: list[str | Path] | None = None,
) -> str:
    """Pin a stable executable outside the workspace and cache/temp roots.

    One owner-controlled POSIX launcher symlink is supported for pipx-style
    ``~/.local/bin`` installs. Both the link and its direct target are pinned and
    validated; nested links and changing links fail closed.

    ``workspace`` is ``None`` where the caller has no project directory for this
    launcher to be refused for coming out of; the cache and temporary roots are
    refused either way.
    """
    requested = Path(executable).expanduser()
    if not requested.is_absolute():
        raise ConfigError("mcp_command_untrusted", "The MCP server command must resolve to an absolute path.", {"path": str(requested)})
    path = absolute_without_symlinks(requested)
    workspace_roots = [] if workspace is None else [Path(workspace)]
    # Both shapes of every root: macOS reports its temporary directory as
    # /var/folders while a path under it resolves to /private/var/folders, and a
    # root that only matches in one shape is a root that can be walked around.
    # Widening a refusal is always safe; narrowing one is not.
    forbidden = [absolute_without_symlinks(root) for root in workspace_roots]
    for root in [*workspace_roots, *(disallowed_roots or [])]:
        expanded = Path(root).expanduser()
        forbidden.append(absolute_without_symlinks(expanded))
        with suppress(OSError):
            forbidden.append(expanded.resolve())

    def reject_forbidden(candidate: Path) -> None:
        shapes = [candidate]
        with suppress(OSError):
            shapes.append(candidate.resolve())
        if any(is_path_within_frozen(shape, root) for shape in shapes for root in forbidden):
            raise ConfigError("mcp_command_untrusted", "The MCP server command must not come from the workspace or a temporary/cache directory.", {"path": str(candidate)})

    reject_forbidden(path)

    if os.name == "nt":
        # The chain is held open while the file is: that blocks a rename or a
        # delete of any component for the duration, which is what stops the
        # command that gets written into an agent's configuration from being a
        # different object than the one that was checked. Who else the ACLs let
        # write it is no longer asked: that check was removed in 0.8.0.
        handles = _windows_hold_directory_chain(path.parent)
        try:
            with safe_open_binary(path):
                pass
        finally:
            _close_windows_handles(handles)
        return str(path)

    def trusted_parent_chain(candidate: Path) -> list[int]:
        trusted_uids = frozenset({0, os.geteuid()})
        descriptors = _hold_posix_directory_chain(candidate.parent)
        try:
            for index, descriptor in enumerate(descriptors):
                opened = os.fstat(descriptor)
                final = index == len(descriptors) - 1
                reason = untrusted_launcher_directory(opened, final=final, trusted_uids=trusted_uids)
                if reason is not None:
                    # Name the component and its mode: the caller cannot fix a
                    # directory the message does not identify, and one bad
                    # ancestor of a shared prefix condemns every launcher below.
                    parents = list(candidate.parents)
                    position = len(descriptors) - 1 - index
                    ancestor = parents[position] if 0 <= position < len(parents) else candidate.parent
                    raise ConfigError(
                        "mcp_command_untrusted",
                        f"The MCP server executable has a parent directory that is {reason}.",
                        {"path": str(candidate), "directory": str(ancestor), "mode": f"{stat.S_IMODE(opened.st_mode):04o}", "uid": opened.st_uid},
                    )
            return descriptors
        except BaseException:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
            raise

    def validate_executable_file(candidate: Path) -> None:
        reject_forbidden(candidate)
        target_descriptors = trusted_parent_chain(candidate)
        try:
            with safe_open_binary(candidate) as handle:
                opened = os.fstat(handle.fileno())
                mode = stat.S_IMODE(opened.st_mode)
                reason = untrusted_launcher_file(opened, trusted_uids=frozenset({0, os.geteuid()}))
                if reason is not None:
                    # The failing condition, the path it failed on, and the mode,
                    # owner and group behind it all travel with the refusal for
                    # the same reason the directory's do: this is the last thing
                    # between an operator and a registration, and one sentence
                    # covering four different faults sent people to stat the file
                    # themselves to find out which one they had.
                    raise ConfigError(
                        "mcp_command_untrusted",
                        f"The MCP server executable at {candidate} is {reason}. It must be trusted, executable, and writable by nobody but its owner.",
                        {"path": str(candidate), "mode": f"{mode:04o}", "uid": opened.st_uid, "gid": opened.st_gid, "untrusted_because": reason},
                    )
        finally:
            for descriptor in reversed(target_descriptors):
                os.close(descriptor)

    descriptors = trusted_parent_chain(path)
    try:
        parent_descriptor = descriptors[-1]
        first = os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
        if stat.S_ISLNK(first.st_mode):
            if first.st_uid not in {0, os.geteuid()} or first.st_nlink != 1:
                raise ConfigError("mcp_command_untrusted", "The MCP launcher symlink must have a trusted owner and one link.", {"path": str(path)})
            link_value = os.readlink(path.name, dir_fd=parent_descriptor)
            current = os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
            if not os.path.samestat(first, current):
                raise ConfigError("mcp_command_untrusted", "The MCP launcher symlink changed during validation.", {"path": str(path)})
            direct_target = Path(link_value)
            direct_target = absolute_without_symlinks(direct_target if direct_target.is_absolute() else path.parent / direct_target)
            try:
                resolved_target = direct_target.resolve(strict=True)
            except OSError as error:
                raise ConfigError("mcp_command_untrusted", "The MCP launcher symlink target does not exist.", {"path": str(path)}) from error
            if resolved_target != direct_target:
                raise ConfigError("mcp_command_untrusted", "The MCP launcher symlink target must not contain another symlink.", {"path": str(path), "target": str(direct_target)})
            validate_executable_file(direct_target)
            final = os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
            if not os.path.samestat(first, final):
                raise ConfigError("mcp_command_untrusted", "The MCP launcher symlink changed during validation.", {"path": str(path)})
            return str(path)
        if not stat.S_ISREG(first.st_mode):
            raise ConfigError("mcp_command_untrusted", "The MCP server command must be a regular executable or one trusted launcher symlink.", {"path": str(path)})
        validate_executable_file(path)
        final = os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
        if not os.path.samestat(first, final):
            raise ConfigError("mcp_command_untrusted", "The MCP server executable changed during validation.", {"path": str(path)})
        return str(path)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def refuse_redirected_parent(path: Path) -> None:
    """Refuse a path whose parent names one place and resolves to another.

    Split from the object check in ``safe_file_path``, because the two refusals
    ask a caller to look at completely different things and one sentence covering
    both sent an operator down a chain that had nothing wrong with it. This one is
    about the parent naming a different place than it resolves to, which is what a
    symlinked component does and equally what an MSIX AppContainer's virtualized
    %APPDATA% does with no symlink anywhere on the chain. So it carries
    `resolved_parent`, the spelling it compared against and the one that works,
    instead of asserting a symlink that may not exist (#354).

    A function of its own, and public, because it is the one rule whose answer may
    not depend on which platform asks it. It used to be reachable only from inside
    ``safe_file_path``, which the guarded read consults on Windows and not on
    POSIX, so the same missing file under the same redirected parent was a refusal
    on one platform and an absence on the other (#361). Stated once and called
    from each entry point above its platform branch, the answer is the same
    everywhere: the optional read, the mandatory read in ``safe_open_binary``, and
    the raw writer in ``atomic_write_bytes`` (#370). The lock primitive
    ``safe_file_lock`` and the append primitive ``safe_append_text`` open their
    named file directly on POSIX rather than through any of those three, so each
    calls this rule itself above its own platform branch, for the audit and
    recovery ledgers they create, completing the same #370 contract. Every
    remaining primitive in this family goes through one of those callers, so none
    of them carries a copy of this rule that could drift.

    Says nothing about the leaf, deliberately. Redirection is a property of the
    tree, so it is decidable for a file that is not there, and that is exactly the
    case a caller must not be told is a plain absence.
    """
    resolved_parent = path.parent.resolve()
    if resolved_parent != path.parent:
        raise ConfigError(
            "unsafe_configured_path",
            # Not "output file": reads reach this too, and the whole point of
            # #361 is that they reach it on every platform.
            "Configured file's parent directory resolves to a different location than it names.",
            {"path": str(path), "resolved_parent": str(resolved_parent)},
        )


def safe_file_path(file_path: str | Path, workspace: str | Path | None = None) -> Path:
    path = _validated_absolute_file_path(file_path, workspace)
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    refuse_redirected_parent(path)
    if existing is not None and (not stat.S_ISREG(existing.st_mode) or existing.st_nlink != 1):
        raise ConfigError(
            "unsafe_configured_path",
            "Output file must be a single-link regular file without symlinked parents.",
            {"path": str(path)},
        )
    return path


def _validated_absolute_file_path(file_path: str | Path, workspace: str | Path | None = None) -> Path:
    path = absolute_without_symlinks(Path(file_path))
    if workspace is not None and not is_path_within_frozen(path, Path(workspace)):
        raise ConfigError(
            "unsafe_configured_path",
            # Reads reach this too (artifact validation), so do not say "output".
            "Path leaves the workspace.",
            {"path": str(path)},
        )
    return path


def _open_directory_fd(directory: Path, *, create: bool = False) -> int:
    path = absolute_without_symlinks(directory)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    parts = path.parts
    descriptor = os.open(parts[0], flags)
    walked = Path(parts[0])
    try:
        for part in parts[1:]:
            walked = walked / part
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=descriptor)
            next_descriptor = os.open(part, flags, dir_fd=descriptor)
            try:
                opened = os.fstat(next_descriptor)
                if not stat.S_ISDIR(opened.st_mode):
                    raise ConfigError("unsafe_configured_path", "Configured path component is not a directory.", {"path": str(path)})
            except BaseException:
                os.close(next_descriptor)
                raise
            os.close(descriptor)
            descriptor = next_descriptor
        return descriptor
    except ConfigError:
        os.close(descriptor)
        raise
    except OSError as error:
        os.close(descriptor)
        _raise_unsafe_path_error(error, path, walked)
        raise


def _hold_posix_directory_chain(directory: Path, *, create: bool = False) -> list[int]:
    """Open every POSIX directory component and retain all descriptors."""
    path = absolute_without_symlinks(directory)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    parts = path.parts
    descriptors: list[int] = []
    try:
        descriptors.append(os.open(parts[0], flags))
        for part in parts[1:]:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=descriptors[-1])
            descriptor = os.open(part, flags, dir_fd=descriptors[-1])
            opened = os.fstat(descriptor)
            if not stat.S_ISDIR(opened.st_mode):
                os.close(descriptor)
                raise ConfigError("unsafe_configured_path", "Configured path component is not a directory.", {"path": str(path)})
            descriptors.append(descriptor)
        return descriptors
    except ConfigError:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        raise
    except OSError as error:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        _raise_unsafe_path_error(error, path)
        raise


def _raise_unsafe_path_error(error: OSError, path: Path, component: Path | None = None) -> None:
    if error.errno in {errno.ELOOP, errno.ENOTDIR}:
        # Name the component that stopped the walk. A caller told only the full
        # path has to guess which link to replace, and a symlinked agent
        # directory is a common, legitimate-looking setup.
        details = {"path": str(path)}
        if component is not None and component != path:
            details["component"] = str(component)
        raise ConfigError(
            "unsafe_configured_path",
            "Configured path contains a symlink or non-directory component.",
            details,
        ) from error


@contextmanager
def _path_lock(path: Path) -> Iterator[None]:
    key = os.path.normcase(str(path))
    with _PATH_LOCKS_GUARD:
        lock, references = _PATH_LOCKS.get(key, (threading.Lock(), 0))
        _PATH_LOCKS[key] = (lock, references + 1)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _PATH_LOCKS_GUARD:
            current = _PATH_LOCKS.get(key)
            if current is not None and current[0] is lock:
                if current[1] == 1:
                    _PATH_LOCKS.pop(key, None)
                else:
                    _PATH_LOCKS[key] = (lock, current[1] - 1)


@contextmanager
def safe_file_lock(file_path: str | Path, *, workspace: str | Path | None = None) -> Iterator[None]:
    path = _validated_absolute_file_path(file_path, workspace)
    # The same rule the mandatory read and the raw writer ask, asked here for the
    # same reason: the Windows branch reaches it through ``safe_file_path`` and the
    # POSIX branch opens the named lock file directly, so a lock taken under a
    # redirected parent was created on POSIX and refused on Windows. This primitive
    # guards the canonical audit ledger and the recovery ledger, so the file it
    # creates has to answer the redirection the same way everywhere it runs, the
    # raw-write contract #370 settled for the read and the atomic writer.
    #
    # Before the lock as well as before the branch, because a refused path has
    # nothing to serialize against, the way ``atomic_write_bytes`` asks it.
    refuse_redirected_parent(path)
    with _path_lock(path):
        if os.name != "nt":
            parent_descriptor = _open_directory_fd(path.parent)
            descriptor = -1
            try:
                flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                descriptor = os.open(path.name, flags, 0o600, dir_fd=parent_descriptor)
                _validate_open_file(descriptor, path)
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
                os.close(parent_descriptor)
            return

        directory_handles = _windows_hold_directory_chain(path.parent)
        descriptor = -1
        try:
            path = safe_file_path(path, workspace)
            descriptor = _windows_open_regular_file(path, read=True, write=True, create=True)
            opened = _validate_open_file(descriptor, path)
            if not os.path.samestat(opened, os.stat(path, follow_symlinks=False)):
                raise ConfigError("unsafe_configured_path", "Lock file changed while it was being opened.", {"path": str(path)})
            if opened.st_size == 0:
                os.write(descriptor, b"0")
            import msvcrt

            # LK_LOCK gives up after ~10 seconds; keep retrying so the Windows
            # branch blocks like the POSIX flock(LOCK_EX) branch does.
            while True:
                os.lseek(descriptor, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
                    break
                except OSError as error:
                    if error.errno not in {errno.EACCES, errno.EDEADLK}:
                        raise
            try:
                yield
            finally:
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            _close_windows_handles(directory_handles)


def _windows_hold_directory_chain(directory: Path, *, create: bool = False) -> list[int]:
    import ctypes
    from ctypes import wintypes

    class ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    get_info = kernel32.GetFileInformationByHandle
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(ByHandleFileInformation)]
    get_info.restype = wintypes.BOOL
    invalid_handle = ctypes.c_void_p(-1).value
    file_read_attributes = 0x80
    file_list_directory = 0x1
    file_share_read_write = 0x1 | 0x2
    open_existing = 3
    file_flag_open_reparse_point = 0x00200000
    file_flag_backup_semantics = 0x02000000
    file_attribute_directory = 0x10
    file_attribute_reparse_point = 0x400

    path = absolute_without_symlinks(directory)
    current = Path(path.anchor)
    components = [current]
    for part in path.parts[1:]:
        current /= part
        components.append(current)

    handles: list[int] = []
    try:
        for component in components:
            if create and not component.exists():
                component.mkdir(exist_ok=True)
            # FILE_LIST_DIRECTORY participates in sharing checks, so this handle
            # blocks renames of the component while coexisting with other holders;
            # attributes-only handles are excluded from sharing and cannot pin.
            handle = create_file(
                str(component),
                file_list_directory | file_read_attributes,
                file_share_read_write,
                None,
                open_existing,
                file_flag_open_reparse_point | file_flag_backup_semantics,
                None,
            )
            if handle == invalid_handle:
                error_code = ctypes.get_last_error()  # type: ignore[attr-defined]
                if error_code != 5:
                    raise ctypes.WinError(error_code)  # type: ignore[attr-defined]
                handle = create_file(
                    str(component),
                    file_read_attributes,
                    file_share_read_write,
                    None,
                    open_existing,
                    file_flag_open_reparse_point | file_flag_backup_semantics,
                    None,
                )
                if handle == invalid_handle:
                    raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
            numeric_handle = int(handle)
            handles.append(numeric_handle)
            info = ByHandleFileInformation()
            if not get_info(handle, ctypes.byref(info)):
                raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
            if info.dwFileAttributes & file_attribute_reparse_point or not info.dwFileAttributes & file_attribute_directory:
                raise ConfigError("unsafe_configured_path", "Configured path contains a Windows reparse point.", {"path": str(component)})
        return handles
    except BaseException:
        _close_windows_handles(handles)
        raise


def _close_windows_handles(handles: list[int]) -> None:
    if not handles:
        return
    import ctypes
    from ctypes import wintypes

    close_handle = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle  # type: ignore[attr-defined]
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    for handle in reversed(handles):
        close_handle(handle)


def _windows_open_regular_file(
    path: Path,
    *,
    read: bool = False,
    write: bool = False,
    create: bool = False,
    append: bool = False,
) -> int:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    get_file_type = kernel32.GetFileType
    get_file_type.argtypes = [wintypes.HANDLE]
    get_file_type.restype = wintypes.DWORD
    get_info = kernel32.GetFileInformationByHandle
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(ByHandleFileInformation)]
    get_info.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    access = (0x80000000 if read else 0) | (0x40000000 if write else 0)
    handle = create_file(
        str(path),
        access,
        0x1 | 0x2,
        None,
        4 if create else 3,
        0x80 | 0x00200000,
        None,
    )
    invalid_handle = ctypes.c_void_p(-1).value
    if handle == invalid_handle:
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    try:
        information = ByHandleFileInformation()
        if get_file_type(handle) != 0x1 or not get_info(handle, ctypes.byref(information)):
            raise ConfigError("unsafe_configured_path", "Configured file is not a disk file.", {"path": str(path)})
        if information.dwFileAttributes & (0x10 | 0x400) or information.nNumberOfLinks != 1:
            raise ConfigError("unsafe_configured_path", "Configured file must be a single-link regular file without reparse points.", {"path": str(path)})
        descriptor_flags = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
        descriptor_flags |= os.O_RDWR if read and write else os.O_WRONLY if write else os.O_RDONLY
        if append:
            descriptor_flags |= os.O_APPEND
        descriptor = msvcrt.open_osfhandle(int(handle), descriptor_flags)  # type: ignore[attr-defined]
        handle = invalid_handle
        return descriptor
    finally:
        if handle != invalid_handle:
            close_handle(handle)


def _validate_open_file(descriptor: int, path: Path) -> os.stat_result:
    opened = os.fstat(descriptor)
    if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
        raise ConfigError(
            "unsafe_configured_path",
            "Configured file must be a single-link regular file.",
            {"path": str(path)},
        )
    return opened


@contextmanager
def safe_open_binary(file_path: str | Path, *, workspace: str | Path | None = None) -> Iterator[BinaryIO]:
    path = _validated_absolute_file_path(file_path, workspace)
    # Above the platform branch, because that branch is where the answer used to
    # come from: the Windows half asks this rule through ``safe_file_path`` and
    # the POSIX half asked nothing like it, so the mandatory read of a present
    # file under a redirected parent refused on one platform and handed back its
    # bytes on the other (#370). This is the one function every mandatory read
    # goes through, so stating the rule once here is what makes the answer one
    # answer rather than two that happen to agree.
    #
    # ``refuse_redirected_parent`` rather than hoisting ``safe_file_path`` into
    # the POSIX branch, which would look like the same fix and is not: it would
    # carry the lstat type and link-count pre-check across as well, and that
    # check answers a bad chain with one sentence about an *output* file, where
    # the walk below names the component that stopped it. Artifact validation is
    # a read, and it reaches this path with ``workspace=`` set, so that sentence
    # would name neither the file it is about nor what is wrong with it.
    refuse_redirected_parent(path)
    if os.name != "nt":
        parent_descriptor = _open_directory_fd(path.parent)
        descriptor = -1
        try:
            flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            try:
                descriptor = os.open(path.name, flags, dir_fd=parent_descriptor)
            except OSError as error:
                _raise_unsafe_path_error(error, path)
                raise
            opened = _validate_open_file(descriptor, path)
            current = os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
            if not os.path.samestat(opened, current):
                raise ConfigError("unsafe_configured_path", "Configured file changed while it was being opened.", {"path": str(path)})
            with os.fdopen(descriptor, "rb") as handle:
                descriptor = -1
                yield handle
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            os.close(parent_descriptor)
        return

    directory_handles = _windows_hold_directory_chain(path.parent)
    descriptor = -1
    try:
        path = safe_file_path(path, workspace)
        descriptor = _windows_open_regular_file(path, read=True)
        opened = _validate_open_file(descriptor, path)
        current = os.stat(path, follow_symlinks=False)
        if not os.path.samestat(opened, current) or path.parent.resolve() != path.parent:
            raise ConfigError("unsafe_configured_path", "Configured file changed while it was being opened.", {"path": str(path)})
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            yield handle
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        _close_windows_handles(directory_handles)


def safe_read_bytes(file_path: str | Path, *, workspace: str | Path | None = None) -> bytes:
    with safe_open_binary(file_path, workspace=workspace) as handle:
        return handle.read()


def safe_read_text(
    file_path: str | Path,
    *,
    encoding: str = "utf-8",
    workspace: str | Path | None = None,
) -> str:
    return safe_read_bytes(file_path, workspace=workspace).decode(encoding)


# Windows refuses a rename onto a name another handle holds open (`winerror` 5,
# under every share mode) and a rename of a source another handle holds without
# delete sharing (`winerror` 32), both recorded on NTFS. The holders that cause it
# on a bench are short-lived: another process reading the report, an agent's own
# file read, a virus scanner or the indexer looking at a file that just changed.
# One such refusal failed a report write, and a failed report write quarantines
# the bench, so the two are retried for this long before the refusal is raised
# as Windows gave it. A refusal that outlasts the budget, such as a real access
# denial, is the failure it always was, only later.
WINDOWS_REPLACE_RETRY_BUDGET_S = 2.0
WINDOWS_REPLACE_RETRY_WINERRORS = frozenset({5, 32})


def _windows_replace(source: Path, destination: Path) -> None:
    deadline = time.monotonic() + WINDOWS_REPLACE_RETRY_BUDGET_S
    delay = 0.005
    while True:
        try:
            os.replace(source, destination)
            return
        except PermissionError as error:
            remaining = deadline - time.monotonic()
            if getattr(error, "winerror", None) not in WINDOWS_REPLACE_RETRY_WINERRORS or remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.1)


_FSYNC_SKIPPED: ContextVar[bool] = ContextVar("fsync_skipped", default=False)


@contextmanager
def without_fsync() -> Iterator[None]:
    """In this block, `atomic_write_bytes` and `safe_append_text` do not wait for the disk (#1230).

    The path checks, the locks and the atomic rename stay. What is written
    outlives this process, but a power loss can still take it. So whoever
    enters this block syncs the files afterwards (`open_for_sync`), or writes
    something a power loss may take."""
    token = _FSYNC_SKIPPED.set(True)
    try:
        yield
    finally:
        _FSYNC_SKIPPED.reset(token)


def _fsync(descriptor: int) -> None:
    if not _FSYNC_SKIPPED.get():
        os.fsync(descriptor)


def open_for_sync(file_path: str | Path) -> int:
    """Open an existing file for the fsync its writer skipped. The caller closes the descriptor.

    Checked like the append that wrote it, and under none of its locks: the
    fsync may take seconds, and the next append must not wait for it. Read-only
    on POSIX, so a file that no longer takes lines fails at the append and not
    here. Windows flushes only a handle that may write."""
    path = _validated_absolute_file_path(file_path)
    refuse_redirected_parent(path)
    if os.name != "nt":
        parent_descriptor = _open_directory_fd(path.parent)
        try:
            flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            try:
                descriptor = os.open(path.name, flags, dir_fd=parent_descriptor)
            except OSError as error:
                _raise_unsafe_path_error(error, path)
                raise
        finally:
            os.close(parent_descriptor)
    else:
        directory_handles = _windows_hold_directory_chain(path.parent)
        try:
            descriptor = _windows_open_regular_file(safe_file_path(path), write=True)
        finally:
            _close_windows_handles(directory_handles)
    try:
        _validate_open_file(descriptor, path)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def open_directory_for_sync(directory: str | Path) -> int:
    """Open a directory for the fsync that puts a rename in it on the disk. POSIX only; the caller closes the descriptor."""
    return _open_directory_fd(Path(directory))


def atomic_write_bytes(
    file_path: str | Path,
    data: bytes,
    *,
    workspace: str | Path | None = None,
    mode: int | None = None,
) -> None:
    path = _validated_absolute_file_path(file_path, workspace)
    # The rule the mandatory read asks, asked by the raw writer for the same
    # reason and in the same place: the Windows branch reaches it through
    # ``safe_file_path`` and the POSIX branch never asked resolve-identity at
    # all, so a raw write under a redirected parent landed on POSIX and was
    # refused on Windows (#370).
    #
    # A write is the half that can least afford to differ. The bytes go into the
    # tree the name resolves into, every read of the spelling that wrote them is
    # refused, and the caller is told the file is where it asked for it. Asked
    # before the lock as well as before the branch, because a refused path has
    # nothing to serialize against.
    refuse_redirected_parent(path)
    with _path_lock(path):
        if os.name != "nt":
            parent_descriptor = _open_directory_fd(path.parent)
            temporary_name = f".agentic-hil-write-{secrets.token_hex(16)}"
            descriptor = -1
            try:
                try:
                    current = os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
                except FileNotFoundError:
                    current = None
                if current is not None and (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1):
                    raise ConfigError("unsafe_configured_path", "Output file must be a single-link regular file.", {"path": str(path)})
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
                descriptor = os.open(temporary_name, flags, 0o600 if mode is None else mode, dir_fd=parent_descriptor)
                if mode is not None:
                    # Set, not left to the umask: a file shared through a group
                    # directory is no use to the group without its bits (#777).
                    os.fchmod(descriptor, mode)
                with os.fdopen(descriptor, "wb") as handle:
                    descriptor = -1
                    handle.write(data)
                    handle.flush()
                    _fsync(handle.fileno())
                os.replace(temporary_name, path.name, src_dir_fd=parent_descriptor, dst_dir_fd=parent_descriptor)
                _fsync(parent_descriptor)
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
                with suppress(FileNotFoundError):
                    os.unlink(temporary_name, dir_fd=parent_descriptor)
                os.close(parent_descriptor)
            return

        directory_handles = _windows_hold_directory_chain(path.parent)
        try:
            path = safe_file_path(path, workspace)
            descriptor, temporary_name = tempfile.mkstemp(prefix=".agentic-hil-write-", dir=path.parent)
            temporary_path = Path(temporary_name)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    _fsync(handle.fileno())
                _windows_replace(temporary_path, path)
            finally:
                if temporary_path.exists():
                    temporary_path.unlink()
        finally:
            _close_windows_handles(directory_handles)


def atomic_write_text(
    file_path: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
    workspace: str | Path | None = None,
    mode: int | None = None,
) -> None:
    atomic_write_bytes(file_path, text.encode(encoding), workspace=workspace, mode=mode)


def safe_append_text(file_path: str | Path, text: str, *, encoding: str = "utf-8") -> None:
    path = _validated_absolute_file_path(file_path)
    data = text.encode(encoding)
    # The append is a write, and a write is the half that can least afford to
    # differ: the Windows branch asks this rule through ``safe_file_path`` and the
    # POSIX branch opens the named file directly, so an audit line appended under a
    # redirected parent landed on POSIX and was refused on Windows. The bytes would
    # go into the tree the name resolves into while every read back through the
    # spelling that wrote them is refused, which is exactly the audit-ledger case
    # this function exists for, so it is refused before either branch, completing
    # the raw-write contract #370 settled at the read and the atomic writer.
    refuse_redirected_parent(path)
    with _path_lock(path):
        if os.name != "nt":
            parent_descriptor = _open_directory_fd(path.parent)
            try:
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                try:
                    descriptor = os.open(path.name, flags, 0o600, dir_fd=parent_descriptor)
                except OSError as error:
                    _raise_unsafe_path_error(error, path)
                    raise
            finally:
                os.close(parent_descriptor)
            try:
                _validate_open_file(descriptor, path)
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX)
                _write_all(descriptor, data)
                _fsync(descriptor)
            finally:
                os.close(descriptor)
            return

        directory_handles = _windows_hold_directory_chain(path.parent)
        try:
            path = safe_file_path(path)
            lock_path = path.with_name(f".{path.name}.lock")
            safe_file_path(lock_path)
            lock_descriptor = _windows_open_regular_file(lock_path, read=True, write=True, create=True)
            try:
                lock_stat = _validate_open_file(lock_descriptor, lock_path)
                if not os.path.samestat(lock_stat, os.stat(lock_path, follow_symlinks=False)):
                    raise ConfigError("unsafe_configured_path", "Append lock changed while it was being opened.", {"path": str(lock_path)})
                if os.fstat(lock_descriptor).st_size == 0:
                    os.write(lock_descriptor, b"0")
                os.lseek(lock_descriptor, 0, os.SEEK_SET)
                import msvcrt

                msvcrt.locking(lock_descriptor, msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
                descriptor = _windows_open_regular_file(path, write=True, create=True, append=True)
                try:
                    opened = _validate_open_file(descriptor, path)
                    current = os.stat(path, follow_symlinks=False)
                    if not os.path.samestat(opened, current):
                        raise ConfigError("unsafe_configured_path", "Append target changed while it was being opened.", {"path": str(path)})
                    _write_all(descriptor, data)
                    _fsync(descriptor)
                finally:
                    os.close(descriptor)
                    os.lseek(lock_descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(lock_descriptor, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            finally:
                os.close(lock_descriptor)
        finally:
            _close_windows_handles(directory_handles)


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("File write made no progress.")
        view = view[written:]


def safe_write_text(
    config: AgenticHILConfig,
    file_path: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
) -> None:
    atomic_write_text(file_path, text, encoding=encoding, workspace=config.work_dir)


def resolve_work_path(config: AgenticHILConfig, requested_path: str) -> str:
    requested = Path(requested_path)
    candidate = requested if requested.is_absolute() else Path(config.work_dir) / requested
    return str(candidate.resolve())


def display_path(config: AgenticHILConfig, requested_path: str) -> str:
    requested = Path(requested_path)
    if not requested.is_absolute():
        return to_posix(str(requested))
    try:
        return to_posix(str(requested.resolve().relative_to(Path(config.work_dir).resolve())))
    except ValueError:
        return str(requested_path)


def to_posix(value: str) -> str:
    return value.replace("\\", "/")


def raise_config_validation_error(error: Any, config_path: str | None = None, document: Any = None) -> None:
    from agentic_hil.power_supply import secret_bearing_fields

    details: JsonObject = {"field": schema_error_field(error)}
    if config_path is not None:
        details["path"] = config_path
    # A supply's serials are named by their field and never repeated: the value
    # of a malformed one is still the serial of a real unit.
    secret = details["field"] in secret_bearing_fields(document)

    if error.validator == "additionalProperties":
        raise_unknown_field_error(error, details, document)
    if error.validator == "enum":
        details["allowed_values"] = error.validator_value
        if not secret:
            add_scalar_schema_value(details, error.instance)
        raise ConfigError("config_invalid", f"{details['field']} has an unsupported value.", details) from error
    if error.validator == "type":
        details["expected_type"] = error.validator_value
        if not secret:
            add_scalar_schema_value(details, error.instance)
        raise ConfigError("config_invalid", f"{details['field']} has the wrong type.", details) from error

    details["validator"] = error.validator
    details["schema_error"] = "Value does not satisfy the Agentic HIL configuration schema."
    if not secret:
        add_scalar_schema_value(details, error.instance)
    raise ConfigError("config_invalid", "Agentic HIL configuration failed schema validation.", details) from error


def raise_unknown_field_error(error: Any, details: JsonObject, document: Any = None) -> NoReturn:
    """Refuse the keys this schema does not define, and say which they are.

    The refusal used to name the container the keys sat under and the thirteen
    keys that were allowed there, and never the keys it had thrown out, which is
    the one thing an operator needs in order to find them in their own file. It
    reads as "you mistyped something" either way, and on the bench that reported
    this the truth was the other cause: a newer Agentic HIL had written the file
    and the installation reading it had not caught up. So a refusal that can tell
    which cause it is looking at says so, and names the upgrade as the next step
    rather than leaving an operator to hunt for a typo that is not there.

    Which release wrote the file is read out of the file. `provenance.
    agentic_hil_version` is written on generation and is the only record of it
    that travels with the document. `FIELDS_INTRODUCED_IN` cannot answer the
    question on its own and never could: a build only knows the fields it has,
    so a key a later release adds is a key this table has no entry for, and the
    branch it guarded was unreachable on every shipped build. It stays as a
    refinement for a file with no provenance at all, where a key the table does
    know is still evidence of the same thing.

    The strictness does not move. An unknown key still stops the load on both
    branches: a configuration read past in silence is a policy nobody wrote being
    enforced, and a file from a newer release is exactly a file whose meaning this
    code does not know.
    """
    rejected = unexpected_property_names(error.message)
    if rejected:
        details["rejected_fields"] = rejected
    details["allowed_fields"] = sorted((error.schema.get("properties") or {}).keys())
    parts = [str(part) for part in error.absolute_path]
    where = f"under {format_document_path(list(error.absolute_path))}" if parts else "at the top level of the file"
    wrote_it = recorded_writing_release(document)
    introduced = fields_from_a_newer_release(config_container_key(parts), rejected) if not wrote_it else {}
    newest = wrote_it or (max(introduced.values(), key=release_order) if introduced else "")
    if newest and release_order(newest) > release_order(__version__):
        if introduced:
            details["fields_introduced_in"] = introduced
        details["written_by_release"] = newest
        details["installed_version"] = __version__
        details["next_step"] = "Run `agentic-hil upgrade` on this machine, then start Agentic HIL again."
        arrived = (
            f"{name_fields(rejected)} {where} arrived in {newest}"
            if introduced
            else f"it records {newest} as the release that wrote it, and it carries {name_fields(rejected)} {where}"
        )
        summary = f"This configuration was written by a newer Agentic HIL than this one: {arrived}, and this installation is {__version__}."
        raise ConfigError("config_invalid", summary, details) from error
    if not rejected:
        # The validator named no key, which leaves the sentence this always was.
        # A container named with no keys beside it would read as the container
        # being the unknown thing.
        raise ConfigError("config_invalid", "Unknown Agentic HIL configuration field.", details) from error
    noun = "field" if len(rejected) == 1 else "fields"
    raise ConfigError("config_invalid", f"Unknown Agentic HIL configuration {noun} {name_fields(rejected)} {where}.", details) from error


def name_fields(fields: list[str]) -> str:
    """A list of keys as a person reads it, with the last one joined by `and`."""
    quoted = [f"`{field}`" for field in fields]
    if len(quoted) < 2:
        return "".join(quoted)
    return ", ".join(quoted[:-1]) + f" and {quoted[-1]}"


def unexpected_property_names(message: str) -> list[str]:
    """The keys jsonschema names in an `additionalProperties` message.

    Read off the message because that is where the validator puts them: the
    error carries the schema and the instance, and the difference between them
    is computed only for this sentence. One key is quoted and "was unexpected";
    several are quoted, comma separated, and "were unexpected", which is why
    reading only the singular form left every multi-key refusal naming nothing.
    Sorted rather than left in the file's own order, so one document produces one
    refusal whatever order the keys were written in.
    """
    match = re.match(r"^Additional properties are not allowed \((.+) (?:was|were) unexpected\)$", message)
    if match is None:
        return []
    return sorted({single or double for single, double in re.findall(r"'([^']*)'|\"([^\"]*)\"", match.group(1))})


def config_container_key(parts: list[str]) -> str:
    """Where a container sits in the schema, with the bench's own names taken out.

    `debuggers.dut` and `debuggers.board_b` are one place in the schema and one
    line in the release table; the entry name belongs to whoever wrote the file.
    Collapsing it here rather than in the table is what keeps the table a record
    of the schema instead of a list of names a bench happens to use.
    """
    named = list(parts)
    if len(named) > 1 and named[0] in CONFIG_NAMED_SECTIONS:
        named[1] = "*"
    return format_field_path(named)


def recorded_writing_release(document: Any) -> str:
    """The release the file says wrote it, or empty where it says nothing.

    `provenance.agentic_hil_version` is stamped on generation and is the one
    record of the writing release that travels with the document, so it is the
    only thing that can tell a file from a *later* release apart from a
    misspelling. The table of field additions cannot: a build knows only the
    fields it has, so the keys a later release adds are exactly the keys no entry
    exists for, and the branch reading the table for this was unreachable on
    every shipped build.

    Informational elsewhere and informational here: it grants nothing, changes no
    permission and decides only which of two sentences an operator reads about a
    file that is being refused either way. A value that is not a release number
    is no answer at all.
    """
    if not isinstance(document, dict):
        return ""
    provenance = document.get("provenance")
    recorded = provenance.get("agentic_hil_version") if isinstance(provenance, dict) else None
    if not isinstance(recorded, str) or not release_order(recorded.strip()):
        return ""
    return recorded.strip()


def fields_from_a_newer_release(container: str, fields: list[str]) -> dict[str, str]:
    """`fields` with the release that added each, or empty unless all of them qualify.

    All of them, deliberately. The upgrade sentence is only true when nothing
    else is wrong with the section, and one misspelling next to three keys a
    later release added would make it a sentence that sends an operator away from
    the typo actually in their file. The general refusal names every rejected key
    in that case, which is what a person needs in order to see both.

    A refinement rather than the judgement: it is consulted only for a document
    with no `provenance.agentic_hil_version`, because a file that records which
    release wrote it has already answered the question this is guessing at.
    """
    known = FIELDS_INTRODUCED_IN.get(container, {})
    installed = release_order(__version__)
    introduced = {field: known[field] for field in fields if field in known and release_order(known[field]) > installed}
    return introduced if fields and len(introduced) == len(fields) else {}


def release_order(version: str) -> tuple[int, ...]:
    """A release string as the numbers that order it against another.

    The leading numeric components and nothing else, so `0.21.4.dev0` orders as
    `0.21.4`: a development build of a release is treated as having that
    release's fields, which is the direction that errs toward the general
    refusal rather than toward telling an operator their own file came from the
    future.
    """
    parts: list[int] = []
    for piece in version.split("."):
        digits = re.match(r"\d+", piece)
        if digits is None:
            break
        parts.append(int(digits.group(0)))
    return tuple(parts)


def add_scalar_schema_value(details: JsonObject, value: object) -> None:
    if isinstance(value, str):
        details["value"] = value[:128]
    elif isinstance(value, float) and not math.isfinite(value):
        details["value"] = "non-finite"
    elif isinstance(value, (int, float, bool)) or value is None:
        details["value"] = value


def reject_nonfinite_numbers(value: object, error_type: str, path: str | None = None, parts: list[str | int] | None = None) -> None:
    field_parts = parts or []
    if isinstance(value, float) and not math.isfinite(value):
        details: JsonObject = {"field": format_document_path(field_parts), "value": "non-finite"}
        if path is not None:
            details["path"] = path
        raise ConfigError(error_type, "Configuration values must be finite numbers.", details)
    if isinstance(value, dict):
        for key, child in value.items():
            reject_nonfinite_numbers(child, error_type, path, [*field_parts, str(key)])
    elif isinstance(value, list):
        for index, child in enumerate(value):
            reject_nonfinite_numbers(child, error_type, path, [*field_parts, index])


def schema_error_field(error: Any) -> str:
    """The dotted key one refusal is about.

    A single unexpected key is part of the field path, because the field the
    refusal is about is that key. Several of them are not: there is no one field
    to name, so the path stops at the container they sat under and
    `rejected_fields` carries the keys themselves.
    """
    parts: list[str | int] = list(error.absolute_path)
    if error.validator == "additionalProperties":
        names = unexpected_property_names(error.message)
        if len(names) == 1:
            parts.append(names[0])
    return format_document_path(parts)


def format_field_path(parts: list[str]) -> str:
    result = ""
    for part in parts:
        if part.isdigit():
            result = f"{result}[{part}]" if result else f"[{part}]"
        else:
            result = f"{result}.{part}" if result else part
    return result or "$"


def format_document_path(parts: list[str | int]) -> str:
    """A path into a parsed document, with a list index and a mapping key told apart.

    A list index is written `[0]` and a mapping key `.key`, a key of digits
    included: a supply's channel `1` is `channels.1`, the key the file holds,
    and never an index into a list it does not have. Every key a configuration
    holds is text, because the loader refuses any other, so the two kinds of
    step cannot be confused."""
    result = ""
    for part in parts:
        if isinstance(part, int) and not isinstance(part, bool):
            result = f"{result}[{part}]"
        else:
            result = f"{result}.{part}" if result else str(part)
    return result or "$"


def target_config(raw: JsonObject) -> TargetConfig:
    return TargetConfig(name=str(raw.get("name", "unknown-target")), controller=str(raw.get("controller", "unknown-controller")))


def debugger_resource_identity(debugger: DebuggerConfig) -> str:
    # Mirror devices.DebuggerDevice.lock_key so config validation rejects exactly
    # the collisions the coordinator would (and OpenOCD would silently share).
    # It stays a mirror rather than a call because devices.py sits above this
    # module in the import graph; tests/test_devices.py asserts the two agree,
    # case included, so they cannot drift.
    if debugger.type == "esptool" and debugger.com_port is not None and debugger.com_port_config is not None:
        return com_port_resource_identity(debugger.com_port, debugger.com_port_config)
    if debugger.resource_id:
        return f"physical:{fold_hardware_id(debugger.resource_id)}"
    if debugger.probe_id:
        return f"probe:{fold_hardware_id(debugger.probe_id)}"
    if debugger.executable:
        # `probe-exe:`, not `probe:`: the executable is the one path-like
        # component, and it keeps its own prefix so `probe:` stays a hardware id
        # that folds identically raw or derived. See DebuggerDevice.lock_key.
        return f"probe-exe:{fold_device_path(debugger.executable)}"
    return f"probe:{fold_hardware_id(debugger.type)}"


def com_port_resource_identity(name: str, port: ComPortConfig) -> str:
    # Mirror devices.UartDevice.lock_key, for the one debugger whose identity is a
    # port's: an esptool entry holds exactly the keys of the `com_ports` entry it
    # names (devices.DebuggerDevice._port_device). The same parity test holds it.
    if port.resource_id:
        return f"physical:{fold_hardware_id(port.resource_id)}"
    if port.serial_number:
        return f"com:serial:{fold_hardware_id(port.serial_number)}"
    if com_port_is_unbound(port):
        return f"com:unbound:{fold_hardware_id(name)}"
    return f"com:{fold_device_path(port.device)}"


def resolve_esptool_ports(debuggers: dict[str, DebuggerConfig], com_ports: dict[str, ComPortConfig]) -> dict[str, DebuggerConfig]:
    """Every debugger, with each esptool entry carrying the port it names.

    An ESP32 board has no debug probe between the host and the chip. esptool
    opens the board's USB-UART bridge and talks to the ROM bootloader through
    it, so which board a flash reaches is decided by which serial line it
    opens, and the `com_ports` entry is where this configuration already says
    that: its `serial_number`, `vid` and `pid` are checked against the adapter
    behind the device name before anything is opened. Attaching that entry to
    the debugger keeps the board's identity in one place instead of a device
    path copied into a second section that would drift from the first.

    A name that matches no entry is a configuration that cannot say which board
    it flashes, and it is refused here rather than at the first flash."""
    resolved: dict[str, DebuggerConfig] = {}
    for name, debugger in debuggers.items():
        if debugger.type != "esptool":
            resolved[name] = debugger
            continue
        port = com_ports.get(debugger.com_port or "")
        if port is None:
            raise ConfigError(
                "config_invalid",
                f"debuggers.{name}.com_port names '{debugger.com_port}', and com_ports declares no entry of that name. "
                "An esptool debugger reaches its board through the serial line of a configured com_ports entry, whose "
                "serial_number, vid and pid say which board a flash reaches.",
                {"field": f"debuggers.{name}.com_port", "value": debugger.com_port, "allowed_values": sorted(com_ports)},
            )
        resolved[name] = replace(debugger, com_port_config=port)
    return resolved


DEBUGGER_TYPES = ("openocd", "stlink", "pyocd", "esptool", "picotool", "probe-rs")


def valid_probe_rs_value(value: str | None) -> bool:
    return bool(value and value.strip() and not value.lstrip().startswith(("-", "@")) and "\x00" not in value)


def named_debugger_config(name: str, value: Any, default_target: TargetConfig) -> DebuggerConfig:
    field = f"debuggers.{name}"
    raw = mapping(value, field)
    debugger_type = str(raw.get("type", "openocd"))
    if debugger_type not in DEBUGGER_TYPES:
        raise ConfigError(
            "config_invalid",
            "Unsupported debugger type.",
            {"field": f"{field}.type", "value": debugger_type, "allowed_values": list(DEBUGGER_TYPES)},
        )
    target: TargetConfig | None = None
    if raw.get("target") is not None:
        target_raw = mapping(raw.get("target"), f"{field}.target")
        target = TargetConfig(
            name=str(target_raw.get("name", default_target.name)),
            controller=str(target_raw.get("controller", default_target.controller)),
        )
    return debugger_config(raw, debugger_type, field, target)


def debugger_config(raw: JsonObject, debugger_type: str, field: str = "debugger", target: TargetConfig | None = None) -> DebuggerConfig:
    if debugger_type == "esptool":
        reject_esptool_probe_identity(raw, field)
    elif raw.get("com_port") is not None:
        # Refused rather than ignored: an entry that names a port and is driven
        # through a probe says two different things about which board it reaches,
        # and the one this server would act on is the one nobody reads.
        raise ConfigError(
            "config_invalid",
            f"{field}.com_port is set on a {debugger_type} debugger. Only an esptool debugger reaches its board "
            "through a com_ports entry; every other type is identified by its probe, so remove the key or set the "
            "type to esptool.",
            {"field": f"{field}.com_port", "value": str(raw.get("com_port"))[:128]},
        )
    executable = optional_string(raw.get("executable"))
    probe_id = optional_string(raw.get("probe_id"))
    target_type = optional_string(raw.get("target_type"))
    if debugger_type == "picotool":
        if probe_id is None or not probe_id.strip() or probe_id.startswith(("-", "@")):
            raise ConfigError("config_invalid", "Picotool requires a USB serial without a leading '-' or '@'.", {"field": f"{field}.probe_id"})
        if target_type is not None and target_type not in {"rp2040", "rp2350"}:
            raise ConfigError("config_invalid", "The picotool target_type must be rp2040 or rp2350.", {"field": f"{field}.target_type"})
        if executable is not None:
            executable = str(Path(executable))
    if debugger_type == "probe-rs":
        for key, value in (("probe_id", probe_id), ("target_type", target_type), ("executable", executable)):
            if key == "executable" and value is None:
                continue
            if not valid_probe_rs_value(value):
                raise ConfigError(
                    "config_invalid",
                    f"{field}.{key} must name a probe-rs value and cannot start with '-' or '@'.",
                    {"field": f"{field}.{key}"},
                )
    return DebuggerConfig(
        type=debugger_type,  # type: ignore[arg-type]
        executable=executable,
        probe_id=probe_id,
        target_type=esptool_chip(raw.get("target_type"), f"{field}.target_type") if debugger_type == "esptool" else target_type,
        interface=str(raw.get("interface", "SWD")),
        interface_cfg=str(raw.get("interface_cfg", "interface/stlink.cfg")),
        target_cfg=str(raw.get("target_cfg", "target/stm32f4x.cfg")),
        flash_address=optional_string(raw.get("flash_address")),
        timeout_s=positive_timeout_config(raw.get("timeout_s"), 60.0, f"{field}.timeout_s"),
        resource_id=optional_string(raw.get("resource_id")),
        connect_mode=debugger_connect_mode(raw.get("connect_mode"), debugger_type, f"{field}.connect_mode"),  # type: ignore[arg-type]
        permissions=debugger_permissions(mapping(raw.get("permissions"), f"{field}.permissions")),
        target=target,
        gdb_server_executable=optional_string(raw.get("gdb_server_executable")) if debugger_type == "stlink" else None,
        # Read by esptool alone; the other backends reach the board through a
        # probe of their own and never open the serial line for it.
        com_port=esptool_com_port(raw.get("com_port"), f"{field}.com_port") if debugger_type == "esptool" else None,
    )


# esptool's `--chip` names are lowercase letters and digits (`esp32`,
# `esp32s3`, `esp32c3`). Held to that shape at load rather than handed through:
# the value lands on esptool's command line, where a leading `@` names a file
# whose lines esptool splices into its arguments and a leading `-` is an option.
ESPTOOL_CHIP_PATTERN = re.compile(r"[a-z0-9]{1,32}")


def esptool_chip(value: object, field: str) -> str | None:
    """An esptool entry's `target_type`, as the chip name esptool's `--chip` takes.

    Unset leaves the choice to esptool (`--chip auto`), which reads the chip off
    the ROM bootloader; naming it makes a flash of the wrong family fail before
    anything is written instead of after."""
    if value is None:
        return None
    chip = str(value).lower()
    if ESPTOOL_CHIP_PATTERN.fullmatch(chip) is None:
        raise ConfigError(
            "config_invalid",
            f"{field} is '{str(value)[:64]}', which is not an esptool chip name. esptool names chips in lowercase "
            "letters and digits without separators (esp32, esp32s3, esp32c3); leave the key unset to let esptool "
            "detect the chip.",
            {"field": field, "value": str(value)[:128]},
        )
    return chip


def esptool_com_port(value: object, field: str) -> str:
    """The `com_ports` entry an esptool debugger names, which it cannot do without."""
    if value is None or not str(value):
        raise ConfigError(
            "config_invalid",
            f"{field} is required on an esptool debugger. esptool reaches the board through its USB-UART bridge, so "
            "the entry names the com_ports entry for that bridge, and that entry's serial_number, vid and pid say "
            "which board a flash reaches.",
            {"field": field},
        )
    return str(value)


def reject_esptool_probe_identity(raw: JsonObject, field: str) -> None:
    """Refuse the two identity keys an esptool entry takes from its port instead.

    There is no probe between the host and an ESP32, so a `probe_id` would name
    nothing esptool could be checked against, and a `resource_id` here would
    give the debugger a lock of its own beside the port's, which is exactly the
    pair that must stay one lock. Both belong on the `com_ports` entry."""
    for key in ("probe_id", "resource_id"):
        if raw.get(key) is not None:
            raise ConfigError(
                "config_invalid",
                f"{field}.{key} is set on an esptool debugger, which takes its identity from the com_ports entry it "
                "names. Remove it here; a serial number belongs in that entry's serial_number, and a shared "
                "resource_id in that entry's resource_id.",
                {"field": f"{field}.{key}", "debugger_type": "esptool"},
            )


# Which connect modes each backend can actually carry out, as opposed to which
# ones the schema spells. Every backend has `hotplug`, because that is the name
# for what each of them has always done: connect to the target as it is. For
# esptool that already includes a reset, because the ROM bootloader is entered
# through the board's DTR and RTS lines on every call.
# `under_reset` is available on ST-Link and probe-rs. A value that would be silently ignored is a
# refusal at load instead. That is the same rule `target_type` is *not* held to,
# and deliberately: an ignored `target_type` is a field the wrong backend reads,
# while an ignored `under_reset` is a bench that asked to stop erasing under a
# running core and was told nothing.
DEBUGGER_CONNECT_MODES: dict[str, tuple[str, ...]] = {
    "stlink": ("hotplug", "under_reset"),
    "openocd": ("hotplug",),
    "pyocd": ("hotplug",),
    "esptool": ("hotplug",),
    "picotool": ("hotplug",),
    "probe-rs": ("hotplug", "under_reset"),
}
DEFAULT_DEBUGGER_CONNECT_MODE = "hotplug"


def debugger_connect_mode(value: object, debugger_type: str, field: str) -> str:
    """`connect_mode` as this backend can honour it, or a refusal naming both.

    Unset is the default and is how every configuration written before this key
    existed reads, so nothing about those files changes. A value the schema does
    not spell never reaches here (the enum refuses it first, with
    `allowed_values`); what this adds is the per-backend half the schema cannot
    state without an `if`/`then` per backend, and the sentence that says where
    the same effect lives for the backend that refuses.
    """
    if value is None:
        return DEFAULT_DEBUGGER_CONNECT_MODE
    mode = str(value)
    allowed = DEBUGGER_CONNECT_MODES.get(debugger_type, (DEFAULT_DEBUGGER_CONNECT_MODE,))
    if mode not in allowed:
        raise ConfigError(
            "config_invalid",
            f"{field} is '{mode[:64]}', which the {debugger_type} backend cannot carry out, and a value it would ignore "
            "is refused rather than accepted. Connecting under reset is carried by STM32CubeProgrammer, so it needs "
            "`type: stlink`; OpenOCD takes the same effect from the scripts named by interface_cfg and target_cfg, "
            "this server sets nothing of the kind for pyOCD, and esptool resets the chip into its bootloader on every "
            "call already.",
            {"field": field, "value": mode[:128], "debugger_type": debugger_type, "allowed_values": list(allowed)},
        )
    return mode


def debugger_permissions(raw: JsonObject) -> DebuggerPermissions:
    return DebuggerPermissions(
        allow_probe=bool(raw.get("allow_probe", False)),
        allow_flash=bool(raw.get("allow_flash", False)),
        allow_reset=bool(raw.get("allow_reset", False)),
        allow_raw_debugger_commands=bool(raw.get("allow_raw_debugger_commands", False)),
        allow_mass_erase=bool(raw.get("allow_mass_erase", False)),
        allow_debug_execution=bool(raw.get("allow_debug_execution", False)),
    )


def io_permissions(raw: JsonObject) -> IoPermissions:
    return IoPermissions(allow_read=bool(raw.get("allow_read", False)), allow_write=bool(raw.get("allow_write", False)))


def project_permissions(raw: JsonObject) -> ProjectPermissions:
    return ProjectPermissions(
        allow_config_write=bool(raw.get("allow_config_write", False)),
        allow_config_description_write=bool(raw.get("allow_config_description_write", False)),
        allow_config_permissions_write=bool(raw.get("allow_config_permissions_write", False)),
        allow_recover=bool(raw.get("allow_recover", False)),
        allow_upgrade=bool(raw.get("allow_upgrade", False)),
    )


def debugger_access_enabled(debugger: DebuggerConfig) -> bool:
    return any([debugger.permissions.allow_probe, debugger.permissions.allow_flash, debugger.permissions.allow_reset])


@cache
def _skeleton_debugger() -> JsonObject:
    """The one `debuggers` entry the shipped skeleton writes, parsed once."""
    loaded = yaml.safe_load(DEFAULT_CONFIG_TEMPLATE)
    entries = loaded.get("debuggers") if isinstance(loaded, dict) else None
    entry = next((value for value in entries.values() if isinstance(value, dict)), {}) if isinstance(entries, dict) else {}
    return entry


def skeleton_debugger_scripts() -> tuple[str, str]:
    """The interface and target scripts the shipped skeleton names, in that order.

    Read off the skeleton rather than restated, so that bootstrap discovery
    reaches a board through the same two scripts the entry it is about to write
    will name. A second copy of the pair is the copy that goes on naming
    `target/stm32f4x.cfg` after the skeleton has moved on."""
    entry = _skeleton_debugger()
    return str(entry.get("interface_cfg") or "interface/stlink.cfg"), str(entry.get("target_cfg") or "target/stm32f4x.cfg")


def debugger_is_starter_entry(debugger: DebuggerConfig) -> bool:
    """Whether this is the shipped skeleton entry, untouched in every driving field.

    Asked before pinning, and the only entry pinning refuses to find a toolchain
    for. Type and both script names exactly as the skeleton writes them, and no
    executable named: nothing in it says which board this is or what runs it.
    Autodetecting `openocd` for it would make "drives nothing" and "is checked by
    nobody" two different sets on any host with OpenOCD installed, which is the
    hole this predicate closes.

    Untouched has to mean untouched, identity included. The predicate once asked
    only about the type, the two script names and the absent executable, and
    called an entry with `probe_id: "066AFF49..."` in it a starter, so a bench
    somebody had identified, on a host with OpenOCD on PATH, resolved no
    executable, took the disabled marker instead, and was skipped by `doctor` for
    looking untouched. An entry that names a board is not the shipped skeleton
    however its scripts read; it resolves its toolchain normally and its scripts
    are validated with everything else's, each for what it is: a search name
    OpenOCD will resolve, or a path that has to exist outside the workspace.

    An entry an operator has typed is outside this in the same way: `type:
    stlink` on the skeleton, the documented first edit of `init`, plug the board
    in, adopt, and its script fields are read by no backend at all.
    """
    skeleton = _skeleton_debugger()
    return (
        debugger.executable is None
        and debugger.type == skeleton.get("type")
        and debugger.interface_cfg == skeleton.get("interface_cfg")
        and debugger.target_cfg == skeleton.get("target_cfg")
        # Nothing that names which physical board this is, or what runs on it.
        # Each of these is a field only a person or an adoption fills in.
        and debugger.probe_id is None
        and debugger.resource_id is None
        and debugger.target_type is None
        and debugger.target is None
        and debugger.flash_address is None
    )


def debugger_is_placeholder(debugger: DebuggerConfig) -> bool:
    """Whether this entry has no toolchain behind it and so drives nothing.

    One rule, asked of the pinned entry: no executable named, or the marker
    pinning substituted because nothing resolved. That marker is what makes the
    answer survive pinning, which replaces an unresolved executable with a path
    under the configuration directory that deliberately does not exist.

    It has to be asked because a generation makes every permission true by
    default, bar the two the flash interlock refuses on. Two rules key on "this bench is meant to drive hardware": config
    load insists such an entry's toolchain resolves and, for OpenOCD, that its
    scripts are absolute files outside the workspace, and `doctor` probes it. A
    granted permission used to be a deliberate human edit and so a good signal
    for both; now it is what a generation writes, so the starter file would
    otherwise demand an installed toolchain the moment `init` produced it.

    The predicate used to answer "still holds both skeleton script names"
    instead, and that was wrong in the one direction that matters: an entry with
    a real OpenOCD executable behind it and those two relative names in it was
    exempted from script validation and skipped by `doctor` while
    `backends/openocd.py` passed exactly those names to a real program. Pinning
    OpenOCD's working directory to its own executable's directory keeps the
    workspace out of the search, but `OPENOCD_SCRIPTS` and the per-user script
    directories are still in it, so what ran was neither inert nor validated.
    An entry that can drive is now an entry that is checked, and an entry that is
    exempt is one nothing can drive.
    """
    return debugger.executable is None or executable_is_disabled(debugger.executable)


def debugger_can_reach_hardware(config: AgenticHILConfig, debugger: DebuggerConfig) -> bool:
    """Whether anything this configuration permits reaches this entry's board.

    The read model belongs in this answer, and leaving it out was the hole:
    `debugger_access_enabled` names the three mutation grants, but under version 2
    reading needs no grant at all, so an entry with all three false is still
    probed. Nothing was validated for it and `doctor` skipped it, while
    `probe_target` on it started a real debugger. Under version 1 the union is
    just the three grants again, which is what that model says."""
    return config.read_free or debugger_access_enabled(debugger)


def debugger_drives_hardware(config: AgenticHILConfig, debugger: DebuggerConfig) -> bool:
    """Whether this entry can reach a board: a toolchain behind it and a way in.

    The single answer config load and `doctor` share, so the set `doctor` checks
    stays exactly the set config load validated: for OpenOCD that means its
    scripts had to be absolute files outside the workspace. Asked of the pinned
    entry, because pinning is where an executable is resolved."""
    return debugger_can_reach_hardware(config, debugger) and not debugger_is_placeholder(debugger)


def debug_interface_config(raw: JsonObject) -> DebugInterfaceConfig:
    return DebugInterfaceConfig(
        gdb_executable=optional_string(raw.get("gdb_executable")),
        allowed_symbols=string_list(raw.get("allowed_symbols"), []),
        allow_all_symbols=bool(raw.get("allow_all_symbols", False)),
        max_dump_size_bytes=positive_integer_config(raw.get("max_dump_size_bytes"), 1024 * 1024, "debug.max_dump_size_bytes"),
    )


# One root that names ``workspace_root`` itself, so every directory under it is
# permitted. It needs no special case anywhere: it pins to the workspace and the
# ordinary containment comparison then matches every path inside it.
WHOLE_WORKSPACE_ARTIFACT_ROOT = "."
# What an omitted ``artifacts.allowed_roots`` has always meant, and still means.
# Generated configurations name WHOLE_WORKSPACE_ARTIFACT_ROOT explicitly rather
# than relying on this: changing what the *absence* of the key means would widen
# every existing file that never named it, and an update does not broaden what an
# operator set (decision 0018).
LEGACY_ARTIFACT_ROOTS = ["build"]


def artifacts_config(raw: JsonObject) -> ArtifactsConfig:
    return ArtifactsConfig(
        allowed_roots=string_list(raw.get("allowed_roots"), LEGACY_ARTIFACT_ROOTS),
        upload_directory=str(raw.get("upload_directory", ".agentic-hil/artifacts")),
        allowed_extensions=[item.lower() for item in string_list(raw.get("allowed_extensions"), [".elf", ".hex", ".bin"])],
        max_upload_size_mb=int(raw.get("max_upload_size_mb", 64)),
        allow_upload=bool(raw.get("allow_upload", False)),
    )


def com_port_config(name: str, value: Any) -> ComPortConfig:
    raw = mapping(value, f"com_ports.{name}")
    # Absent or null is an entry that names a port and no device yet: the empty
    # string is how that reaches the rest of the code, and `com_port_is_unbound`
    # is how it is asked about. `str(None)` used to make it the literal "None",
    # which is a device name nothing can open and nothing recognises as unset.
    device = raw.get("device")
    return ComPortConfig(
        device="" if device is None else str(device),
        baudrate=int(raw.get("baudrate", 115200)),
        timeout_s=float(raw.get("timeout_s", 0.1)),
        write_timeout_s=float(raw.get("write_timeout_s", 1.0)),
        encoding=str(raw.get("encoding", "utf-8")),
        max_buffer_bytes=int(raw.get("max_buffer_bytes", 65536)),
        max_write_bytes=int(raw.get("max_write_bytes", 4096)),
        assert_dtr=bool(raw.get("assert_dtr", True)),
        assert_rts=bool(raw.get("assert_rts", True)),
        serial_number=optional_string(raw.get("serial_number")),
        vid=usb_id_config(raw.get("vid"), f"com_ports.{name}.vid"),
        pid=usb_id_config(raw.get("pid"), f"com_ports.{name}.pid"),
        resource_id=optional_string(raw.get("resource_id")),
        identity_source=optional_string(raw.get("identity_source")),
        permissions=io_permissions(mapping(raw.get("permissions"), f"com_ports.{name}.permissions")),
    )


def can_filter_config(bus: str, share: str, index: int, value: Any) -> CanFilterConfig:
    raw = mapping(value, f"can_buses.{bus}.shares.{share}.filter[{index}]")
    identifier = int(raw.get("id", 0))
    mask = int(raw.get("mask", 0x7FF))
    if identifier < 0 or mask < 0:
        raise ConfigError(
            "config_invalid",
            "A CAN share filter identifier and mask must not be negative.",
            {"field": f"can_buses.{bus}.shares.{share}.filter[{index}]", "id": identifier, "mask": mask},
        )
    return CanFilterConfig(identifier=identifier, mask=mask, extended=bool(raw.get("extended", False)))


# Names a share may not carry. `configwrite.permission_surface` reads a mapping
# called `permissions` as a block of grants at any depth below an entry id, and
# `description_view` drops one; a share named `permissions` would have its own
# view read as a permission block and dropped from the description. The
# collision is refused where the name is read rather than repaired in two
# walkers that would then have to agree with each other.
RESERVED_SHARE_NAMES = ("permissions", "provenance")
# And the same argument for that walk's other name-driven arm. It reads any key
# beginning with `allow_` as a grant, and suppresses that reading only one level
# below a named section, where the schema says the keys are operator-chosen entry
# ids. A share name is operator-chosen too, but it sits two levels down, so
# `shares.allow_writes` would be collected as a grant whose value is the whole
# share mapping, and the ratchet would be comparing a subtree against a boolean.
# Teaching the walker about a third id level would be a second place that has to
# know the schema; refusing the name is one.
RESERVED_SHARE_NAME_PREFIX = "allow_"


def can_share_config(bus: str, name: str, value: Any) -> CanShareConfig:
    field_path = f"can_buses.{bus}.shares.{name}"
    if name in RESERVED_SHARE_NAMES or name.startswith(RESERVED_SHARE_NAME_PREFIX):
        raise ConfigError(
            "config_invalid",
            "A CAN share may not be named after a configuration block or a permission flag.",
            {
                "field": field_path,
                "value": name,
                "reserved_names": list(RESERVED_SHARE_NAMES),
                "reserved_name_prefix": RESERVED_SHARE_NAME_PREFIX,
            },
        )
    raw = mapping(value, field_path)
    filters_raw = raw.get("filter", [])
    if not isinstance(filters_raw, list):
        raise ConfigError("config_invalid", "A CAN share filter must be a list of acceptance terms.", {"field": f"{field_path}.filter"})
    max_frames = int(raw.get("max_frames", 1024))
    if max_frames < 1:
        raise ConfigError("config_invalid", "A CAN share frame budget must be at least one frame.", {"field": f"{field_path}.max_frames", "value": max_frames})
    return CanShareConfig(
        filters=tuple(can_filter_config(bus, name, index, item) for index, item in enumerate(filters_raw)),
        max_frames=max_frames,
        requires_listen_only=bool(raw.get("requires_listen_only", False)),
        permissions=io_permissions(mapping(raw.get("permissions"), f"{field_path}.permissions")),
    )


def can_bus_config(name: str, value: Any) -> CanBusConfig:
    raw = mapping(value, f"can_buses.{name}")
    adapter = str(raw.get("adapter", "peak"))
    if adapter not in {"peak", "socketcan", "process"}:
        raise ConfigError(
            "config_invalid",
            "Unsupported can_buses adapter.",
            {"field": f"can_buses.{name}.adapter", "value": adapter, "allowed_values": ["peak", "socketcan", "process"]},
        )
    enforcement = str(raw.get("listen_only_enforcement", "controller"))
    if enforcement not in {"controller", "service"}:
        raise ConfigError(
            "config_invalid",
            "Unsupported can_buses listen_only_enforcement.",
            {"field": f"can_buses.{name}.listen_only_enforcement", "value": enforcement, "allowed_values": ["controller", "service"]},
        )
    shares = {share: can_share_config(name, share, entry) for share, entry in mapping(raw.get("shares"), f"can_buses.{name}.shares").items()}
    fd = bool(raw.get("fd", False))
    return CanBusConfig(
        adapter=adapter,  # type: ignore[arg-type]
        channel=str(raw["channel"]),
        bitrate=int(raw.get("bitrate", 500000)),
        fd=fd,
        data_bitrate=None if raw.get("data_bitrate") is None else int(raw["data_bitrate"]),
        pcanbasic_dll=optional_string(raw.get("pcanbasic_dll")),
        executable=optional_string(raw.get("executable")),
        args=[],
        timeout_s=float(raw.get("timeout_s", 10.0)),
        poll_interval_ms=int(raw.get("poll_interval_ms", 10)),
        receive_own_messages=bool(raw.get("receive_own_messages", False)),
        listen_only=bool(raw.get("listen_only", False)),
        max_buffer_frames=int(raw.get("max_buffer_frames", 1024)),
        max_frame_data_bytes=int(raw.get("max_frame_data_bytes", 64 if fd else 8)),
        resource_id=optional_string(raw.get("resource_id")),
        permissions=io_permissions(mapping(raw.get("permissions"), f"can_buses.{name}.permissions")),
        listen_only_enforcement=enforcement,  # type: ignore[arg-type]
        shares=shares,
    )


def validation_config(raw: JsonObject) -> ValidationConfig:
    return ValidationConfig(
        require_existing_file=bool(raw.get("require_existing_file", True)),
        require_allowed_root=bool(raw.get("require_allowed_root", True)),
        require_allowed_extension=bool(raw.get("require_allowed_extension", True)),
        compute_sha256=bool(raw.get("compute_sha256", True)),
        inspect_known_formats=bool(raw.get("inspect_known_formats", True)),
    )


def reports_config(raw: JsonObject) -> ReportsConfig:
    return ReportsConfig(directory=str(raw.get("directory", ".agentic-hil/reports")))


def logs_config(raw: JsonObject) -> LogsConfig:
    return LogsConfig(directory=str(raw.get("directory", ".agentic-hil/logs")))


def recovery_config(raw: JsonObject) -> RecoveryConfig:
    # Whether the key was named is recorded, not just its value: a bench that
    # never chose a policy still gets the default, but machine recovery says so
    # in the audit the first time it acts physically under it.
    return RecoveryConfig(
        auto_recover=str(raw.get("auto_recover", RecoveryConfig.auto_recover)),
        max_attempts=int(raw.get("max_attempts", RecoveryConfig.max_attempts)),
        auto_recover_explicit="auto_recover" in raw,
    )


REMOVED_SECTIONS: dict[str, tuple[str, JsonObject]] = {
    "permissions": (
        "The top-level permissions block was removed. Declare permissions on the device they authorize.",
        {
            "allow_probe": "debuggers.<name>.permissions.allow_probe",
            "allow_flash": "debuggers.<name>.permissions.allow_flash",
            "allow_reset": "debuggers.<name>.permissions.allow_reset",
            "allow_raw_debugger_commands": "debuggers.<name>.permissions.allow_raw_debugger_commands",
            "allow_mass_erase": "debuggers.<name>.permissions.allow_mass_erase",
            "allow_com_read": "com_ports.<name>.permissions.allow_read",
            "allow_com_write": "com_ports.<name>.permissions.allow_write",
            "allow_can_read": "can_buses.<name>.permissions.allow_read",
            "allow_can_write": "can_buses.<name>.permissions.allow_write",
            "allow_adapter_read": "no replacement; test adapters are not supported in this release",
            "allow_adapter_write": "no replacement; test adapters are not supported in this release",
        },
    ),
    "debugger": (
        "The single top-level debugger block was removed. Every debug probe is now a named entry under debuggers.",
        {"debugger": "debuggers.<name> (pick any name; test plans and tool calls address the probe by it)"},
    ),
    "devices": (
        "The devices block was removed. Debug probes, COM ports, and CAN buses are addressed by their own names.",
        {
            "devices.<name>.debugger": "debuggers.<name> (the debugger name IS the routing key)",
            "devices.<name>.uart": "com_ports.<name> (test steps and tool calls name the port directly)",
            "devices.<name>.target": "debuggers.<name>.target",
        },
    ),
    "adapters": (
        "Test adapters are not supported in this release; the adapters block was removed.",
        {"adapters": "no replacement yet"},
    ),
}


# A top-level `permissions` block exists again, holding the grants that are not
# about a device. The refusal below therefore has to fire on the removed device
# grants inside it rather than on the section's name, or every file written after
# this release would be read as a pre-migration file. Every project-scoped grant
# the schema declares belongs in this set; a test compares the two, because a
# grant added to the schema and forgotten here would make every file that uses it
# unloadable with a migration error about a block from three releases ago.
SURVIVING_SECTION_KEYS = {"permissions": set(GENERATED_PROJECT_PERMISSIONS)}


def reject_removed_sections(raw: JsonObject, config_path: str) -> None:
    """Refuse config sections this release removed.

    Schema validation alone would only say the field is unknown. A permission or
    routing model is the last thing an operator should have to guess at, so name
    where each removed key went and fail closed rather than running a config
    whose grants and device bindings are no longer read by anything."""
    for section, (summary, migration) in REMOVED_SECTIONS.items():
        if section not in raw:
            continue
        surviving = SURVIVING_SECTION_KEYS.get(section)
        value = raw[section]
        if surviving is not None and isinstance(value, dict) and set(value) <= surviving:
            continue
        raise ConfigError("config_invalid", summary, {"path": config_path, "field": section, "migration": migration})


def configured_version(raw: JsonObject, config_path: str) -> int:
    """Which rules this file is read under.

    A file with no ``version:`` was written when reading needed a grant, and it
    keeps that meaning. Nothing infers a newer model from the absence of a key:
    that inference is exactly the silent widening this marker exists to stop, and
    it is why every version this project has ever written is still read here."""
    value = raw.get("version")
    if value is None:
        return LEGACY_CONFIG_VERSION
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("config_invalid", "version must be an integer.", {"path": config_path, "field": "version", "value": value})
    if value not in set(SUPPORTED_CONFIG_VERSIONS):
        supported = ", ".join(str(item) for item in SUPPORTED_CONFIG_VERSIONS)
        raise ConfigError(
            "config_invalid",
            f"Unsupported configuration version; this release reads versions {supported}.",
            {"path": config_path, "field": "version", "value": value, "supported_versions": list(SUPPORTED_CONFIG_VERSIONS)},
        )
    return value


# Top-level keys this release removed, and what a file that still carries one
# has to be told. Same argument as ``reject_removed_sections``: the schema would
# only say the key is unknown, and a key that used to select a security policy is
# the last thing to leave a reader guessing about.
REMOVED_KEYS: dict[str, tuple[str, JsonObject]] = {
    "windows_path_trust": (
        "windows_path_trust was removed together with the Windows ACL and POSIX mode path trust check it selected. "
        "No path is judged by who else on the machine could write it any more, so the key selects nothing.",
        {
            "removed": "The ancestor walk and the principal classification, on both platforms. A multi-user guarantee "
            "was never a requirement of this project, and the check could never hold one: the operator owns these "
            "objects and holds FullControl on them, so every ordinary process of that user could always rewrite them.",
            "instead": "Detection rather than prevention. `config_status` in every tool result reports whether the "
            "configuration on disk is still the one this server loaded, by SHA-256 of the exact bytes, and the audit "
            "trail records the digest an action ran under.",
            "unchanged": "state_root is still created and opened before it is used, symlinked path components are "
            "still refused, and the file-level deny rules `agentic-hil setup` writes into an agent's configuration are "
            "untouched.",
            "action": "Delete the key. Nothing replaces it.",
        },
    ),
}


def reject_removed_keys(raw: JsonObject, config_path: str) -> None:
    """Refuse a top-level key this release removed, by name.

    Ignoring it silently would leave an operator believing a policy is still
    being selected by a line that nothing reads. 0.8.0 is unreleased, so no file
    in the field carries this, which is exactly why the removal is free now."""
    for key, (summary, migration) in REMOVED_KEYS.items():
        if key in raw:
            raise ConfigError("config_invalid", summary, {"path": config_path, "field": key, "migration": migration})


def reject_empty_allowed_roots(raw: JsonObject, config_path: str) -> None:
    """Refuse an empty ``artifacts.allowed_roots``, because it reads both ways.

    An empty list is one obvious way to write "no restriction" and equally the
    obvious way to write "nothing at all". Here it has always meant the second
    (``debug.allowed_symbols: []`` denies every symbol), so a reader who writes it
    meaning the first gets the exact opposite in silence. There is one spelling
    for the whole workspace and this is not it; say so by name rather than let
    the two readings share a key."""
    artifacts = raw.get("artifacts")
    if not isinstance(artifacts, dict):
        return
    roots = artifacts.get("allowed_roots")
    if not isinstance(roots, list) or roots:
        return
    raise ConfigError(
        "config_invalid",
        "artifacts.allowed_roots must name at least one directory; an empty list is ambiguous.",
        {
            "path": config_path,
            "field": "artifacts.allowed_roots",
            "migration": {
                "whole_workspace": f'["{WHOLE_WORKSPACE_ARTIFACT_ROOT}"] permits every directory under workspace_root, recursively',
                "narrower": 'Name the directories firmware may be flashed from, for example ["build", "cmake-build-debug"]',
                "uploads_only": "Name artifacts.upload_directory to permit uploaded artifacts and nothing else",
            },
        },
    )


# The permission each section used to spell "may read", and where it went.
READ_PERMISSIONS = {
    "debuggers": "allow_probe",
    "com_ports": "allow_read",
    "can_buses": "allow_read",
}


def reject_read_permissions(raw: JsonObject, config_path: str, version: int) -> None:
    """Refuse a read permission in a version 2 file, by name.

    Version 2 has no read permission to set, so a file that still carries one is
    either half-migrated or written against the old model. Both are worth a
    refusal that names the key: silently ignoring it would leave an operator
    believing a flag still gates something."""
    if version < READ_FREE_CONFIG_VERSION:
        return
    for section, flag in READ_PERMISSIONS.items():
        entries = raw.get(section)
        if not isinstance(entries, dict):
            continue
        for name, value in entries.items():
            permissions = value.get("permissions") if isinstance(value, dict) else None
            if isinstance(permissions, dict) and flag in permissions:
                raise ConfigError(
                    "config_invalid",
                    f"Version {READ_FREE_CONFIG_VERSION} has no read permission: reading needs no grant, and exclusivity for the duration of a run replaced it. Remove this key.",
                    {
                        "path": config_path,
                        "field": f"{section}.{name}.permissions.{flag}",
                        "migration": {
                            "remove": f"{section}.<name>.permissions.{flag}",
                            "keep": "allow_flash, allow_reset, allow_write, allow_mass_erase and allow_raw_debugger_commands are unchanged; this migration touches the read permissions and nothing else",
                            "instead": "Declare the device in the test description; it is locked for the whole run, and a device the description does not name is refused.",
                        },
                    },
                )


# The command that fills a serial port entry's identity in from the attached
# adapter, written once so the refusal below, the schema and the documentation
# cannot come to name different commands.
ADOPT_HARDWARE_COMMAND = "agentic-hil adopt-hardware"
# The rule version 3 adds, in one sentence. Quoted verbatim by the refusal, so
# what a reader is told and what the loader does are the same text.
COM_PORT_IDENTITY_RULE = (
    f"Under version {IDENTIFIED_COM_PORT_CONFIG_VERSION} every com_ports entry must say which hardware it is. An entry carrying a "
    "`serial_number`, a `resource_id`, or a `/dev/serial/by-id/...` device name already does. An entry carrying none of "
    "those is identified by something the host reassigns, so it must declare what does identify it with "
    "`identity_source`: `vid_pid` (or `vid`/`pid`) for an adapter that publishes USB ids but no serial number, `device` "
    "for one that publishes neither."
)


def validate_com_port_identity_declarations(com_ports: dict[str, ComPortConfig], config_path: str) -> None:
    """Refuse an ``identity_source`` that does not describe the entry it is in.

    The key is a declaration, never a second source of truth: what actually
    identifies a port is decided by ``serial_number``, ``resource_id`` and
    ``vid``/``pid``, exactly as before, and this says out loud which of them the
    operator meant. So a declaration that disagrees with those keys is refused
    rather than believed: `identity_source: serial_number` on an entry with no
    serial would otherwise be a file that satisfies version 3's requirement by
    asserting something untrue, which is worse than the warning it replaces.

    Checked at every version. The key is new, so no configuration in the field
    carries one to be broken by this, and a declaration that is wrong is wrong
    under version 1 too."""
    for name, port in com_ports.items():
        declared = port.identity_source
        # An entry with no device yet has no identity to declare or contradict:
        # what identifies a port is settled once it is bound, and until then a
        # derived `device` would be a claim about a device name that is not
        # there. The check runs in full the moment `adopt-hardware` or an
        # operator names one.
        if declared is None or com_port_is_unbound(port):
            continue
        derived = com_port_identity_source(port)
        if declared == derived:
            continue
        raise ConfigError(
            "config_invalid",
            f"com_ports.{name}.identity_source says `{declared}`, but this entry is identified by `{derived}`. "
            "The declaration records which key carries the identity; it does not create one.",
            {
                "path": config_path,
                "field": f"com_ports.{name}.identity_source",
                "value": declared,
                "actual_identity_source": derived,
                "migration": {
                    "declare": f"Set com_ports.{name}.identity_source to `{derived}`, which is what this entry's keys say.",
                    "or_identify": f"Set the key you meant (`serial_number`, `resource_id`, or `vid` and `pid`), or run `{ADOPT_HARDWARE_COMMAND}` to fill it in from the attached adapter.",
                    "allowed_values": list(COM_PORT_IDENTITY_SOURCES),
                },
            },
        )


def reject_unidentified_com_ports(com_ports: dict[str, ComPortConfig], config_path: str, version: int) -> None:
    """Refuse a version 3 com_ports entry that names no hardware, by name.

    The requirement version 3 adds, and the only one. `serial_number`, `vid` and
    `pid` have shipped beside `device` for a while, `adopt-hardware` and `init`
    write them, and `doctor` warns about an entry carrying none of them, but a
    warning is not a property of the file, and a bench nobody runs `doctor` on
    keeps identifying a board by an enumeration order. Under version 3 it is a
    property of the file.

    Decidable from the document alone, which is what makes it a version rule
    rather than a host check. The loader cannot ask whether *this* adapter
    publishes a serial number: configurations are read on hosts with nothing
    attached, and a rule that needed the hardware present would refuse a bench for
    being unplugged. So the file carries the answer. An adapter that publishes a
    serial has it written down; one that publishes only USB ids says
    `identity_source: vid_pid`; one that publishes nothing says
    `identity_source: device`, which is a deliberate sentence somebody wrote
    rather than a key nobody filled in. `adopt-hardware` writes whichever of the
    three the attached adapter turns out to justify, so the declaration is
    ordinarily a record of what was read off the hardware and not a promise.

    Versions 1 and 2 are untouched: an entry with a bare `device:` loads there
    exactly as it always has, and moving a bench to version 3 is the operator's
    edit: the same shape as version 2's read-permission removal."""
    if version < IDENTIFIED_COM_PORT_CONFIG_VERSION:
        return
    for name, port in com_ports.items():
        # An entry with no device yet is not identified by an enumeration order,
        # because it is not identified by anything and cannot be opened at all.
        # Version 3's rule is about a name that can come to reach another board;
        # a port nothing can reach has no such name. It is asked the moment the
        # device is filled in, which is the point at which the answer exists.
        if com_port_carries_hardware_identity(port) or port.identity_source is not None or com_port_is_unbound(port):
            continue
        derived = com_port_identity_source(port)
        undeclared = (
            f"com_ports.{name} is identified by `{port.device}` alone, which is an enumeration order rather than a "
            "board: attaching a second adapter can hand this entry another one."
            if derived == "device"
            else (
                f"com_ports.{name} carries `{derived}` and no serial number, so it names a kind of adapter rather than "
                f"a unit and its lock still follows `{port.device}`, which is an enumeration order rather than a board."
            )
        )
        raise ConfigError(
            "config_invalid",
            f"{undeclared} {COM_PORT_IDENTITY_RULE}",
            {
                "path": config_path,
                "field": f"com_ports.{name}",
                "device": port.device,
                "actual_identity_source": derived,
                "config_version": version,
                "migration": {
                    "identify": (
                        f"Run `{ADOPT_HARDWARE_COMMAND}` with the board attached. It fills in `serial_number` and the "
                        "`vid`/`pid` of the adapter behind this port, and records `identity_source` when the adapter "
                        "publishes no serial number of its own."
                    ),
                    "order": (
                        f"That command loads this configuration, so run it while the file still says `version: "
                        f"{READ_FREE_CONFIG_VERSION}` and set `version: {IDENTIFIED_COM_PORT_CONFIG_VERSION}` afterwards: the same one-edit migration "
                        f"version {READ_FREE_CONFIG_VERSION} needed."
                    ),
                    "by_hand": (
                        f"Or declare it yourself: `com_ports.{name}.serial_number` for the adapter's USB serial, or "
                        f"`com_ports.{name}.identity_source: {derived}` to state deliberately that this is all this "
                        "port has."
                    ),
                    "stay": (
                        f"Or leave the file at `version: {READ_FREE_CONFIG_VERSION}`, where this entry loads exactly as it does today and "
                        "`agentic-hil doctor` reports the same identity as a warning."
                    ),
                    "allowed_values": list(COM_PORT_IDENTITY_SOURCES),
                },
            },
        )


def reject_bridge_args(raw: JsonObject, config_path: str) -> None:
    for section in ("can_buses",):
        entries = raw.get(section)
        if not isinstance(entries, dict):
            continue
        for name, value in entries.items():
            if isinstance(value, dict) and "args" in value:
                raise ConfigError(
                    "config_invalid",
                    "Process bridge args are not accepted across the trusted policy boundary. Pin an operator-controlled wrapper directly as executable.",
                    {"path": config_path, "field": f"{section}.{name}.args"},
                )


def mapping(value: Any, field_name: str) -> JsonObject:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError("config_invalid", f"{field_name} must be a mapping.", {"field": field_name})
    return value


def optional_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text or None


def string_list(value: Any, default_value: list[str]) -> list[str]:
    if value is None:
        return list(default_value)
    if not isinstance(value, list):
        raise ConfigError("config_invalid", "Configuration value must be a list.")
    return [str(item) for item in value]


def positive_integer_config(value: Any, default_value: int, field: str) -> int:
    parsed = int(value if value is not None else default_value)
    if parsed < 1:
        raise ConfigError("config_invalid", f"{field} must be a finite integer >= 1.", {"field": field, "value": value})
    return parsed


# A USB vendor or product id is a 16-bit number, and it has two spellings in the
# wild: pyserial hands out `1155`, while `lsusb`, the `hwid` string pyserial
# itself builds (`VID:PID=0483:374F`) and every vendor datasheet print `0483`.
# Both are accepted and both mean the same device, because the alternative is an
# operator transcribing hex into decimal by hand at exactly the moment they are
# writing down which board a write may reach.
#
# The rule is one line and has no middle: a number in the file is decimal (the
# spelling `adopt-hardware` writes), and a *quoted* value is hex, with or
# without the `0x` marker. A file therefore cannot say `0483` unquoted and mean
# 1155, and it does not have to: YAML would already read a leading zero as
# something else. Both normalise to the integer here, so nothing downstream sees
# two spellings, and refusals print the hex back (`types.format_usb_id`) so a
# value entered under the wrong rule is visible rather than merely wrong.
USB_ID_HEX = re.compile(r"^(?:0[xX])?[0-9A-Fa-f]{1,4}$")
USB_ID_MAX = 0xFFFF


def usb_id_config(value: Any, field: str) -> int | None:
    """One USB vendor or product id, in either spelling, as an integer."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if not USB_ID_HEX.match(text):
            raise ConfigError(
                "config_invalid",
                f"{field} is written as text, which is the hexadecimal spelling `lsusb` prints, so it must be one to "
                "four hex digits such as \"0483\" (a plain number is read as decimal instead).",
                {"field": field, "value": value},
            )
        return int(text, 16)
    # `bool` is an `int` in Python and `pid: true` is not a product id.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(
            "config_invalid",
            f"{field} must be a whole number (the decimal id pyserial reports) or the hexadecimal spelling in quotes.",
            {"field": field, "value": value},
        )
    if not 0 <= value <= USB_ID_MAX:
        raise ConfigError(
            "config_invalid",
            f"{field} must be a 16-bit USB id between 0 and {USB_ID_MAX}.",
            {"field": field, "value": value},
        )
    return value


def positive_timeout_config(value: Any, default_value: float, field: str) -> float:
    """A timeout the loader itself refuses at zero, not only the schema.

    The shipped schema says `exclusiveMinimum: 0`, and every documented load
    path validates against it, but the bound has to hold where the value is
    turned into the number a backend waits on, or it is a bound on the file
    rather than on the configuration. Zero is the case worth naming: it passes
    a `>= 0` check, reaches `communicate(timeout=...)` already expired, and
    reports hardware that never answered as a timeout."""
    parsed = float(value if value is not None else default_value)
    if math.isfinite(parsed) and parsed > 0:
        return parsed
    details: JsonObject = {"field": field}
    # Non-finite is echoed as a string, because this travels into a report that
    # is serialized with allow_nan=False.
    add_scalar_schema_value(details, value)
    raise ConfigError("config_invalid", f"{field} must be a number greater than 0.", details)
