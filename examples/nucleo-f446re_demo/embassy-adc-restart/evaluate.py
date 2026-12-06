"""Host evaluator of the HQ #726 captures (Embassy #4122 at c135b62): standard library only.

It re-judges what the firmware printed, position by position, against SEQ = [IN17 VREFINT (class H),
IN18 temperature (class L)]. Shifted data is never re-sorted: a buffer whose classes are rotated by
one is SHIFTED, and it is counted as such.

Wire contract (ASCII, LF only, at most 1024 bytes per line):
    HQ726 <K> seq=<n> img=<img8> <key>=<value> ... crc32=<8 lowercase hex>
crc32 is zlib.crc32 of the line bytes before " crc32="; values hold no space and are read with
urllib.parse.unquote. seq is 0 at the banner and counts up. img is tree_sha256[:8]. A console capture
(console.txt) runs from the banner through E. A V capture is I, V, W x4, E. A group capture is
I, V, W x4, Q x4, F x36, T x40, L, C, S, E. The F lines are fixed slots: 20 control slots, then 16
restart slots; an unfilled slot is printed as verdict=ABSENT with no data. Samples are packed 12-bit,
two samples per 3 bytes.

    python evaluate.py    print the campaign report as JSON; writes nothing; exit 0 only when the
                          hardware evidence is complete
"""
import base64
import binascii
import hashlib
import json
import re
import struct
import sys
import zlib
from pathlib import Path
from urllib.parse import unquote

HERE = Path(__file__).resolve().parent

REVISION_MAIN = "c135b62af805273792354b9fe460b46582edc956"
IMAGE_MAIN = "main-c135b62"
IMAGE_FIX = "fix-c135b62"
IMAGES = (IMAGE_MAIN, IMAGE_FIX)
PATCH_PATH = "patches/embassy-stm32-adc-restart.diff"
CELLS = ("V", "G-R4-L0", "G-R4-L1", "G-R16-L0", "G-R16-L1", "G-R64-L0", "G-R64-L1")
# The unpatched image needs only these cells when its restart is inoperative (every restart attempt
# ends with ADON cleared after start). Otherwise it needs all seven cells, like the fix.
UNPATCHED_REQUIRED = ("V", "G-R4-L0")
UNPATCHED_VARIANTS = ("main",)
# The measurement profile of the firmware: core clock, ADC sample time (cycles), and the L1 task load
# (TIM2 update interrupt rate and fixed body length).
SEED = 173001
CPU_HZ = 168_000_000
SMP_CYCLES = 480
L1_IRQ_HZ = 20_000
L1_BODY_CYCLES = 2_000
BUDGET = 40000
LINE_MAX = 1024
ATTEMPTS = 1000
MAX_DISCARDS = 10
V_SAMPLES = 256
W_PART = 128
HEAD = 4
F_CONTROL_HEAD = 4
F_MAX = 16
# Fixed F slots: the control block owns the first 20 F lines, the restart block the next 16.
F_CONTROL_SLOTS = F_CONTROL_HEAD + F_MAX
F_RESTART_SLOTS = F_MAX
RECORD_LEN = 12
BAND_MARGIN = 32
SEPARATION = 64
VERDICTS = ("OK", "SHIFTED", "MIXED", "UNCLASSIFIED", "ERROR")
CODE = {name: code for code, name in enumerate(VERDICTS)}
UART_READS = ("uart_read",)

LINE = re.compile(rb"HQ726 ([A-Z]) seq=(0|[1-9][0-9]*) img=([0-9a-f]{8})((?: [a-z][a-z0-9_]*=[!-~]*)*)"
                  rb" crc32=([0-9a-f]{8})\n")
REVISION = re.compile(r"[0-9a-f]{40}(?:\+patch\.[0-9a-f]{16})?")
V_ORDER = re.compile(r"IVWWWWE")
GROUP_ORDER = re.compile(r"IVWWWWQQQQ" + "F" * (F_CONTROL_SLOTS + F_RESTART_SLOTS) + r"T{40}LCSE")
CELL = re.compile(r"G-R(4|16|64)-(L0|L1)")


