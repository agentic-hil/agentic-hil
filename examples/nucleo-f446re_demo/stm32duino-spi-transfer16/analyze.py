#!/usr/bin/env python3
"""Recompute the SCK timing and transmitted words from the F446 UART capture."""

import argparse
from pathlib import Path


CASES = (
    "msb_before", "msb_word", "msb_after",
    "lsb_before", "lsb_word", "lsb_after",
)


def fields(tokens):
    return dict(token.split("=", 1) for token in tokens)


def capture(row, endpoint_tolerance, boundary_tolerance):
    label, *tokens = row
    data = fields(tokens)
    bits = 16 if label.endswith("_word") else 8
    edges = [int(value, 16) for value in data["edges"].split(",")]
    pads = [int(value, 16) for value in data["pads"].split(",")]
    if data["ok"] != "1" or len(edges) != 2 * bits or len(pads) != bits:
        raise ValueError(f"{label}: invalid capture or sample count")
    if any(not (pad & (1 << 10)) for pad in pads):
        raise ValueError(f"{label}: MOSI sample taken while SCK was low")

    decoded = sum(
        ((pad >> 15) & 1) << (index if label.startswith("lsb_") else bits - 1 - index)
        for index, pad in enumerate(pads)
    )
    if decoded != int(data["mosi"], 16):
        raise ValueError(f"{label}: decoded MOSI differs from the reported value")

    clock = int(data["period"])
    half_periods = [(last - first) % 65536 for first, last in zip(edges, edges[1:])]
    rising = [(last - first) % 65536 for first, last in zip(edges[::2], edges[2::2])]
    boundary = rising.pop(7) if bits == 16 else None
    if (boundary or 0, min(rising), max(rising)) != tuple(
        int(data[key]) for key in ("boundary", "other_min", "other_max")
    ):
        raise ValueError(f"{label}: timing summary differs from the raw edges")
    ordinary_halves = (
        half for edge, half in enumerate(half_periods, start=1)
        if bits != 16 or edge != 16
    )
    steady = all(half_periods) and all(
        abs(half - clock // 2) <= endpoint_tolerance for half in ordinary_halves
    )
    if boundary is not None:
        steady &= min(rising) - boundary_tolerance <= boundary <= max(rising) + boundary_tolerance
    return [
        label, str(len(edges)), data["tx"], f"{decoded:0{bits // 4}X}",
        str(boundary) if boundary is not None else "—",
        f"{min(rising)}–{max(rising)}", "yes" if steady else "no",
    ]


def analyze(path):
    records = [line.split() for line in path.read_text().splitlines() if line.startswith("HQ740 ")]
    if len(records) != len(CASES) + 3:
        raise ValueError(f"{path}: unexpected or incomplete acquisition")
    if records[0] != ["HQ740", "J", "high=1", "low=1"]:
        raise ValueError(f"{path}: jumper check missing or failed")
    if records[1][:2] != ["HQ740", "T"] or records[-1] != ["HQ740", "END", "acquisition=1"]:
        raise ValueError(f"{path}: incomplete timing acquisition")
    timing = fields(records[1][2:])
    rows = [line[2:] for line in records[2:-1] if line[1] == "C"]
    if tuple(row[0] for row in rows) != CASES:
        raise ValueError(f"{path}: unexpected or incomplete capture matrix")
    print(f"\n{path.name} · timer {timing['timer_hz']} Hz\n")
    print("| Case | SCK edges | TX (hex) | MOSI (hex) | Bit 8–9 (ticks) | Other rising (ticks) | Steady SCK |")
    print("|---|---:|---:|---:|---:|---:|---|")
    for row in rows:
        values = capture(row, int(timing["endpoint_tolerance_ticks"]), int(timing["boundary_tolerance_ticks"]))
        print("| " + " | ".join(values) + " |")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", nargs="+", type=Path)
    for log in parser.parse_args().logs:
        analyze(log)
