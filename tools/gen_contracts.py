"""Generate dashboard/js/contracts.js from backend/contracts.py.

The dashboard has no build step, so its copy of the shared contract is generated
rather than hand-written. ``--check`` fails when the generated file is stale,
which the test suite enforces.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import contracts  # noqa: E402
from backend.config import PROJECT_ROOT  # noqa: E402

OUTPUT = PROJECT_ROOT / "dashboard" / "js" / "contracts.js"


def render_js() -> str:
    keys = ", ".join(f'"{key}"' for key in contracts.WS_TOP_LEVEL_KEYS)
    sources = ", ".join(f'"{source}"' for source in contracts.SOURCES)
    lines = [
        "// GENERATED FILE - do not edit.",
        "// Source of truth: backend/contracts.py.",
        "// Regenerate with: python tasks.py contracts",
        "",
        f"export const SCHEMA_VERSION = {contracts.WS_SCHEMA_VERSION};",
        f"export const WS_TOP_LEVEL_KEYS = [{keys}];",
        f"export const SOURCES = [{sources}];",
        f"export const HEATMAP_MIN_DBM = {contracts.HEATMAP_MIN_DBM};",
        f"export const HEATMAP_MAX_DBM = {contracts.HEATMAP_MAX_DBM};",
        f"export const DEFAULT_STRONG_DBM = {contracts.DEFAULT_STRONG_DBM};",
        f"export const DEFAULT_WEAK_BELOW_DBM = {contracts.DEFAULT_WEAK_BELOW_DBM};",
        f"export const POSITION_DISCLAIMER = {json.dumps(contracts.POSITION_DISCLAIMER)};",
        f"export const MAP_FRAME = {json.dumps(contracts.MAP_FRAME)};",
        "export function signalPct(dbm) {",
        "  if (dbm === null || dbm === undefined || Number.isNaN(Number(dbm))) return null;",
        "  return Math.max(0, Math.min(100, Math.round(2 * (Number(dbm) + 100))));",
        "}",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if the file is stale")
    args = parser.parse_args(argv)

    rendered = render_js()
    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
        if current != rendered:
            print(f"stale: {OUTPUT.relative_to(PROJECT_ROOT)} - run python tasks.py contracts")
            return 1
        print("dashboard contract file is up to date")
        return 0

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(rendered, encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