class _Malformed(Exception):
    """A framed line whose values do not have the declared shape."""


# ---------------------------------------------------------------- judging

def _classify(sample, bands):
    in_h = bands["H"][0] <= sample <= bands["H"][1]
    in_l = bands["L"][0] <= sample <= bands["L"][1]
    if in_h and not in_l:
        return "H"
    if in_l and not in_h:
        return "L"
    return None


def judge_buffer(samples, bands, order=("H", "L")):
    """Judge one buffer at every position against order[i % 2]. The input is never reordered."""
    classes = [_classify(sample, bands) for sample in samples]
    unclassified = sum(1 for cls in classes if cls is None)
    mismatches = sum(1 for i, cls in enumerate(classes) if cls != order[i % 2])
    if unclassified:
        verdict = "UNCLASSIFIED"
    elif mismatches == 0:
        verdict = "OK"
    elif all(cls == order[(i + 1) % 2] for i, cls in enumerate(classes)):
        verdict = "SHIFTED"
    else:
        verdict = "MIXED"
    return {"verdict": verdict, "mismatches": mismatches, "unclassified": unclassified}


def bands_from_v(h, l):
    """Class bands from the single-channel V raw: each class widened by 32 counts."""
    return {
        "H": (min(h) - BAND_MARGIN, max(h) + BAND_MARGIN),
        "L": (min(l) - BAND_MARGIN, max(l) + BAND_MARGIN),
        "separated": max(l) + SEPARATION < min(h),
    }


# ---------------------------------------------------------------- parsing

def unpack12(data):
    if len(data) % 3:
        raise _Malformed("packed samples are not a multiple of 3 bytes")
    out = []
    for i in range(0, len(data), 3):
        b0, b1, b2 = data[i], data[i + 1], data[i + 2]
        out.append(b0 | ((b1 & 0x0F) << 8))
        out.append((b1 >> 4) | (b2 << 4))
    return out


def _b64(value):
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raise _Malformed("bad base64")


def _int(fields, key):
    value = fields.get(key)
    if value is None or not re.fullmatch(r"0|[1-9][0-9]*", value):
        raise _Malformed("bad integer %s" % key)
    return int(value)


def _parse(console):
    """Split a console into framed lines. Returns (lines, reasons); unframed chunks are foreign."""
    reasons = []
    lines = []
    pos = 0
    while pos < len(console):
        end = console.find(b"\n", pos)
        chunk = console[pos:] if end < 0 else console[pos:end + 1]
        start, pos = pos, pos + len(chunk)
        match = LINE.fullmatch(chunk) if len(chunk) <= LINE_MAX else None
        if match is None:
            _add(reasons, "foreign_output")
            continue
        cut = chunk.rindex(b" crc32=")
        fields = {}
        malformed = False
        for pair in match.group(4).decode("ascii").split(" ")[1:]:
            key, _, value = pair.partition("=")
            if key in fields:
                malformed = True
            fields[key] = unquote(value)
        lines.append({
            "kind": match.group(1).decode("ascii"),
            "seq": int(match.group(2)),
            "img": match.group(3).decode("ascii"),
            "fields": fields,
            "crc_ok": format(zlib.crc32(chunk[:cut]) & 0xFFFFFFFF, "08x") == match.group(5).decode("ascii"),
            "malformed": malformed,
            "offset": start,
        })
    return lines, reasons


def _add(reasons, reason):
    if reason not in reasons:
        reasons.append(reason)


def _counts(attempts=0):
    return {"attempts": attempts, "OK": 0, "SHIFTED": 0, "MIXED": 0, "UNCLASSIFIED": 0, "ERROR": 0}


def _tally(codes):
    counts = _counts(len(codes))
    for code in codes:
        counts[VERDICTS[code]] += 1
    return counts


