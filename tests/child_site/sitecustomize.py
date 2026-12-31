"""Device-lock isolation and scripted backend subprocesses for the test suite.

tests/conftest.py puts this directory on the PYTHONPATH of the children the
suite starts, and names the root in AGENTIC_HIL_TEST_MACHINE_DEVICE_LOCK_ROOT,
so every child that inherits that environment takes its device locks where the
test process looks. The hooks apply when agentic_hil.bench or agentic_hil.process
is imported. A child that never imports the package is left alone.

It imports nothing from tests/. It is never named tests/sitecustomize.py, which
would sit on the path of children that bring their own sitecustomize.
"""

import importlib.abc
import os
import pathlib
import shutil
import sys

_VARIABLE = "AGENTIC_HIL_TEST_MACHINE_DEVICE_LOCK_ROOT"
_BENCH = "agentic_hil.bench"
_PROCESS = "agentic_hil.process"

_CAN_BRIDGE_SETTINGS = (
    "FAKE_CAN_BRIDGE_RX", "FAKE_CAN_BRIDGE_FAIL_READ", "FAKE_CAN_BRIDGE_FAIL_SEND",
    "FAKE_CAN_BRIDGE_TX_LOG", "FAKE_CAN_BRIDGE_EXIT_ON_CLOSE",
)
_HUNG_DEBUGGER_SETTINGS = ("AGENTIC_HIL_TEST_PID_FILE", "AGENTIC_HIL_TEST_DEBUGGER_HANG_S")
# The process-lock test's copied script imports tests/support.py.
_PICOTOOL_SETTINGS = ("PYTHONPATH",) + tuple(
    "AGENTIC_HIL_FAKE_PICOTOOL_" + name
    for name in (
        "LOG", "WATCH_SERIAL", "WATCH_PIDS", "BOARDS", "SERIAL", "STATE", "CHIP",
        "STATE_FILE", "DIALECT", "WAIT_RETRIES", "ABSOLUTE_FAMILY", "HANG_COMMAND",
        "HANG_SERIAL", "HANG_RELEASE", "RAW_COMMAND", "STDOUT", "STDERR", "EXIT",
        "VERSION", "MALFORMED_INFO_SERIAL",
    )
)
_SCRIPT_SETTINGS = {
    "fake_can_bridge.py": _CAN_BRIDGE_SETTINGS,
    "fake_debugger_transcript.py": tuple(
        "AGENTIC_HIL_FAKE_TRANSCRIPT_" + name for name in ("RECORDING", "STDOUT", "STDERR", "EXIT")
    ),
    "fake_esptool.py": tuple(
        "AGENTIC_HIL_FAKE_ESPTOOL_" + name
        for name in ("LOG", "VERSION", "VERSION_HANG", "SCENARIO", "STDOUT", "STDERR", "EXIT", "PORT_HANG_S", "CHIP")
    ),
    "fake_gdb.py": ("FAKE_GDB_BEHAVIOR",),
    "fake_openocd.py": tuple(
        "FAKE_OPENOCD_" + name
        for name in ("RECORD", "LISTEN_AFTER_S", "LINE_AFTER_S", "DECOY_LINES", "FLOOD_LINES", "VERSION_SWALLOWED")
    ),
    "fake_openocd_hung.py": _HUNG_DEBUGGER_SETTINGS,
    "hung_debugger.py": _HUNG_DEBUGGER_SETTINGS,  # Windows launcher in test_debugger_processes.py
    "fake_openocd_missing_cfg.py": ("AGENTIC_HIL_FAKE_OPENOCD_SCRIPTS",),
    "fake_openocd_recorded.py": tuple(
        "AGENTIC_HIL_FAKE_OPENOCD_" + name for name in ("ARGV_LOG", "VERSION", "ADAPTER_DRIVER", "CALL", "SCRATCH")
    ),
    "fake_picotool.py": _PICOTOOL_SETTINGS,
    "fake_probe_rs.py": tuple(
        "AGENTIC_HIL_FAKE_PROBE_RS_" + name
        for name in (
            "LOG", "VERSION", "ROWS", "RAW_COMMAND", "STDOUT", "STDERR", "EXIT", "HANG", "VERIFY_MISMATCH", "RAM_START",
        )
    ),
    "picotool.py": _PICOTOOL_SETTINGS,  # Copies used by test_picotool_backend.py
    "fake_pyocd.py": ("FAKE_PYOCD_GDBSERVER_EVENTS", "FAKE_PYOCD_GDBSERVER", "FAKE_PYOCD_GDBSERVER_RELEASE"),
    "fake_pyocd_halt_recorded.py": ("AGENTIC_HIL_FAKE_PYOCD_CORE_STATE",),
    "fake_pyocd_no_probe.py": tuple(
        "AGENTIC_HIL_FAKE_PYOCD_" + name for name in ("PROBES", "RELEASE", "HANGS_DESPITE_NO_WAIT")
    ),
    "fake_st_link_gdbserver.py": (
        "FAKE_ST_LINK_GDBSERVER_EVENTS", "FAKE_ST_LINK_GDBSERVER",
        "FAKE_ST_LINK_SHARED_PORT", "FAKE_ST_LINK_GDBSERVER_NEVER_READY",
    ),
    "fake_stlink_server.py": ("FAKE_STLINK_SERVER_PORT", "FAKE_STLINK_SERVER_EVENTS", "FAKE_STLINK_SERVER_SCENARIO"),
}


