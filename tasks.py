"""Cross-platform task runner (replaces a Makefile).

Works identically on Windows and on the Raspberry Pi:

    python tasks.py test
    python tasks.py lint
    python tasks.py fmt
    python tasks.py contracts
    python tasks.py check-contracts
    python tasks.py run
    python tasks.py run-sim
    python tasks.py browser-check
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence

from backend.config import PROJECT_ROOT


def run(command: Sequence[str]) -> int:
    print(f"$ {' '.join(command)}", flush=True)
    completed = subprocess.run(command, cwd=PROJECT_ROOT, check=False)
    return completed.returncode


COMMANDS: dict[str, list[list[str]]] = {
    "test": [[sys.executable, "-m", "pytest", "-q"]],
    "lint": [
        [sys.executable, "-m", "ruff", "check", "."],
        [sys.executable, "-m", "ruff", "format", "--check", "."],
    ],
    "fmt": [
        [sys.executable, "-m", "ruff", "format", "."],
        [sys.executable, "-m", "ruff", "check", "--fix", "."],
    ],
    "contracts": [[sys.executable, "tools/gen_contracts.py"]],
    "check-contracts": [[sys.executable, "tools/gen_contracts.py", "--check"]],
    "run": [[sys.executable, "-m", "backend.main"]],
    "run-sim": [[sys.executable, "-m", "backend.main", "--simulate"]],
    "browser-check": [[sys.executable, "tools/ui_check.py"]],
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=sorted(COMMANDS))
    parser.add_argument("args", nargs=argparse.REMAINDER, help="passed to the task")
    args = parser.parse_args(argv)

    for command in COMMANDS[args.task]:
        code = run([*command, *args.args])
        if code != 0:
            return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