def _summary_matches(fields, counts):
    keys = (("attempts", "attempts"), ("ok", "OK"), ("shifted", "SHIFTED"), ("mixed", "MIXED"),
            ("unclassified", "UNCLASSIFIED"), ("error", "ERROR"))
    return all(_int(fields, key) == counts[name] for key, name in keys)


# ---------------------------------------------------------------- one capture

def evaluate_capture(console, build, *, budget=BUDGET):
    """Judge one capture (the bytes of a console.txt) against its builds.json entry."""
    console = bytes(console)
    result = {
        "valid": False,
        "reasons": [],
        "cell": None,
        "variant": None,
        "image": None,
        "synthetic": True,
        "bytes": len(console),
        "bands": None,
        "control": _counts(),
        "restart": _counts(),
        "restart_inoperative": False,
        "adon_off": 0,
        "latency": None,
    }
    reasons = result["reasons"]
    if len(console) > budget:
        _add(reasons, "over_budget")
    lines, parse_reasons = _parse(console)
    for reason in parse_reasons:
        _add(reasons, reason)

    for expected, item in enumerate(lines):
        if item["seq"] != expected:
            _add(reasons, "seq_gap")
            break
    if any(not item["crc_ok"] for item in lines):
        _add(reasons, "bad_crc")
    if any(item["malformed"] for item in lines):
        _add(reasons, "foreign_output")
    img = str(build.get("tree_sha256", ""))[:8]
    if any(item["img"] != img for item in lines):
        _add(reasons, "identity_mismatch")
    good = [item for item in lines if item["crc_ok"] and not item["malformed"]]

    ends = [item for item in good if item["kind"] == "E"]
    if not ends:
        _add(reasons, "incomplete")
    else:
        try:
            if _int(ends[-1]["fields"], "bytes") != ends[-1]["offset"]:
                _add(reasons, "size_mismatch")
        except _Malformed:
            _add(reasons, "foreign_output")
        if lines and lines[-1] is not ends[-1]:
            _add(reasons, "foreign_output")

    try:
        _judge_content(good, build, result)
    except _Malformed:
        _add(reasons, "foreign_output")
    result["valid"] = not reasons
    return result


def _judge_content(good, build, result):
    reasons = result["reasons"]
    if not good or good[0]["kind"] != "I":
        _add(reasons, "incomplete")
        return
    banner = good[0]["fields"]
    result["image"] = banner.get("image")
    result["variant"] = banner.get("variant")
    result["cell"] = banner.get("cell")
    # Only a banner that says synthetic=0 can be hardware evidence; one that says nothing is not.
    result["synthetic"] = banner.get("synthetic") != "0"
    revision = banner.get("revision", "")
    if "+patch.unrecorded" in revision or "+patch.unrecorded" in str(build.get("revision", "")):
        _add(reasons, "unrecorded_patch")
    required = ("fmt", "image", "revision", "variant", "lock_sha256", "tree_sha256", "cell", "synthetic")
    if any(key not in banner for key in required) or banner.get("synthetic") not in ("0", "1"):
        _add(reasons, "incomplete")
    for key in ("image", "revision", "lock_sha256", "tree_sha256"):
        if banner.get(key) != build.get(key):
            _add(reasons, "identity_mismatch")
    if (banner.get("fmt") != "1" or banner.get("seed") != str(SEED) or banner.get("order") != "17,18"
            or not REVISION.fullmatch(revision) or not revision.startswith(REVISION_MAIN)):
        _add(reasons, "identity_mismatch")
    if banner.get("cpu_hz") != str(CPU_HZ) or banner.get("smp") != str(SMP_CYCLES):
        _add(reasons, "identity_mismatch")

    cell = banner.get("cell")
    kinds = "".join(item["kind"] for item in good)
    match = None
    if cell == "V":
        r, load = 0, None
        if not V_ORDER.fullmatch(kinds) or banner.get("r", "0") != "0" or "load" in banner:
            _add(reasons, "incomplete")
    else:
        match = CELL.fullmatch(cell or "")
        if match is None:
            _add(reasons, "incomplete")
            return
        r, load = int(match.group(1)), match.group(2)
        if not GROUP_ORDER.fullmatch(kinds) or banner.get("r") != str(r) or banner.get("load") != load:
            _add(reasons, "incomplete")

    bands = _judge_v(good, result)
    if bands is None or cell == "V" or match is None:
        return
    _judge_group(good, r, load, bands, result)


