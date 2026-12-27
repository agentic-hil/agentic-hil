"""The line a debug session over pyOCD waits for, held against the installed pyOCD.

A session goes on once `pyocd gdbserver` has said that its port listens. That
line is the only thing a start can go by: the server serves one client and then
exits, so connecting to look would end the server it looked at. 0.47.0 worded the
line anew, every start on it waited out its whole budget and failed with
`gdb_server_not_ready`, and no test noticed, because the fake server they run on
only ever printed what an older release had been recorded printing (#1215).

So the line under test is printed by the installed pyOCD here, the way
`test_pyocd_unknown_target_phrases.py` has it word its refusal of an unknown
target type. A release that words the line anew fails these tests when it is
taken up, instead of failing every session on somebody's bench.

No hardware and no network are involved. The server is pyOCD's own `GDBServer`,
logging the way its command line does, and it binds a port and listens on it.
Only the session it is handed is a stand-in, because opening one takes a probe:
its options are pyOCD's, and a mock answers for the board behind it.
"""

from __future__ import annotations

import re
import subprocess
import sys

import pytest
from fixtures.fake_pyocd import (
    GDBSERVER_READY_WORDS,
    GDBSERVER_REWORDED_LINES,
    GDBSERVER_REWORDED_PORT,
    GDBSERVER_STARTUP_SCENARIO,
    gdbserver_recording,
    recorded_line,
)
from support import scaled_time_bound

from agentic_hil.backends.pyocd import PYOCD_GDB_SERVER_STEPS

pyocd = pytest.importorskip("pyocd", reason="pyOCD is an optional extra (install agentic-hil[pyocd])")

# In a process of its own, as the real server is: what comes back is what a pipe
# carries, and pyOCD's log handlers stay out of this one. Port 0 has the server
# take a free port and read its number back, which goes to stdout, where pyOCD
# logs nothing.
START_AND_STOP_A_SERVER = '''
from unittest.mock import MagicMock

from pyocd.core.session import Session
from pyocd.gdbserver.gdbserver import GDBServer
from pyocd.utility.color_log import build_color_logger

build_color_logger()
session_options = {"gdbserver_port": 0, "serve_local_only": True, "semihost_console_type": "off"}
session = MagicMock(options=Session(None, no_config=True, options=session_options).options)
server = GDBServer(session, core=0)
server.start()
server.stop()
print(server.port)
'''


@pytest.fixture(scope="module")
def started_server() -> tuple[int, list[str]]:
    """The port the installed pyOCD's server listened on, and every line it printed."""
    finished = subprocess.run(
        [sys.executable, "-c", START_AND_STOP_A_SERVER],
        capture_output=True,
        text=True,
        timeout=scaled_time_bound(60),
        check=False,
    )
    assert finished.returncode == 0, f"pyOCD {pyocd.__version__} started no server for this test:\n{finished.stderr}"
    return int(finished.stdout), finished.stderr.splitlines()


def wording(line: str, port: int) -> str:
    """One log line without what differs from run to run: the time it was printed and the port."""
    return re.sub(r"^\d+ ", "", line).replace(str(port), "<port>")


def test_a_session_start_takes_the_ready_line_the_installed_pyocd_prints(started_server: tuple[int, list[str]]) -> None:
    port, printed = started_server

    assert any(PYOCD_GDB_SERVER_STEPS.is_ready_line(line, port) for line in printed), (
        f"pyOCD {pyocd.__version__} says that its GDB server listens on port {port} in words no session start waits for, "
        f"so every debug session on it times out. Name its wording in `other_ready_lines` of `PYOCD_GDB_SERVER_STEPS`. "
        f"It printed: {printed}"
    )


def test_the_fake_server_prints_the_ready_line_of_the_installed_pyocd(started_server: tuple[int, list[str]]) -> None:
    """The session tests run on the fake, so they are only evidence if its line is the library's.

    One of its lines, rather than one by release: a release that keeps the words
    of the one before it needs none of its own there."""
    port, printed = started_server
    startup = gdbserver_recording()["scenarios"][GDBSERVER_STARTUP_SCENARIO]
    replayed = {wording(recorded_line(startup["output"], GDBSERVER_READY_WORDS), startup["gdb_port"])}
    replayed |= {wording(lines["ready"], GDBSERVER_REWORDED_PORT) for lines in GDBSERVER_REWORDED_LINES.values()}

    assert replayed & {wording(line, port) for line in printed}, (
        f"tests/fixtures/fake_pyocd.py replays no ready line of pyOCD {pyocd.__version__}. Add what that release prints to "
        f"`GDBSERVER_REWORDED_LINES`. It printed: {printed}"
    )
