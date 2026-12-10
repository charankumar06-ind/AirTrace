#!/usr/bin/env bash
# Start AirTrace on the Raspberry Pi (or any Linux) with the real boards on USB.
# The first run creates .venv and installs the packages.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  echo "First run: creating the virtual environment..."
  python3 -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
fi

exec .venv/bin/python -m backend.main "$@"
