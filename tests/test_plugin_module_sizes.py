"""Check the Claude Directory inspection limit for bundled server modules."""

from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
BUNDLED_PACKAGE = Path("plugins/agentic-hil/server/agentic_hil")
DIRECTORY_LIMIT = 262_144


def assert_bundled_modules_fit(root: Path) -> None:
    oversized = []
    for path in sorted((root / BUNDLED_PACKAGE).rglob("*.py")):
        if not path.is_file():
            continue
        size = len(path.read_bytes())
        if size > DIRECTORY_LIMIT:
            oversized.append(f"{path.relative_to(root).as_posix()} ({size} bytes)")
    if oversized:
        raise AssertionError(f"Oversized bundled modules (limit {DIRECTORY_LIMIT} bytes): {', '.join(oversized)}")


def test_every_bundled_python_module_fits_the_directory_limit() -> None:
    assert_bundled_modules_fit(REPOSITORY_ROOT)


def test_limit_accepts_262144_bytes_and_reports_nested_module_at_262145_bytes(tmp_path: Path) -> None:
    module = tmp_path / BUNDLED_PACKAGE / "backends" / "example.py"
    module.parent.mkdir(parents=True)
    module.write_bytes(b"#" * 262_144)
    assert_bundled_modules_fit(tmp_path)

    module.write_bytes(b"#" * 262_145)
    with pytest.raises(AssertionError) as error:
        assert_bundled_modules_fit(tmp_path)
    assert str(error.value) == (
        "Oversized bundled modules (limit 262144 bytes): "
        "plugins/agentic-hil/server/agentic_hil/backends/example.py (262145 bytes)"
    )
