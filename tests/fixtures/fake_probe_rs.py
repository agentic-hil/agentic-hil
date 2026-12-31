#!/usr/bin/env python3
"""A device-free double for the probe-rs 0.32.0 CLI in issue #1220 and its bench run."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

PREFIX = "AGENTIC_HIL_FAKE_PROBE_RS_"
VERSION = "probe-rs 0.32.0 (git commit: 48f5e4d)"
CHIP = "STM32F446RETx"
SERIAL = "ProbeRsFixtureA1234"
OTHER_SERIAL = "ProbeRsFixtureB5678"
SELECTOR = f"0483:374b:{SERIAL}"
HEADER = "The following debug probes were found:"
EMPTY = "No debug probes were found."
FINISHED = "     Finished in 0.125s"
VERIFY_OK = "Verification successful"
VERIFY_FAILED = "Verification failed: contents do not match"
FLASH_MISMATCH = "Flash content verification failed."
INFO_CHIP_WARNING = "Warning: info ignores --chip and attempts to auto-detect the chip."
INFO_AUTODETECT_ERROR = "Error while probing target: Connecting to the chip was unsuccessful."
RAM_START = 0x20000000
READ_WORD = "0123abcd"
FORBIDDEN = {
    "--chip-erase", "--allow-erase-all", "--cycle-power", "--dry-run",
    "--preset", "--prefer-flash-algorithm", "--chip-description-path",
    "--erase-all", "--config-preset",
}
PROBE_COMMANDS = {"download", "info", "read", "reset", "verify"}
ROWS = [
    f"Neighbor -- 1209:0001:{SERIAL}99 (CMSIS-DAP)",
    f"ST-LINK/V2-1 -- {SELECTOR} (ST-LINK)",
    f"CMSIS-DAP -- 1209:0002-2:{OTHER_SERIAL} (CMSIS-DAP) (inaccessible)",
]


def setting(name, default=""):
    return os.environ.get(PREFIX + name, default)


def refuse(message):
    print(message, file=sys.stderr)
    return 2


def windows_stdin_is_closed():
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileType.argtypes = [wintypes.HANDLE]
    kernel32.GetFileType.restype = wintypes.DWORD
    kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetConsoleMode.restype = wintypes.BOOL
    file_type_char = 0x0002
    mode = wintypes.DWORD()
    try:
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(0))
        # Check the handle before reading so a console or pipe cannot block.
        return (
            kernel32.GetFileType(handle) == file_type_char
            and not kernel32.GetConsoleMode(handle, ctypes.byref(mode))
            and os.read(0, 1) == b""
        )
    except OSError:
        return False


def record(argv, child_pid=None):
    log = setting("LOG")
    if not log:
        return
    stdin_closed = (
        windows_stdin_is_closed() if os.name == "nt"
        else os.path.samestat(os.fstat(0), os.stat(os.devnull))
    )
    locations = {Path.cwd(), Path(__file__).resolve().parent, Path.home()}
    if profile := os.environ.get("USERPROFILE"):
        locations.add(Path(profile))
    visible_configs = sorted(str(path) for directory in locations for path in directory.glob(".probe-rs.*"))
    entry = {
        "argv": argv, "env": dict(os.environ), "cwd": str(Path.cwd()), "stdin_closed": stdin_closed,
        "configs": visible_configs, "pid": os.getpid(), "child_pid": child_pid,
    }
    with Path(log).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry) + "\n")


def shell_arguments(argv):
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    for option in ("--probe", "--chip", "--binary-format", "--base-address", "--protocol", "--speed"):
        parser.add_argument(option)
    parser.add_argument("--format", choices=("hex-table", "simple-hex"))
    for option in ("--non-interactive", "--verify", "--reset", "--connect-under-reset", "--disable-progressbars"):
        parser.add_argument(option, action="store_true")
    parser.add_argument("words", nargs="*")
    return parser.parse_intermixed_args(argv)


def ram_start():
    return int(setting("RAM_START", hex(RAM_START)), 0)


def is_single_ram_word(words):
    if len(words) != 3 or words[0] != "b32" or words[2] != "1":
        return False
    try:
        address = int(words[1], 0)
    except ValueError:
        return False
    return address % 4 == 0 and address == ram_start()


def transcript(command, chip, rows, args):
    if command == "list":
        if rows:
            print(HEADER)
            for index, row in enumerate(rows):
                print(f"[{index}]: {row}")
        else:
            print(EMPTY)
        return 0
    if command != "info" and chip != CHIP:
        return refuse(f"The chip '{chip}' was not found in the database.")
    if command == "chip":
        start = ram_start()
        print(
            f"{chip}\nCores (1):\n    - main (Armv7em)\n"
            "NVM: 0x08000000..0x08080000 (512.0 KiB)\n"
            f"RAM: {start:#010x}..{start + 0x20000:#010x} (128.0 KiB)"
        )
        return 0
    candidates = [row for row in rows if row.split(" -- ")[1].split(" ")[0] == args.probe]
    if not candidates:
        return refuse("Probe not found")
    if any(row.endswith(" (inaccessible)") for row in candidates):
        return refuse("Failed to open probe: Permission denied")
    if command == "info":
        print(INFO_CHIP_WARNING, file=sys.stderr)
        print(INFO_AUTODETECT_ERROR, file=sys.stderr)
        return 1
    if command == "read":
        if args.format == "simple-hex":
            print(READ_WORD)
        else:
            print(f"{int(args.words[2], 0):08x}: {READ_WORD}")
    elif command == "download":
        print(FINISHED, file=sys.stderr)
    elif command == "verify":
        print(VERIFY_FAILED if setting("VERIFY_MISMATCH") else VERIFY_OK)
    return 0


def main(argv):
    if any(arg.split("=", 1)[0] in FORBIDDEN for arg in argv):
        record(argv)
        return refuse("Forbidden option")
    if argv == ["--version"]:
        record(argv)
        print(setting("VERSION", VERSION))
        return 0

    try:
        args = shell_arguments(argv)
    except SystemExit as error:
        record(argv)
        return error.code
    command = args.words[0] if args.words else ""
    words = args.words[1:]
    if args.format is not None and command != "read":
        record(argv)
        return refuse("--format is only supported for read")
    if command in PROBE_COMMANDS:
        if not (
            args.probe and re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{4}:[^:\s]+", args.probe)
            and args.chip and args.non_interactive
        ):
            record(argv)
            return refuse("Probe commands require VID:PID:Serial, --chip and --non-interactive")
        if command == "download" and (
            not args.verify or args.binary_format not in {"elf", "hex", "bin"} or len(words) != 1
            or (args.base_address is not None) != (args.binary_format == "bin")
        ):
            record(argv)
            return refuse("Download requires a verified ELF, HEX or addressed BIN")
        if command == "read" and (
            not is_single_ram_word(words) or args.reset or args.connect_under_reset or args.verify
        ):
            record(argv)
            return refuse("Read requires b32 at the aligned chip RAM start with a count of one")
    elif not (
        ((command == "list" and not words) or (command == "chip" and len(words) == 2 and words[0] == "info"))
        and not args.probe and not args.chip
    ):
        record(argv)
        return refuse("Unrecognized command or probe selection on a hardware-free command")

    if command == setting("HANG"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        record(argv, child.pid)
        try:
            time.sleep(60)
        finally:
            child.terminate()
            child.wait()
    else:
        record(argv)
    if command == setting("RAW_COMMAND"):
        sys.stdout.write(setting("STDOUT"))
        sys.stderr.write(setting("STDERR").replace("{artifact}", words[-1] if words else ""))
        return int(setting("EXIT", "0"))
    rows = json.loads(setting("ROWS", json.dumps(ROWS)))
    chip = words[1] if command == "chip" else args.chip
    return transcript(command, chip, rows, args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
