"""The single source of truth for AirTrace contracts.

Dashboard constants are generated into ``dashboard/js/contracts.js`` by
``tools/gen_contracts.py``. No signal values, MACs, channels, SSIDs or room
sizes are baked into the JS contract.
"""

from __future__ import annotations

from backend.config import RoomConfig

#: Valid RSSI bounds on parsed P lines (dBm).
RSSI_MIN_DBM = -120
RSSI_MAX_DBM = 0

#: Coverage thresholds (dBm): strong >= -60, fair -70 .. -60, weak < -70.
DEFAULT_STRONG_DBM = -60.0
DEFAULT_WEAK_BELOW_DBM = -70.0

#: Heatmap display scale (dBm), fixed across UI and PNG export.
HEATMAP_MIN_DBM = -90
HEATMAP_MAX_DBM = -35

#: Footer label.
POSITION_DISCLAIMER = (
    "Signal strength (RSSI) from a fixed transmitter, measured at each point · dBm"
)

#: Coordinates of the map frame: origin at the lower-left of the room outline.
MAP_FRAME = "origin lower-left, x right, y up the plan, metres"


def signal_pct(dbm: float) -> int:
    """Estimated signal %: clamp(2 * (dBm + 100), 0, 100)."""
    return int(max(0, min(100, round(2.0 * (float(dbm) + 100.0)))))


# --------------------------------------------------------------------------- #
# WebSocket / REST contract
# --------------------------------------------------------------------------- #

WS_SCHEMA_VERSION = 8

#: Shown in the About box and by ``/api/version``.
APP_VERSION = "9.2.0"

WS_TOP_LEVEL_KEYS: tuple[str, ...] = (
    "schema_version",
    "ts",
    "source",
    "status",
    "link",
    "tx",
    "room",
    "survey",
    "distance",
    "points",
    "recording",
    "last_result",
    "heatmap",
    "analysis",
    "suggest",
    "settings",
    "devices",
    "wifi",
    "sources",
    "debug",
    "health",
    "saved_at",
)

SOURCE_LIVE = "live"
SOURCE_SIMULATED = "simulated"
SOURCES: tuple[str, ...] = (SOURCE_LIVE, SOURCE_SIMULATED)

REST_ENDPOINTS: tuple[str, ...] = (
    "/api/config",
    "/api/health",
    "/api/devices",
    "/api/devices/scan",
    "/api/devices/select",
    "/api/devices/serial",
    "/api/source/v2",
    "/api/source/v2/scan",
    "/api/tx/v2",
    "/api/wifi/networks",
    "/api/wifi/scan",
    "/api/wifi/mine",
    "/api/wifi/alerts/ack",
    "/api/wifi/autoscan",
    "/api/room",
    "/api/room/preset",
    "/api/room/sketch",
    "/api/room/solve-walls",
    "/api/tx",
    "/api/rx",
    "/api/distance",
    "/api/method",
    "/api/survey",
    "/api/survey/new",
    "/api/survey/reset",
    "/api/survey/active",
    "/api/grid",
    "/api/points",
    "/api/points/record",
    "/api/points/cancel",
    "/api/points/suggest",
    "/api/points/{point_id}",
    "/api/points/clear",
    "/api/heatmap",
    "/api/analysis",
    "/api/export/png",
    "/api/export/csv",
    "/api/settings",
    "/api/simulate/impairment",
    "/api/simulate/position",
    "/api/surveys",
    "/api/surveys/{survey_id}",
    "/api/models",
    "/api/backup/export",
    "/api/backup/list",
    "/api/backup/restore",
    "/api/version",
)


def room_to_three(x: float, y: float, z: float, room: RoomConfig) -> tuple[float, float, float]:
    """Map room coordinates to three.js Y-up coordinates (kept for tooling)."""
    return (x - room.width_m / 2.0, z, y - room.depth_m / 2.0)