def _judge_v(good, result):
    reasons = result["reasons"]
    v_lines = [item for item in good if item["kind"] == "V"]
    w_lines = [item for item in good if item["kind"] == "W"]
    raw = {17: [], 18: []}
    for expected, item in enumerate(w_lines):
        fields = item["fields"]
        channel = 17 if expected < 2 else 18
        if _int(fields, "part") != expected or _int(fields, "ch") != channel:
            _add(reasons, "incomplete")
            return None
        samples = unpack12(_b64(fields.get("data", "")))
        if len(samples) != W_PART:
            _add(reasons, "incomplete")
            return None
        raw[channel].extend(samples)
    if len(v_lines) != 1 or len(raw[17]) != V_SAMPLES or len(raw[18]) != V_SAMPLES:
        _add(reasons, "incomplete")
        return None
    h, l = raw[17], raw[18]
    bands = bands_from_v(h, l)
    result["bands"] = {"H": list(bands["H"]), "L": list(bands["L"]), "separated": bands["separated"]}
    summary = v_lines[0]["fields"]
    if (_int(summary, "n") != V_SAMPLES or _int(summary, "h_min") != min(h) or _int(summary, "h_max") != max(h)
            or _int(summary, "l_min") != min(l) or _int(summary, "l_max") != max(l)
            or _int(summary, "separated") != int(bands["separated"])):
        _add(reasons, "count_mismatch")
    if not bands["separated"]:
        _add(reasons, "classes_not_separated")
    return bands


def _concat(lines):
    data = b""
    for expected, item in enumerate(lines):
        if _int(item["fields"], "part") != expected:
            raise _Malformed("parts out of order")
        data += _b64(item["fields"].get("data", ""))
    return data


def _record_counts_ok(code, mismatches, unclassified, r):
    """Whether a non-ERROR restart record's counters fit its verdict code for buffers of r samples.

    judge_buffer counts over the whole buffer: a fully classified buffer that is wrong at every position
    is SHIFTED, so MIXED never reaches r mismatches.
    """
    if mismatches > r or unclassified > r:
        return False
    verdict = VERDICTS[code]
    if verdict == "OK":
        return mismatches == 0 and unclassified == 0
    if verdict == "SHIFTED":
        return mismatches == r and unclassified == 0
    if verdict == "UNCLASSIFIED":
        return unclassified >= 1
    return unclassified == 0 and 0 < mismatches < r


