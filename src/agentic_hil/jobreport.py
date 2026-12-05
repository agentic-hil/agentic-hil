"""The compact view of a shared bench job and its supplemental readback."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import cast

from agentic_hil.config import ConfigError
from agentic_hil.gdbmi import read_intel_hex_file
from agentic_hil.redact import redact_stream_text, redact_values
from agentic_hil.report import overall_success, safe_filename
from agentic_hil.types import JsonObject

DUMP_PREVIEW_BYTES = 32
PASSING_STEP_LABEL = re.compile(r"[0-9]+(?:\[[0-9]+\]\.[0-9]+)* [a-z][a-z0-9_]* ok")


def readback_path(job_directory: Path, handle: str) -> Path:
    return job_directory / "report" / f"{safe_filename(handle, 'run')}.readback.json"


def mask_readbacks(readbacks: JsonObject, secrets: frozenset[str]) -> JsonObject:
    return {
        position: {**value, "hex": redact_values(value["hex"], secrets)}
        if isinstance(value, dict) and "hex" in value else redact_values(value, secrets)
        for position, value in readbacks.items()
    }


def dump_preview(result: JsonObject, workspace: str) -> JsonObject | None:
    output = result.get("output")
    address, size = result.get("address"), result.get("size_bytes")
    if not isinstance(output, dict) or not isinstance(output.get("resolved_path"), str):
        return None
    if not isinstance(address, str) or type(size) is not int or size <= 0:
        return None
    try:
        data = read_intel_hex_file(Path(output["resolved_path"]), int(address, 16), min(size, DUMP_PREVIEW_BYTES), workspace=workspace)
    except (ConfigError, ValueError):
        return None
    return {"hex": data.hex(), "size_bytes": len(data)} if data is not None else None


def verbose_report_url(job_id: str) -> str:
    return f"/v1/jobs/{job_id}/report?verbose=1"


def _mask_artifact_digests(
    digests: Mapping[str, str | list[str]], secrets: frozenset[str],
) -> dict[str, str | list[str]]:
    """Keep all digests when distinct paths share a masked label."""
    grouped: dict[str, list[str]] = {}
    for path, digest in digests.items():
        label = cast(str, redact_values(path, secrets))
        grouped.setdefault(label, []).extend([digest] if isinstance(digest, str) else digest)
    return {path: items[0] if len(items) == 1 else items for path, items in grouped.items()}


def _mask_step_row(row: object, secrets: frozenset[str]) -> object:
    if isinstance(row, str):
        label, separator, readback = row.partition("  ")
        if PASSING_STEP_LABEL.fullmatch(label):
            return f"{label}{separator}{redact_values(readback, secrets)}"
    return redact_values(row, secrets)


def mask_compact_report(report: JsonObject, secrets: frozenset[str]) -> JsonObject:
    masked = {}
    for key, value in report.items():
        if key in {"job_id", "verbose_url", "plan_digest"}:
            masked[key] = value
        elif key == "artifact_digests" and isinstance(value, dict):
            masked[key] = _mask_artifact_digests(value, secrets)
        elif key == "steps" and isinstance(value, list):
            masked[key] = [_mask_step_row(row, secrets) for row in value]
        else:
            masked[key] = redact_values(value, secrets)
    return masked


def compact_report(
    job: JsonObject, report: JsonObject, readbacks: JsonObject, *, job_ok: bool, secrets: frozenset[str],
) -> JsonObject:
    compact = {
        "name": report.get("name") or job.get("plan_name"),
        "plan_digest": job.get("plan_digest"),
        "artifact_digests": {
            path: entry["sha256"] for path, entry in job.get("artifacts", {}).items() if "sha256" in entry
        },
        "ok": job_ok and overall_success(report),
    }
    if compact["ok"]:
        for field in ("tool", "submitted_by", "submitted_by_source"):
            if field in report:
                compact[field] = report[field]
    else:
        # A refusal or a failed job keeps its evidence, including run cleanup.
        compact = {**report, **compact}
    compact.pop("steps", None)
    job_id = job["job_id"]
    compact.update(job_id=job_id, verbose_url=verbose_report_url(job_id))
    compact = mask_compact_report(compact, secrets)
    compact["steps"] = list(_step_rows(report.get("steps", []), mask_readbacks(readbacks, secrets), secrets))
    return compact


def _step_rows(
    steps: object, readbacks: JsonObject, secrets: frozenset[str], prefix: str = "",
) -> Iterator[str | JsonObject]:
    if not isinstance(steps, list):
        return
    for step in steps:
        if not isinstance(step, dict):
            continue
        if "index" not in step or "action" not in step:
            yield redact_values(step, secrets)
            continue
        position = f"{prefix}{step['index']}"
        iterations = step.get("iterations", [])
        result = step.get("result")
        if not isinstance(result, dict) or not overall_success(result) or result.get("stop_requested") is True:
            failed = redact_values({key: value for key, value in step.items() if key != "iterations"}, secrets)
            yield {**failed, "position": position} if prefix else failed
        else:
            line = f"{position} {step['action']} ok"
            readback = _step_readback(step["action"], redact_values(result, secrets), readbacks.get(position))
            yield line if readback is None else f"{line}  {_single_line(readback)}"
        # The repeat's result still describes where it stopped. Each child
        # appears once, with its iteration in its position.
        for iteration in iterations:
            yield from _step_rows(iteration["steps"], readbacks, secrets, f"{position}[{iteration['iteration']}].")


def _step_readback(action: str, result: JsonObject, captured: object) -> str | None:
    if action == "uart_expect":
        if isinstance(captured, str):
            return captured or '""'
        if "expected_text" in result:
            return result["expected_text"]
        return f"match unavailable (pattern {result.get('expected_pattern', '')})"
    if action == "uart_read":
        if "frames" in result:
            return " | ".join(_defmt_frame_text(frame) for frame in result["frames"]) or "no frames"
        data = result.get("matched_text", result.get("data")) or {}
        observed = redact_stream_text(data.get("text") or "")
        if not observed or ("�" in observed and "[redacted]" not in observed):
            return data.get("hex") or observed or '""'
        return observed
    if action == "defmt_expect":
        return _defmt_frame_text(result.get("frame") or {})
    if action == "can_read":
        frames = [result["frame"]] if "frame" in result else result.get("frames", [])
        return " | ".join(_can_frame(frame) for frame in frames) or "no frames"
    if action == "read_symbol":
        reading = result.get("reading", "value_unsigned")
        value = result.get(reading, result.get("value_signed", result.get("hex", "value unavailable")))
        return f"{result.get('symbol', 'symbol')} = {value}"
    if action == "dump_memory":
        destination = (result.get("output") or {}).get("path", "output")
        total = result.get("size_bytes")
        if type(total) is not int or total <= 0:
            return f"{destination} (preview unavailable)"
        if isinstance(captured, str):
            # Older captures stored only the displayed value. The reader
            # captured the entire requested window or returned no preview.
            captured = {"hex": captured, "size_bytes": min(total, DUMP_PREVIEW_BYTES)}
        if not isinstance(captured, dict):
            return f"{destination} (preview unavailable)"
        shown, preview = captured.get("size_bytes"), captured.get("hex")
        if type(shown) is not int or not 0 < shown <= min(total, DUMP_PREVIEW_BYTES) or not isinstance(preview, str):
            return f"{destination} (preview unavailable)"
        count = f"{shown} of {total} bytes" if shown < total else f"{shown} bytes"
        return f"{destination} ({count}) {preview}"
    return None


def _defmt_frame_text(frame: JsonObject) -> str:
    if "text" in frame:
        return frame["text"]
    if "error" in frame:
        detail = frame.get("detail")
        return f"defmt {frame['error']}: {detail}" if detail else f"defmt {frame['error']}"
    return "frame unavailable"


def _can_frame(frame: JsonObject) -> str:
    identifier = frame.get("id_hex") or frame.get("id", "?")
    kind = "extended" if frame.get("extended") else "standard"
    dlc = f" DLC {frame['dlc']}" if "dlc" in frame else ""
    payload = "remote request" if frame.get("rtr") else frame.get("data_hex") or "empty payload"
    return f"{identifier} ({kind}){dlc} {payload}"


def _single_line(text: str) -> str:
    escaped = json.dumps(redact_stream_text(text), ensure_ascii=False)[1:-1]
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in escaped)


def compact_report_lines(report: JsonObject, *, envelope: JsonObject | None = None) -> list[str] | None:
    """Keep the caller's existing rendering for full and unrelated reports."""
    steps = report.get("steps")
    if "verbose_url" not in report or not isinstance(steps, list):
        return None
    header = {key: value for key, value in report.items() if key != "steps"}
    if envelope is not None:
        header = {**envelope, "report": header}
    return [
        json.dumps(header, ensure_ascii=False),
        *(step if isinstance(step, str) else json.dumps(step, ensure_ascii=False) for step in steps),
    ]
