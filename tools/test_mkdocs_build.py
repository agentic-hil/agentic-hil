from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_mkdocs_build_strict(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    requirements = environment.get("AGENTIC_HIL_MKDOCS_INSTALL_REQUIREMENTS")
    if requirements:
        dependencies = tmp_path / "dependencies"
        subprocess.run(
            [
                sys.executable, "-m", "pip", "--disable-pip-version-check", "install",
                "--no-cache-dir", "--target", str(dependencies), "-r", requirements,
            ],
            cwd=root,
            check=True,
        )
        python_path = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = os.pathsep.join(filter(None, (str(dependencies), python_path)))

    result = subprocess.run(
        [sys.executable, "-m", "mkdocs", "build", "--strict", "--site-dir", str(tmp_path / "site")],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
