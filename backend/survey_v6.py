"""The v6 survey: one room polygon, one transmitter, free recorded points.

Owns the active recording window, the point list, the cached heatmap and
coverage results. Anything that changes points, transmitter or room invalidates
the caches; the render loop never recomputes the interpolation.

A survey (schema 8) is the unit of work. This class tracks one active survey:
points, measurement method and the optional dense-grid guide belong to it.
Reset clears the active survey only; older surveys keep their rows.
"""

from __future__ import annotations

import logging
import math
import time
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from backend import coverage, grid_survey, heatmap
from backend import plan as plan_mod
from backend import points as points_mod
from backend.config import AppConfig
from backend.points import PointRecorder
from backend.store import Store

LOG = logging.getLogger("airtrace.survey")

POINTS_KEY = "points_v6"
ROOM_KEY = "room_v6"
TX_KEY = "tx_v6"
RX_KEY = "rx_v8"
ACTIVE_SURVEY_KEY = "active_survey_v8"
GRID_KEY_PREFIX = "grid_v8"
GRID_FAIL_KEY_PREFIX = "grid_fail_v8"


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


class SurveyV6:
    def __init__(self, config: AppConfig, store: Store, source: str) -> None:
        self.config = config
        self.store = store
        self.source = source
        self.room: plan_mod.RoomPlan = self._load_room()
        tx = self._load_tx()
        self.tx_x: float = tx[0]
        self.tx_y: float = tx[1]
        self.tx_estimated_m: float | None = tx[2]
        self.tx_placed: bool = tx[3]
        rx = self._load_rx()
        self.rx_x: float | None = rx[0]
        self.rx_y: float | None = rx[1]
        self.rx_placed: bool = rx[2]
        self.recorder: PointRecorder | None = None
        self.last_result: dict[str, Any] | None = None
        self.last_warning: str | None = None
        self._heat: heatmap.HeatResult | None = None
        self._analysis: dict[str, Any] | None = None
        self._suggest: dict[str, Any] | None = None
        self._suggest_key: tuple[Any, ...] | None = None
        self._model_key: tuple[Any, ...] | None = None
        self.points: list[dict[str, Any]] = []
        self.survey_row: dict[str, Any] | None = None
        self.active_survey_id: int | None = None
        self.method: str = "auto"
        self.method_params: dict[str, Any] = heatmap.normalise_params(None, config)
        self._ensure_active_survey()
        self.reload_points(migrate=True)

    # -- persistence ------------------------------------------------------- #

    def _load_room(self) -> plan_mod.RoomPlan:
        stored = self.store.get_setting(ROOM_KEY)
        if isinstance(stored, dict):
            try:
                return plan_mod.RoomPlan.from_dict(stored)
            except ValueError as error:
                LOG.warning("stored room plan ignored: %s", error)
        return plan_mod.rectangle(
            self.config.room.width_m,
            self.config.room.depth_m,
            quality="Room size from the configuration file — edit it if it is not measured.",
        )

    def _load_tx(self) -> tuple[float, float, float | None, bool]:
        stored = self.store.get_setting(TX_KEY)
        if isinstance(stored, dict) and "x" in stored and "y" in stored:
            x = float(stored["x"])
            y = float(stored["y"])
            if self.room.contains(x, y, ignore_obstacles=True):
                estimated = stored.get("estimated_m")
                return (
                    x,
                    y,
                    None if estimated is None else float(estimated),
                    bool(stored.get("placed")),
                )
        return (self.config.tx.x, self.config.tx.y, None, False)

    def _load_rx(self) -> tuple[float | None, float | None, bool]:
        stored = self.store.get_setting(RX_KEY)
        if isinstance(stored, dict) and stored.get("x") is not None:
            x = float(stored["x"])
            y = float(stored["y"])
            if self.room.contains(x, y, ignore_obstacles=True):
                return (x, y, True)
        return (None, None, False)

    def _save_room(self) -> None:
        try:
            self.store.set_setting(ROOM_KEY, self.room.to_dict())
        except Exception as error:  # noqa: BLE001
            LOG.warning("room persistence failed: %s", error)

    def _save_tx(self) -> None:
        try:
            self.store.set_setting(
                TX_KEY,
                {
                    "x": self.tx_x,
                    "y": self.tx_y,
                    "estimated_m": self.tx_estimated_m,
                    "placed": self.tx_placed,
                },
            )
        except Exception as error:  # noqa: BLE001
            LOG.warning("TX persistence failed: %s", error)

    def _save_rx(self) -> None:
        if self.rx_x is None or self.rx_y is None:
            return
        try:
            self.store.set_setting(RX_KEY, {"x": self.rx_x, "y": self.rx_y})
        except Exception as error:  # noqa: BLE001
            LOG.warning("RX persistence failed: %s", error)

    # -- active survey ----------------------------------------------------- #

    def _ensure_active_survey(self) -> None:
        stored = self.store.get_setting(ACTIVE_SURVEY_KEY)
        row: dict[str, Any] | None = None
        if isinstance(stored, (int, float)) or (isinstance(stored, str) and stored.isdigit()):
            row = self.store.get_survey(int(stored))
        if row is None:
            row = self.store.latest_survey()
        if row is None:
            row = self._create_survey_row("Survey 1")
        self._adopt_survey(row)

    def _next_label(self) -> str:
        try:
            count = len(self.store.list_surveys())
        except Exception:  # noqa: BLE001
            count = 0
        return f"Survey {count + 1}"

    def _create_survey_row(self, label: str | None = None) -> dict[str, Any]:
        room = self.room.to_dict()
        row = self.store.create_survey(
            {
                "label": label or self._next_label(),
                "source_type": "esp_now_link",
                "room_length_m": room.get("width_m"),
                "room_breadth_m": room.get("depth_m"),
                "room_json": room,
                "notes": "Created automatically by the AirTrace dashboard.",
            }
        )
        return row

    def _adopt_survey(self, row: dict[str, Any]) -> None:
        self.survey_row = row
        self.active_survey_id = int(row["id"])
        try:
            self.store.set_setting(ACTIVE_SURVEY_KEY, self.active_survey_id)
        except Exception as error:  # noqa: BLE001
            LOG.warning("active survey persistence failed: %s", error)
        self.method = heatmap.normalise_method(str(row.get("model") or "auto"))
        raw_params = row.get("model_params")
        self.method_params = heatmap.normalise_params(
            raw_params if isinstance(raw_params, dict) else None, self.config
        )
        self._model_key = None

    def survey_payload(self) -> dict[str, Any]:
        row = self.survey_row or {}
        values = [float(point["median_dbm"]) for point in self.points]
        return {
            "id": self.active_survey_id,
            "label": row.get("label") or "",
            "status": "empty" if not self.points else "in_progress",
            "source_type": row.get("source_type") or "esp_now_link",
            "created_at": row.get("created_at"),
            "points": len(self.points),
            "method": self.method,
            "method_label": heatmap.MODEL_LABELS.get(self.method, self.method),
            "method_params": self.method_params,
            "methods": [
                {
                    "id": method,
                    "label": heatmap.MODEL_LABELS.get(method, method),
                }
                for method in heatmap.SELECTABLE_METHODS
            ],
            "measured_range_dbm": (
                [round(min(values), 1), round(max(values), 1)] if values else None
            ),
            "room": {
                "width_m": round(self.room.width_m, 2),
                "depth_m": round(self.room.depth_m, 2),
                "area_m2": round(self.room.area_m2, 1),
            },
            "grid": self.grid_payload(),
        }

    def list_survey_summaries(self) -> list[dict[str, Any]]:
        counts = self.store.count_points_by_survey(self.source)
        rooms = self.store.list_surveys()
        out: list[dict[str, Any]] = []
        for row in rooms:
            out.append(
                {
                    "id": row["id"],
                    "label": row.get("label") or "",
                    "created_at": row.get("created_at"),
                    "updated_at": row.get("updated_at"),
                    "source_type": row.get("source_type"),
                    "model": row.get("model") or "",
                    "points": counts.get(int(row["id"]), 0),
                    "active": int(row["id"]) == self.active_survey_id,
                }
            )
        return out

    def new_survey(self, label: str | None = None) -> dict[str, Any]:
        """Start a new survey; the current survey keeps all its points."""
        if self.recorder is not None:
            self.recorder = None
            self.last_result = None
        row = self._create_survey_row(label)
        self._adopt_survey(row)
        self.invalidate()
        self.reload_points()
        return self.survey_payload()

    def reset_survey(self, label: str | None = None) -> dict[str, Any]:
        """Clear the active survey's points, then start a fresh survey."""
        previous_id = self.active_survey_id
        self.recorder = None
        self.last_result = None
        self.last_warning = None
        removed = 0
        if previous_id is not None:
            removed = self.store.clear_points(self.source, previous_id)
            self.store.clear_measurements(previous_id)
            with suppress(Exception):
                self.store.set_setting(f"{GRID_KEY_PREFIX}:{previous_id}", None)
                self.store.set_setting(f"{GRID_FAIL_KEY_PREFIX}:{previous_id}", None)
            try:
                self.store.update_survey(
                    previous_id,
                    {"notes": f"Reset and closed at {_utc_iso()}; its points were removed."},
                )
            except Exception as error:  # noqa: BLE001
                LOG.warning("could not annotate the reset survey: %s", error)
        row = self._create_survey_row(label or self._next_label())
        self._adopt_survey(row)
        self.invalidate()
        self.reload_points()
        payload = self.survey_payload()
        payload["removed_points"] = int(removed)
        return payload

    def set_active_survey(self, survey_id: int) -> dict[str, Any]:
        row = self.store.get_survey(int(survey_id))
        if row is None:
            raise ValueError("That survey does not exist.")
        if self.recorder is not None:
            raise ValueError("Finish or cancel the recording before you switch surveys.")
        self._adopt_survey(row)
        self.invalidate()
        self.reload_points()
        return self.survey_payload()

    def delete_survey(self, survey_id: int) -> dict[str, Any]:
        if int(survey_id) == self.active_survey_id:
            raise ValueError("That is the active survey. Reset it or start a new survey instead.")
        row = self.store.get_survey(int(survey_id))
        if row is None:
            raise ValueError("That survey does not exist.")
        removed = self.store.delete_survey(int(survey_id))
        with suppress(Exception):
            self.store.set_setting(f"{GRID_KEY_PREFIX}:{int(survey_id)}", None)
            self.store.set_setting(f"{GRID_FAIL_KEY_PREFIX}:{int(survey_id)}", None)
        return {"deleted": int(survey_id), **removed}

    # -- measurement method ------------------------------------------------ #

    def set_method(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        choice = heatmap.normalise_method(method)
        options = heatmap.normalise_params(
            params if params is not None else self.method_params, self.config
        )
        self.method = choice
        self.method_params = options
        if self.active_survey_id is not None:
            self.store.update_survey(
                self.active_survey_id, {"model": choice, "model_params": options}
            )
        self.invalidate()
        return {
            "id": self.active_survey_id,
            "method": self.method,
            "method_label": heatmap.MODEL_LABELS.get(self.method, self.method),
            "method_params": self.method_params,
            "methods": [
                {"id": item, "label": heatmap.MODEL_LABELS.get(item, item)}
                for item in heatmap.SELECTABLE_METHODS
            ],
        }

    # -- dense grid -------------------------------------------------------- #

    def _grid_key(self) -> str | None:
        if self.active_survey_id is None:
            return None
        return f"{GRID_KEY_PREFIX}:{self.active_survey_id}"

    def set_grid(
        self,
        *,
        spacing_m: float | None = None,
        cols: int | None = None,
        rows: int | None = None,
        samples_per_point: int = 1,
    ) -> dict[str, Any]:
        spec = grid_survey.build_spec(
            self.room,
            spacing_m=spacing_m,
            cols=cols,
            rows=rows,
            samples_per_point=samples_per_point,
        )
        key = self._grid_key()
        if key is None:
            raise ValueError("No active survey to attach the grid to.")
        self.store.set_setting(key, spec)
        with suppress(Exception):
            self.store.set_setting(self._grid_fail_key(), None)
        return self.grid_payload()

    def clear_grid(self) -> dict[str, Any]:
        key = self._grid_key()
        if key is not None:
            self.store.set_setting(key, None)
            with suppress(Exception):
                self.store.set_setting(self._grid_fail_key(), None)
        return self.grid_payload()

    def _grid_fail_key(self) -> str | None:
        if self.active_survey_id is None:
            return None
        return f"{GRID_FAIL_KEY_PREFIX}:{self.active_survey_id}"

    def grid_failures(self) -> dict[str, Any]:
        key = self._grid_fail_key()
        stored = self.store.get_setting(key) if key else None
        return stored if isinstance(stored, dict) else {}

    def _note_grid_failure(self, x: float, y: float, reason: str) -> None:
        """Mark the grid target at this spot as failed but retryable."""
        key = self._grid_fail_key()
        grid_key = self._grid_key()
        if key is None or grid_key is None:
            return
        spec = self.store.get_setting(grid_key)
        if not isinstance(spec, dict):
            return
        tolerance = max(0.2, float(spec.get("spacing_m") or 1.0) * 0.3)
        target = next(
            (
                item
                for item in spec.get("targets") or []
                if math.hypot(float(item["x"]) - x, float(item["y"]) - y) <= tolerance
            ),
            None,
        )
        if target is None:
            return
        failures = self.grid_failures()
        failures[str(target["index"])] = {
            "at": _utc_iso(),
            "reason": reason[:200],
            "x": target["x"],
            "y": target["y"],
        }
        with suppress(Exception):
            self.store.set_setting(key, failures)

    def grid_payload(self) -> dict[str, Any]:
        key = self._grid_key()
        spec = self.store.get_setting(key) if key else None
        if not isinstance(spec, dict):
            spec = None
        return grid_survey.progress(spec, self.points, failures=self.grid_failures())

    def reload_points(self, *, migrate: bool = False) -> None:
        if migrate:
            moved = self.store.migrate_cells_to_points(self.source)
            if moved:
                LOG.info("migrated %d old cell measurements to points", moved)
        rows = self.store.list_points(self.source, self.active_survey_id)
        self.points = [
            points_mod.point_payload(
                row,
                strong_dbm=self.config.survey.strong_dbm,
                weak_below_dbm=self.config.survey.weak_below_dbm,
            )
            for row in rows
        ]
        self.invalidate()

    def invalidate(self) -> None:
        self._heat = None
        self._analysis = None
        self._suggest = None
        self._suggest_key = None

    # -- room & transmitter ------------------------------------------------ #

    def set_room(self, raw: dict[str, Any]) -> plan_mod.RoomPlan:
        if raw.get("preset"):
            preset = raw["preset"]
            if isinstance(preset, str):
                self.room = plan_mod.from_preset(preset, raw.get("params") or {})
            else:
                self.room = plan_mod.from_preset(
                    str(preset.get("kind") or "rectangle"),
                    {**raw.get("params", {}), **{k: v for k, v in preset.items() if k != "kind"}},
                )
        elif raw.get("width_m") is not None and raw.get("depth_m") is not None:
            self.room = plan_mod.rectangle(float(raw["width_m"]), float(raw["depth_m"]))
        else:
            self.room = plan_mod.normalize(raw)
        self.room.custom = True
        if not self.room.contains(self.tx_x, self.tx_y, ignore_obstacles=True):
            min_x, min_y, max_x, max_y = self.room.bounds
            self.tx_x = round(min(max_x - 1e-3, max(min_x, self.tx_x)), 3)
            self.tx_y = round(min(max_y - 1e-3, max(min_y, self.tx_y)), 3)
            self._save_tx()
        if (
            self.rx_x is not None
            and self.rx_y is not None
            and not self.room.contains(self.rx_x, self.rx_y, ignore_obstacles=True)
        ):
            self.rx_x = None
            self.rx_y = None
            self.rx_placed = False
        self._save_room()
        self.invalidate()
        return self.room

    def set_tx(self, x: float, y: float, estimated_m: float | None = None) -> dict[str, Any]:
        if not self.room.contains(x, y, ignore_obstacles=True):
            raise ValueError("The transmitter must be inside the room outline.")
        self.tx_x = round(float(x), 3)
        self.tx_y = round(float(y), 3)
        self.tx_estimated_m = None if estimated_m is None else max(0.0, float(estimated_m))
        self.tx_placed = True
        self._save_tx()
        self.invalidate()
        return self.tx_payload()

    def tx_payload(self) -> dict[str, Any]:
        return {
            "x": self.tx_x,
            "y": self.tx_y,
            "estimated_m": self.tx_estimated_m,
            "placed": self.tx_placed,
        }

    def set_rx(self, x: float, y: float) -> dict[str, Any]:
        if not self.room.contains(x, y, ignore_obstacles=True):
            raise ValueError("The receiver must be inside the room outline.")
        self.rx_x = round(float(x), 3)
        self.rx_y = round(float(y), 3)
        self.rx_placed = True
        self._save_rx()
        return self.distance_payload()

    def rx_position(self) -> tuple[float, float] | None:
        """The receiver position: the live spot, the manual mark, or the last point."""
        if self.recorder is not None:
            return (float(self.recorder.x), float(self.recorder.y))
        if self.rx_placed and self.rx_x is not None and self.rx_y is not None:
            return (float(self.rx_x), float(self.rx_y))
        if self.points:
            last = self.points[-1]
            return (float(last["x"]), float(last["y"]))
        return None

    def rx_payload(self) -> dict[str, Any]:
        position = self.rx_position()
        if position is None:
            return {"x": None, "y": None, "available": False}
        return {"x": round(position[0], 3), "y": round(position[1], 3), "available": True}

    def distance_payload(self) -> dict[str, Any]:
        """TX-RX distance from the mapped positions, never from RSSI."""
        rx = self.rx_position()
        base = {
            "available": False,
            "distance_m": None,
            "distance_3d_m": None,
            "tx": self.tx_payload(),
            "rx": self.rx_payload(),
            "reason": None,
            "basis": "mapped positions",
        }
        if not self.tx_placed:
            return {**base, "reason": "TX position not set."}
        if rx is None:
            return {**base, "reason": "Distance unavailable: RX position not set."}
        distance = math.hypot(self.tx_x - rx[0], self.tx_y - rx[1])
        height = None
        if self.config.survey.rx_height_m is not None:
            height = abs(float(self.config.tx.z) - float(self.config.survey.rx_height_m))
        return {
            **base,
            "available": True,
            "distance_m": round(distance, 3),
            "distance_3d_m": round(math.hypot(distance, height), 3)
            if height is not None
            else None,
            "tx": self.tx_payload(),
            "rx": self.rx_payload(),
        }

    # -- thresholds & settings --------------------------------------------- #

    def set_thresholds(self, strong_dbm: float, weak_below_dbm: float) -> dict[str, float]:
        if weak_below_dbm >= strong_dbm:
            raise ValueError("The weak threshold must be below the strong threshold.")
        self.config = self.config.model_copy(
            update={
                "survey": self.config.survey.model_copy(
                    update={"strong_dbm": strong_dbm, "weak_below_dbm": weak_below_dbm}
                )
            }
        )
        self.store.set_setting(
            "thresholds_v6", {"strong_dbm": strong_dbm, "weak_below_dbm": weak_below_dbm}
        )
        self.reload_points()
        return {"strong_dbm": strong_dbm, "weak_below_dbm": weak_below_dbm}

    def thresholds(self) -> dict[str, float]:
        return {
            "strong_dbm": self.config.survey.strong_dbm,
            "weak_below_dbm": self.config.survey.weak_below_dbm,
        }

    def settings_payload(self) -> dict[str, Any]:
        return {
            "record_seconds": self.config.survey.record_seconds,
            "record_choices": points_mod.RECORD_CHOICES,
            "discard_seconds": self.config.survey.discard_seconds,
            "min_samples": self.config.survey.min_samples,
            "max_loss_pct": self.config.survey.max_loss_pct,
            "max_gap_m": self.config.survey.max_gap_m,
            "strong_dbm": self.config.survey.strong_dbm,
            "weak_below_dbm": self.config.survey.weak_below_dbm,
            "unstable_std_db": self.config.survey.unstable_std_db,
            "rerecord_warn_db": self.config.survey.rerecord_warn_db,
            "rx_height_m": self.config.survey.rx_height_m,
            "min_points_analysis": self.config.spatial.min_points_for_model,
            "survey_role": self.store.get_setting("survey_role_v6") or "TX fixed, RX moves",
        }

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "record_seconds",
            "max_gap_m",
            "unstable_std_db",
            "rerecord_warn_db",
            "rx_height_m",
            "survey_role",
        }
        survey_patch = {k: patch[k] for k in allowed if k in patch and patch[k] is not None}
        if "record_seconds" in survey_patch:
            survey_patch["record_seconds"] = max(
                5.0, min(600.0, float(survey_patch["record_seconds"]))
            )
        if "max_gap_m" in survey_patch:
            survey_patch["max_gap_m"] = max(0.2, min(20.0, float(survey_patch["max_gap_m"])))
        if survey_patch:
            self.config = self.config.model_copy(
                update={"survey": self.config.survey.model_copy(update=survey_patch)}
            )
            self.store.set_setting("survey_v6", survey_patch)
            self.invalidate()
        if patch.get("survey_role") is not None:
            self.store.set_setting("survey_role_v6", patch["survey_role"])
        if patch.get("strong_dbm") is not None or patch.get("weak_below_dbm") is not None:
            self.set_thresholds(
                float(patch.get("strong_dbm", self.config.survey.strong_dbm)),
                float(patch.get("weak_below_dbm", self.config.survey.weak_below_dbm)),
            )
        return self.settings_payload()

    # -- recording --------------------------------------------------------- #

    def start_recording(
        self,
        now: float,
        x: float,
        y: float,
        *,
        seconds: float | None = None,
        rx_height_m: float | None = None,
        expected: int = 0,
        received: int = 0,
        src_mac: str | None = None,
        point_id: int | None = None,
        channel: int | None = None,
        bssid: str | None = None,
        source_type: str = "esp_now_link",
        target_samples: int | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        if self.recorder is not None:
            raise ValueError("A recording is already running — wait for it to finish or cancel it.")
        if not self.tx_placed:
            raise ValueError("Place the transmitter on the map first (step 3).")
        if not self.room.contains(x, y):
            raise ValueError(
                "That spot is outside the room (or inside an obstacle). Click inside the room plan."
            )
        previous = None
        if point_id is not None:
            previous = next((p for p in self.points if p["id"] == int(point_id)), None)
            if previous is None:
                raise ValueError("That point no longer exists.")
        duration = float(seconds) if seconds is not None else self.config.survey.record_seconds
        duration = max(5.0, min(600.0, duration))
        # A target below the survey minimum would end the window with too few
        # readings and reject an otherwise good spot. The minimum wins.
        target = (
            None
            if target_samples is None
            else max(int(self.config.survey.min_samples), int(target_samples))
        )
        if target is not None:
            if timeout_s is not None:
                window_timeout = max(1.0, float(timeout_s))
            else:
                # Two seconds past the expected time for N readings.
                rate = (
                    float(self.config.wifi.tx_rate_hz)
                    if source_type == "esp_now_link"
                    else 1.0 / points_mod.BEACON_INTERVAL_S
                )
                window_timeout = max(
                    points_mod.DEFAULT_WINDOW_TIMEOUT_S, target / max(1.0, rate) + 2.0
                )
        else:
            window_timeout = None if timeout_s is None else max(1.0, float(timeout_s))
        height = self.config.survey.rx_height_m if rx_height_m is None else float(rx_height_m)
        self.recorder = PointRecorder(
            x=float(x),
            y=float(y),
            started=now,
            duration=duration,
            discard=max(0.0, float(self.config.survey.discard_seconds)),
            started_expected=expected,
            started_received=received,
            src_mac=src_mac,
            rx_height_m=height,
            point_id=int(point_id) if point_id is not None else None,
            previous=previous,
            channel=channel,
            bssid=bssid,
            source_type=source_type,
            target_samples=target,
            timeout_s=window_timeout,
        )
        self.rx_x = round(float(x), 3)
        self.rx_y = round(float(y), 3)
        self.rx_placed = True
        self._save_rx()
        if height is not None:
            self.config = self.config.model_copy(
                update={"survey": self.config.survey.model_copy(update={"rx_height_m": height})}
            )
        self.last_warning = None
        self.last_result = None
        return self.recorder.progress(now)

    def reload_all(self) -> None:
        """Re-read the project after a restore: room, TX, RX and points."""
        self.recorder = None
        self.room = self._load_room()
        tx = self._load_tx()
        self.tx_x, self.tx_y, self.tx_estimated_m, self.tx_placed = tx
        rx = self._load_rx()
        self.rx_x, self.rx_y, self.rx_placed = rx
        self._heat = None
        self._analysis = None
        self._suggest = None
        self._model_key = None
        self._ensure_active_survey()
        self.reload_points(migrate=False)

    def add(
        self,
        now: float,
        rssi: float,
        src_mac: str | None = None,
        *,
        seq: int | None = None,
        count: int | None = None,
        lost: int | None = None,
        basis: str | None = None,
    ) -> None:
        if self.recorder is not None:
            self.recorder.add(
                now, rssi, src_mac, seq=seq, count=count, lost=lost, basis=basis
            )

    def cancel(self, now: float) -> dict[str, Any]:
        if self.recorder is None:
            return {"cancelled": False, "message": "No recording was running."}
        self.recorder = None
        self.last_result = {"accepted": False, "cancelled": True, "message": "Recording cancelled."}
        return self.last_result

    def abort(self, reason: str) -> dict[str, Any]:
        self.recorder = None
        self.last_warning = reason
        self.last_result = {"accepted": False, "aborted": True, "message": reason}
        return self.last_result

    def tick(
        self,
        now: float,
        expected: int,
        received: int,
        *,
        stale: bool,
        alive: dict[str, Any] | None = None,
    ) -> None:
        recorder = self.recorder
        if recorder is None:
            return
        if stale:
            self.abort("Recording stopped: no packets for 2 s. Check the receiver and transmitter.")
            return
        elapsed = now - recorder.started
        target_done = (
            recorder.target_samples is not None
            and recorder.sample_count >= recorder.target_samples
            and elapsed >= recorder.discard
        )
        if elapsed >= recorder.window_s or target_done:
            self.finish(now, expected, received, alive=alive)

    def finish(
        self,
        now: float,
        expected: int,
        received: int,
        *,
        alive: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        recorder = self.recorder
        if recorder is None:
            raise ValueError("No recording is running.")
        self.recorder = None
        result = points_mod.summarize(
            recorder,
            now=now,
            expected=expected,
            received=received,
            min_samples=self.config.survey.min_samples,
            max_loss_pct=self.config.survey.max_loss_pct,
            unstable_std_db=self.config.survey.unstable_std_db,
            rerecord_warn_db=self.config.survey.rerecord_warn_db,
            strong_dbm=self.config.survey.strong_dbm,
            weak_below_dbm=self.config.survey.weak_below_dbm,
            alive=alive,
        )
        if not result["accepted"]:
            if result.get("no_signal"):
                self._note_grid_failure(
                    float(result["x"]), float(result["y"]), str(result["message"])
                )
            self.last_result = result
            self.last_warning = result["message"]
            return result

        row = {
            "source": self.source,
            "x": result["x"],
            "y": result["y"],
            "median_dbm": result["median_dbm"],
            "std_db": result["std_db"],
            "samples": result["samples"],
            "loss_pct": result["loss_pct"],
            "rx_height_m": result["rx_height_m"],
            "tx_mac": result["tx_mac"],
            "ts": result["ts"],
            "timestamp": result["timestamp"],
            "duration_s": result["duration_s"],
            "note": "",
            "migrated": 0,
            "survey_id": self.active_survey_id,
            "source_type": recorder.source_type,
            "flags": result.get("flags") or [],
        }
        saved = self.store.save_point(row, replace_id=recorder.point_id)
        result["id"] = int(saved["id"])
        result["survey_id"] = self.active_survey_id
        self.last_result = result
        self.last_warning = "; ".join(result.get("warnings") or []) or None
        self.reload_points()
        return result

    # -- points ------------------------------------------------------------ #

    def update_point(self, point_id: int, note: str) -> dict[str, Any]:
        if not any(p["id"] == point_id for p in self.points):
            raise ValueError("That point does not exist.")
        self.store.update_point_note(self.source, point_id, note)
        self.reload_points()
        return next(p for p in self.points if p["id"] == point_id)

    def delete_point(self, point_id: int) -> None:
        if not any(p["id"] == point_id for p in self.points):
            raise ValueError("That point does not exist.")
        self.store.delete_point(self.source, point_id)
        self.reload_points()

    def clear_points(self) -> int:
        removed = self.store.clear_points(self.source, self.active_survey_id)
        if self.active_survey_id is not None:
            self.store.clear_measurements(self.active_survey_id)
        self.last_result = None
        self.reload_points()
        return int(removed)

    def recording_progress(self, now: float) -> dict[str, Any]:
        if self.recorder is None:
            return {"active": False}
        return self.recorder.progress(now)

    # -- derived results --------------------------------------------------- #

    def heatmap(self) -> heatmap.HeatResult:
        if self._heat is None:
            self._heat = heatmap.compute(
                self.points,
                self.room,
                self.config,
                method=self.method,
                method_params=self.method_params,
            )
            self._record_model(self._heat)
        return self._heat

    def _record_model(self, result: heatmap.HeatResult) -> None:
        """Keep model training and test results separate from the raw points."""
        if self.active_survey_id is None or not result.ready:
            return
        key = (
            self.active_survey_id,
            result.method,
            tuple(sorted((str(k), str(v)) for k, v in result.method_params.items())),
            tuple(sorted((int(p["id"]), round(float(p["median_dbm"]), 2)) for p in self.points)),
        )
        if key == self._model_key:
            return
        self._model_key = key
        try:
            self.store.save_model(
                {
                    "survey_id": self.active_survey_id,
                    "type": result.method,
                    "params": result.method_params,
                    "trained_at": time.time(),
                    "n_spots": result.points_count,
                    "dataset_hash": f"{len(self.points)}-{self.active_survey_id}",
                    "metrics": {
                        "evaluation": "leave-one-out",
                        "typical_error_db": result.typical_error_db,
                        "models": result.models,
                        "uncertainty": result.meta().get("uncertainty_available", False),
                    },
                }
            )
        except Exception as error:  # noqa: BLE001 - metrics must never break the map
            LOG.warning("model result not saved: %s", error)

    def analysis(self) -> dict[str, Any]:
        if self._analysis is None:
            heat = self.heatmap()
            self._analysis = coverage.analyse(
                heat,
                strong_dbm=self.config.survey.strong_dbm,
                weak_below_dbm=self.config.survey.weak_below_dbm,
                min_points=self.config.spatial.min_points_for_model,
                room_area_m2=self.room.area_m2,
            )
        return self._analysis

    def suggest(self) -> dict[str, Any] | None:
        key = (len(self.points), tuple(p["id"] for p in self.points), self.room.created_at)
        if self._suggest is None or self._suggest_key != key:
            self._suggest = heatmap.suggest_next(self.room, self.points)
            self._suggest_key = key
        return self._suggest

    def snapshot(self, now: float) -> dict[str, Any]:
        heat = self.heatmap() if self.points else None
        return {
            "room": self.room.to_dict(),
            "tx": self.tx_payload(),
            "points": self.points,
            "recording": self.recording_progress(now),
            "last_result": self.last_result,
            "heatmap": heat.meta() if heat is not None else {"ready": False, "points": 0},
            "analysis": self.analysis() if heat is not None else None,
            "settings": self.settings_payload(),
            "suggest": self.suggest() if len(self.points) >= 1 else None,
            "survey": self.survey_payload(),
            "distance": self.distance_payload(),
            "saved_at": time.time(),
        }
