from __future__ import annotations

import ctypes
import struct
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from agentic_hil import process


@pytest.mark.parametrize(
    ("status", "bytes_read", "expected"),
    [
        (2, 136, "1700000000.000042"),
        (5, 136, None),
        (2, 135, None),
        (2, 0, None),
        (2, None, None),
    ],
    ids=["live", "zombie", "short-read", "failed-call", "libproc-unavailable"],
)
def test_darwin_creation_time_uses_libproc_without_spawning(
    monkeypatch: pytest.MonkeyPatch, status: int, bytes_read: int | None, expected: str | None,
) -> None:
    def proc_pidinfo(pid: int, flavor: int, arg: int, buffer: Any, size: int) -> int:
        if (pid, flavor, arg, size) != (123, 3, 0, 136):
            pytest.fail(f"unexpected proc_pidinfo arguments {(pid, flavor, arg, size)}")
        # Set status and the start time at their proc_bsdinfo ABI offsets.
        record = bytearray(size)
        struct.pack_into("=I", record, 4, status)
        struct.pack_into("=QQ", record, 120, 1_700_000_000, 42)
        assert bytes_read is not None
        ctypes.memmove(buffer, bytes(record), bytes_read)
        return bytes_read

    libproc = SimpleNamespace(proc_pidinfo=proc_pidinfo) if bytes_read is not None else None
    monkeypatch.setattr(process, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(process, "_load_libproc", lambda: libproc)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: pytest.fail("creation time lookup started a process"))

    assert process.process_creation_time(123) == expected
