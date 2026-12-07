"""HQ #741 evaluator: verifies the gate readings of the six RP2040 watchdog campaigns.

verify_campaign() reads a gate-readings document (evidence/gate-readings.json has this
shape), refuses anything that is not one complete and consistent campaign, and returns one
result row per variant. results_table() renders those rows as the Markdown table of the
README. Standard library only.

Run as a script to print the table of a readings file, optionally writing the results too:
    python3 validation/hq-741/evaluate.py validation/hq-741/evidence/gate-readings.json
    python3 validation/hq-741/evaluate.py readings.json --results results.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

SOURCE = "Passing frozen product gate"
BOARD = "rpi_pico"
RUNS = 10
DIGEST = re.compile(r"[0-9a-f]{64}")
HIGH_BITS = 0xFFFF0000  # bits 16 to 31 of a run word are always clear

# (variant, variant code, tree, CONFIG_WDT_DISABLE_AT_BOOT column, wdt_disable() in new boot)
VARIANTS = (
    ("main", 0, "main", "n/a", False),
    ("main-disable", 4, "main", "n/a", True),
    ("pr-n", 1, "pr128135", "n", False),
    ("pr-n-disable", 5, "pr128135", "n", True),
    ("pr-y", 3, "pr128135", "y", False),
    ("pr-y-disable", 7, "pr128135", "y", True),
)

# Bit n of a run word is FLAG_NAMES[n]. The firmware sets them in the boot that closes a run.
FLAG_NAMES = (
    "recorded",
    "reboot_cause_watchdog",
    "reboot_cause_software",
    "reboot_reason_timer",
    "reboot_reason_force",
    "reboot_chip_had_por",
    "reboot_chip_had_run",
    "reboot_chip_had_psm_restart",
    "ctrl_enable_first",
    "ctrl_enable_second",
    "time_decreased",
    "disable_called",
    "disable_failed",
    "observed_reset",
    "observed_reset_watchdog",
    "observation_complete",
)
OUTCOMES = ("watchdog_reset", "other_reset", "no_reset")
DISABLE_CALLED_BIT = 11
VARIANT_DISABLE_BIT = 4  # the variant code bit that means wdt_disable() in the new boot

# The read_symbol steps 9 to 24 of the bench plans, by step number.
STEP_SYMBOLS = {
    "9": "hq741_variant",
    "10": "hq741_runs_done",
    "11": "hq741_campaign_ok",
    **{str(12 + run): f"hq741_run{run}" for run in range(RUNS)},
    "22": "hq741_time_delta_min",
    "23": "hq741_time_delta_max",
    "24": "hq741_end_ctrl",
}

TABLE_HEADER = (
    "| Variant | Tree | CONFIG_WDT_DISABLE_AT_BOOT | wdt_disable() in new boot | Runs "
    "| WDT enabled after sys_reboot | CTRL.TIME lower after 100 ms | Watchdog reset "
    "| Other reset | No reset | Verdict |"
)
TABLE_RULE = "|---|---|---|---|---|---|---|---|---|---|---|"


def _bit(word: int, number: int) -> bool:
    return bool((word >> number) & 1)


def _check_run_word(name: str, run: int, word: int) -> None:
    """Refuse a run word that no firmware path can produce."""

    def refuse(reason: str) -> ValueError:
        return ValueError(f"{name} run {run}: run word 0x{word:08x} is not valid: {reason}")

    if not _bit(word, 0):
        raise refuse("recorded (bit 0) is clear")
    if word & HIGH_BITS:
        raise refuse("bits 16 to 31 must be clear")
    if _bit(word, 13) == _bit(word, 15):
        raise refuse("exactly one of observed_reset (bit 13) and observation_complete (bit 15) "
                     "must be set")
    if _bit(word, 14) and not _bit(word, 13):
        raise refuse("observed_reset_watchdog (bit 14) needs observed_reset (bit 13)")
    if _bit(word, 12) and not _bit(word, DISABLE_CALLED_BIT):
        raise refuse("disable_failed (bit 12) needs disable_called (bit 11)")


def _outcome(word: int) -> str:
    if _bit(word, 13):
        return "watchdog_reset" if _bit(word, 14) else "other_reset"
    return "no_reset"


def _verdict(outcomes: list[str]) -> str:
    if all(outcome == "watchdog_reset" for outcome in outcomes):
        return "watchdog_fires"
    if all(outcome == "no_reset" for outcome in outcomes):
        return "no_reset"
    return "mixed"


def verify_campaign(readings_path):
    """Return one result row per variant, or raise ValueError naming the first defect."""
    document = json.loads(Path(readings_path).read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("gate readings are not a JSON object")
    digest = document.get("source_evidence_sha256")
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("source digest is missing or is not 64 lowercase hex digits")
    if document.get("source") != SOURCE:
        raise ValueError(f"source is not {SOURCE!r}")
    if document.get("board") != BOARD:
        raise ValueError(f"board is not {BOARD}")
    variants = document.get("variants")
    if not isinstance(variants, dict):
        variants = {}

    results = {}
    for name, code, tree, config, disable in VARIANTS:
        entry = variants.get(name)
        if (not isinstance(entry, dict) or entry.get("plan") != f"plans/{name}.yaml"
                or entry.get("exit_code") != 0):
            raise ValueError(f"{name}: missing plan run, the readings need plans/{name}.yaml "
                             "with exit_code 0")
        readings = entry.get("readings")
        if not isinstance(readings, dict):
            readings = {}

        values = {}
        for step, symbol in STEP_SYMBOLS.items():
            reading = readings.get(step)
            if not isinstance(reading, dict) or reading.get("symbol") != symbol:
                raise ValueError(f"{name}: missing symbol {symbol} at step {step}")
            value = reading.get("value")
            if isinstance(value, bool) or not isinstance(value, int) \
                    or not 0 <= value <= 0xFFFFFFFF:
                raise ValueError(f"{name}: {symbol} at step {step} is not an unsigned 32-bit value")
            values[step] = value

        if values["9"] != code:
            raise ValueError(f"{name}: variant mismatch, hq741_variant is {values['9']} "
                             f"but the variant is {code}")
        if values["10"] != RUNS:
            raise ValueError(f"{name}: runs_done is {values['10']}, wanted {RUNS}")
        if values["11"] != 1:
            raise ValueError(f"{name}: campaign_ok is {values['11']}, wanted 1")
        if values["22"] > values["23"]:
            raise ValueError(f"{name}: time delta minimum is above the maximum")

        runs = []
        counts = dict.fromkeys(OUTCOMES, 0)
        for run in range(RUNS):
            word = values[str(12 + run)]
            _check_run_word(name, run, word)
            disable_bit = _bit(word, DISABLE_CALLED_BIT)
            if disable_bit != bool(code & VARIANT_DISABLE_BIT):
                raise ValueError(
                    f"{name} run {run}: variant mismatch, disable_called (bit 11) is "
                    f"{int(disable_bit)} but the variant {code} "
                    f"{'calls' if code & VARIANT_DISABLE_BIT else 'does not call'} wdt_disable()")
            outcome = _outcome(word)
            counts[outcome] += 1
            row = {"run": run, "word": word, "outcome": outcome}
            row.update((flag, _bit(word, index)) for index, flag in enumerate(FLAG_NAMES))
            runs.append(row)

        results[name] = {
            "code": code,
            "tree": tree,
            "wdt_disable_at_boot": config,
            "disable_in_new_boot": disable,
            "counts": counts,
            "enabled_after_reboot": sum(run["ctrl_enable_first"] for run in runs),
            "time_decreased_after_reboot": sum(run["time_decreased"] for run in runs),
            "time_delta_min": values["22"],
            "time_delta_max": values["23"],
            "end_ctrl": values["24"],
            "verdict": _verdict([run["outcome"] for run in runs]),
            "runs": runs,
        }
    return results


def results_table(results):
    """The README table of the results: one row per variant, in the order of results."""
    lines = [TABLE_HEADER, TABLE_RULE]
    for name, row in results.items():
        runs = len(row["runs"])
        counts = row["counts"]
        disable = "yes" if row["disable_in_new_boot"] else "no"
        lines.append(
            f"| {name} | {row['tree']} | {row['wdt_disable_at_boot']} | {disable} | {runs} "
            f"| {row['enabled_after_reboot']}/{runs} | {row['time_decreased_after_reboot']}/{runs} "
            f"| {counts['watchdog_reset']} | {counts['other_reset']} | {counts['no_reset']} "
            f"| {row['verdict']} |"
        )
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Verify the HQ #741 gate readings.")
    parser.add_argument("readings", type=Path, help="gate-readings.json of the six campaigns")
    parser.add_argument("--results", type=Path, help="also write the results as JSON here")
    args = parser.parse_args(argv)
    try:
        results = verify_campaign(args.readings)
    except ValueError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    if args.results is not None:
        args.results.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(results_table(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
