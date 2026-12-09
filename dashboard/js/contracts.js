// GENERATED FILE - do not edit.
// Source of truth: backend/contracts.py.
// Regenerate with: python tasks.py contracts

export const SCHEMA_VERSION = 8;
export const WS_TOP_LEVEL_KEYS = ["schema_version", "ts", "source", "status", "link", "tx", "room", "survey", "distance", "points", "recording", "last_result", "heatmap", "analysis", "suggest", "settings", "devices", "wifi", "sources", "debug", "health", "saved_at"];
export const SOURCES = ["live", "simulated"];
export const HEATMAP_MIN_DBM = -90;
export const HEATMAP_MAX_DBM = -35;
export const DEFAULT_STRONG_DBM = -60.0;
export const DEFAULT_WEAK_BELOW_DBM = -70.0;
export const POSITION_DISCLAIMER = "Signal strength (RSSI) from a fixed transmitter, measured at each point \u00b7 dBm";
export const MAP_FRAME = "origin lower-left, x right, y up the plan, metres";
export function signalPct(dbm) {
  if (dbm === null || dbm === undefined || Number.isNaN(Number(dbm))) return null;
  return Math.max(0, Math.min(100, Math.round(2 * (Number(dbm) + 100))));
}
