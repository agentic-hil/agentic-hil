"""Windows can refuse a snapshot read while another handle has delete access."""

from __future__ import annotations

import ctypes
import errno
import os
from ctypes import wintypes
from pathlib import Path

import pytest
from bench_job_fakes import TERMINAL, FakeWorkerSource, job_bench, open_service, plan, stored_jobs, wait_for_state
from httpserver_fakes import GRANTED_RIGHTS

from agentic_hil.httpapi import Caller

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows file sharing is enforced by the kernel")

DELETE = 0x00010000
FILE_SHARE_READ_WRITE_DELETE = 0x00000007
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80


def test_stored_jobs_reads_each_submission_after_windows_sharing_contention(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    bench = job_bench(tmp_path, monkeypatch)
    snapshot = bench.job_root / "queue.json"
    read_text = Path.read_text
    refused = False

    def read_during_contention(path: Path, *args, **kwargs) -> str:
        nonlocal refused
        if path != snapshot or refused:
            return read_text(path, *args, **kwargs)

        # Give the first read the same sharing conflict as a pending replace.
        # Release the handle as that read unwinds so the retry can open the file.
        handle = create_file(str(path), DELETE, FILE_SHARE_READ_WRITE_DELETE, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
        if handle == ctypes.c_void_p(-1).value:
            raise RuntimeError(f"could not hold the submitted snapshot: {ctypes.WinError(ctypes.get_last_error())}")
        try:
            return read_text(path, *args, **kwargs)
        except PermissionError as error:
            assert error.errno == errno.EACCES
            refused = True
            raise
        finally:
            if not close_handle(handle):
                raise ctypes.WinError(ctypes.get_last_error())

    with open_service(bench, FakeWorkerSource()) as service:
        for index in range(3):
            submitted = service.submit(
                plan(name=f"snapshot {index}"), {}, idempotency_key=None, submitted_by="alice", caller=Caller("alice", GRANTED_RIGHTS),
            )
            job_id = submitted["job_id"]
            # Let the real writer finish before controlling the next sharing conflict.
            wait_for_state(service, job_id, TERMINAL)
            refused = False
            with monkeypatch.context() as scoped:
                scoped.setattr(Path, "read_text", read_during_contention)
                try:
                    jobs = stored_jobs(bench)
                except PermissionError as error:
                    raise AssertionError("stored_jobs propagated a transient Windows PermissionError while reading the submitted queue") from error
            assert refused, "Windows did not refuse the first snapshot read"
            assert job_id in jobs
