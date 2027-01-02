"""Stand-in for the local program behind an `adapters` entry (issue #1229).

Run as `fake_scpi_adapter.py <scenario.json> <events.jsonl>`. It speaks SCPI
over stdin and stdout, one line each way, and by default keeps the contract an
adapter program has: only queries are answered, `OUTP?` follows `OUTP ON` and
`OUTP OFF`, the error queue is empty, and at the end of stdin it switches the
output off and exits 0.

Every line it receives is appended to the event log and flushed before its
answer is written, so a test that has an answer also has the line in the log.
Each entry of the log is one JSON object: `start` with the pid, `line` with the
received text, `stderr` when delayed text was written, `eof`, and `exit` with
the code.

The scenario file holds one JSON object. Each key bends one thing:

- `identity`: the four fields of the `*IDN?` answer
- `output_on`: true starts with the output on
- `start_exit`: exit with this code before reading anything
- `replies`: query to the raw line answered in place of the real one, or to a
  list of them, one for each time it is asked, the last one from then on
- `errors`: command to the `[code, text]` entries it puts on the error queue
- `endless_errors`: true answers every `SYST:ERR?` with another entry
- `refused`: query to the `[code, text]` entry it puts on the error queue
  instead of an answer, as IEEE 488.2 has it
- `silent`: commands that get no answer and leave no entry
- `mute_after`: commands after which nothing is answered any more
- `ignored`: commands that are received and change nothing
- `exit_on`: command to the code the program exits with on receiving it
- `unasked`: command to an extra line written to stdout after it
- `stderr`: command to the text written to stderr before the next answer
- `stderr_at_start`: text written to stderr before anything is read
- `stderr_on_file`: `path` and `text`; the text is written once the file exists
- `ignore_eof`: true keeps running at the end of stdin
- `self_test_delay_s`: delay of the `*TST?` answer
- `ramp_delay_s`: delay of the first `SYST:ERR?` answer after a ramp command

Everything here is synthetic. It proves what Agentic HIL sends and how it reads
the answers, and nothing about a real instrument.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

# A program told to ignore the end of stdin still ends by itself after this
# time, so a test whose subject fails to kill it leaves nothing behind for good.
SELF_END_S = 60.0
# How long the delayed stderr text waits for its file. The thread is a daemon,
# so the program's own end stops it earlier.
FILE_WAIT_S = 120.0

DEFAULT_IDENTITY = ("ACME", "SIG-1", "SN-ADAPTER-0042", "1.0")
NO_ERROR = '0,"No error"'
ENDLESS_CODE = -350


class Program:
    def __init__(self, scenario: dict[str, Any], log_path: Path) -> None:
        self.scenario = scenario
        self.log_path = log_path
        self.log_lock = threading.Lock()
        self.output_on = bool(scenario.get("output_on", False))
        self.levels = {"VOLT": "0", "CURR": "0"}
        self.queue: list[tuple[int, str]] = []
        self.endless_read = 0
        self.ramp_pending = False
        self.mute = False
        self.asked: dict[str, int] = {}

    def log(self, event: str, **fields: Any) -> None:
        with self.log_lock, self.log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": event, **fields}) + "\n")
            stream.flush()

    def answer(self, line: str) -> None:
        # A reader that gave up has closed its end. The program goes on to the
        # end of its stdin all the same, which is where it switches off.
        with contextlib.suppress(OSError):
            sys.stdout.buffer.write(line.encode("utf-8") + b"\n")
            sys.stdout.buffer.flush()

    def complain(self, text: str) -> None:
        with contextlib.suppress(OSError):
            sys.stderr.buffer.write(text.encode("utf-8") + b"\n")
            sys.stderr.buffer.flush()

    def end(self, code: int) -> None:
        self.log("exit", code=code)
        # No interpreter teardown: the thread of `stderr_on_file` may still be
        # waiting, and the code has to be exactly the one the scenario names.
        os._exit(code)

    def complain_once_the_file_exists(self, path: Path, text: str) -> None:
        deadline = time.monotonic() + FILE_WAIT_S
        while not path.exists():
            if time.monotonic() >= deadline:
                return
            time.sleep(0.01)
        self.complain(text)
        self.log("stderr", text=text)

    def run(self) -> None:
        self.log("start", pid=os.getpid())
        if self.scenario.get("stderr_at_start") is not None:
            self.complain(self.scenario["stderr_at_start"])
        if self.scenario.get("start_exit") is not None:
            self.end(int(self.scenario["start_exit"]))
        delayed = self.scenario.get("stderr_on_file")
        if delayed is not None:
            threading.Thread(target=self.complain_once_the_file_exists, args=(Path(delayed["path"]), delayed["text"]), daemon=True).start()
        for raw in iter(sys.stdin.buffer.readline, b""):
            self.receive(raw.decode("ascii", errors="backslashreplace").rstrip("\r\n"))
        self.log("eof")
        if self.scenario.get("ignore_eof"):
            time.sleep(SELF_END_S)
        self.output_on = False
        self.end(0)

    def receive(self, line: str) -> None:
        self.log("line", text=line)
        if line in self.scenario.get("exit_on", {}):
            self.end(int(self.scenario["exit_on"][line]))
        if line in self.scenario.get("stderr", {}):
            self.complain(self.scenario["stderr"][line])
        reply = None if line in self.scenario.get("ignored", ()) else self.perform(line)
        for code, text in self.scenario.get("errors", {}).get(line, ()):
            self.queue.append((int(code), text))
        if line in self.scenario.get("replies", {}):
            reply = self.scenario["replies"][line]
            if isinstance(reply, list):
                self.asked[line] = self.asked.get(line, 0) + 1
                reply = reply[min(self.asked[line], len(reply)) - 1]
        if line in self.scenario.get("refused", {}):
            reply = None
            code, text = self.scenario["refused"][line]
            self.queue.append((int(code), text))
        self.mute = self.mute or line in self.scenario.get("mute_after", ())
        if reply is not None and not self.mute and line not in self.scenario.get("silent", ()):
            self.answer(reply)
        if line in self.scenario.get("unasked", {}):
            self.answer(self.scenario["unasked"][line])

    def perform(self, line: str) -> str | None:
        """Do what the line says. The answer of a query, None for everything else."""
        header, _, argument = line.partition(" ")
        if line == "*IDN?":
            return ",".join(self.scenario.get("identity", DEFAULT_IDENTITY))
        if line == "*TST?":
            time.sleep(float(self.scenario.get("self_test_delay_s", 0)))
            return "0"
        if line == "SYST:ERR?":
            return self.next_error()
        if line == "OUTP?":
            return "1" if self.output_on else "0"
        if line in ("MEAS:VOLT?", "MEAS:CURR?"):
            return self.levels[line[5:9]] if self.output_on else "0"
        if line in ("OUTP ON", "OUTP OFF"):
            self.output_on = line == "OUTP ON"
            return None
        if header in ("SOUR:VOLT", "SOUR:CURR") and argument:
            self.levels[header[5:]] = argument
            return None
        if header == "SOUR:RAMP" and argument.count(",") == 3:
            quantity, _start, target, _duration_ms = argument.split(",")
            if quantity in self.levels:
                self.levels[quantity] = target
                self.ramp_pending = True
                return None
        if header in ("SOUR:RANG", "SOUR:FAULT") and argument:
            return None
        if line == "SOUR:FAULT:CLE" or (header == "SOUR:FAULT:INT" and argument.count(",") == 2):
            return None
        # As an instrument answers a header it does not have, so a command
        # outside the contract fails the call that sent it.
        self.queue.append((-113, "Undefined header"))
        return None

    def next_error(self) -> str:
        if self.ramp_pending:
            self.ramp_pending = False
            time.sleep(float(self.scenario.get("ramp_delay_s", 0)))
        if self.scenario.get("endless_errors"):
            self.endless_read += 1
            return f'{ENDLESS_CODE},"Queue entry {self.endless_read}"'
        if not self.queue:
            return NO_ERROR
        code, text = self.queue.pop(0)
        return f'{code},"{text}"'


def main() -> None:
    scenario_path, log_path = (Path(argument) for argument in sys.argv[1:3])
    Program(json.loads(scenario_path.read_text(encoding="utf-8")), log_path).run()


if __name__ == "__main__":
    main()