def is_native_probe_rs(command):
    return pathlib.Path(os.fsdecode(command)).name.lower() in {"probe-rs", "probe-rs.exe"}


def _without_host_probe_rs(command, *args, **kwargs):
    if is_native_probe_rs(command):
        return None
    return _system_which(command, *args, **kwargs)


_system_which = shutil.which


class BackendFixtureSubprocess:
    """Supply scripted settings to known test doubles after the product builds its environment."""

    def __init__(self, subprocess_module):
        self._subprocess = subprocess_module

    def __getattr__(self, name):
        return getattr(self._subprocess, name)

    def Popen(self, args, *positional, env=None, **options):
        program = options.get("executable", args[0] if isinstance(args, (list, tuple)) and args else args)
        if os.environ.get(_VARIABLE) and isinstance(program, (str, bytes, os.PathLike)) and is_native_probe_rs(program):
            raise AssertionError("Ordinary tests must use the probe-rs fixture")
        if (
            env is not None
            and os.environ.get(_VARIABLE)
            and isinstance(args, (list, tuple))
            and args
            and os.path.normcase(os.fsdecode(args[0])) == os.path.normcase(sys.executable)
        ):
            if list(args[1:3]) == ["-m", "agentic_hil.canbroker"]:
                # The broker must load the suite's lock redirect, then
                # pass the scripted CAN traffic to its own fake adapter.
                settings = (*_CAN_BRIDGE_SETTINGS, "PYTHONPATH", _VARIABLE)
            else:
                script = pathlib.Path(os.fsdecode(args[1])).name if len(args) > 1 else ""
                settings = _SCRIPT_SETTINGS.get(script, ())
            additions = {name: os.environ[name] for name in settings if name in os.environ and name not in env}
            if additions:
                env = {**env, **additions}
        return self._subprocess.Popen(args, *positional, env=env, **options)


class _LoadWithTestIsolation(importlib.abc.Loader):
    """Use the original loader, then install the applicable suite fixture."""

    def __init__(self, loader):
        self._loader = loader

    def create_module(self, spec):
        create = getattr(self._loader, "create_module", None)
        return create(spec) if create is not None else None

    def exec_module(self, module):
        self._loader.exec_module(module)
        if root := os.environ.get(_VARIABLE):
            if module.__name__ == _BENCH:
                module.MACHINE_DEVICE_LOCK_ROOT = pathlib.Path(root)
            else:
                module.subprocess = BackendFixtureSubprocess(module.subprocess)

    def __getattr__(self, name):
        if name == "_loader":
            raise AttributeError(name)
        return getattr(self._loader, name)


class _Finder(importlib.abc.MetaPathFinder):
    """Wrap the original loader for modules that launch children or take locks."""

    def find_spec(self, fullname, path, target=None):
        if fullname not in {_BENCH, _PROCESS} or not os.environ.get(_VARIABLE):
            return None
        for finder in sys.meta_path:
            if finder is self:
                continue
            find = getattr(finder, "find_spec", None)
            if find is None:
                continue
            try:
                spec = find(fullname, path, target)
            except Exception:
                continue
            if spec is not None:
                if spec.loader is not None:
                    spec.loader = _LoadWithTestIsolation(spec.loader)
                return spec
        return None


if __name__ == "sitecustomize" and os.environ.get(_VARIABLE):
    shutil.which = _without_host_probe_rs
    sys.meta_path.insert(0, _Finder())
