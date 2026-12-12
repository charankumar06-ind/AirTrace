"""AirTrace entry point.

``python -m backend.main``                 read the RX board over USB serial
``python -m backend.main --simulate``      generate simulated serial lines
"""

from __future__ import annotations

import argparse
import logging

import uvicorn

from backend.api import create_app
from backend.config import get_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the AirTrace API and dashboard")
    parser.add_argument("--simulate", action="store_true", help="generate simulated serial lines")
    parser.add_argument("--host", default=None, help="bind address (default from config)")
    parser.add_argument("--port", type=int, default=None, help="port (default from config)")
    parser.add_argument("--log-level", default="info")
    return parser


# [ENTRY POINT]
# Reads CLI args (--simulate, --host, --port), builds the FastAPI app via
# create_app(), and starts the Uvicorn web server on http://127.0.0.1:8000.
def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format="%(levelname)s %(name)s: %(message)s")
    config = get_config()
    app = create_app(config, simulate=args.simulate)
    host = args.host or config.api.host
    port = args.port or config.api.port
    if not args.simulate:
        logging.getLogger("airtrace").info(
            "serial mode at %d baud; waiting for the RX board",
            config.serial.baud,
        )
    uvicorn.run(app, host=host, port=port, log_level=args.log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
