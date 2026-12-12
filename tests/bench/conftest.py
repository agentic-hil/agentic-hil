"""What the bench tier runs against: a probe, the board behind it, and nothing else.

This tier is the small remainder the container tier cannot cover. Everything
that needs only a real tool runs there, with the image it runs in published
beside it; what is left here is what needs a debug probe and the board it is
wired to, which is a machine somebody owns and keeps.

Nothing in this directory names a bench. There is no host, no user, no address,
no path under a home directory and no probe serial in any of these files, and no
assertion compares against one: what is asserted is the shape of an answer and
that the parts which identify hardware are present, never what they say. That is
not tidiness. These files are public, the machine is not, and a test that pinned
a serial would be a test that only passes on one bench anyway.

How a run reaches the bench:

* ``AGENTIC_HIL_BENCH=1`` says this is one. Without it every test here skips, so
  a developer's ``pytest``, the hosted matrix and the container image are
  unaffected. With it, the tier has one rule for what a setup step cannot find,
  and the rule has two halves. The probe and the board are strict: a hardware
  setup step that cannot be completed is a failure and not a skip, because the
  variable is the operator's statement that a probe and a board are attached,
  and a tier that skipped its way past a false one would report success having
  executed nothing on hardware. A missing host tool is not that. An executable
  the host provides (the cross compiler and the build tools ``firmware`` looks
  for, the cross debugger ``gdb`` resolves the way the product resolves it, any
  other host package) skips the tests that need it, with one sentence naming
  the executable and where it was looked for, and the rest still run: the
  variable says nothing about the host's toolchain, and a bench without one
  still has hardware worth measuring. Each check runs once per session, before
  any test that needs it reaches the probe, and pytest reports its skip once,
  with a count, at the line of the check.
* the run ends with a ``bench tier`` section that says, for the hardware tests,
  the build half and the debug half, whether each ran, was skipped and why, or
  was not selected, so a bench that skipped a half cannot be read as a full
  tier that passed. There is one probe, so the tier runs serially: the section
  is written by the process that ran the tests, and a run split across workers
  writes none.
* the CLI every command here runs is this checkout. The user site directory is
  left out of the child and this tree's ``src`` goes to the front of its import
  path, and the session fixture then asks the child where its ``agentic_hil``
  came from and refuses a bench where the answer is outside this tree. A regular
  install of the released product outranks an editable install of a checkout, so
  without that the gate would flash the board with the release and report the
  branch green.
* the project is this repository's own Nucleo-F446RE demo, copied into a
  temporary directory, built, and configured by ``agentic-hil init``, which is
  what reads the attached bench and binds the probe and the port it publishes.
  The operator's own configurations are never read and never written: the
  configuration root and the state root are redirected into that temporary
  directory, under both the POSIX names and the Windows ones, and the
  configuration ``init`` selects is checked against that root before any test
  runs.
* ``AGENTIC_HIL_BENCH_DEVICE_GROUPS=withheld`` says the groups the probe is
  opened through were withheld, which ``tools/bench_in_container.py
  --without-device-group`` does. Such a run carries one stage alone, the module
  marked ``without_device_group``, and every other run on a bench leaves that
  module out; both are deselections, never skips.
* ``AGENTIC_HIL_BENCH_USB_UART=<node>`` says a USB-UART adapter is wired to the
  board beside the probe's own port, and names the adapter's node, which
  ``tools/bench_in_container.py`` sets when it hands one in. The tests marked
  ``usb_uart`` drive the board over it; a bench run without it deselects them,
  with one line saying so, like the tests the package index leaves out.
* ``AGENTIC_HIL_BENCH_ESP32=<node>`` says an ESP32 development board is attached
  through its own USB-UART bridge, and names the bridge's node, which
  ``tools/bench_in_container.py --esp32`` sets when it hands one in. Only the
  ESP32 stage, ``esp32_recordings.py``, reads it. That stage is a module of its
  own, collected only where a run names it, and it fails rather than skips on a
  run that was handed no board.
* ``AGENTIC_HIL_BENCH_POWER_SUPPLY=<workspace>`` names a bench workspace whose
  authoritative configuration declares a power supply, its limits and the
  grants to set it. The tests marked ``power_supply`` drive that supply through
  the MCP server in that workspace; a bench run that names none, or names
  something that is no directory, deselects them with one line saying why.
* HOME is deliberately *not* redirected for the commands this tier runs. The
  machine-wide device locks live under it, and they are what keeps this run off
  a board another run is holding. A tier that isolated HOME would be a tier that
  could meet the nightly job on the board without either of them knowing it.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Generator, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from support import scaled_time_bound

# What says this run is on a bench. Set by the operator, or by the battery in
# `tools/bench_battery.py`, and by nothing that runs unattended.
BENCH_ENV = "AGENTIC_HIL_BENCH"

# What says this run withholds the groups the probe is opened through, and the
# mark of the one stage that runs there. Set by
# `tools/bench_in_container.py --without-device-group`, which copies the name
# and the value; a test keeps the copies one.
DEVICE_GROUPS_ENV = "AGENTIC_HIL_BENCH_DEVICE_GROUPS"
DEVICE_GROUPS_WITHHELD = "withheld"
WITHOUT_DEVICE_GROUP = "without_device_group"

# The package index `tools/bench/Dockerfile` builds into the bench image, and the
# mark of the tests that install the product from it. Where it is not, on a bench
# run directly or in any other image, those tests are deselected.
WHEELHOUSE = Path("/wheelhouse")
NEEDS_THE_WHEELHOUSE = "wheelhouse"
# The STM32CubeCLT tree a run was given, and the mark of the tests that drive the
# board through it: typed debug sessions on `type: stlink`, which run the
# ST-LINK_gdbserver that tree carries beside its STM32_Programmer_CLI. The bench
# image built with `tools/bench_in_container.py --cubeclt-archive` names its own;
# a bench run directly names one by hand. Where none is named, or what is named
# is no directory, those tests are deselected, and the run says why in one line.
CUBECLT_ENV = "AGENTIC_HIL_BENCH_CUBECLT"
CUBECLT = "cubeclt"
CUBECLT_LEFT_OUT = pytest.StashKey[str]()
# The bench workspace a run was given for a power supply, and the mark of the
# tests that drive it. The workspace is a project whose authoritative
# configuration the owner wrote, with the supply, its limits and its grants;
# the tests read that configuration and never write it. Where none is named, or
# what is named is no directory, those tests are deselected, and the run says
# why in one line.
POWER_SUPPLY_ENV = "AGENTIC_HIL_BENCH_POWER_SUPPLY"
POWER_SUPPLY = "power_supply"
POWER_SUPPLY_LEFT_OUT = pytest.StashKey[str]()
# The mark of a test that can make the in-circuit debugger remove its serial
# port and create it again (#620). A container started with fixed `--device`
# bindings keeps the node it was given, so every test after that one would fail
# on the binding. On a bench the hook below runs such a test after every other,
# so a re-enumeration fails it alone, under its own message.
REENUMERATES_THE_PROBE = "reenumerates_the_probe"
# What says a run is in the bench image, written by `tools/bench/Dockerfile`, and
# what an image built on another distribution says it is: the distribution's
# name, written by its head under `tools/bench/distributions`. The default image
# names none. In the bench image the tests with the index's mark always run,
# with or without the index, unless the image names a distribution on which a
# clean account cannot do what the quick start's install line does: there they
# are deselected, and the run says why in one line.
BENCH_IMAGE = Path("/etc/agentic-hil/bench-test-image")
DISTRIBUTION_NAME = Path("/etc/agentic-hil/bench-distribution")
# What a new login shell's `python` answers about that line, `python -m pip
# install --user`: which interpreter it is, whether it has pip, and the marker by
# which its distribution keeps it for its own packages (PEP 668). pip refuses a
# `--user` install under that marker too, and ignores it in a virtual
# environment, as this does.
ASK_ABOUT_A_USER_INSTALL = (
    "import importlib.util, json, os, sys, sysconfig; "
    "marker = os.path.join(sysconfig.get_path('stdlib'), 'EXTERNALLY-MANAGED'); "
    "managed = sys.prefix == sys.base_prefix and os.path.isfile(marker); "
    "print(json.dumps({'python': sys.executable, 'pip': importlib.util.find_spec('pip') is not None, 'managed': marker if managed else ''}))"
)
INDEX_LEFT_OUT = pytest.StashKey[str]()

# What names the USB-UART adapter wired to the board beside the probe's own
# port, and the mark of the tests that drive the board over it. Set by
# `tools/bench_in_container.py` when it hands an adapter in, which copies the
# name; a test keeps the copies one. The adapter's entry is declared under the
# mark's name, at the rate the peer image boots at on both of its lines.
USB_UART_ENV = "AGENTIC_HIL_BENCH_USB_UART"
# The public USB identity the runner hands an adapter in by, copied the same way:
# FTDI's vendor id and the product ids of its FT232R, FT2232, FT4232, FT232H and
# FT-X parts.
USB_UART_VENDOR_ID = 0x0403
USB_UART_PRODUCT_IDS = frozenset({0x6001, 0x6010, 0x6011, 0x6014, 0x6015})
USB_UART = "usb_uart"
USB_UART_BAUDRATE = 115200
USB_UART_LEFT_OUT = pytest.StashKey[str]()
# The two lines a module that redefines `bench` over both drives the board on:
# the probe's own port, and the adapter, whose tests carry the adapter's mark.
PROBE_PORT = "probe_port"
OVER_BOTH_LINES = [
    pytest.param(PROBE_PORT, id=PROBE_PORT),
    pytest.param(USB_UART, id=USB_UART, marks=getattr(pytest.mark, USB_UART)),
]
# What names the USB-UART bridge of the ESP32 board the ESP32 stage flashes and
# resets through esptool, and the public USB identities the runner hands one in
# by: WCH's CH340 and CH9102 and Silicon Labs' CP210x. Set by
# `tools/bench_in_container.py --esp32`, which copies both; a test keeps the
# copies one. The stage declares the board's debugger and port under the name.
ESP32_ENV = "AGENTIC_HIL_BENCH_ESP32"
ESP32_BRIDGE_IDS = frozenset({(0x1A86, 0x7523), (0x1A86, 0x55D4), (0x10C4, 0xEA60)})
ESP32 = "esp32"

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CHECKOUT_SOURCES = REPOSITORY_ROOT / "src"
DEMO = REPOSITORY_ROOT / "examples" / "nucleo-f446re_demo"
# The ELF the demo's Debug preset leaves, relative to a copy of the demo.
DEMO_IMAGE = Path("build") / "Debug" / "nucleo-f446re_demo.elf"

# The bench's own firmware, one C file per image, each built as the demo's
# `main.c` with the demo's startup code, linker script and toolchain file.
BENCH_FIRMWARE = Path(__file__).resolve().parent / "firmware"
# Where a built image is put inside the project before a plan flashes it. Under
# `build` because that is the artifact root a configuration that names none
# still permits, and a generated one permits the whole workspace anyway.
IMAGES_IN_THE_PROJECT = Path("build") / "bench-images"

# What a child of this tier asks the interpreter for its own package, so the
# session can compare the answer against this tree before anything reaches the
# board.
WHERE_THE_PRODUCT_CAME_FROM = "import agentic_hil; print(agentic_hil.__file__)"

# What a child of this tier runs to find the debugger the way a debug session
# finds it: the configuration loaded as the server loads it, pinning included,
# then the resolver every debug session calls. Where the product refuses the
# debugger, the child also reads what the document itself names, and whether
# that is there: by name on PATH, as the product looks a bare name up, or as a
# path from the workspace.
FIND_THE_DEBUGGER = r"""
import json
import shutil
import sys
from pathlib import Path

