"""Fail if the running environment cannot import something app/ imports.

The image once shipped without asyncpg while app/sms_inbox.py imported it inside
a method, so the container started, died in lifespan, and the app answered 503
with nothing in the tests to catch it: the dev venv had the package, the image
did not. This walks every module under app/, collects the third-party modules
named in import statements at any depth (function bodies included), and asks
this interpreter whether each one is importable. Run it inside the image at
build time and it cannot happen again.

Stdlib and first-party imports are skipped. Exit code 1 lists what is missing.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

FIRST_PARTY = {"app", "tests", "scripts"}


def imported_modules(root: Path) -> dict[str, str]:
    """Map third-party module name -> first place it was imported, as file:line."""
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level or node.module is None:
                    continue
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top in FIRST_PARTY or top in sys.stdlib_module_names:
                    continue
                found.setdefault(top, f"{path}:{node.lineno}")
    return found


def missing(modules: dict[str, str]) -> dict[str, str]:
    return {
        name: where
        for name, where in modules.items()
        if importlib.util.find_spec(name) is None
    }


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent / "app"
    if not root.is_dir():
        print(f"no such directory: {root}", file=sys.stderr)
        return 2
    modules = imported_modules(root)
    gaps = missing(modules)
    if gaps:
        print("these imports are not available in this environment:", file=sys.stderr)
        for name, where in sorted(gaps.items()):
            print(f"  {name} (first imported at {where})", file=sys.stderr)
        return 1
    print(f"{len(modules)} third-party imports, all importable here")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
