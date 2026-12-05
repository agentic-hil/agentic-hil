"""Fresh official and Python defmt output must agree with the preserved oracle."""

from __future__ import annotations

import re
import sys
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import defmt_reference  # noqa: E402, I001


ROOT = Path(__file__).resolve().parents[1]
DECODER_DIR = ROOT / "tests" / "fixtures" / "defmt" / "reference-decoder"
DECODER_MANIFEST = DECODER_DIR / "Cargo.toml"
DECODER_LOCK = DECODER_DIR / "Cargo.lock"
# The head of knurling-rs/defmt#1125, which moves cbor-edn to 0.0.12 and so drops chrono.
PINNED_COMMIT = "bf71a1903e97479b983de7cc1e58416755379d02"
PINNED_SOURCE = f"git+https://github.com/knurling-rs/defmt?rev={PINNED_COMMIT}#{PINNED_COMMIT}"
OTHER_COMMIT = "1111111111111111111111111111111111111111"
PINNED_EXPLANATION_TERMS = ("knurling-rs/defmt", PINNED_COMMIT, "#1125", "chrono", "crates.io")
EXPLAINING_FILES = {
    "testing_guide": "docs/testing.md",
    "decoder_module": "src/agentic_hil/defmt.py",
    "scenario": "tests/fixtures/defmt/scenario.py",
    "replay_tests": "tests/test_defmt.py",
    "decoder_manifest": "tests/fixtures/defmt/reference-decoder/Cargo.toml",
}
REFUSED_DECODER_LOCKS = {
    "crates_io": ("1.2.0", "registry+https://github.com/rust-lang/crates.io-index"),
    "other_rev": ("1.2.0", f"git+https://github.com/knurling-rs/defmt?rev={OTHER_COMMIT}#{OTHER_COMMIT}"),
    "branch": ("1.2.0", f"git+https://github.com/knurling-rs/defmt?branch=no-chrono#{PINNED_COMMIT}"),
    "other_version": ("1.2.1", PINNED_SOURCE),
}


SAMPLE_RECORDS = [
    {"index": 7, "level": "INFO", "timestamp": None, "message": "first", "line": "INFO first"},
    {"index": 8, "level": "INFO", "timestamp": None, "message": "second", "line": "INFO second"},
]
SOURCES = ("expected", "official_committed", "python_committed", "official_rebuilt")


def sources_with_sample_records() -> dict[str, list[dict]]:
    return {name: deepcopy(SAMPLE_RECORDS) for name in SOURCES}


def test_compare_records_accepts_agreement():
    sources = sources_with_sample_records()

    discrepancies = defmt_reference.compare_records("rzcobs", sources)

    assert discrepancies == []


def test_compare_records_reports_disagreements():
    sources = sources_with_sample_records()
    sources["official_committed"][0]["message"] = "changed"
    sources["python_committed"].pop()

    discrepancies = defmt_reference.compare_records("rzcobs", sources)

    assert discrepancies == [
        {
            "stream": "rzcobs",
            "record": 1,
            "field": "message",
            "sources": ["expected", "official_committed"],
            "expected": "first",
            "actual": "changed",
        },
        {
            "stream": "rzcobs",
            "record": 2,
            "field": "$record",
            "sources": ["expected", "python_committed"],
            "expected": "present",
            "actual": "missing",
        },
    ]


class CommandRan(Exception):
    """Verification reached a command after it had read the decoder lock."""


def refuse_command(command: list[str], *, cwd: Path, environment: dict[str, str]) -> str:
    raise CommandRan("verify ran a command after reading the decoder lock")


def lock_packages(lockfile: Path) -> list[dict[str, str]]:
    """The name, version and source of each [[package]] block in a Cargo.lock file."""
    blocks = re.split(r"(?m)^\[\[package\]\]$", lockfile.read_text(encoding="utf-8"))[1:]
    return [dict(re.findall(r'(?m)^(name|version|source) = "([^"]*)"$', block)) for block in blocks]


def decoder_patch_entry(manifest: str) -> dict[str, str] | None:
    """The key/value pairs of the defmt-decoder entry in [patch.crates-io], or None."""
    section = re.search(r"(?ms)^\[patch\.crates-io\]$(.*?)(?=^\[|\Z)", manifest)
    if section is None:
        return None
    entry = re.search(r"(?m)^defmt-decoder\s*=\s*\{([^}]*)\}$", section.group(1))
    if entry is None:
        return None
    return dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', entry.group(1)))