from agentic_hil.backends.gdbdebug import resolve_gdb_executable
from agentic_hil.config import GDB_AUTODETECT_CANDIDATES, ConfigError, load_authoritative_config, load_config, resolve_work_path

workspace, document = sys.argv[1:3]
try:
    config = load_authoritative_config(workspace)
except ConfigError as refused:
    product = refused.to_dict()
else:
    product = resolve_gdb_executable(config, "" if config.debugger is None else config.debugger.type)
configured, by_name, there = None, False, False
if product.get("error_type") == "gdb_not_found" or product.get("field") == "debug.gdb_executable":
    written = load_config(document)
    configured = written.debug.gdb_executable
    if configured is not None:
        by_name = not (Path(configured).is_absolute() or "/" in configured or "\\" in configured)
        there = shutil.which(configured) is not None if by_name else Path(resolve_work_path(written, configured)).exists()
answer = {"product": product, "candidates": GDB_AUTODETECT_CANDIDATES, "configured": configured, "by_name": by_name, "exists": there}
print(json.dumps(answer, default=str))
"""

# The operator's own home, read here, at collection, before the suite's own
# isolation has moved it. The commands this tier runs get it back, because the
# device locks that serialise this bench are under it; the test process itself
# stays inside the suite's sandbox, which is what keeps a stray write off the
# operator's profile.
OPERATOR_HOME = str(Path.home())

# Long enough for a flash and a boot on a slow link, short enough that a wedged
# probe fails the run rather than holding it.
COMMAND_TIMEOUT_S = scaled_time_bound(600.0)
BUILD_TIMEOUT_S = scaled_time_bound(900.0)


def _why_this_is_not_a_bench() -> str | None:
    if os.environ.get(BENCH_ENV) != "1":
        return f"the bench tier runs only where {BENCH_ENV}=1 says a probe and a board are attached"
    if not DEMO.is_dir():
        return "this checkout carries no Nucleo-F446RE demo, and the bench tier drives it"
    return None


_NOT_A_BENCH = _why_this_is_not_a_bench()

# Every module in this tier carries this beside its `bench` marker, and it has
# to be a mark rather than an autouse fixture. A skip raised from a fixture is
# raised after the session-scoped fixtures a test asked for have already been set
# up, so an ordinary `pytest` in a checkout would copy the demo, build its
# firmware and look for a probe before finding out it was never going to run
# anything. A `skipif` is evaluated before any fixture of the item is touched.
BENCH_ONLY = pytest.mark.skipif(_NOT_A_BENCH is not None, reason=_NOT_A_BENCH or "a probe and a board are attached")


def child_command(*arguments: str) -> list[str]:
    """The CLI under test, through this interpreter, with the user site left out.

    ``-s`` because the per-user site directory is reached through ``sys.path``
    ahead of an appended editable finder, so a regular install of the released
    product there wins over the checkout this tier is meant to be measuring. The
    import path in ``Bench.environment`` puts this tree's ``src`` in front of
    what is left, and the session fixture checks the result rather than trusting
    either.
    """
    return [sys.executable, "-s", "-m", "agentic_hil", *arguments]


def import_path(existing: str | None = None) -> str:
    """This checkout's sources, ahead of whatever the caller's path already said."""
    already = [entry for entry in (existing or "").split(os.pathsep) if entry]
    return os.pathsep.join([str(CHECKOUT_SOURCES), *already])


def isolated_environment(config_root: Path, state_root: Path, **overrides: str) -> dict[str, str]:
    """The operator's home, this session's configuration and state, this checkout's code.

    HOME comes back because the device locks are under it. The configuration
    root and the state root do not, and both platforms' names for them are set:
    the product reads ``XDG_CONFIG_HOME`` and ``XDG_STATE_HOME`` on POSIX and
    ``APPDATA`` and ``LOCALAPPDATA`` on Windows, so a redirect that moved only
    the first pair left every command here writing into the operator's own roots
    on a supported host.
    """
    environment = {
        **os.environ,
        "HOME": OPERATOR_HOME,
        "USERPROFILE": OPERATOR_HOME,
        "XDG_CONFIG_HOME": str(config_root),
        "XDG_STATE_HOME": str(state_root),
        "APPDATA": str(config_root),
        "LOCALAPPDATA": str(state_root),
        "PYTHONPATH": import_path(os.environ.get("PYTHONPATH")),
    }
    environment.update(overrides)
    return environment


@pytest.fixture(autouse=True)
def _bench_children_keep_the_machine_device_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bench command takes its device locks where a real run does, in the machine directory when there is one (#1081).

    The suite hands every child it starts the root of its own process, which is a sandboxed path that holds nothing.
    On a bench the machine-wide holds are what keep a command off a board another run is using, so the variable the
    suite sets is taken out of this test's environment, and each command goes back to the root the product picks.
    tests/child_site stays on the path, and without the variable it does nothing.
    """
    monkeypatch.delenv("AGENTIC_HIL_TEST_MACHINE_DEVICE_LOCK_ROOT", raising=False)


