"""The image must be able to import everything app/ imports.

A missing asyncpg in the image took the live app down at startup while the dev
venv, and so every test, had the package. These tests pin the checker that the
Dockerfile now runs at build time.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECKER = ROOT / "scripts" / "check_runtime_imports.py"


def test_every_import_in_app_is_importable_here() -> None:
    result = subprocess.run(
        [sys.executable, str(CHECKER), str(ROOT / "app")],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "all importable here" in result.stdout


def test_the_checker_flags_an_import_the_environment_does_not_have(tmp_path: Path) -> None:
    """The guard must fail on a package that is not installed, including a lazy one."""
    package = tmp_path / "app"
    package.mkdir()
    (package / "module.py").write_text(
        "def connect():\n"
        "    import not_a_real_package_xyz\n"
        "    return not_a_real_package_xyz\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(CHECKER), str(package)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    assert "not_a_real_package_xyz" in result.stderr
    assert "module.py:2" in result.stderr


def test_the_checker_ignores_stdlib_and_first_party_imports(tmp_path: Path) -> None:
    package = tmp_path / "app"
    package.mkdir()
    (package / "module.py").write_text(
        "import json\nfrom pathlib import Path\nfrom app.core import config\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(CHECKER), str(package)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