def _judge_group(good, r, load, bands, result):
    reasons = result["reasons"]

    def first(kind):
        found = [item for item in good if item["kind"] == kind]
        return found[0]["fields"] if found else None

    # Control block: one start, ATTEMPTS consecutive buffers, one stop.
    control_bytes = _concat([item for item in good if item["kind"] == "Q"])
    control_codes = [byte & 0x07 for byte in control_bytes]
    if any(code >= len(VERDICTS) for code in control_codes):
        _add(reasons, "count_mismatch")
        control_codes = [min(code, CODE["ERROR"]) for code in control_codes]
    control = _tally(control_codes)
    result["control"] = control
    c_line = first("C")
    if c_line is None or not _summary_matches(c_line, control):
        _add(reasons, "count_mismatch")

    # Restart block: ATTEMPTS Start/Read/Stop cycles, one 12-byte record each.
    records = _concat([item for item in good if item["kind"] == "T"])
    if len(records) % RECORD_LEN:
        raise _Malformed("restart records are not a multiple of 12 bytes")
    restart_codes, latencies = [], []
    # Whether any restart attempt delivered a sample: a non-ERROR record, or a record with head data.
    restarted_sample = False
    for start in range(0, len(records), RECORD_LEN):
        blob = records[start:start + RECORD_LEN]
        if any(blob[0:6]):
            restarted_sample = True
        head = unpack12(blob[0:6])[:min(HEAD, r)]
        mismatches, unclassified, flags = blob[6], blob[7], blob[8]
        latency = struct.unpack("<H", blob[9:11])[0] * 16
        code = flags & 0x07
        if code >= len(VERDICTS) or blob[11] != 0:
            _add(reasons, "count_mismatch")
            code = CODE["ERROR"]
        restart_codes.append(code)
        latencies.append(latency)
        if code == CODE["ERROR"]:
            # A discard carries no samples and no counts: head, mismatches and unclassified are zero.
            if any(blob[0:8]):
                _add(reasons, "count_mismatch")
            continue
        if not _record_counts_ok(code, mismatches, unclassified, r):
            _add(reasons, "count_mismatch")
        judged = judge_buffer(head, bands)
        if r == HEAD:
            if (judged["verdict"] != VERDICTS[code] or judged["mismatches"] != mismatches
                    or judged["unclassified"] != unclassified):
                _add(reasons, "count_mismatch")
        elif judged["verdict"] != "OK" and code == CODE["OK"]:
            _add(reasons, "count_mismatch")
    restart = _tally(restart_codes)
    result["restart"] = restart
    s_line = first("S")
    if s_line is None or not _summary_matches(s_line, restart):
        _add(reasons, "count_mismatch")
    elif latencies:
        ordered = sorted(latencies)
        if _int(s_line, "lat_p50") != ordered[len(ordered) // 2] or _int(s_line, "lat_max") != ordered[-1]:
            _add(reasons, "count_mismatch")
        result["latency"] = {"p50_cycles": ordered[len(ordered) // 2], "max_cycles": ordered[-1]}

    # Full buffers: re-judged at every position, and held against the Q byte or the record. The F
    # lines are fixed slots: the control block's slots come first, then the restart block's. A slot
    # that holds no buffer is ABSENT and carries no data; the present slots fill from slot 0 up.
    seen = {"control": [], "restart": []}
    slots = {"control": 0, "restart": 0}
    absent = {"control": 0, "restart": 0}
    f_items = [item for item in good if item["kind"] == "F"]
    if [item["fields"].get("blk") for item in f_items] != (
            ["control"] * F_CONTROL_SLOTS + ["restart"] * F_RESTART_SLOTS):
        _add(reasons, "incomplete")
    for item in f_items:
        fields = item["fields"]
        block = fields.get("blk")
        if block not in seen:
            raise _Malformed("bad full-buffer line")
        if _int(fields, "slot") != slots[block]:
            _add(reasons, "count_mismatch")
        slots[block] += 1
        if fields.get("verdict") == "ABSENT":
            if "idx" in fields or "data" in fields:
                raise _Malformed("absent slot carries data")
            absent[block] += 1
            continue
        if absent[block]:
            _add(reasons, "count_mismatch")
        idx, name = _int(fields, "idx"), fields.get("verdict")
        data = _b64(fields.get("data", ""))
        if name not in CODE or len(data) < 4:
            raise _Malformed("bad full-buffer line")
        f_idx, f_code, f_mismatches = struct.unpack("<HBB", data[:4])
        samples = unpack12(data[4:])
        codes = control_codes if block == "control" else restart_codes
        if f_idx != idx or f_code != CODE[name] or idx >= len(codes) or codes[idx] != f_code:
            _add(reasons, "count_mismatch")
        if block == "control" and idx < len(control_bytes) and (control_bytes[idx] >> 3) != min(f_mismatches, 31):
            _add(reasons, "count_mismatch")
        seen[block].append(idx)
        if block == "restart" and f_code != CODE["ERROR"]:
            restarted_sample = True
        if f_code == CODE["ERROR"]:
            if any(samples):
                _add(reasons, "count_mismatch")
            continue
        if len(samples) != r:
            _add(reasons, "count_mismatch")
            continue
        judged = judge_buffer(samples, bands)
        if judged["verdict"] != name or judged["mismatches"] != f_mismatches:
            _add(reasons, "count_mismatch")
    if slots["control"] != F_CONTROL_SLOTS or slots["restart"] != F_RESTART_SLOTS:
        _add(reasons, "incomplete")
    expected_control = sorted(set(range(min(F_CONTROL_HEAD, len(control_codes))))
                              | set([i for i, code in enumerate(control_codes) if code != CODE["OK"]][:F_MAX]))
    expected_restart = [i for i, code in enumerate(restart_codes) if code != CODE["OK"]][:F_MAX]
    if sorted(seen["control"]) != expected_control or sorted(seen["restart"]) != expected_restart:
        _add(reasons, "count_mismatch")

    # Defined task load.
    l_line = first("L")
    if l_line is None or l_line.get("load") != load:
        _add(reasons, "incomplete")
    else:
        irqs = _int(l_line, "irqs")
        if (load == "L0" and irqs != 0) or (load == "L1" and irqs == 0):
            _add(reasons, "count_mismatch")
        profile = (_int(l_line, "irq_hz"), _int(l_line, "body_cycles"))
        if profile != ((0, 0) if load == "L0" else (L1_IRQ_HZ, L1_BODY_CYCLES)):
            _add(reasons, "count_mismatch")

    # An inoperative restart block: every attempt ERROR with ADON found cleared after start, and no
    # restarted sample anywhere. Its discards stay counted under ERROR; for an unpatched image it is the
    # restart_inoperative finding, not too_many_discards. A fix capture is never excused this way.
    adon_off = _int(s_line, "x_adon_off") if s_line is not None and "x_adon_off" in s_line else 0
    result["adon_off"] = adon_off
    inoperative = (restart["attempts"] == ATTEMPTS and restart["ERROR"] == restart["attempts"]
                   and adon_off == restart["attempts"] and not restarted_sample)
    result["restart_inoperative"] = inoperative and result["variant"] in UNPATCHED_VARIANTS

    for block, counts in (("control", control), ("restart", restart)):
        if counts["attempts"] != ATTEMPTS:
            _add(reasons, "incomplete")
        if counts["ERROR"] > MAX_DISCARDS and not (block == "restart" and result["restart_inoperative"]):
            _add(reasons, "too_many_discards")


# ---------------------------------------------------------------- verdicts and the campaign

def _restart_inoperative(cells):
    """V valid and separated, and a valid G-R4-L0 whose control block is clean and whose restart is inoperative."""
    v, group = cells.get("V"), cells.get("G-R4-L0")
    if v is None or group is None or v.get("valid") is not True or group.get("valid") is not True:
        return False
    if not (v.get("bands") or {}).get("separated"):
        return False
    control = group["control"]
    clean = (control["attempts"] == ATTEMPTS and control["OK"] == ATTEMPTS
             and all(control[name] == 0 for name in VERDICTS[1:]))
    return clean and group.get("restart_inoperative") is True


def variant_verdict(cells, *, unpatched=False):
    """One image's verdict from its cell results.

    reproduced, not_reproduced or inconclusive over all seven cells. With unpatched=True also
    restart_inoperative, which needs only V and G-R4-L0.
    """
    if unpatched and _restart_inoperative(cells):
        return "restart_inoperative"
    for cell in CELLS:
        result = cells.get(cell)
        if result is None or result.get("valid") is not True or result.get("restart_inoperative") is True:
            return "inconclusive"
    groups = [cells[cell] for cell in CELLS if cell != "V"]
    if any(group["control"]["SHIFTED"] + group["control"]["MIXED"] > 0 for group in groups):
        return "inconclusive"
    if any(group["restart"]["SHIFTED"] + group["restart"]["MIXED"] > 0 for group in groups):
        return "reproduced"
    return "not_reproduced"


def _load_json(path):
    try:
        return json.loads(Path(path).read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _sha256_file(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).is_file() else None
    except OSError:
        return None


def _text_file(path):
    return Path(path).read_bytes().decode("utf-8", errors="replace")


def _uart_reads(steps):
    """The UART read results of a job report in execution order, repeat iterations included."""
    found = []
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict):
            continue
        result = step.get("result")
        if isinstance(result, dict) and step.get("action") in UART_READS:
            found.append(result)
        for iteration in step.get("iterations") or []:
            if isinstance(iteration, dict):
                found.extend(_uart_reads(iteration.get("steps")))
    return found


CONSOLE_START = b"HQ726 I seq=0 "
CONSOLE_END = b"HQ726 E seq="


def _report_console(report):
    """The console the job report's UART reads carry, as console.txt holds it: from the banner through
    the E line. Each read contributes its matched text or, for a failed read, its received tail; the
    ready lines printed before the banner are not part of the console. None when the report has no
    banner or its E line is cut short."""
    if not isinstance(report, dict):
        return None
    data = b""
    for result in _uart_reads(report.get("steps")):
        for key in ("matched_text", "received_tail"):
            block = result.get(key)
            if isinstance(block, dict) and isinstance(block.get("hex"), str):
                try:
                    data += bytes.fromhex(block["hex"])
                except ValueError:
                    return None
                break
    start = data.find(CONSOLE_START)
    if start < 0:
        return None
    data = data[start:]
    end = data.find(CONSOLE_END)
    if end >= 0:
        newline = data.find(b"\n", end)
        if newline < 0:
            return None
        data = data[:newline + 1]
    return data


def _build_problems(root, image, build):
    problems = []
    for key in ("sha256", "size", "revision", "lock_sha256", "tree_sha256", "toolchain"):
        if key not in build:
            problems.append("invalid: evidence/builds.json: %s has no %s" % (image, key))
    revision = build.get("revision")
    if not isinstance(revision, str) or not REVISION.fullmatch(revision) or not revision.startswith(REVISION_MAIN):
        problems.append("invalid: evidence/builds.json: %s revision is not c135b62" % image)
    if image == IMAGE_MAIN:
        if revision != REVISION_MAIN:
            problems.append("invalid: evidence/builds.json: %s has a patched revision" % image)
        lock = root / "variants" / IMAGE_MAIN / "Cargo.lock"
        if _sha256_file(lock) != build.get("lock_sha256"):
            problems.append("invalid: evidence/builds.json: %s lock_sha256 is not variants/%s/Cargo.lock"
                            % (image, IMAGE_MAIN))
        elif (REVISION_MAIN not in _text_file(lock)
              or "git+https://github.com/embassy-rs/embassy" not in _text_file(lock)):
            problems.append("invalid: %s: its lock does not name Embassy at c135b62" % image)
    else:
        patch_digest = _sha256_file(root / PATCH_PATH)
        if patch_digest is None or patch_digest != build.get("patch_sha256"):
            problems.append("invalid: evidence/builds.json: %s patch_sha256 is not %s" % (image, PATCH_PATH))
        if _sha256_file(root / "firmware" / "Cargo.lock") != build.get("lock_sha256"):
            problems.append("invalid: evidence/builds.json: %s lock_sha256 is not firmware/Cargo.lock" % image)
        expected = "%s+patch.%s" % (REVISION_MAIN, str(build.get("patch_sha256") or "")[:16])
        if revision != expected:
            problems.append("invalid: evidence/builds.json: %s revision does not carry the patch digest" % image)
    return problems


def verify_campaign(root):
    """Judge the whole record under root (validation/hq-726 or a test tree). Never raises."""
    root = Path(root)
    evidence = root / "evidence"
    failures = []
    data = _load_json(evidence / "builds.json")
    builds = {}
    if not isinstance(data, dict) or not isinstance(data.get("builds"), list):
        failures.append("missing: evidence/builds.json")
    else:
        for entry in data["builds"]:
            if isinstance(entry, dict) and isinstance(entry.get("image"), str):
                if entry["image"] in builds:
                    failures.append("invalid: evidence/builds.json: two entries for %s" % entry["image"])
                builds.setdefault(entry["image"], entry)

    hardware = 0
    variants = {}
    for image in IMAGES:
        build = builds.get(image)
        required = UNPATCHED_REQUIRED if image == IMAGE_MAIN else CELLS
        cells = {}
        if build is None:
            failures.append("missing: build %s" % image)
        else:
            try:
                failures.extend(_build_problems(root, image, build))
            except Exception:
                failures.append("invalid: evidence/builds.json: %s could not be checked" % image)
        for cell in CELLS:
            run_dir = "%s/%s" % (image, cell)
            console_path = evidence / "runs" / image / cell / "console.txt"
            report_path = evidence / "runs" / image / cell / "report.json"
            if build is None:
                continue
            if not console_path.is_file() or not report_path.is_file():
                if cell in required:
                    failures.append("missing: %s" % run_dir)
                continue
            try:
                console = console_path.read_bytes()
                result = evaluate_capture(console, build)
                report_bytes = _report_console(_load_json(report_path))
            except Exception:
                failures.append("invalid: %s: unreadable" % run_dir)
                continue
            cells[cell] = result
            if result["cell"] != cell or result["image"] != image:
                failures.append("invalid: %s: banner names %s/%s" % (run_dir, result["image"], result["cell"]))
            if not result["valid"]:
                failures.append("invalid: %s: %s" % (run_dir, ",".join(result["reasons"])))
            if report_bytes != console:
                failures.append("binding: %s: console.txt is not the UART text of report.json" % run_dir)
            if result["synthetic"]:
                failures.append("synthetic: %s" % run_dir)
            else:
                hardware += 1
        verdict = variant_verdict(cells, unpatched=image == IMAGE_MAIN)
        if verdict == "inconclusive":
            failures.append("verdict: %s inconclusive" % image)
        variants[image] = {"verdict": verdict, "cells": cells}
    synthetic_only = hardware == 0
    findings = sorted("%s: restart_inoperative" % image for image, variant in variants.items()
                      if variant["verdict"] == "restart_inoperative")
    return {
        "synthetic_only": synthetic_only,
        "hardware_evidence_complete": failures == [] and not synthetic_only,
        "failures": failures,
        "findings": findings,
        "variants": variants,
    }


def results_table(report):
    """The results table of a campaign report, one row per stored capture, as Markdown."""
    lines = [
        "| image | cell | control ok | control error | restart ok | restart error | shifted and mixed "
        "| x_adon_off | lat_p50 | lat_max | variant verdict |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for image in IMAGES:
        variant = report["variants"].get(image, {})
        verdict = variant.get("verdict", "-")
        for cell in CELLS:
            result = variant.get("cells", {}).get(cell)
            if result is None:
                continue
            control, restart = result["control"], result["restart"]
            latency = result.get("latency") or {}
            if control["attempts"]:
                blocks = (str(control["OK"]), str(control["ERROR"]))
                restart_cells = (str(restart["OK"]), str(restart["ERROR"]))
                mixed = str(control["SHIFTED"] + control["MIXED"] + restart["SHIFTED"] + restart["MIXED"])
            else:
                blocks = restart_cells = ("-", "-")
                mixed = "-"
            lines.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
                image, cell, blocks[0], blocks[1], restart_cells[0], restart_cells[1], mixed,
                result.get("adon_off", 0),
                latency.get("p50_cycles", "-"), latency.get("max_cycles", "-"), verdict,
            ))
    return "\n".join(lines) + "\n"


def main(argv=None):
    report = verify_campaign(HERE)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["hardware_evidence_complete"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
