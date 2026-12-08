"""The v6 survey: one room polygon, one transmitter, free recorded points.

Owns the active recording window, the point list, and the cached heatmap and
coverage results. Anything that changes points, transmitter or room invalidates
the caches; the render loop never recomputes the interpolation.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from backend import coverage, heatmap
from backend import plan as plan_mod
from backend import points as points_mod
from backend.config import AppConfig
from backend.points import PointRecorder
from backend.store import Store

LOG = logging.getLogger("airtrace.survey")

POINTS_KEY = "points_v6"
ROOM_KEY = "room_v6"
TX_KEY = "tx_v6"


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
        self.recorder: PointRecorder | None = None
        self.last_result: dict[str, Any] | None = None
        self.last_warning: str | None = None
        self._heat: heatmap.HeatResult | None = None
        self._analysis: dict[str, Any] | None = None
        self._suggest: dict[str, Any] | None = None
        self._suggest_key: tuple[Any, ...] | None = None
        self.points: list[dict[str, Any]] = []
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

    def reload_points(self, *, migrate: bool = False) -> None:
        if migrate:
            moved = self.store.migrate_cells_to_points(self.source)
            if moved:
                LOG.info("migrated %d old cell measurements to points", moved)
        rows = self.store.list_points(self.source)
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
        )
        if height is not None:
            self.config = self.config.model_copy(
                update={"survey": self.config.survey.model_copy(update={"rx_height_m": height})}
            )
        self.last_warning = None
        self.last_result = None
        return self.recorder.progress(now)

    def add(self, now: float, rssi: float, src_mac: str | None = None) -> None:
        if self.recorder is not None:
            self.recorder.add(now, rssi, src_mac)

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

    def tick(self, now: float, expected: int, received: int, *, stale: bool) -> None:
        recorder = self.recorder
        if recorder is None:
            return
        if stale:
            self.abort("Recording stopped: no packets for 2 s. Check the receiver and transmitter.")
            return
        if now - recorder.started >= recorder.duration:
            self.finish(now, expected, received)

    def finish(self, now: float, expected: int, received: int) -> dict[str, Any]:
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
        )
        if not result["accepted"]:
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
        }
        saved = self.store.save_point(row, replace_id=recorder.point_id)
        result["id"] = int(saved["id"])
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

    def clear_points(self) -> None:
        self.store.clear_points(self.source)
        self.reload_points()

    def recording_progress(self, now: float) -> dict[str, Any]:
        if self.recorder is None:
            return {"active": False}
        return self.recorder.progress(now)

    # -- derived results --------------------------------------------------- #

    def heatmap(self) -> heatmap.HeatResult:
        if self._heat is None:
            self._heat = heatmap.compute(self.points, self.room, self.config)
        return self._heat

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
            "saved_at": time.time(),
        }