def not_the_checkout(module_file: str) -> str | None:
    """Why the ``agentic_hil`` a child resolved is not this tree, or None where it is."""
    try:
        inside = Path(module_file).resolve().is_relative_to(REPOSITORY_ROOT)
    except (OSError, ValueError):  # pragma: no cover - a path this host cannot resolve is not this tree
        inside = False
    if inside:
        return None
    return (
        f"the bench tier resolved `agentic_hil` to {module_file}, which is outside this checkout at {REPOSITORY_ROOT}. "
        "A run against another copy would drive the board with code nobody is reviewing and report this branch on the result."
    )


def outside_this_runs_root(config: Path, config_root: Path) -> str | None:
    """Why the configuration ``init`` selected is not this session's, or None where it is."""
    try:
        inside = config.resolve().is_relative_to(config_root.resolve())
    except (OSError, ValueError):  # pragma: no cover - a path this host cannot resolve is not this root
        inside = False
    if inside:
        return None
    return (
        f"`agentic-hil init` selected {config}, which is not under this session's configuration root {config_root}. "
        "The redirect this tier promises did not hold, so the commands below would read and write a configuration somebody owns."
    )


def refuse(why: str) -> None:
    """A bench that was declared and could not be set up, reported as what it is.

    The variable is the operator's statement that a probe and a board are
    attached. When it turns out to be false there is nothing here to measure,
    and a skip is a run that exits 0 having executed nothing on hardware. The
    sibling entry point already treats these conditions this way:
    ``tools/bench_battery.py`` exits 2 when ``init`` cannot configure the
    project and records a FAIL when doctor exits non-zero.
    """
    pytest.fail(why, pytrace=False)


