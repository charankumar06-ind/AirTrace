"""Typed access to ``config.yaml``.

Every tunable in AirTrace lives in ``config.yaml``; this module validates it and
exposes it as plain typed objects. Unknown keys are rejected so a typo in the
YAML fails loudly instead of silently doing nothing.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.yaml"


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RoomConfig(_Section):
    """Default room used only until the user draws the real outline."""

    width_m: float = Field(gt=0)
    depth_m: float = Field(gt=0)
    height_m: float = Field(gt=0)


class PointConfig(_Section):
    x: float
    y: float
    z: float


class WifiConfig(_Section):
    channel: int = Field(ge=1, le=14)
    tx_rate_hz: int = Field(ge=1, le=200)


class SerialConfig(_Section):
    port: str | None = None
    baud: int = Field(ge=9600, le=3_000_000)


class WifiPanelConfig(_Section):
    """The Wi-Fi networks tab: how often the OS list is re-read."""

    auto_scan_s: float = Field(ge=2, le=600)


class SpatialConfig(_Section):
    """Interpolation tunables. The model is chosen automatically by LOO CV."""

    random_state: int = 42
    k_neighbours: int = Field(default=3, ge=1)
    idw_power: float = Field(default=2.0, gt=0)
    min_points_for_model: int = Field(default=8, ge=3)


class ApiConfig(_Section):
    host: str
    port: int = Field(ge=1, le=65535)
    ws_hz: float = Field(gt=0, le=20)


class SurveyConfig(_Section):
    """Recording window, validity rules and the honest heatmap limits."""

    record_seconds: float = Field(default=20.0, gt=1)
    countdown_seconds: float = Field(default=5.0, ge=0, le=30)
    discard_seconds: float = Field(default=2.0, ge=0)
    min_samples: int = Field(default=20, ge=5)
    max_loss_pct: float = Field(default=15.0, ge=0, le=100)
    strong_dbm: float = Field(default=-60.0, lt=0)
    weak_below_dbm: float = Field(default=-70.0, lt=0)
    unstable_std_db: float = Field(default=6.0, gt=0)
    rerecord_warn_db: float = Field(default=5.0, gt=0)
    rx_height_m: float | None = Field(default=1.0, ge=0.0, le=10.0)
    max_gap_m: float = Field(default=2.0, gt=0.1, le=20.0)
    walk_bin_seconds: float = Field(default=1.0, ge=0.5, le=10.0)
    walk_min_spacing_m: float = Field(default=0.4, ge=0.1, le=5.0)

    @model_validator(mode="after")
    def _window_and_thresholds(self) -> SurveyConfig:
        if self.discard_seconds >= self.record_seconds:
            raise ValueError("discard_seconds must be shorter than record_seconds")
        if self.weak_below_dbm >= self.strong_dbm:
            raise ValueError("weak_below_dbm must be below strong_dbm")
        return self


class PathsConfig(_Section):
    reports: str = "reports"
    database: str = "data/airtrace.db"

    def resolve(self, relative: str) -> Path:
        """Resolve a configured path against the project root."""
        path = Path(relative)
        return path if path.is_absolute() else PROJECT_ROOT / path


class ImpairmentConfig(_Section):
    """Deliberate simulator faults, so degraded UI states are exercised."""

    rssi_noise_db: float = Field(ge=0)
    loss_burst_every_s: float = Field(gt=0)
    loss_burst_seconds: float = Field(ge=0)
    loss_burst_ratio: float = Field(ge=0, le=1)
    dropout_at_s: float = Field(ge=0)
    dropout_seconds: float = Field(ge=0)
    stale_at_s: float = Field(ge=0)
    stale_seconds: float = Field(ge=0)
    base_loss_pct: float = Field(default=1.0, ge=0, le=50)


class SimulatorConfig(_Section):
    seed: int
    impairments: ImpairmentConfig


class AppConfig(_Section):
    room: RoomConfig
    tx: PointConfig
    wifi: WifiConfig
    serial: SerialConfig
    survey: SurveyConfig
    spatial: SpatialConfig
    api: ApiConfig
    wifi_panel: WifiPanelConfig
    paths: PathsConfig
    simulator: SimulatorConfig
    source: Literal["live", "simulated"] = "live"

    @model_validator(mode="after")
    def _points_inside_room(self) -> AppConfig:
        if not (0 <= self.tx.x <= self.room.width_m):
            raise ValueError("tx.x outside room width")
        if not (0 <= self.tx.y <= self.room.depth_m):
            raise ValueError("tx.y outside room depth")
        if not (0 <= self.tx.z <= self.room.height_m):
            raise ValueError("tx.z outside room height")
        return self


def load_config(path: str | Path | None = None) -> AppConfig:
    """Load and validate ``config.yaml``."""
    config_path = Path(path) if path is not None else CONFIG_PATH
    with config_path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    if not isinstance(raw, dict):
        raise ValueError(f"{config_path} must contain a YAML mapping")
    return AppConfig.model_validate(raw)


@lru_cache(maxsize=1)
def get_config() -> AppConfig:
    """Process-wide validated configuration."""
    return load_config()
