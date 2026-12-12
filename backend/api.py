"""FastAPI application: one WebSocket (~10 Hz) and focused REST routes.

The dashboard is served from ``dashboard/`` as static files; there is no build
step and no external request at runtime.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from backend import (
    backup,
    connected_devices,
    contracts,
    export_v6,
    shapes,
    sketch,
    wifi_networks,
)
from backend import devices as serial_devices
from backend import heatmap as heatmap_mod
from backend import plan as plan_mod
from backend import sources as source_mod
from backend.config import PROJECT_ROOT, AppConfig, get_config
from backend.devices import DeviceTable
from backend.lines import LineParser, normalise_mac
from backend.schemas import (
    ConnectedDevicesScanRequest,
    DeviceSelectRequest,
    GridRequest,
    ImpairmentRequest,
    MethodRequest,
    PointNoteRequest,
    PointRecordRequest,
    PresetRequest,
    RoomRequest,
    RxRequest,
    SerialSettingsRequest,
    SettingsRequest,
    SimPositionRequest,
    SurveyActivateRequest,
    SurveyCreateRequest,
    SurveyPatchRequest,
    SurveyStartRequest,
    TxRequest,
    WifiAlertAckRequest,
    WifiMineRequest,
    validate_snapshot,
)
from backend.serial_reader import SerialReader
from backend.simulator import SimulatedSource
from backend.state import RuntimeState
from backend.store import Store
from backend.v2_tx import V2TxPort

LOG = logging.getLogger("airtrace.api")
DASHBOARD_DIR = PROJECT_ROOT / "dashboard"
TICK_S = 0.02


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _git_commit() -> str | None:
    """Short commit of the checked-out tree, without a subprocess."""
    git_dir = PROJECT_ROOT / ".git"
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref:"):
            ref = head.split(" ", 1)[1].strip()
            return (git_dir / ref).read_text(encoding="utf-8").strip()[:7]
        return head[:7]
    except OSError:
        return None


class Runtime:
    """Owns the serial/simulator source, state, Wi-Fi service, and broadcast loop."""

    def __init__(self, config: AppConfig, *, simulate: bool) -> None:
        self.config = config
        self.source = contracts.SOURCE_SIMULATED if simulate else contracts.SOURCE_LIVE
        db_override = os.environ.get("AIRTRACE_DB")
        database = Path(db_override) if db_override else Path(config.paths.database)
        if not database.is_absolute():
            database = PROJECT_ROOT / database
        self.store = Store(database)
        self.state = RuntimeState(config, self.source, self.store)
        self.simulator: SimulatedSource | None = (
            SimulatedSource(self.state._config) if simulate else None
        )
        self._sim_parser: LineParser | None = LineParser() if simulate else None
        self._sim_debug_window: deque[tuple[float, int]] = deque(maxlen=40)
        self._sim_xy: tuple[float, float] | None = None
        self.reader: SerialReader | None = (
            None
            if simulate
            else SerialReader(self.state._config, last_rx_port=self.state.last_rx_port)
        )
        self._serial_task: asyncio.Task[None] | None = None
        #: A v2 TX on its own USB port, if one is plugged in.
        self.tx_port: V2TxPort | None = None
        self._saved_v2_source: dict[str, Any] | None = None
        self.clients: set[WebSocket] = set()
        self._task: asyncio.Task[None] | None = None
        self._wifi_task: asyncio.Task[None] | None = None
        self._wifi_auto_scan: bool = True
        self.wifi_networks = wifi_networks.WifiNetworkService(
            auto_scan_s=config.wifi_panel.auto_scan_s,
            store=self.store,
        )
        self.connected_devices = connected_devices.ConnectedDevicesService(
            store=self.store,
            wifi_service=self.wifi_networks,
        )
        # A saved v2 source is the user's choice: restore it on every start.
        saved_source = self._load_v2_source()
        if saved_source is not None:
            self._apply_v2_source(saved_source, persist=False)

    async def start(self) -> None:
        if self.reader is not None:
            self._serial_task = asyncio.create_task(
                self.reader.run(
                    self._ingest_serial_lines,
                    self._handle_serial_disconnect,
                    self._handle_serial_scan,
                    self._handle_rx_activity,
                ),
                name="airtrace-serial",
            )
        self._task = asyncio.create_task(self._loop(), name="airtrace-loop")
        self._wifi_task = asyncio.create_task(self._wifi_loop(), name="airtrace-wifi")
        self._backup_task = asyncio.create_task(self._backup_loop(), name="airtrace-backup")

    # -- v2 source and TX bench ------------------------------------------- #

    def _load_v2_source(self) -> dict[str, Any] | None:
        try:
            stored = self.store.get_setting("v2_source")
        except Exception:  # noqa: BLE001
            return None
        return stored if isinstance(stored, dict) and stored.get("mode") else None

    # [SOURCE SWITCH]
    # Validates user choice (AP with BSSID+channel, or ESPNOW with optional channel),
    # configures V2Driver, clears old RSSI readings, and saves the choice to SQLite.
    def _apply_v2_source(self, payload: dict[str, Any], *, persist: bool = True) -> dict[str, Any]:
        mode = str(payload.get("mode", "")).strip().upper()
        if mode not in ("AP", "ESPNOW"):
            raise ValueError("Source must be ESPNOW or AP.")
        bssid = payload.get("bssid")
        channel = payload.get("channel")
        # Refuse a bad BSSID or channel before any byte reaches the board.
        clean_bssid: str | None = None
        clean_channel: int | None = None
        if mode == "AP":
            try:
                clean_bssid = normalise_mac(str(bssid or ""))
                clean_channel = int(channel)  # type: ignore[arg-type]
            except (TypeError, ValueError) as error:
                raise ValueError(
                    "AP mode needs the router BSSID (twelve hex digits) and its channel."
                ) from error
            if not 1 <= clean_channel <= 14:
                raise ValueError("The router channel must be between 1 and 14.")
        elif channel is not None and str(channel).strip() != "":
            try:
                clean_channel = int(channel)  # type: ignore[arg-type]
            except (TypeError, ValueError) as error:
                raise ValueError("The TX channel must be between 1 and 14.") from error
            if not 1 <= clean_channel <= 14:
                raise ValueError("The TX channel must be between 1 and 14.")
        if self.reader is None:
            raise ValueError("The source control needs the live hardware, not Demo mode.")
        snapshot = self.reader.v2_set_source(mode, clean_bssid, clean_channel)
        self.state.clear_live_readings()
        self.state.set_measure_mode("router" if mode == "AP" else "link")
        self.state.sync_v2_source(snapshot)
        record = {
            "mode": mode,
            "bssid": snapshot.get("desired_bssid"),
            "channel": snapshot.get("desired_channel"),
        }
        self._saved_v2_source = record
        if persist:
            with suppress(Exception):
                self.store.set_setting("v2_source", record)
        return {"source": self.state.v2_source, "measure_mode": self.state.measure_mode}

    def _sync_tx_port(self, ports: list[str]) -> None:
        """Open the first TX port found, and close it when it disappears."""
        wanted = ports[0] if ports else None
        current = self.tx_port.port if self.tx_port is not None else None
        if wanted == current:
            return
        if self.tx_port is not None:
            self.tx_port.stop()
            self.tx_port = None
        if wanted:
            self.tx_port = V2TxPort(wanted)
            self.tx_port.start()

    async def _handle_rx_activity(self, port: str) -> None:
        self.state.devices.observe_rx_activity(port, time.monotonic())
        if self.reader is not None:
            self.state.set_debug(self.reader.debug_snapshot(time.monotonic()))

    async def _ingest_serial_lines(self, items: list, port: str) -> None:
        now = time.monotonic()
        if self.reader is not None:
            self.state.sync_v2_source(self.reader.v2_source_snapshot())
        self.state.ingest_summaries(items, now, port=port)
        if self.reader is not None:
            self.state.set_debug(self.reader.debug_snapshot(now))

    async def _handle_serial_disconnect(self, error: str | None) -> None:
        self.state.mark_serial_disconnected(error)
        if self.reader is not None:
            self.state.sync_v2_source(self.reader.v2_source_snapshot())
            self.state.set_debug(self.reader.debug_snapshot(time.monotonic()))

    async def _handle_serial_scan(self, scan: dict[str, Any]) -> None:
        self.state.devices.claim_scan(scan, time.monotonic())

    async def stop(self) -> None:
        if self.reader is not None:
            self.reader.stop()
            if self._serial_task is not None:
                self._serial_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self._serial_task
                self._serial_task = None
        if self._wifi_task is not None:
            self._wifi_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._wifi_task
            self._wifi_task = None
        backup_task = getattr(self, "_backup_task", None)
        if backup_task is not None:
            backup_task.cancel()
            with suppress(asyncio.CancelledError):
                await backup_task
            self._backup_task = None
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self.tx_port is not None:
            self.tx_port.stop()
            self.tx_port = None
        self.state._flush_samples(time.monotonic(), force=True)
        self.store.close()

    async def set_mode(self, simulate: bool) -> dict[str, Any]:
        """Switch between simulated signal mode and live hardware-detect mode."""
        target = contracts.SOURCE_SIMULATED if simulate else contracts.SOURCE_LIVE
        if self.source == target:
            return {"source": self.source, "devices": self.state.devices_snapshot(time.monotonic())}

        if self.reader is not None:
            self.reader.stop()
            if self._serial_task is not None:
                self._serial_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self._serial_task
                self._serial_task = None
            self.reader = None

        self.source = target
        self.state.source = target
        self.state.survey.source = target
        self.state.devices = DeviceTable(simulated=simulate)

        if simulate:
            self.simulator = SimulatedSource(self.state._config)
            self._sim_parser = LineParser()
        else:
            self.simulator = None
            self._sim_parser = None
            self.reader = SerialReader(self.state._config, last_rx_port=self.state.last_rx_port)
            self._serial_task = asyncio.create_task(
                self.reader.run(
                    self._ingest_serial_lines,
                    self._handle_serial_disconnect,
                    self._handle_serial_scan,
                    self._handle_rx_activity,
                ),
                name="airtrace-serial",
            )
            if self._saved_v2_source is not None:
                with suppress(ValueError):
                    self._apply_v2_source(self._saved_v2_source, persist=False)
            self.scan_devices()

        await self.broadcast()
        return {"source": self.source, "devices": self.state.devices_snapshot(time.monotonic())}

    async def _backup_loop(self) -> None:
        """One automatic backup per day, keeping the newest seven."""
        await asyncio.sleep(20)
        while True:
            try:
                await asyncio.to_thread(backup.write_daily_backup, self.store)
            except Exception:  # noqa: BLE001 - a failed backup must not stop the app
                LOG.exception("daily backup failed; the app keeps running")
            await asyncio.sleep(3600.0)

    async def _wifi_loop(self) -> None:
        await asyncio.sleep(0.5)
        interval = max(2.0, float(self.config.wifi_panel.auto_scan_s))
        while True:
            if self._wifi_auto_scan:
                with suppress(Exception):
                    await asyncio.to_thread(self.wifi_networks.scan, self.state.esp_channel())
            await asyncio.sleep(interval)

    def _sim_debug_snapshot(self, now: float) -> dict[str, object]:
        assert self._sim_parser is not None
        stats = self._sim_parser.stats
        parsed = int(stats.parsed)
        self._sim_debug_window.append((now, parsed))
        while len(self._sim_debug_window) > 1 and now - self._sim_debug_window[0][0] > 5.0:
            self._sim_debug_window.popleft()
        first_t, first_count = self._sim_debug_window[0]
        span = now - first_t
        rate = (parsed - first_count) / span if span > 0.25 else 0.0
        return {
            "available": True,
            "lines": [
                {"kind": kind, "text": text} for kind, text in list(self._sim_parser.recent)[-20:]
            ],
            "line_count": int(stats.lines),
            "parsed": parsed,
            "malformed": int(stats.malformed),
            "ignored": int(stats.ignored),
            "rate_hz": round(rate, 1),
            "last_error": stats.last_error,
        }

    def set_sim_position(self, x: float, y: float) -> None:
        self._sim_xy = (float(x), float(y))

    def _shadow_db(self, x: float, y: float) -> float:
        """Simulated wall shadow: the TX-RX segment crossing an obstacle costs 8 dB."""
        survey = self.state.survey
        tx = (survey.tx_x, survey.tx_y)
        for obstacle in survey.room.obstacles:
            if _segment_crosses_polygon(tx, (x, y), obstacle):
                return 8.0
        return 0.0

    async def _loop(self) -> None:
        last = time.monotonic()
        next_send = last
        while True:
            await asyncio.sleep(TICK_S)
            now = time.monotonic()
            dt = min(max(now - last, 0.0), 0.25)
            last = now

            # One bad packet, export or Wi-Fi summary must never kill the loop:
            # without this the dashboard silently freezes on its last snapshot.
            try:
                if self.simulator is not None and self._sim_parser is not None:
                    recorder = self.state.survey.recorder
                    if recorder is not None:
                        rx_xy = (recorder.x, recorder.y)
                    elif self._sim_xy is not None:
                        rx_xy = self._sim_xy
                    else:
                        room = self.state.survey.room
                        rx_xy = (room.width_m * 0.5, room.depth_m * 0.5)
                    self.simulator.shadow_db = self._shadow_db(*rx_xy)
                    raw = self.simulator.advance_bytes(dt, rx_xy=rx_xy)
                    if raw:
                        items = self._sim_parser.feed(raw)
                        self.state.ingest_summaries(items, now, port="SIMULATED")
                    self.state.set_debug(self._sim_debug_snapshot(now))

                if now >= next_send:
                    next_send = now + 1.0 / self.config.api.ws_hz
                    if self.reader is not None:
                        self.state.set_debug(self.reader.debug_snapshot(now))
                    wifi_summary = self.wifi_networks.summary(self.state.esp_channel())
                    self.state.tick(now, wifi_summary)
                    await self.broadcast()
            except Exception:  # noqa: BLE001
                LOG.exception("background loop iteration failed; continuing")

    def scan_devices(self) -> dict[str, Any]:
        """Probe serial ports for HELLO,RX; auto-select RX port when found."""
        baud = self.reader.baud if self.reader is not None else self.state._config.serial.baud
        if self.simulator is not None:
            result: dict[str, Any] = {
                "at": _utc_iso(),
                "baud": baud,
                "ports": [],
                "rx_ports": [],
                "selected_port": None,
                "tx_ports": [],
                "unknown_ports": [],
                "message": "Simulated source: no serial ports are opened.",
            }
            self.state.devices.claim_scan(result, time.monotonic())
            return result

        active_port = self.reader.active_port if self.reader else None
        active_hello = self.state.devices.rx if active_port else None
        result = serial_devices.scan_devices(
            baud=baud,
            active_rx_port=active_port,
            active_rx_hello=active_hello,
            last_rx_port=self.state.last_rx_port,
        )
        self.state.devices.claim_scan(result, time.monotonic())
        selected_port = result.get("selected_port")
        if selected_port and self.reader is not None:
            self.reader.set_port(str(selected_port))
        self._sync_tx_port([str(port) for port in result.get("tx_ports") or []])
        LOG.info("device scan: %s", result.get("message"))
        return result

    def payload(self) -> dict[str, Any]:
        now = time.monotonic()
        if self.reader is not None:
            self.state.v2_source = self.reader.v2_source_snapshot()
        self.state.set_wifi_summary(self.wifi_networks.summary(self.state.esp_channel()))
        snapshot = self.state.snapshot(now, _utc_iso())
        validate_snapshot(snapshot)
        return snapshot

    async def broadcast(self) -> None:
        if not self.clients:
            return
        payload = json.dumps(self.payload())
        dead: list[WebSocket] = []
        for client in self.clients:
            try:
                await client.send_text(payload)
            except Exception:  # noqa: BLE001
                dead.append(client)
        for client in dead:
            self.clients.discard(client)


def sync_survey_room(survey: Any) -> None:
    """Keep the active survey row in step with the room it was measured in."""
    if survey.active_survey_id is None:
        return
    try:
        survey.store.update_survey(
            survey.active_survey_id,
            {
                "room_length_m": survey.room.width_m,
                "room_breadth_m": survey.room.depth_m,
                "room_json": survey.room.to_dict(),
            },
        )
    except Exception:  # noqa: BLE001 - the room itself is already saved
        LOG.warning("could not update the survey room", exc_info=True)


def _segment_crosses_polygon(
    a: tuple[float, float], b: tuple[float, float], polygon: list[list[float]]
) -> bool:
    n = len(polygon)
    for index in range(n):
        c = (float(polygon[index][0]), float(polygon[index][1]))
        d = (float(polygon[(index + 1) % n][0]), float(polygon[(index + 1) % n][1]))
        if shapes.segments_intersect(a, b, c, d):
            return True
    return False


def create_app(
    config: AppConfig | None = None,
    *,
    simulate: bool = False,
) -> FastAPI:
    settings = config or get_config()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runtime = Runtime(settings, simulate=simulate)
        app.state.runtime = runtime
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    app = FastAPI(
        title="AirTrace",
        version="1.0.0",
        description="Room signal heatmap for ESP32 ESP-NOW RSSI",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def no_stale_dashboard(request, call_next):
        response = await call_next(request)
        if not request.url.path.startswith("/api"):
            response.headers["Cache-Control"] = "no-store, must-revalidate"
        return response

    def runtime_of(app: FastAPI) -> Runtime:
        runtime: Runtime | None = getattr(app.state, "runtime", None)
        if runtime is None:
            raise HTTPException(status_code=503, detail="runtime not started")
        return runtime

    def survey_of(app: FastAPI):
        return runtime_of(app).state.survey

    # -- config, health ---------------------------------------------------- #

    @app.get("/api/config")
    def get_config_endpoint() -> dict[str, Any]:
        runtime = runtime_of(app)
        live = runtime.config
        return {
            "room_default": live.room.model_dump(),
            "tx_default": live.tx.model_dump(),
            "survey": live.survey.model_dump(),
            "spatial": live.spatial.model_dump(),
            "tx_rate_hz": live.wifi.tx_rate_hz,
            "ws_hz": live.api.ws_hz,
            "serial": {"baud": live.serial.baud, "port": live.serial.port},
            "wifi_panel": live.wifi_panel.model_dump(),
            "heatmap_scale": {
                "min_dbm": contracts.HEATMAP_MIN_DBM,
                "max_dbm": contracts.HEATMAP_MAX_DBM,
            },
            "thresholds": {
                "strong_dbm": live.survey.strong_dbm,
                "weak_below_dbm": live.survey.weak_below_dbm,
            },
            "record_choices": {"quick": 15, "standard": 30, "careful": 60},
            "source": runtime.source,
            "schema_version": contracts.WS_SCHEMA_VERSION,
        }

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        runtime = runtime_of(app)
        return runtime.state.snapshot(time.monotonic(), _utc_iso())["health"]

    # -- devices ----------------------------------------------------------- #

    @app.get("/api/devices")
    def devices_view() -> dict[str, Any]:
        return runtime_of(app).state.devices_snapshot(time.monotonic())

    @app.post("/api/devices/scan")
    def devices_scan() -> dict[str, Any]:
        return runtime_of(app).scan_devices()

    @app.post("/api/mode")
    async def switch_mode(payload: dict[str, Any]) -> dict[str, Any]:
        mode = str(payload.get("mode", "")).strip().lower()
        if mode not in ("simulated", "hardware", "live"):
            raise HTTPException(status_code=400, detail="mode must be 'simulated' or 'hardware'")
        return await runtime_of(app).set_mode(simulate=(mode == "simulated"))

    @app.post("/api/devices/select")
    def devices_select(payload: DeviceSelectRequest) -> dict[str, Any]:
        runtime = runtime_of(app)
        try:
            return runtime.state.select_tx_source(payload.mac)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.post("/api/devices/serial")
    def devices_serial_settings(payload: SerialSettingsRequest) -> dict[str, Any]:
        runtime = runtime_of(app)
        saved = runtime.state.set_serial_settings(payload.port, payload.baud)
        if runtime.reader is not None:
            runtime.reader.set_serial_settings(payload.port, payload.baud)
        return {"serial": saved, "devices": runtime.state.devices_snapshot(time.monotonic())}

    # -- v2 source, board scan and TX bench -------------------------------- #

    @app.get("/api/source/v2")
    def v2_source_view() -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.reader is None:
            return {
                "available": False,
                "reason": "Demo mode has no serial port. Switch to Real hardware.",
                "measure_mode": runtime.state.measure_mode,
            }
        return {
            "available": True,
            "measure_mode": runtime.state.measure_mode,
            "source": runtime.reader.v2_source_snapshot(),
        }

    @app.post("/api/source/v2")
    def v2_source_set(payload: dict[str, Any]) -> dict[str, Any]:
        runtime = runtime_of(app)
        try:
            return runtime._apply_v2_source(payload)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.post("/api/source/v2/scan")
    def v2_source_scan() -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.reader is None:
            raise HTTPException(
                status_code=409, detail="The board scan needs the live hardware."
            )
        result = runtime.reader.v2_start_scan()
        if not result.get("started"):
            raise HTTPException(status_code=409, detail=str(result.get("reason")))
        return result

    @app.get("/api/source/v2/scan")
    def v2_scan_view() -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.reader is None:
            return {"scanning": False, "rows": [], "networks": 0, "error": None}
        return runtime.reader.v2_scan_snapshot()

    @app.post("/api/track")
    def v2_track_start(payload: dict[str, Any]) -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.reader is None:
            raise HTTPException(status_code=409, detail="TRACK needs live hardware.")
        try:
            result = runtime.reader.v2_start_track(
                str(payload.get("bssid", "")),
                int(payload.get("channel", 1)),
                int(payload.get("samples", 15)),
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if not result.get("started"):
            raise HTTPException(status_code=409, detail=str(result.get("reason")))
        return result

    @app.get("/api/track")
    def v2_track_view() -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.reader is None:
            return {
                "tracking": False,
                "samples": [],
                "misses": [],
                "received": 0,
                "missed": 0,
                "error": None,
            }
        return runtime.reader.v2_track_snapshot()

    @app.get("/api/rawlog")
    def raw_log_view() -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.reader is None:
            return {"lines": [], "malformed": 0, "total_lines": 0, "last_error": None}
        return runtime.reader.raw_log_snapshot()

    @app.get("/api/pipeline")
    def pipeline_view(bssid: str | None = None) -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.reader is None:
            return {"available": False, "selected_record": None, "stats": {}}
        return {"available": True, **runtime.reader.v2_pipeline_snapshot(bssid)}

    @app.post("/api/probe/poll")
    def probe_poll(payload: dict[str, Any]) -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.reader is None:
            return {"started": False, "reason": "No serial reader in simulated mode."}
        return runtime.reader.v2_poll_selected(
            str(payload.get("bssid", "")),
            int(payload.get("channel", 1)),
        )

    @app.get("/api/serial_probe")
    def serial_probe_view(bssid: str | None = None) -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.reader is None:
            return {"available": False, "lines": [], "selected_record": None}
        key = str(bssid or "").strip().upper().replace("-", ":")
        raw = runtime.reader.raw_log_snapshot()
        pipe = runtime.reader.v2_pipeline_snapshot(key)
        filtered = [
            entry for entry in (raw.get("lines") or [])
            if not key or key in str(entry.get("raw", "")).upper()
        ]
        return {
            "available": True,
            "selected_bssid": key or None,
            "selected_record": pipe.get("selected_record"),
            "lines": filtered[-30:],
        }

    @app.get("/api/tx/v2")
    def v2_tx_view() -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.tx_port is None:
            return {
                "connected": False,
                "port": None,
                "reason": (
                    "No TX board on USB. Plug the transmitter in to tune it; "
                    "the readout shown in the app comes from the radio only."
                ),
            }
        return runtime.tx_port.snapshot()

    @app.post("/api/tx/v2")
    def v2_tx_command(payload: dict[str, Any]) -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.tx_port is None:
            raise HTTPException(
                status_code=409, detail="No TX board on USB, so no command was sent."
            )
        try:
            return runtime.tx_port.send(str(payload.get("command", "")))
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    # -- Wi-Fi networks tab ----------------------------------------------- #

    @app.get("/api/wifi/networks")
    def wifi_networks_latest() -> dict[str, Any]:
        runtime = runtime_of(app)
        return runtime.wifi_networks.snapshot(runtime.state.esp_channel())

    @app.get("/api/wifi/scan")
    async def wifi_networks_scan() -> dict[str, Any]:
        runtime = runtime_of(app)
        return await asyncio.to_thread(runtime.wifi_networks.scan, runtime.state.esp_channel())

    @app.post("/api/wifi/mine")
    def wifi_networks_mine(payload: WifiMineRequest) -> dict[str, Any]:
        runtime = runtime_of(app)
        esp_ch = runtime.state.esp_channel()
        if payload.entries is not None:
            return runtime.wifi_networks.merge_mine(
                [(entry.ssid, entry.bssid) for entry in payload.entries],
                esp_channel=esp_ch,
            )
        if not payload.bssid:
            raise HTTPException(status_code=422, detail="bssid is required")
        return runtime.wifi_networks.set_mine(
            payload.ssid, payload.bssid, bool(payload.mine), esp_channel=esp_ch
        )

    @app.post("/api/wifi/alerts/ack")
    def wifi_alert_ack(payload: WifiAlertAckRequest) -> dict[str, Any]:
        runtime = runtime_of(app)
        return runtime.wifi_networks.acknowledge_alert(
            payload.id, esp_channel=runtime.state.esp_channel()
        )

    @app.post("/api/wifi/autoscan")
    def wifi_autoscan_toggle(payload: dict[str, Any]) -> dict[str, Any]:
        runtime = runtime_of(app)
        runtime._wifi_auto_scan = bool(payload.get("enabled", True))
        return {"enabled": runtime._wifi_auto_scan}

    # -- Connected devices tab -------------------------------------------- #

    @app.get("/api/connected-devices")
    def connected_devices_snapshot(
        ssid: str | None = None,
        bssid: str | None = None,
        full_mac: bool = False,
    ) -> dict[str, Any]:
        runtime = runtime_of(app)
        survey_id = survey_of(app).active_survey_id
        snap = runtime.connected_devices.snapshot(
            survey_id=survey_id,
            ssid=ssid,
            bssid=bssid,
            full_mac=full_mac,
        )
        snap["progress"] = runtime.connected_devices.progress()
        return snap

    @app.post("/api/connected-devices/scan")
    async def connected_devices_scan(
        payload: ConnectedDevicesScanRequest,
    ) -> dict[str, Any]:
        runtime = runtime_of(app)
        survey_id = survey_of(app).active_survey_id
        return await asyncio.to_thread(
            runtime.connected_devices.scan,
            survey_id=survey_id,
            ssid=payload.ssid,
            bssid=payload.bssid,
            full_mac=payload.full_mac,
        )

    @app.get("/api/connected-devices/progress")
    def connected_devices_progress() -> dict[str, Any]:
        runtime = runtime_of(app)
        return runtime.connected_devices.progress()

    @app.get("/api/connected-devices/export")
    def connected_devices_export(
        ssid: str | None = None,
        bssid: str | None = None,
        full_mac: bool = False,
    ) -> PlainTextResponse:
        runtime = runtime_of(app)
        survey_id = survey_of(app).active_survey_id
        csv_text = runtime.connected_devices.export_csv(
            survey_id=survey_id,
            ssid=ssid,
            bssid=bssid,
            full_mac=full_mac,
        )
        return PlainTextResponse(
            csv_text,
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="connected-devices.csv"'},
        )

    # -- room -------------------------------------------------------------- #

    @app.get("/api/room")
    def get_room() -> dict[str, Any]:
        survey = survey_of(app)
        return {
            "room": survey.room.to_dict(),
            "tx": survey.tx_payload(),
            "points": len(survey.points),
            "thresholds": survey.thresholds(),
        }

    @app.put("/api/room")
    def put_room(payload: RoomRequest) -> dict[str, Any]:
        survey = survey_of(app)
        raw = payload.model_dump(exclude_none=True)
        try:
            plan = survey.set_room(raw)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        sync_survey_room(survey)
        return {
            "room": plan.to_dict(),
            "tx": survey.tx_payload(),
            "distance": survey.distance_payload(),
        }

    @app.post("/api/room/preset")
    def post_room_preset(payload: PresetRequest) -> dict[str, Any]:
        survey = survey_of(app)
        try:
            plan = plan_mod.from_preset(payload.kind, payload.params, quality=payload.quality)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        survey.set_room({"outline": plan.outline, "source": plan.source, "quality": plan.quality})
        sync_survey_room(survey)
        return {
            "room": survey.room.to_dict(),
            "tx": survey.tx_payload(),
            "distance": survey.distance_payload(),
        }

    @app.post("/api/room/sketch")
    async def upload_sketch(request: Request) -> dict[str, Any]:
        runtime = runtime_of(app)
        content_type = request.headers.get("content-type", "")
        raw_body = await request.body()
        if len(raw_body) > sketch.MAX_SKETCH_BYTES + 65536:
            raise HTTPException(status_code=413, detail="Sketch image exceeds the 10 MB limit.")
        if "multipart/form-data" in content_type.lower():
            from email.parser import BytesParser
            from email.policy import default as email_default

            msg = BytesParser(policy=email_default).parsebytes(
                f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + raw_body
            )
            file_bytes: bytes | None = None
            for part in msg.iter_parts():
                if part.get_content_disposition() == "form-data":
                    payload = part.get_payload(decode=True)
                    if isinstance(payload, bytes) and payload:
                        file_bytes = payload
                        break
            if file_bytes is None:
                raise HTTPException(status_code=422, detail="No file part found in the upload.")
            raw = file_bytes
        else:
            raw = raw_body
        if len(raw) > sketch.MAX_SKETCH_BYTES:
            raise HTTPException(status_code=413, detail="Sketch image exceeds the 10 MB limit.")
        try:
            info = sketch.process_sketch_upload(raw, runtime.store.sketches_dir())
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        runtime.store.record_sketch(
            info["id"], info["width"], info["height"], info["source_format"]
        )
        return {
            **info,
            "url": f"/api/room/sketch/{info['id']}",
            "opencv_available": sketch.opencv_available(),
        }

    @app.get("/api/room/sketch/{sketch_id}")
    def get_sketch_image(sketch_id: str) -> Response:
        runtime = runtime_of(app)
        try:
            path = sketch.sketch_file_path(runtime.store.sketches_dir(), sketch_id)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Sketch image not found.")
        return FileResponse(path, media_type="image/png")

    # -- transmitter ------------------------------------------------------- #

    @app.put("/api/tx")
    def set_tx(payload: TxRequest) -> dict[str, Any]:
        survey = survey_of(app)
        try:
            tx = survey.set_tx(payload.x, payload.y, payload.estimated_m)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        return {**tx, "distance": survey.distance_payload()}

    @app.put("/api/rx")
    def set_rx(payload: RxRequest) -> dict[str, Any]:
        survey = survey_of(app)
        try:
            return survey.set_rx(payload.x, payload.y)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.get("/api/distance")
    def get_distance() -> dict[str, Any]:
        return survey_of(app).distance_payload()

    # -- measurement method ------------------------------------------------ #

    @app.get("/api/method")
    def get_method() -> dict[str, Any]:
        survey = survey_of(app)
        return {
            "id": survey.active_survey_id,
            "method": survey.method,
            "method_label": heatmap_mod.MODEL_LABELS.get(survey.method, survey.method),
            "method_params": survey.method_params,
            "methods": [
                {"id": item, "label": heatmap_mod.MODEL_LABELS.get(item, item)}
                for item in heatmap_mod.SELECTABLE_METHODS
            ],
        }

    @app.post("/api/method")
    def set_method(payload: MethodRequest) -> dict[str, Any]:
        try:
            return survey_of(app).set_method(payload.method, payload.params() or None)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    # -- surveys ---------------------------------------------------------- #

    @app.get("/api/survey")
    def get_active_survey() -> dict[str, Any]:
        survey = survey_of(app)
        return {
            "survey": survey.survey_payload(),
            "surveys": survey.list_survey_summaries(),
            "distance": survey.distance_payload(),
            "grid": survey.grid_payload(),
        }

    @app.post("/api/survey/new")
    def start_new_survey(payload: SurveyStartRequest) -> dict[str, Any]:
        survey = survey_of(app)
        return {
            "survey": survey.new_survey(payload.label),
            "surveys": survey.list_survey_summaries(),
        }

    @app.post("/api/survey/reset")
    def reset_active_survey(payload: SurveyStartRequest) -> dict[str, Any]:
        survey = survey_of(app)
        return {
            "survey": survey.reset_survey(payload.label),
            "surveys": survey.list_survey_summaries(),
        }

    @app.post("/api/survey/active")
    def activate_survey(payload: SurveyActivateRequest) -> dict[str, Any]:
        survey = survey_of(app)
        try:
            active = survey.set_active_survey(payload.survey_id)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return {"survey": active, "surveys": survey.list_survey_summaries()}

    # -- dense grid -------------------------------------------------------- #

    @app.get("/api/grid")
    def get_grid() -> dict[str, Any]:
        return survey_of(app).grid_payload()

    @app.post("/api/grid")
    def post_grid(payload: GridRequest) -> dict[str, Any]:
        try:
            return survey_of(app).set_grid(
                spacing_m=payload.spacing_m,
                cols=payload.cols,
                rows=payload.rows,
                samples_per_point=payload.samples_per_point,
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    @app.delete("/api/grid")
    def delete_grid() -> dict[str, Any]:
        return survey_of(app).clear_grid()

    # -- points ------------------------------------------------------------ #

    @app.get("/api/points")
    def get_points() -> dict[str, Any]:
        runtime = runtime_of(app)
        survey = runtime.state.survey
        now = time.monotonic()
        return {
            "points": survey.points,
            "recording": survey.recording_progress(now),
            "last_result": survey.last_result,
            "suggest": survey.suggest(),
            "thresholds": survey.thresholds(),
            "can_record": runtime.state.can_record(now),
        }

    @app.post("/api/points/record")
    def record_point(payload: PointRecordRequest) -> dict[str, Any]:
        runtime = runtime_of(app)
        try:
            progress = runtime.state.start_recording(
                time.monotonic(),
                payload.x,
                payload.y,
                seconds=payload.seconds,
                rx_height_m=payload.rx_height_m,
                point_id=payload.point_id,
                channel=runtime.state.esp_channel(),
                bssid=payload.bssid,
                target_samples=payload.samples,
                timeout_s=payload.timeout_s,
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        runtime.set_sim_position(payload.x, payload.y)
        return progress

    @app.post("/api/points/cancel")
    def cancel_point() -> dict[str, Any]:
        return survey_of(app).cancel(time.monotonic())

    @app.patch("/api/points/{point_id}")
    def patch_point(point_id: int, payload: PointNoteRequest) -> dict[str, Any]:
        try:
            return survey_of(app).update_point(point_id, payload.note)
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @app.delete("/api/points/{point_id}")
    def delete_point(point_id: int) -> dict[str, Any]:
        try:
            survey_of(app).delete_point(point_id)
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {"deleted": point_id}

    @app.post("/api/points/clear")
    def clear_points() -> dict[str, Any]:
        removed = survey_of(app).clear_points()
        return {"status": "cleared", "removed_points": removed}

    @app.get("/api/points/suggest")
    def suggest_next() -> dict[str, Any]:
        suggestion = survey_of(app).suggest()
        if suggestion is None:
            return {"available": False, "reason": "Draw the room first."}
        return {"available": True, **suggestion}

    # -- heatmap, analysis, export ---------------------------------------- #

    @app.get("/api/heatmap")
    def get_heatmap(
        res: float | None = None,
        method: str | None = None,
        idw_power: float | None = None,
        rbf_smoothing: float | None = None,
        rbf_neighbours: int | None = None,
        gp_length_scale: float | None = None,
    ) -> dict[str, Any]:
        survey = survey_of(app)
        preview_params = {
            key: value
            for key, value in (
                ("idw_power", idw_power),
                ("rbf_smoothing", rbf_smoothing),
                ("rbf_neighbours", rbf_neighbours),
                ("gp_length_scale", gp_length_scale),
            )
            if value is not None
        }
        if method is not None or preview_params:
            try:
                heat = heatmap_mod.compute(
                    survey.points,
                    survey.room,
                    survey.config,
                    method=method or survey.method,
                    method_params=preview_params or survey.method_params,
                )
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
        else:
            heat = survey.heatmap()
        payload = heat.to_dict()
        if res is not None:
            payload["requested_res_m"] = max(0.05, min(1.0, float(res)))
        payload["point_list"] = survey.points
        payload["tx"] = survey.tx_payload()
        payload["rx"] = survey.rx_payload()
        payload["room"] = survey.room.to_dict()
        payload["survey"] = survey.survey_payload()
        payload["distance"] = survey.distance_payload()
        return payload

    @app.get("/api/analysis")
    def get_analysis() -> dict[str, Any]:
        return {"analysis": survey_of(app).analysis()}

    @app.get("/api/export/csv")
    def export_csv() -> Response:
        runtime = runtime_of(app)
        survey = runtime.state.survey
        is_demo = runtime.source == contracts.SOURCE_SIMULATED
        text = export_v6.points_csv(
            plan=survey.room, points=survey.points, tx=survey.tx_payload(), simulated=is_demo,
            role=survey.store.get_setting("survey_role_v6") or "TX fixed, RX moves"
        )
        filename = "airtrace_points_SIMULATED.csv" if is_demo else "airtrace_points.csv"
        return Response(
            content=text,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/export/png")
    def export_png(sketch_underlay: bool = False) -> Response:
        runtime = runtime_of(app)
        survey = runtime.state.survey
        if len(survey.points) < 3:
            raise HTTPException(
                status_code=409, detail="Record at least 3 points before exporting a heatmap."
            )
        try:
            content = export_v6.render_png(
                plan=survey.room,
                points=survey.points,
                heat=survey.heatmap(),
                tx=survey.tx_payload(),
                rx_height_m=survey.config.survey.rx_height_m,
                thresholds=survey.thresholds(),
                include_sketch=bool(sketch_underlay),
                sketches_dir=runtime.store.sketches_dir(),
                simulated=runtime.source == contracts.SOURCE_SIMULATED,
            )
        except Exception as error:  # noqa: BLE001
            LOG.exception("PNG export failed")
            raise HTTPException(status_code=500, detail=f"PNG export failed: {error}") from error
        filename = (
            "airtrace_heatmap_SIMULATED.png"
            if runtime.source == "simulated"
            else "airtrace_heatmap.png"
        )
        return Response(
            content=content,
            media_type="image/png",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # -- surveys (schema 8) ------------------------------------------------ #

    @app.get("/api/surveys")
    def list_surveys() -> dict[str, Any]:
        survey = survey_of(app)
        return {
            "surveys": survey.list_survey_summaries(),
            "current": survey.active_survey_id,
        }

    @app.post("/api/surveys")
    def create_survey(payload: SurveyCreateRequest) -> dict[str, Any]:
        runtime = runtime_of(app)
        state = runtime.state
        fields = payload.model_dump()
        # One survey maps one source: refuse a mixed survey with a clear message.
        for existing in runtime.store.list_surveys():
            try:
                source_mod.assert_compatible(existing["source_type"], fields["source_type"])
            except source_mod.MixedSourceError:
                continue
        if not fields.get("label"):
            fields["label"] = fields["ssid"] or source_mod.SOURCE_LABELS.get(
                fields["source_type"], fields["source_type"]
            )
        rx = state.devices.rx if hasattr(state.devices, "rx") else None
        rx_mac = getattr(rx, "mac", None) if rx is not None else None
        fields.update(
            {
                "rx_mac": rx_mac,
                "tx_mac": state.tx_monitor.src_mac,
                "tx_power_qdbm": state.tx_monitor.tx_power_qdbm,
                "rx_firmware": state.rx_firmware,
                "tx_firmware": state.tx_firmware,
                "room_length_m": state.survey.room.width_m,
                "room_breadth_m": state.survey.room.depth_m,
                "room_json": state.survey.room.to_dict(),
                "cfg_history": [state.rx_config.get("cfg_id")]
                if state.rx_config.get("cfg_id") is not None
                else [],
            }
        )
        survey = runtime.store.create_survey(fields)
        return {"survey": survey}

    @app.get("/api/surveys/{survey_id}")
    def get_survey(survey_id: int) -> dict[str, Any]:
        runtime = runtime_of(app)
        row = runtime.store.get_survey(survey_id)
        if row is None:
            raise HTTPException(status_code=404, detail="No such survey.")
        points = [
            p
            for p in runtime.store.list_points(runtime.source)
            if p.get("survey_id") == survey_id
        ]
        return {
            "survey": row,
            "points": points,
            "measurements": len(runtime.store.list_measurements(survey_id)),
            "models": runtime.store.list_models(survey_id),
            "raw_logs": runtime.store.list_raw_logs(survey_id),
        }

    @app.patch("/api/surveys/{survey_id}")
    def patch_survey(survey_id: int, payload: SurveyPatchRequest) -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.store.get_survey(survey_id) is None:
            raise HTTPException(status_code=404, detail="No such survey.")
        patch = payload.model_dump(exclude_none=True)
        if "anchor_known" in patch:
            patch["anchor_known"] = 1 if patch["anchor_known"] else 0
        row = runtime.store.update_survey(survey_id, patch)
        return {"survey": row}

    @app.delete("/api/surveys/{survey_id}")
    def delete_survey(survey_id: int) -> dict[str, Any]:
        survey = survey_of(app)
        try:
            removed = survey.delete_survey(survey_id)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return {**removed, "surveys": survey.list_survey_summaries()}

    @app.get("/api/models")
    def models_index(survey_id: int | None = None) -> dict[str, Any]:
        runtime = runtime_of(app)
        return {"models": runtime.store.list_models(survey_id)}

    # -- backup and restore ------------------------------------------------ #

    @app.get("/api/backup/export")
    def backup_export() -> Response:
        runtime = runtime_of(app)
        try:
            data = backup.export_zip(runtime.store)
        except Exception as error:  # noqa: BLE001
            LOG.exception("backup export failed")
            raise HTTPException(status_code=500, detail=f"Backup failed: {error}") from error
        stamp = datetime.now(UTC).strftime("%Y-%m-%d")
        return Response(
            content=data,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="airtrace_backup_{stamp}.zip"'
            },
        )

    @app.get("/api/backup/list")
    def backup_list() -> dict[str, Any]:
        runtime = runtime_of(app)
        return {"backups": backup.list_backups(runtime.store)}

    @app.post("/api/backup/restore")
    async def backup_restore(request: Request, confirm: bool = False) -> dict[str, Any]:
        runtime = runtime_of(app)
        raw = await request.body()
        if not raw:
            raise HTTPException(status_code=422, detail="No backup file was uploaded.")
        try:
            result = backup.restore_zip(runtime.store, raw, confirm=confirm)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        if result.get("confirmed"):
            runtime.state.survey.reload_all()
            await runtime.broadcast()
        return result

    # -- settings ---------------------------------------------------------- #

    @app.post("/api/settings")
    def post_settings(payload: SettingsRequest) -> dict[str, Any]:
        survey = survey_of(app)
        patch = payload.model_dump(exclude_none=True)
        if not patch:
            return survey.settings_payload()
        if (
            patch.get("weak_below_dbm") is not None
            and patch.get("strong_dbm") is not None
            and patch["weak_below_dbm"] >= patch["strong_dbm"]
        ):
            raise HTTPException(
                status_code=422, detail="The weak threshold must be below the strong threshold."
            )
        return survey.update_settings(patch)

    @app.post("/api/settings/thresholds/reset")
    def reset_thresholds() -> dict[str, Any]:
        survey = survey_of(app)
        survey.set_thresholds(contracts.DEFAULT_STRONG_DBM, contracts.DEFAULT_WEAK_BELOW_DBM)
        return survey.settings_payload()

    # -- simulator --------------------------------------------------------- #

    @app.post("/api/simulate/impairment")
    def force_impairment(payload: ImpairmentRequest) -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.simulator is None:
            raise HTTPException(status_code=409, detail="Impairment control needs --simulate")
        applied = runtime.simulator.force_impairment(payload.kind, payload.seconds)
        return {"impairment": applied, "seconds": payload.seconds}

    @app.post("/api/simulate/position")
    def simulate_position(payload: SimPositionRequest) -> dict[str, Any]:
        runtime = runtime_of(app)
        if runtime.simulator is None:
            return {"applied": False, "reason": "live hardware mode"}
        runtime.set_sim_position(payload.x, payload.y)
        return {"applied": True, "x": payload.x, "y": payload.y}

    # -- websocket & version ---------------------------------------------- #

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        runtime = runtime_of(app)
        await websocket.accept()
        runtime.clients.add(websocket)
        try:
            await websocket.send_text(json.dumps(runtime.payload()))
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            runtime.clients.discard(websocket)

    @app.get("/api/version")
    def version() -> JSONResponse:
        runtime = runtime_of(app)
        return JSONResponse(
            {
                "name": "AirTrace",
                "app_version": contracts.APP_VERSION,
                "git_commit": _git_commit(),
                "schema_version": contracts.WS_SCHEMA_VERSION,
                "source": runtime.source,
                "firmware": {
                    "rx": runtime.state.rx_firmware,
                    "tx": runtime.state.tx_firmware,
                },
            }
        )

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    def unknown_api_route(path: str) -> JSONResponse:
        raise HTTPException(status_code=404, detail=f"unknown api route: /api/{path}")

    if DASHBOARD_DIR.is_dir():
        app.mount("/", StaticFiles(directory=DASHBOARD_DIR, html=True), name="dashboard")
    else:  # pragma: no cover
        LOG.warning("dashboard directory missing: %s", DASHBOARD_DIR)

    return app
