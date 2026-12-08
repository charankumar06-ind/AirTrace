"""REST request bodies and the WebSocket snapshot check, validated by Pydantic."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# -- room, transmitter, points, settings ------------------------------------ #


class RoomRequest(_Strict):
    """Either a rectangle, a preset, or an explicit outline with obstacles."""

    width_m: float | None = Field(default=None, gt=0)
    depth_m: float | None = Field(default=None, gt=0)
    outline: list[list[float]] | None = None
    obstacles: list[Any] | None = None
    quality: str | None = None
    source: str | None = None
    sketch: dict[str, Any] | None = None
    preset: str | dict[str, Any] | None = None
    params: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _has_geometry(self) -> RoomRequest:
        if self.preset is None and self.outline is None and not (self.width_m and self.depth_m):
            raise ValueError("Give a width and depth, an outline, or a preset.")
        return self


class PresetRequest(_Strict):
    kind: Literal["rectangle", "l_shape", "u_shape", "t_shape"]
    params: dict[str, Any] = Field(default_factory=dict)
    quality: str | None = None


class TxRequest(_Strict):
    x: float
    y: float
    estimated_m: float | None = Field(default=None, ge=0, le=10)


class PointRecordRequest(_Strict):
    x: float
    y: float
    seconds: float | None = Field(default=None, ge=5, le=600)
    rx_height_m: float | None = Field(default=None, ge=0, le=10)
    point_id: int | None = None


class PointNoteRequest(_Strict):
    note: str = Field(default="", max_length=500)


class SettingsRequest(_Strict):
    record_seconds: float | None = Field(default=None, ge=5, le=600)
    max_gap_m: float | None = Field(default=None, ge=0.2, le=20)
    unstable_std_db: float | None = Field(default=None, gt=0, le=30)
    rerecord_warn_db: float | None = Field(default=None, gt=0, le=30)
    rx_height_m: float | None = Field(default=None, ge=0, le=10)
    strong_dbm: float | None = Field(default=None, lt=0, ge=-110)
    weak_below_dbm: float | None = Field(default=None, lt=0, ge=-110)


# -- devices ---------------------------------------------------------------- #


class DeviceSelectRequest(_Strict):
    mac: str | None = None


class SerialSettingsRequest(_Strict):
    port: str | None = None
    baud: int = Field(ge=9600, le=3_000_000)


class ImpairmentRequest(_Strict):
    kind: Literal["dropout", "stale", "loss_burst", "none"]
    seconds: float = Field(gt=0, le=600)


class SimPositionRequest(_Strict):
    x: float
    y: float


# -- surveys (schema 8) ------------------------------------------------------ #


class SurveyCreateRequest(_Strict):
    """A survey is one source and one network (BSSID) or one link."""

    source_type: Literal["tx_probe_router", "esp_now_link", "laptop_scan"] = "tx_probe_router"
    ssid: str = Field(default="", max_length=64)
    bssid: str = Field(default="all", max_length=32)
    channel: int | None = Field(default=None, ge=1, le=196)
    band: str = Field(default="2.4", max_length=8)
    anchor_known: bool = False
    anchor_x: float | None = None
    anchor_y: float | None = None
    anchor_height_m: float | None = Field(default=None, ge=0, le=10)
    tx_height_m: float | None = Field(default=None, ge=0, le=10)
    label: str = Field(default="", max_length=120)
    notes: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _anchor_needs_a_position(self) -> SurveyCreateRequest:
        if self.anchor_known and (self.anchor_x is None or self.anchor_y is None):
            raise ValueError("A known anchor needs x and y.")
        return self


class SurveyPatchRequest(_Strict):
    label: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=500)
    anchor_known: bool | None = None
    anchor_x: float | None = None
    anchor_y: float | None = None
    anchor_height_m: float | None = Field(default=None, ge=0, le=10)
    tx_height_m: float | None = Field(default=None, ge=0, le=10)
    model: str | None = Field(default=None, max_length=40)
    model_params: dict[str, Any] | None = None


# -- Wi-Fi networks --------------------------------------------------------- #


class WifiMineEntry(_Strict):
    ssid: str
    bssid: str


class WifiMineRequest(_Strict):
    ssid: str | None = None
    bssid: str | None = None
    mine: bool | None = None
    entries: list[WifiMineEntry] | None = None


class WifiAlertAckRequest(_Strict):
    id: str


# -- snapshot --------------------------------------------------------------- #

REQUIRED_SNAPSHOT_KEYS = (
    "schema_version",
    "ts",
    "source",
    "status",
    "tx",
    "room",
    "points",
    "recording",
    "heatmap",
    "analysis",
    "devices",
    "wifi",
    "sources",
    "debug",
    "health",
)


def validate_snapshot(payload: dict[str, Any]) -> None:
    """Fail loudly if the WS payload loses a documented top-level field."""
    missing = [key for key in REQUIRED_SNAPSHOT_KEYS if key not in payload]
    if missing:
        raise ValueError(f"snapshot missing keys: {', '.join(missing)}")
    if not isinstance(payload["points"], list):
        raise ValueError("snapshot points must be a list")
    if not isinstance(payload["recording"], dict):
        raise ValueError("snapshot recording must be an object")