class MissingHostTool(pytest.skip.Exception):
    """The skip for an executable this host does not provide, and only that one.

    A class of its own so the report hook at the end of this module finds these
    skips by what raised them and never by what they say. pytest reports a skip
    raised in a fixture at each test that asked for it, which lists a half the
    host could not run test by test; the hook reports these at the check that
    raised them instead, so the tests one missing tool skipped fold into one
    line with a count. Every other skip keeps pytest's own report.
    """


@dataclass(frozen=True)
class Bench:
    """One configured project on this machine's bench, and how to drive it."""

    project: Path
    config: Path
    config_root: Path
    state_root: Path
    # The configured port the tests drive, where it is not the first one.
    serial_port: str | None = None

    def environment(self, **overrides: str) -> dict[str, str]:
        """The environment a command gets: the operator's home, this project's configuration."""
        return isolated_environment(self.config_root, self.state_root, AGENTIC_HIL_CONFIG=str(self.config), **overrides)

    def run(self, *arguments: str, **overrides: str) -> subprocess.CompletedProcess[str]:
        """The CLI under test, through this interpreter, in the project directory."""
        return subprocess.run(
            child_command(*arguments),
            capture_output=True,
            text=True,
            cwd=str(self.project),
            env=self.environment(**overrides),
            timeout=COMMAND_TIMEOUT_S,
            check=False,
        )

    def document(self, *arguments: str, **overrides: str) -> tuple[int, dict]:
        """One command's machine document, with the status it exited on."""
        answered = self.run(*arguments, "--json", **overrides)
        assert answered.stdout.strip(), f"{arguments} printed no document (exit {answered.returncode}):\n{answered.stderr}"
        return answered.returncode, json.loads(answered.stdout)

    def debugger_name(self) -> str:
        return sorted(self.configuration()["debuggers"])[0]

    def com_port_name(self) -> str:
        if self.serial_port is not None:
            return self.serial_port
        ports = sorted(self.configuration().get("com_ports") or {})
        if not ports:
            pytest.skip("this bench's configuration declares no serial port, and these plans read the board's banner over one")
        return ports[0]

    def configuration(self) -> dict:
        import yaml

        return yaml.safe_load(self.config.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def configured_bench(tmp_path_factory: pytest.TempPathFactory) -> Bench:
    """The demo, copied, configured against the attached hardware, once per session.

    ``agentic-hil init`` is what binds it: it reads the bench, writes the probe
    and the port it found into a configuration of its own, and verifies the
    result with doctor. Four things have to hold before any test runs, and each
    of them fails the session by name rather than skipping it: the CLI is this
    checkout, ``init`` answered, the configuration it selected is under this
    session's own root, and doctor says the result is bound to hardware.
    """
    root = tmp_path_factory.mktemp("bench")
    project = root / "nucleo-f446re_demo"
    shutil.copytree(DEMO, project, ignore=shutil.ignore_patterns("build", ".agentic-hil"))
    config_root = root / "config"
    state_root = root / "state"
    environment = isolated_environment(config_root, state_root)
    environment.pop("AGENTIC_HIL_CONFIG", None)
    resolved = subprocess.run(
        [sys.executable, "-s", "-c", WHERE_THE_PRODUCT_CAME_FROM],
        capture_output=True,
        text=True,
        cwd=str(project),
        env=environment,
        timeout=COMMAND_TIMEOUT_S,
        check=False,
    )
    if resolved.returncode != 0 or not resolved.stdout.strip():
        refuse(f"the bench tier could not establish which `agentic_hil` its commands would run:\n{resolved.stdout}\n{resolved.stderr}")
    shadowed = not_the_checkout(resolved.stdout.strip())
    if shadowed is not None:
        refuse(shadowed)
    written = subprocess.run(
        child_command("init", "--json"),
        capture_output=True,
        text=True,
        cwd=str(project),
        env=environment,
        timeout=COMMAND_TIMEOUT_S,
        check=False,
    )
    if written.returncode != 0 or not written.stdout.strip():
        refuse(f"`agentic-hil init` could not configure this bench: {written.stdout or written.stderr}")
    result = json.loads(written.stdout)
    config = Path(result["config_path"])
    strayed = outside_this_runs_root(config, config_root)
    if strayed is not None:
        refuse(strayed)
    prepared = Bench(project=project, config=config, config_root=config_root, state_root=state_root)
    verdict = prepared.run("doctor")
    if verdict.returncode != 0 and not refused_for_the_withheld_groups_alone(prepared):
        refuse(f"this bench is not bound to hardware, so no plan can run against it:\n{verdict.stdout}")
    return prepared


@pytest.fixture(scope="session")
def bench(configured_bench: Bench) -> Bench:
    """The bench a test drives: the configured one, unless its module says which line.

    A fixture of its own beside `configured_bench` so that a module can redefine
    it, over both serial lines for instance, while the session's fixtures that
    build and flash the board keep depending on the one configuration.
    """
    return configured_bench


@pytest.fixture(scope="session")
def usb_uart_bench(configured_bench: Bench) -> Bench:
    """The configured bench with the USB-UART adapter declared beside the probe's port, and driving it.

    `init` binds the probe's own port alone, so the adapter's entry is written
    the way an operator writes one for an adapter `init` does not bind: the
    device by the stable name the product's inventory gives it, the serial
    number and the vendor and product ids the inventory reports, the peer's
    boot rate and the write permission. The copy lives beside the session's
    configuration, outside the workspace, and the entry `init` wrote stays in
    it. Whatever cannot be set up fails the session as `configured_bench` does:
    an adapter the run was not handed, one the inventory does not show at the
    node it was handed in at, and a `doctor` that is red for any reason but the
    access the stage without the device group withholds.
    """
    node = os.environ.get(USB_UART_ENV)
    if not node:
        refuse(f"this run was handed no USB-UART adapter ({USB_UART_ENV} is not set), and a test asked for one")
    code, inventory = configured_bench.document("com-ports")
    found = [port for port in inventory.get("ports") or [] if isinstance(port, dict) and port.get("device") == node]
    if code != 0 or len(found) != 1:
        # By node and USB ids alone: the rest of an entry carries serial numbers.
        shown = [{key: listed.get(key) for key in ("device", "vid", "pid")} for listed in inventory.get("ports") or [] if isinstance(listed, dict)]
        said = inventory.get("summary") if code != 0 else json.dumps(shown)
        refuse(f"the product's inventory shows {len(found)} port(s) at {node}, where the adapter was handed in: {said}")
    port = found[0]
    entry: dict[str, object] = {"device": port.get("stable_device") or node, "baudrate": USB_UART_BAUDRATE}
    if port.get("serial_number"):
        entry["serial_number"] = port["serial_number"]
    entry.update({key: port[key] for key in ("vid", "pid") if isinstance(port.get(key), int) and not isinstance(port.get(key), bool)})
    entry["permissions"] = {"allow_write": True}
    import yaml

    document = configured_bench.configuration()
    document.setdefault("com_ports", {})[USB_UART] = entry
    written = configured_bench.config_root / USB_UART / configured_bench.config.name
    written.parent.mkdir(parents=True, exist_ok=True)
    written.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    declared = replace(configured_bench, config=written, serial_port=USB_UART)
    verdict = declared.run("doctor")
    if verdict.returncode != 0 and not refused_for_the_withheld_groups_alone(declared):
        refuse(f"the bench with the USB-UART adapter declared is not bound to hardware:\n{verdict.stdout}")
    return declared


def bench_over(request: pytest.FixtureRequest, configured_bench: Bench) -> Bench:
    """The bench for one of `OVER_BOTH_LINES`: the probe's own port, or the adapter."""
    if request.param == USB_UART:
        return request.getfixturevalue("usb_uart_bench")
    return configured_bench


# `doctor`'s finding for a probe or a serial port this account may not open.
DEVICE_ACCESS_FINDING = "device_access"


def refused_for_the_withheld_groups_alone(bench: Bench) -> bool:
    """Whether `doctor`'s one finding is the access the stage without the device group withholds.

    That stage hands the container the probe's nodes and none of the groups they
    are opened through, so `doctor` failing its device-access check there is the
    state the stage measures, not a bench that was not set up. Anywhere else, and
    beside any other finding, a red `doctor` still fails the session."""
    if os.environ.get(DEVICE_GROUPS_ENV) != DEVICE_GROUPS_WITHHELD:
        return False
    _, report = bench.document("doctor")
    return report.get("unhealthy") == [DEVICE_ACCESS_FINDING]


def missing_gdb(bench: Bench) -> str | None:
    """Why the debug half cannot run on this bench, in one sentence, or None where it can.

    Asked of the product and not of PATH: a child with the bench's own
    environment loads the configuration the way the server does and calls the
    resolver every debug session calls, so a debugger the product would run is
    never missing here, whatever it is called and wherever it is. What the
    resolver reports missing is a missing host tool. So is a debugger the
    configuration names and this host has not got, told apart from one the
    product refuses for another reason by whether what the document names is
    there, never by the product's wording. The tier's own configuration never
    names such a debugger, because ``init`` writes ``debug.gdb_executable`` only
    for one it has just found on this host. Anything else the product refuses, a
    debugger that is there among it, is a bench that was not set up, and fails
    with the product's own line.
    """
    found = subprocess.run(
        [sys.executable, "-s", "-c", FIND_THE_DEBUGGER, str(bench.project), str(bench.config)],
        capture_output=True,
        text=True,
        cwd=str(bench.project),
        env=bench.environment(),
        timeout=COMMAND_TIMEOUT_S,
        check=False,
    )
    try:
        answer = json.loads(found.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        refuse(f"the bench tier could not ask the product for this bench's debugger (exit {found.returncode}):\n{found.stdout}\n{found.stderr}")
    product = answer["product"]
    if product.get("ok") is True:
        return None
    configured = answer["configured"]
    missing = product.get("error_type") == "gdb_not_found" or (
        product.get("field") == "debug.gdb_executable" and configured is not None and not answer["exists"]
    )
    if not missing:
        refuse(f"the bench tier could not check this bench's debugger: {product.get('error_type')}: {product.get('summary')}\n{json.dumps(product, indent=2)}")
    if configured is None:
        *others, last = answer["candidates"]
        names = f"{', '.join(others)} and {last} are" if others else f"{last} is"
        return f"{names} not on PATH and debug.gdb_executable is not set, so the debug half cannot run here: {product.get('summary')}"
    where = "which is not on PATH" if answer["by_name"] else "which does not exist"
    return f"debug.gdb_executable names {configured}, {where}, so the debug half cannot run here: {product.get('summary')}"


@pytest.fixture(scope="session")
def gdb(configured_bench: Bench) -> None:
    """The debugger the debug half drives, checked once, before any test of that half reaches the probe.

    The debug half's counterpart of the build tools ``firmware`` looks for, and
    asked for ahead of it: a bench without a debugger skips every test that asks
    for this with the one sentence ``missing_gdb`` gives, and runs the rest.
    """
    why = missing_gdb(configured_bench)
    if why is not None:
        raise MissingHostTool(why)


def built_where_it_stands(project: Path) -> str | None:
    """Build a copy of the demo with its own Debug preset; why it did not build, or None."""
    for command in (["cmake", "--preset", "Debug"], ["cmake", "--build", "--preset", "Debug"]):
        built = subprocess.run(command, capture_output=True, text=True, cwd=str(project), timeout=BUILD_TIMEOUT_S, check=False)
        if built.returncode != 0:
            return f"{' '.join(command)}\n{built.stdout[-2000:]}\n{built.stderr[-2000:]}"
    return None


def put_on_board(bench: Bench, image: Path) -> dict:
    """Flash one image inside the project and start it, through the product's own plan runner.

    The report the run printed, whatever it says: the caller decides whether a
    board that refused the image is a failure or the point of the test.
    """
    plan = bench.project / f"bench-put-on-the-board-{image.stem}.yaml"
    plan.write_text(
        chr(10).join([
            "version: 3",
            f"name: bench-put-on-the-board-{image.stem}",
            "steps:",
            f"  - device: {bench.debugger_name()}",
            "    action: flash",
            f"    image_path: {image.relative_to(bench.project).as_posix()}",
            f"  - device: {bench.debugger_name()}",
            "    action: reset",
            "    mode: run",
            "",
        ]),
        encoding="utf-8",
    )
    try:
        flashed = bench.run("test-reactor", "--test-config", plan.name, "--json")
    finally:
        plan.unlink(missing_ok=True)
    try:
        return json.loads(flashed.stdout)
    except ValueError:
        return {"ok": False, "summary": f"the plan printed no report (exit {flashed.returncode}): {flashed.stderr[-1500:]}"}


@pytest.fixture(scope="session")
def firmware(configured_bench: Bench) -> Path:
    """The demo's ELF, built here, because a plan that flashes needs one.

    Built rather than expected: this tier is run on a bench by an operator or by
    ``tools/bench_battery.py``, and either way the tree it is pointed at is a
    fresh copy. A bench without the cross toolchain skips the tests that flash
    and still runs the ones that do not.
    """
    for tool in ("cmake", "arm-none-eabi-gcc"):
        if shutil.which(tool) is None:
            raise MissingHostTool(f"{tool} is not on PATH, so the demo firmware cannot be built here")
    failure = built_where_it_stands(configured_bench.project)
    if failure is not None:
        pytest.skip(f"the demo firmware did not build here: {failure}")
    image = configured_bench.project / DEMO_IMAGE
    assert image.is_file(), f"the build left no ELF at {image}"
    # Put that firmware on the board, once per session, through the product's
    # own plan runner. Every debug session below opens this ELF for its symbols
    # and downloads nothing, so a breakpoint on `main` is an address in this
    # build; a board carrying some other firmware runs straight past it and the
    # resume times out. The flash tests used to be the only thing that made the
    # two agree, which made every debug test depend on running after them.
    report = put_on_board(configured_bench, image)
    if report.get("ok") is not True:
        pytest.fail(f"the demo firmware could not be put on the board before this session: {report.get('summary')}{chr(10)}{json.dumps(report, indent=1, default=str)}", pytrace=False)
    return image


@dataclass
class BoardImages:
    """The bench's own images, built once per session, and which one the board runs.

    Every other module in this tier assumes the board runs the demo, because its
    debug sessions read symbols from the demo's ELF. So an image is put on the
    board for one test and the demo goes back after it, by the ``board_images``
    fixture rather than by the test, which a failed assertion would leave
    halfway.
    """

    bench: Bench
    demo: Path
    build_root: Path
    built: dict[str, Path] = field(default_factory=dict)
    displaced: bool = False

    def image(self, name: str) -> Path:
        """``firmware/<name>.c`` built as the demo's ``main.c``; the ELF, inside the project."""
        if name in self.built:
            return self.built[name]
        source = BENCH_FIRMWARE / f"{name}.c"
        assert source.is_file(), f"there is no bench image called {name!r}: {source} does not exist"
        variant = self.build_root / name
        shutil.copytree(DEMO, variant, ignore=shutil.ignore_patterns("build", ".agentic-hil"))
        shutil.copyfile(source, variant / "Src" / "main.c")
        failure = built_where_it_stands(variant)
        if failure is not None:
            pytest.fail(f"the bench image {name!r} did not build: {failure}", pytrace=False)
        image = self.bench.project / IMAGES_IN_THE_PROJECT / f"{name}.elf"
        image.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(variant / DEMO_IMAGE, image)
        self.built[name] = image
        return image

    def put(self, name: str) -> dict:
        """Put one image on the board through the product; the plan's report."""
        image = self.image(name)
        # Marked before the flash rather than after it: a flash that fails
        # halfway leaves the board running neither image.
        self.displaced = True
        return put_on_board(self.bench, image)

    def restore(self) -> None:
        """The demo back on the board, if anything else was put there."""
        if not self.displaced:
            return
        report = put_on_board(self.bench, self.demo)
        if report.get("ok") is not True:
            pytest.fail(f"the demo firmware could not be put back on the board, so every module after this one would run against the wrong image: {report.get('summary')}{chr(10)}{json.dumps(report, indent=1, default=str)}", pytrace=False)
        self.displaced = False


@pytest.fixture(scope="session")
def board_image_builds(configured_bench: Bench, firmware: Path, tmp_path_factory: pytest.TempPathFactory) -> BoardImages:
    """The session's builds of the bench's own images, shared by every test that puts one on the board."""
    return BoardImages(bench=configured_bench, demo=firmware, build_root=tmp_path_factory.mktemp("bench-images"))


@pytest.fixture
def board_images(board_image_builds: BoardImages) -> Iterator[BoardImages]:
    """The bench's own images for one test, and the demo back on the board after it."""
    yield board_image_builds
    board_image_builds.restore()


def failure_worded_lines(capture: str) -> list[str]:
    """The lines of a debugger capture that carry the words a failure is read out of.

    Written out here rather than imported from the backend, deliberately. The
    claim under test is that the backend's own success marker outranks these
    words, and a test that asked the backend which lines they are would be
    asking the code under test to grade itself.
    """
    return [line for line in capture.splitlines() if "error" in line.lower() or "failed" in line.lower()]


def debugger_capture(bench: Bench, log_path: str) -> str:
    """Everything the debugger wrote for one step, out of the log the step names."""
    recorded = json.loads((bench.project / log_path).read_text(encoding="utf-8"))
    return f"{recorded.get('stdout') or ''}\n{recorded.get('stderr') or ''}"


# The parts of the tier the closing section accounts for, by what a test of each
# needs beyond the probe and the board: nothing, the demo firmware built, or a
# debugger on top of that.
HALVES = ("hardware tests", "build half", "debug half")

# What became of one test, in the order the section counts them, and the kinds
# that mean its body ran.
OUTCOME_KINDS = (
    "passed",
    "failed",
    "errored in setup",
    "errored in teardown",
    "skipped for a missing host tool",
    "skipped",
    "not reached",
)
EXECUTED = frozenset({"passed", "failed", "errored in teardown"})

SELECTED = pytest.StashKey[dict[str, list[str]]]()
OUTCOMES = pytest.StashKey[dict[str, tuple[str, str]]]()


def half_of(item: pytest.Item) -> str:
    needs = getattr(item, "fixturenames", ())
    if "gdb" in needs:
        return "debug half"
    if "firmware" in needs:
        return "build half"
    return "hardware tests"


def first_line_of_why(report: pytest.TestReport, excinfo: pytest.ExceptionInfo[BaseException] | None) -> str:
    """The first line of why a test did not pass, as the run reported it."""
    if report.skipped and isinstance(report.longrepr, tuple):
        why = report.longrepr[2].removeprefix("Skipped: ")
    elif excinfo is not None and isinstance(excinfo.value, pytest.fail.Exception):
        why = excinfo.value.msg or ""
    elif excinfo is not None:
        why = excinfo.exconly()
    else:
        why = str(report.longrepr or "")
    lines = why.strip().splitlines()
    return lines[0] if lines else ""


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    """A missing host tool reported at its check, and every test's outcome kept for the closing section."""
    report = yield
    excinfo = call.excinfo
    missing_tool = excinfo is not None and isinstance(excinfo.value, MissingHostTool) and report.skipped
    if missing_tool:
        raised = excinfo.traceback[-1]
        report.longrepr = (str(raised.path), raised.lineno + 1, f"Skipped: {excinfo.value.msg}")
    outcomes = item.config.stash.setdefault(OUTCOMES, {})
    kind = None
    if report.when == "setup" and report.failed:
        kind = "errored in setup"
    elif report.when == "setup" and report.skipped:
        kind = "skipped for a missing host tool" if missing_tool else "skipped"
    elif report.when == "call":
        kind = report.outcome
    elif report.failed and outcomes.get(item.nodeid, ("", ""))[0] == "passed":
        kind = "errored in teardown"
    if kind is not None:
        outcomes[item.nodeid] = (kind, "" if report.passed else first_line_of_why(report, excinfo))
    return report


def a_clean_accounts_path(search_path: str) -> str:
    """`search_path` without the directory this tier's interpreter runs from.

    A clean account never had that directory on its PATH, and a login shell
    keeps the PATH it is started with unless its distribution's profile sets
    one of its own, which not every distribution's does.
    """
    own = Path(sys.executable).parent
    return os.pathsep.join(entry for entry in search_path.split(os.pathsep) if entry and Path(entry) != own)


def a_clean_login_runs_python(script: str) -> subprocess.CompletedProcess[str]:
    """`python -c script` in a new login shell of an account with an empty home, a clean PATH and nothing else of this run."""
    with tempfile.TemporaryDirectory() as home:
        return subprocess.run(
            ["bash", "-lc", f"python -c {shlex.quote(script)}"],
            capture_output=True,
            text=True,
            cwd=home,
            env={"HOME": home, "PATH": a_clean_accounts_path(os.environ.get("PATH", ""))},
            timeout=COMMAND_TIMEOUT_S,
            check=False,
        )


def why_a_clean_account_cannot_install_for_itself() -> str | None:
    """What stops the quick start's `python -m pip install --user` in a clean login here, or None.

    None as well where the login gives no answer that can be read: the tests
    then run, and fail on whatever stopped it, rather than be left out on a
    guess.
    """
    try:
        answered = a_clean_login_runs_python(ASK_ABOUT_A_USER_INSTALL)
        facts = json.loads(answered.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None
    if answered.returncode != 0 or not isinstance(facts, dict):
        return None
    lacks = []
    if facts.get("pip") is False:
        lacks.append("has no pip")
    if facts.get("managed"):
        lacks.append(f"is marked externally managed by {facts['managed']}")
    return f"its login shell's `python`, {facts.get('python')}, {' and '.join(lacks)}" if lacks else None


def why_the_index_tests_are_left_out() -> str | None:
    """Why the tests with the index's mark are deselected from this run, or None where they run.

    Outside the bench image, only where the index is not. In the image, only on
    a distribution that names itself and whose clean login measurably cannot
    install the product the way the quick start says; the default image names
    none, so nothing leaves them out of the image the gate runs in, and what
    they lack there fails them.
    """
    if not BENCH_IMAGE.is_file():
        return None if WHEELHOUSE.is_dir() else f"deselected, there is no package index at {WHEELHOUSE.as_posix()} outside the bench image"
    try:
        distribution = DISTRIBUTION_NAME.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    lacking = why_a_clean_account_cannot_install_for_itself() if distribution else None
    if lacking is None:
        return None
    return f"deselected on {distribution}, where a clean account cannot do the quick start's `python -m pip install --user`: {lacking}"


def why_the_cubeclt_tests_are_left_out() -> str | None:
    """Why the tests with the STM32CubeCLT mark are deselected from this run, or None where they run."""
    named = os.environ.get(CUBECLT_ENV)
    if not named:
        return f"deselected, {CUBECLT_ENV} names no STM32CubeCLT tree for this run"
    if not Path(named).is_dir():
        return f"deselected, {CUBECLT_ENV} names {named}, which is no directory here"
    return None


def why_the_power_supply_tests_are_left_out() -> str | None:
    """Why the tests with the power supply mark are deselected from this run, or None where they run."""
    named = os.environ.get(POWER_SUPPLY_ENV)
    if not named:
        return f"deselected, {POWER_SUPPLY_ENV} names no bench workspace with a power supply for this run"
    if not Path(named).is_dir():
        return f"deselected, {POWER_SUPPLY_ENV} names {named}, which is no directory here"
    return None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """The stage that withholds the probe's group runs alone, and never beside the tier.

    Where the groups are kept it cannot pass, and where they are withheld
    nothing else can, because every other test opens the probe. So on a bench
    each is deselected from the other's run rather than skipped, since a skip is
    what fails the tier. Off a bench nothing is taken out: every test here skips
    there by its own mark. A hook in this conftest sees the whole session's
    items, so it goes by the mark and never by the directory. A test that
    installs the product from the bench image's package index is deselected the
    same way where `why_the_index_tests_are_left_out` gives a reason, and the
    reason is reported after collection. So is a test with the USB-UART
    adapter's mark on a run that was handed no adapter, and a test that drives
    the board through an STM32CubeCLT tree, where
    `why_the_cubeclt_tests_are_left_out` gives a reason, and a test that drives a
    bench power supply, where `why_the_power_supply_tests_are_left_out` gives
    one. What is kept runs in
    collection order, except that a test marked `REENUMERATES_THE_PROBE` runs
    after every other.
    """
    if os.environ.get(BENCH_ENV) != "1":
        return
    withheld = os.environ.get(DEVICE_GROUPS_ENV) == DEVICE_GROUPS_WITHHELD
    wired = bool(os.environ.get(USB_UART_ENV))
    indexing = not withheld and any(item.get_closest_marker(NEEDS_THE_WHEELHOUSE) is not None for item in items)
    left_out = why_the_index_tests_are_left_out() if indexing else None
    on_cubeclt = not withheld and any(item.get_closest_marker(CUBECLT) is not None for item in items)
    cubeclt_left_out = why_the_cubeclt_tests_are_left_out() if on_cubeclt else None
    on_a_supply = not withheld and any(item.get_closest_marker(POWER_SUPPLY) is not None for item in items)
    supply_left_out = why_the_power_supply_tests_are_left_out() if on_a_supply else None
    kept: list[pytest.Item] = []
    deselected: list[pytest.Item] = []
    unwired = 0
    for item in items:
        in_the_stage = item.get_closest_marker(WITHOUT_DEVICE_GROUP) is not None
        installable = left_out is None or item.get_closest_marker(NEEDS_THE_WHEELHOUSE) is None
        reachable = wired or item.get_closest_marker(USB_UART) is None
        has_its_tree = cubeclt_left_out is None or item.get_closest_marker(CUBECLT) is None
        has_its_supply = supply_left_out is None or item.get_closest_marker(POWER_SUPPLY) is None
        if in_the_stage == withheld and installable and has_its_tree and has_its_supply and not reachable:
            unwired += 1
        (kept if in_the_stage == withheld and installable and has_its_tree and has_its_supply and reachable else deselected).append(item)
    if left_out is not None:
        config.stash[INDEX_LEFT_OUT] = f"tests marked {NEEDS_THE_WHEELHOUSE}: {left_out}"
    if unwired:
        config.stash[USB_UART_LEFT_OUT] = (
            f"tests marked {USB_UART}: deselected, this run was handed no USB-UART adapter ({USB_UART_ENV} is not set)"
        )
    if cubeclt_left_out is not None:
        config.stash[CUBECLT_LEFT_OUT] = f"tests marked {CUBECLT}: {cubeclt_left_out}"
    if supply_left_out is not None:
        config.stash[POWER_SUPPLY_LEFT_OUT] = f"tests marked {POWER_SUPPLY}: {supply_left_out}"
    # Stable, so the rest keep the order they were collected in.
    kept.sort(key=lambda item: item.get_closest_marker(REENUMERATES_THE_PROBE) is not None)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = kept


def pytest_report_collectionfinish(config: pytest.Config) -> str | list[str] | None:
    """One line for each kind of test deselected for what this run lacks: the package index, the USB-UART adapter, the STM32CubeCLT tree, the power supply."""
    lines = [
        line
        for key in (INDEX_LEFT_OUT, USB_UART_LEFT_OUT, CUBECLT_LEFT_OUT, POWER_SUPPLY_LEFT_OUT)
        if (line := config.stash.get(key, None)) is not None
    ]
    if not lines:
        return None
    return lines[0] if len(lines) == 1 else lines


def pytest_collection_finish(session: pytest.Session) -> None:
    """The tests of the tier this run selected, by half, for the section that closes it."""
    selected: dict[str, list[str]] = {half: [] for half in HALVES}
    for item in session.items:
        if item.get_closest_marker("bench") is not None:
            selected[half_of(item)].append(item.nodeid)
    if any(selected.values()):
        session.config.stash[SELECTED] = selected


def verdict(outcomes: list[tuple[str, str]]) -> str:
    """One half's line: whether it ran, what came of its tests, and the first line of each reason one did not pass."""
    if not outcomes:
        return "not selected"
    counted = Counter(kind for kind, _ in outcomes)
    counts = ", ".join(f"{counted[kind]} {kind}" for kind in OUTCOME_KINDS if counted[kind])
    missing = counted["skipped for a missing host tool"]
    if EXECUTED & counted.keys():
        head = f"ran, {counts}"
    elif missing == len(outcomes):
        head = f"skipped {missing} for a missing host tool"
    elif missing + counted["skipped"] == len(outcomes):
        head = f"skipped {len(outcomes)}" + (f", {missing} for a missing host tool" if missing else "")
    else:
        head = f"did not run, {counts}"
    reasons = "; ".join(dict.fromkeys(why for _, why in outcomes if why))
    return f"{head}: {reasons}" if reasons else head


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, config: pytest.Config) -> None:
    """Which halves of the tier ran, so a bench that skipped one is not read as a full tier that passed."""
    selected = config.stash.get(SELECTED, None)
    if os.environ.get(BENCH_ENV) != "1" or selected is None or config.option.collectonly:
        return
    outcomes = config.stash.get(OUTCOMES, {})
    terminalreporter.write_sep("=", "bench tier")
    for half in HALVES:
        reached = [outcomes.get(nodeid, ("not reached", "")) for nodeid in selected[half]]
        terminalreporter.write_line(f"{half}: {verdict(reached)}")