def test_reference_decoder_patches_defmt_decoder_to_the_pinned_commit():
    entry = decoder_patch_entry(DECODER_MANIFEST.read_text(encoding="utf-8"))

    if entry is None:
        raise AssertionError("reference decoder Cargo.toml has no [patch.crates-io] entry for defmt-decoder")
    assert entry == {"git": "https://github.com/knurling-rs/defmt", "rev": PINNED_COMMIT}


def test_reference_decoder_lock_has_no_chrono_and_takes_defmt_decoder_from_the_pinned_commit():
    packages = lock_packages(DECODER_LOCK)

    locked_names = {package.get("name") for package in packages}
    if "chrono" in locked_names:
        raise AssertionError("reference decoder Cargo.lock still locks chrono")
    decoders = [
        (package.get("version"), package.get("source"))
        for package in packages
        if package.get("name") == "defmt-decoder"
    ]
    assert decoders == [("1.2.0", PINNED_SOURCE)]


CRATES_IO_VERSION, CRATES_IO_SOURCE = REFUSED_DECODER_LOCKS["crates_io"]
# Locks holding the pinned entry and a crates.io defmt-decoder entry. TOML reads the unspaced
# spelling of an entry exactly as it reads the Cargo-spaced one, so the guard must refuse both.
TWO_DECODER_LOCKS = {
    "pinned_and_crates_io": f"""version = 4

[[package]]
name = "defmt-decoder"
version = "1.2.0"
source = "{PINNED_SOURCE}"

[[package]]
name = "defmt-decoder"
version = "{CRATES_IO_VERSION}"
source = "{CRATES_IO_SOURCE}"
""",
    "pinned_and_crates_io_unspaced": f"""version = 4

[[package]]
name = "defmt-decoder"
version = "1.2.0"
source = "{PINNED_SOURCE}"

[[package]]
name="defmt-decoder"
version="{CRATES_IO_VERSION}"
source="{CRATES_IO_SOURCE}"
""",
}


@pytest.mark.parametrize(
    "case",
    [
        "pinned",
        "crates_io",
        "other_rev",
        "branch",
        "other_version",
        "pinned_and_crates_io",
        "pinned_and_crates_io_unspaced",
    ],
)
def test_verify_accepts_only_the_pinned_decoder_source(case, tmp_path, monkeypatch):
    monkeypatch.setattr(defmt_reference.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(defmt_reference, "run_command", refuse_command)
    evidence = tmp_path / "evidence.json"
    target = tmp_path / "target"
    if case == "pinned":
        # The committed lock is the one accepted source, so verify must get past the guard to its first command.
        with pytest.raises(CommandRan):
            defmt_reference.verify(evidence, target, write=False)
        return
    lock = tmp_path / "Cargo.lock"
    if case in TWO_DECODER_LOCKS:
        lock.write_text(TWO_DECODER_LOCKS[case], encoding="utf-8")
    else:
        version, source = REFUSED_DECODER_LOCKS[case]
        lock.write_text(
            f'version = 4\n\n[[package]]\nname = "defmt-decoder"\nversion = "{version}"\nsource = "{source}"\n',
            encoding="utf-8",
        )
    monkeypatch.setitem(defmt_reference.ORACLE_FILES, "decoder_cargo_lock", lock)

    assert defmt_reference.verify(evidence, target, write=False) == 1


@pytest.mark.parametrize(
    "package",
    [
        pytest.param("1", id="non-list"),
        pytest.param(
            f'''[
    {{ name = "defmt-decoder", version = "1.2.0", source = "{PINNED_SOURCE}" }},
    "not a table",
]''',
            id="non-table-entry",
        ),
    ],
)
def test_verify_refuses_malformed_package(package, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(defmt_reference.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(defmt_reference, "run_command", refuse_command)
    lock = tmp_path / "Cargo.lock"
    lock.write_text(f"version = 4\npackage = {package}\n", encoding="utf-8")
    monkeypatch.setitem(defmt_reference.ORACLE_FILES, "decoder_cargo_lock", lock)

    assert defmt_reference.verify(tmp_path / "evidence.json", tmp_path / "target", write=False) == 1
    assert capsys.readouterr().err.startswith("reference Cargo.lock must lock exactly one defmt-decoder ")


@pytest.mark.parametrize("relative_path", list(EXPLAINING_FILES.values()), ids=list(EXPLAINING_FILES))
def test_the_pinned_decoder_source_is_explained(relative_path):
    text = (ROOT / relative_path).read_text(encoding="utf-8")

    explained = all(term in text for term in PINNED_EXPLANATION_TERMS)
    if not explained:
        raise AssertionError(f"{relative_path} does not explain the pinned defmt-decoder source")
