"""Check the flash guide's explanation of verdicts and failure evidence."""

from __future__ import annotations

import re
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def test_flash_verdicts_explain_ignored_image_echoes_and_decisive_diagnostics() -> None:
    guide = (REPOSITORY_ROOT / "docs" / "use-cases" / "flash-and-reset.md").read_text(encoding="utf-8")
    section = guide.partition("\n## Flash verdicts\n")[2].split("\n## ", 1)[0].casefold()
    paragraphs = [" ".join(paragraph.split()) for paragraph in section.split("\n\n")]
    required_explanations = (
        ("exit", "zero"),
        ("stm32cubeprogrammer", "download verified successfully"),
        ("openocd", "success marker"),
        ("pyocd", "readback", "verif"),
        ("image path", "basename", "echo", "ignor"),
        ("backend_error", "original", "diagnostic", "redact"),
        ("failure", "classif"),
    )
    has_explanations = all(
        any(all(term in paragraph for term in terms) for paragraph in paragraphs)
        for terms in required_explanations
    )
    has_filename_example = re.search(r"`[^`\s]*(?:failure|failed|error|mismatch)[^`\s]*\.(?:elf|srec|hex|bin|axf)`", section)

    if not (has_explanations and has_filename_example):
        raise AssertionError(
            "The flash guide must explain exit status and backend verdicts, ignored image path and basename echoes with a filename example, "
            "and the original decisive diagnostic in backend_error."
        )
