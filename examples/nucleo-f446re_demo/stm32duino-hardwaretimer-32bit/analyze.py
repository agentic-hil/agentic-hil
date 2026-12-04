#!/usr/bin/env python3
"""Recompute HQ #727 wrap deltas from a complete Agentic HIL bench report."""

import argparse
import csv
import json
import re
import sys
from pathlib import Path


CASES = {
    "limit": (32, 0xFFFFFFFE),
    "ref": (32, 0xFFFFFFFF),
    "full": (32, 0xFFFFFFFF),
    "tim3": (16, 0xFFFF),
}
FIELDS = (
    "image", "boot", "case", "pair", "rcc_csr", "source_hz", "capture_hz",
    "source_arr", "source_psc", "capture_arr", "capture_psc",
    "before", "after", "expected_ticks", "arr_delta", "native_delta",
)


def comparator(step, symbol, expected):
    result = step["result"]
    if (step["action"] != "read_symbol" or result["symbol"] != symbol
            or result["ok"] is not True or result["value_unsigned"] != expected):
        raise ValueError(f"{symbol} did not match {expected}")


def boots(document):
    if document.get("verdict", "passed") != "passed":
        raise ValueError("the bench verdict did not pass")
    report = document.get("report", document)
    if report["ok"] is not True or report["cleanup_ok"] is not True:
        raise ValueError("the bench report requires a completed plan and confirmed cleanup")
    steps = {step["index"]: step for step in report["steps"]}
    iterations = steps[2]["iterations"]
    if [iteration["iteration"] for iteration in iterations] != [1, 2]:
        raise ValueError("the report must contain both pristine boots")
    for iteration in iterations:
        nested = {step["index"]: step for step in iteration["steps"]}
        comparator(nested[5], "hq727_baseline_ok", 1)
        yield "pristine", iteration["iteration"], nested[4]
    for boot, console in enumerate((7, 15), 1):
        comparator(steps[console + 1], "hq727_full_api_arr", 0xFFFFFFFF)
        comparator(steps[console + 2], "hq727_candidate_ok", 1)
        yield "candidate", boot, steps[console]


def capture_rows(image, boot, line, csr, tim2_hz, tim3_hz):
    _, case, arr, psc, source_arr, source_psc, expected, excess, pairs = line.split()
    width, target_arr = CASES[case]
    arr, psc, source_arr, source_psc, expected, excess = (
        int(field, 16) for field in (arr, psc, source_arr, source_psc, expected, excess)
    )
    period = arr + 1
    modulus = 1 << width
    source_hz, capture_hz = (tim2_hz, tim3_hz) if width == 16 else (tim3_hz, tim2_hz)
    derived_ticks, remainder = divmod(
        (source_arr + 1) * (source_psc + 1) * capture_hz, (psc + 1) * source_hz,
    )
    if (arr != target_arr or not 0 < expected < period or excess != modulus - period
            or remainder or derived_ticks != expected or not re.fullmatch(r"[0-9a-f]{160,}", pairs)
            or len(pairs) % 8):
        raise ValueError(f"{image} boot {boot} {case} has invalid register or capture evidence")
    for index in range(0, len(pairs), 8):
        # The fixture checks that CCR-before has ARR's high half and that
        # CCR-after fits in 16 bits before emitting this lossless encoding.
        before = (arr & 0xFFFF0000) | int(pairs[index:index + 4], 16)
        after = int(pairs[index + 4:index + 8], 16)
        arr_delta = (after - before) % period
        native_delta = (after - before) % modulus
        if not (after < before <= arr and arr_delta == expected and native_delta == expected + excess):
            raise ValueError(f"{image} boot {boot} {case} pair {index // 8 + 1} has the wrong wrap delta")
        yield (
            image, boot, case, index // 8 + 1, csr, source_hz, capture_hz,
            hex(source_arr), source_psc, hex(arr), psc,
            hex(before), hex(after), expected, arr_delta, native_delta,
        )


def analyze(document):
    for image, boot, console in boots(document):
        result = console["result"]
        if (console["action"] != "uart_read" or result["ok"] is not True
                or result["overflow_bytes"] != 0 or result["buffer_remaining_bytes"] != 0):
            raise ValueError(f"{image} boot {boot} console data is incomplete")
        lines = result["data"]["text"].splitlines()
        begin, csr, tim2_hz, tim3_hz, wired = lines[0].removeprefix("HQ727 ").split()
        if begin != "BEGIN" or wired != "1" or lines[-1] != "HQ727 READY":
            raise ValueError(f"{image} boot {boot} did not finish with a verified jumper")
        tim2_hz, tim3_hz = int(tim2_hz), int(tim3_hz)
        if not tim2_hz == tim3_hz > 0:
            raise ValueError(f"{image} boot {boot} did not report a shared timer clock")
        required = ["limit", "ref", "tim3"]
        if image == "candidate":
            required.insert(0, "full")
        records = [line for line in lines if line.startswith("W ")]
        if [line.split()[1] for line in records] != required:
            raise ValueError(f"{image} boot {boot} is missing the required wrap cases")
        for line in records:
            yield from capture_rows(image, boot, line, csr, tim2_hz, tim3_hz)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="bench check JSON including the full report")
    args = parser.parse_args()
    try:
        rows = list(analyze(json.loads(args.report.read_text(encoding="utf-8"))))
    except (OSError, ValueError, LookupError, TypeError) as error:
        parser.exit(1, f"invalid HQ #727 evidence: {error}\n")
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(FIELDS)
    writer.writerows(rows)


if __name__ == "__main__":
    main()
