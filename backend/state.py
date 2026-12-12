"""Runtime state: parsed serial lines in, one validated snapshot out.

Freshness uses computer arrival time (``time.monotonic()``): if no P line from
the selected TX source arrives within 2 s, live link metrics become ``None``
and the status chip becomes ``No data``.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections import deque
from datetime import UTC, datetime
from typing import Any

import numpy as np

from backend import contracts, points, sources
from backend.config import AppConfig, SerialConfig
from backend.devices import DeviceTable
from backend.lines import (
    AckLine,
    ApScanLine,
    CfgRxLine,
    CfgTxLine,
    DeviceStatsLine,
    ErrorLine,
    HelloLine,
    LinkSummary,
    RouterWindow,
    TxStatsLine,
    TxStatusLine,
)
from backend.store import Store
from backend.survey_v6 import SurveyV6

PPS_WINDOW_S = 5.0
NO_DATA_AFTER_MS = 2000.0
DEGRADED_LOSS_PCT = 15.0

LOG = logging.getLogger("airtrace.state")


def _iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class RuntimeState:
    """Everything the API serves, updated from parsed serial lines."""

    def __init__(self, config: AppConfig, source: str, store: Store | None = None) -> None:
        self.source = source
        self.store = store if store is not None else Store(":memory:")
        self._config = self._restore_settings(config)
        self.survey = SurveyV6(self._config, self.store, source)
        self.devices = DeviceTable(simulated=(source == contracts.SOURCE_SIMULATED))
        self._restore_devices()

        self._pending_samples: list[dict[str, object]] = []
        self._sample_flush_t = 0.0
        self._debug: dict[str, object] = {
            "available": False,
            "lines": [],
            "line_count": 0,
            "parsed": 0,
            "malformed": 0,
            "ignored": 0,
            "rate_hz": 0.0,
            "last_error": None,
        }
        self._wifi_summary: dict[str, Any] = {
            "count": None,
            "alerts": None,
            "esp_channel": None,
            "overlap_count": None,
            "router_clear": None,
            "scanned": False,
        }
        self._rssi_history: deque[tuple[float, float]] = deque(maxlen=600)
        self._last_rssi: int | None = None
        self._last_selected_pkt_t: float | None = None
        self._started_t: float | None = None
        self._serial_disconnected: bool = False
        self.last_rx_port: str | None = self._load_last_rx_port()
        #: ``link`` measures the ESP-NOW link; ``router`` measures a router's
        #: beacons with one board. The mode changes the gates and the labels.
        self.measure_mode: str = "link"
        #: The v2 board's source handshake, filled by the API layer.
        self.v2_source: dict[str, Any] = {}
        self._last_boot_count: int = 0
        self._last_router_no_signal: bool = False

        # v4 protocol: the TX status line, both live adapters and the laptop scan.
        self.tx_monitor: sources.TxMonitor = sources.TxMonitor()
        self.router_source: sources.RouterProbeAdapter = sources.RouterProbeAdapter(
            self.tx_monitor
        )
        self.link_source: sources.EspNowLinkAdapter = sources.EspNowLinkAdapter(self.tx_monitor)
        self.laptop_source: sources.LaptopScanAdapter = sources.LaptopScanAdapter()
        self.config_session: sources.ConfigSession = sources.ConfigSession()
        self.rx_config: dict[str, Any] = {"mode": None, "channel": None, "bssid": None,
                                           "cfg_id": None, "tx_heard": None}
        self.rx_firmware: str | None = None
        self.tx_firmware: str | None = None

    def _load_last_rx_port(self) -> str | None:
        try:
            val = self.store.get_setting("last_rx_port")
            return val if isinstance(val, str) and val.strip() else None
        except Exception:  # noqa: BLE001
            return None

    # -- configuration ---------------------------------------------------- #

    def _restore_settings(self, config: AppConfig) -> AppConfig:
        updates: dict[str, object] = {}
        try:
            stored_thresholds = self.store.get_setting("thresholds_v6")
            stored_serial = self.store.get_setting("serial")
            stored_survey_cfg = self.store.get_setting("survey_v6")
        except Exception as error:  # noqa: BLE001
            LOG.warning("settings restore failed: %s", error)
            return config
        if isinstance(stored_thresholds, dict):
            with contextlib.suppress(Exception):
                updates["survey"] = config.survey.model_copy(update=stored_thresholds)
        if isinstance(stored_survey_cfg, dict):
            with contextlib.suppress(Exception):
                cur_survey = updates.get("survey", config.survey)
                assert isinstance(cur_survey, type(config.survey))
                patch = {
                    k: stored_survey_cfg[k]
                    for k in (
                        "record_seconds",
                        "max_gap_m",
                        "unstable_std_db",
                        "rerecord_warn_db",
                        "rx_height_m",
                    )
                    if k in stored_survey_cfg
                }
                if patch:
                    updates["survey"] = cur_survey.model_copy(update=patch)
        if isinstance(stored_serial, dict):
            with contextlib.suppress(Exception):
                updates["serial"] = SerialConfig.model_validate(
                    {**config.serial.model_dump(), **stored_serial}
                )
        return config.model_copy(update=updates) if updates else config

    def _restore_devices(self) -> None:
        if self.devices.simulated:
            return
        try:
            selected_tx = self.store.get_setting("selected_tx")
        except Exception:  # noqa: BLE001
            return
        try:
            self.devices.restore(selected_tx=selected_tx if isinstance(selected_tx, str) else None)
        except ValueError as error:
            LOG.warning("stored TX selection ignored: %s", error)

    # -- ingest ----------------------------------------------------------- #

    # [SOURCE ISOLATION]
    # Routes parsed records into RouterProbeAdapter or EspNowLinkAdapter. Enforces strict
    # separation: Router mode rejects ESP-NOW/wrong-BSSID; ESP32 TX mode rejects AP data.
    def ingest_summaries(self, items: list[object], now: float, *, port: str | None = None) -> None:
        """Ingest parsed HELLO / P / S records using computer arrival time ``now``."""
        if self._started_t is None:
            self._started_t = now
        wall = time.time()
        active_port = port if port is not None else self._config.serial.port

        for item in items:
            self._serial_disconnected = False
            if isinstance(item, HelloLine):
                self.devices.observe_hello(item, now, active_port)
                if item.role == "RX":
                    self.rx_firmware = item.firmware
                else:
                    self.tx_firmware = item.firmware
                if (
                    item.role == "RX"
                    and self.source == contracts.SOURCE_LIVE
                    and active_port
                    and active_port != "SIMULATED"
                    and active_port != self.last_rx_port
                ):
                    self.last_rx_port = active_port
                    with contextlib.suppress(Exception):
                        self.store.set_setting("last_rx_port", active_port)
            elif isinstance(item, DeviceStatsLine):
                self.devices.observe_rx_activity(active_port, now)
                self.devices.observe_stats(item, now)
            elif isinstance(item, TxStatsLine):
                self.devices.observe_tx_stats(item, now, active_port)
            elif isinstance(item, ErrorLine):
                self.devices.observe_error(item, now)
            elif isinstance(item, RouterWindow):
                # ROUTER mode only: never accept RouterWindow in link mode,
                # never accept ESPNOW $SAMPLE in router mode, and never accept
                # unverified or mismatched-BSSID AP measurements.
                if self.measure_mode != "router":
                    continue
                if item.source_mode is not None and item.source_mode != "AP":
                    continue
                if self.v2_source.get("desired") == "AP":
                    if not self.is_v2_source_verified():
                        continue
                    desired_bssid = self.v2_source.get("desired_bssid")
                    if desired_bssid and item.bssid.lower() != str(desired_bssid).lower():
                        continue
                self._last_router_no_signal = item.count <= 0
                for sample in self.router_source.feed(item, now):
                    self.survey.add(
                        now,
                        float(sample.rssi_dbm),
                        sample.meta.get("tx_mac"),
                        count=int(sample.meta.get("count") or 0),
                        lost=item.lost,
                        basis=None,
                    )
            elif isinstance(item, TxStatusLine):
                self.tx_monitor.feed(item, now)
                self.router_source.feed(item, now)
                self.link_source.feed(item, now)
                self.config_session.on_line(item, now)
            elif isinstance(item, ApScanLine):
                self.laptop_source.feed(item, now)
            elif isinstance(item, AckLine):
                self.config_session.on_line(item, now)
                if item.command == "SCAN" and item.value == "start":
                    self.laptop_source.begin(now)
                elif item.command == "SCAN" and item.value == "done":
                    self.laptop_source.finish(now)
            elif isinstance(item, CfgRxLine):
                self.rx_config = {
                    "mode": item.mode,
                    "channel": item.channel,
                    "bssid": item.bssid,
                    "cfg_id": item.cfg_id,
                    "tx_heard": item.tx_heard,
                }
                self.config_session.on_line(item, now)
            elif isinstance(item, CfgTxLine):
                pass
            elif isinstance(item, LinkSummary):
                self.devices.observe_rx_activity(active_port, now)
                if self.measure_mode == "router":
                    # Router/Wi-Fi mode must never mix ESP-NOW $RX packets into live RSSI.
                    continue
                if self.v2_source.get("desired") == "ESPNOW" and not self.is_v2_source_verified():
                    continue
                self.devices.observe_packet(item, now)
                self.link_source.feed(item, now)
                if not self.devices.is_selected(item.src_mac):
                    continue
                self._last_selected_pkt_t = now
                self._last_rssi = int(item.rssi)
                self._rssi_history.append((now, float(item.rssi)))
                # A v2 stream drops packets on purpose; its gaps are not loss.
                self.survey.add(
                    now, float(item.rssi), item.src_mac,
                    seq=None if item.source == "v2" else item.seq,
                )
                self._pending_samples.append(
                    {
                        "ts": wall,
                        "source": self.source,
                        "seq": item.seq,
                        "rssi": item.rssi,
                        "tx_ms": item.tx_ms,
                        "rx_ms": item.rx_ms,
                        "src_mac": item.src_mac,
                    }
                )
        self._flush_samples(now)

    def mark_serial_disconnected(self, error: str | None = None) -> None:
        self.devices.mark_disconnected(error)
        self._serial_disconnected = True
        self._last_selected_pkt_t = None
        self._last_rssi = None
        if self.survey.recorder is not None:
            # Port dropped mid-window: abort, store nothing, let reconnect recover.
            self.survey.abort(
                "Recording stopped: the serial port disconnected. Nothing was saved. "
                "Reconnect the receiver and record the spot again."
            )

    def clear_live_readings(self) -> None:
        """Clear live RSSI readings on source change, disconnect, or board reset."""
        self._last_selected_pkt_t = None
        self._last_rssi = None
        self._rssi_history.clear()
        self._last_router_no_signal = False
        self.router_source.reset()
        self.link_source.reset()

    def sync_v2_source(self, snapshot: dict[str, Any]) -> None:
        """Update v2 source state from V2Driver and clear stale data on board reset."""
        boot_count = int(snapshot.get("boot_count") or 0)
        if boot_count > self._last_boot_count:
            self._last_boot_count = boot_count
            self.clear_live_readings()
        self.v2_source = dict(snapshot)

    def is_v2_source_verified(self) -> bool:
        """True when no v2 source is active, or when $STATUS confirms the desired source."""
        desired = self.v2_source.get("desired")
        if not desired:
            return True
        if self.v2_source.get("restarted"):
            return False
        if not self.v2_source.get("status_verified"):
            return False
        return self.v2_source.get("reported") == desired

    def v2_source_reason(self) -> str | None:
        """Human-readable reason why the v2 source is not yet verified."""
        desired = self.v2_source.get("desired")
        if not desired:
            return None
        if self.v2_source.get("restarted"):
            return "RX board restarted"
        if self.v2_source.get("error"):
            return str(self.v2_source["error"])
        reported = self.v2_source.get("reported")
        if reported and reported != desired:
            return "Source mismatch"
        if not self.v2_source.get("status_verified"):
            return (
                "Waiting for AP confirmation"
                if desired == "AP"
                else "Configuring selected source"
            )
        return None

    def set_measure_mode(self, mode: str) -> None:
        """Choose link mode (two boards) or router mode (one board)."""
        clean = str(mode).strip().lower()
        if clean not in ("link", "router"):
            raise ValueError("Measurement mode must be link or router.")
        if clean != self.measure_mode:
            self.clear_live_readings()
        self.measure_mode = clean

    def alive_flags(self, now: float) -> dict[str, bool]:
        """TX and RX liveness from the last 2 s of the v4 line contract."""
        if self.devices.simulated:
            # Demo mode has no serial heartbeat: the built-in simulator is the source.
            return {"tx": True, "rx": True}
        if self.measure_mode == "router":
            # Router mode has one board. A fresh window is the only heartbeat.
            window = self.router_source.last_window
            fresh = window is not None and (now - window) <= points.ALIVE_WINDOW_S
            return {"tx": bool(fresh), "rx": bool(fresh)}
        rx_alive = self.devices.rx is not None and self.devices.is_streaming(now)
        tx_alive = self.tx_monitor.heard(now, points.ALIVE_WINDOW_S)
        if not tx_alive and self.router_source.last_window is not None:
            tx_alive = (now - self.router_source.last_window) <= points.ALIVE_WINDOW_S
        if not tx_alive and self.link_source.last_seen is not None:
            tx_alive = (now - self.link_source.last_seen) <= points.ALIVE_WINDOW_S
        return {"tx": bool(tx_alive), "rx": bool(rx_alive)}

    def sources_snapshot(self, now: float) -> dict[str, Any]:
        """Health of every v4 source, plus the RX configuration and the handshake."""
        return {
            "measure_mode": self.measure_mode,
            "v2": dict(self.v2_source),
            "router": self.router_source.health(now),
            "link": self.link_source.health(now),
            "laptop": self.laptop_source.health(now),
            "rx_config": dict(self.rx_config),
            "config": self.config_session.as_dict(),
            "tx": {
                "state": self.tx_monitor.state,
                "mode": self.tx_monitor.mode,
                "channel": self.tx_monitor.channel,
                "cfg_id": self.tx_monitor.cfg_id,
                "tx_power_qdbm": self.tx_monitor.tx_power_qdbm,
                "link_rssi": self.tx_monitor.link_rssi,
                "age_s": self.tx_monitor.age_s(now),
                "link_trend": self.tx_monitor.link_trend(),
            },
            "firmware": {"rx": self.rx_firmware, "tx": self.tx_firmware},
        }

    def set_debug(self, payload: dict[str, object]) -> None:
        self._debug = dict(payload)

    def set_wifi_summary(self, summary: dict[str, Any]) -> None:
        self._wifi_summary = dict(summary)

    def _flush_samples(self, now: float, *, force: bool = False) -> None:
        if not self._pending_samples:
            return
        if not force and len(self._pending_samples) < 50 and now - self._sample_flush_t < 1.0:
            return
        batch = self._pending_samples
        self._pending_samples = []
        self._sample_flush_t = now
        try:
            self.store.add_samples(batch)
        except Exception as error:  # noqa: BLE001
            LOG.warning("sample persistence failed: %s", error)

    def _rssi_stats(self, seconds: float, now: float) -> tuple[float | None, float | None]:
        values = [rssi for stamp, rssi in self._rssi_history if now - stamp <= seconds]
        if not values:
            return None, None
        return round(float(np.median(values)), 1), round(float(np.std(values)), 2)

    def _rssi_minmax(self, seconds: float, now: float) -> tuple[float | None, float | None]:
        values = [rssi for stamp, rssi in self._rssi_history if now - stamp <= seconds]
        if not values:
            return None, None
        return round(float(min(values)), 1), round(float(max(values)), 1)

    # -- periodic tick ---------------------------------------------------- #

    def tick(self, now: float, wifi_summary: dict[str, Any] | None = None) -> None:
        if self._started_t is None:
            self._started_t = now
        if wifi_summary is not None:
            self._wifi_summary = dict(wifi_summary)

        selected = self.devices.selected_source()
        if selected is not None:
            snap = selected.tracker.snapshot(now)
            expected, received = snap.expected, snap.received
        else:
            expected, received = 0, 0
        alive = self.alive_flags(now)
        # Router mode has no P lines: an R window is the liveness signal there.
        self.survey.tick(
            now, expected, received, stale=not (alive["tx"] and alive["rx"]), alive=alive
        )
        self._flush_samples(now)

    # -- room, transmitter, recording -------------------------------------- #

    def set_tx(self, x: float, y: float, estimated_m: float | None = None) -> dict[str, object]:
        return self.survey.set_tx(x, y, estimated_m)

    def set_thresholds(self, strong_dbm: float, weak_below_dbm: float) -> dict[str, float]:
        return self.survey.set_thresholds(strong_dbm, weak_below_dbm)

    def reset_thresholds(self) -> dict[str, float]:
        return self.survey.set_thresholds(
            contracts.DEFAULT_STRONG_DBM, contracts.DEFAULT_WEAK_BELOW_DBM
        )

    def select_tx_source(self, mac: str | None) -> dict[str, object]:
        selected = self.devices.select_tx(mac)
        self._rssi_history.clear()
        self._last_rssi = None
        self._last_selected_pkt_t = None
        if not self.devices.simulated:
            try:
                self.store.set_setting("selected_tx", selected)
            except Exception as error:  # noqa: BLE001
                LOG.warning("TX selection persistence failed: %s", error)
        return self.devices_snapshot()

    def set_serial_settings(self, port: str | None, baud: int) -> dict[str, object]:
        serial_cfg = SerialConfig(port=port, baud=baud)
        self._config = self._config.model_copy(update={"serial": serial_cfg})
        try:
            self.store.set_setting("serial", serial_cfg.model_dump())
        except Exception as error:  # noqa: BLE001
            LOG.warning("serial settings persistence failed: %s", error)
        return serial_cfg.model_dump()

    def devices_snapshot(self, now: float | None = None) -> dict[str, object]:
        stamp = time.monotonic() if now is None else now
        snap = self.devices.snapshot(stamp)
        rx = snap["rx"]
        if isinstance(rx, dict):
            rx["configured_port"] = self._config.serial.port
            rx["configured_baud"] = self._config.serial.baud
        return snap

    def can_record(self, now: float) -> str | None:
        """The first reason recording is impossible, or ``None``."""
        if self.measure_mode == "router":
            # Only the RX is needed: it counts the router's beacons.
            if self.devices.rx is None:
                return self.devices.port_error or "RX not found — connect the receiver board"
            if not self.devices.is_streaming(now):
                return "RX not streaming — no lines in the last 2 s"
            if self.survey.room is None:
                return "Draw the room outline first (step 2)."
            return None
        gate = self.devices.gate_reason(now)
        if gate is not None:
            return gate
        if not self.survey.tx_placed:
            return "Place the transmitter on the map first (step 3)."
        if self.survey.room is None:
            return "Draw the room outline first (step 2)."
        return None

    def start_recording(
        self,
        now: float,
        x: float,
        y: float,
        *,
        seconds: float | None = None,
        rx_height_m: float | None = None,
        point_id: int | None = None,
        channel: int | None = None,
        bssid: str | None = None,
        source_type: str = "esp_now_link",
        target_samples: int | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, object]:
        # A bad coordinate is an input error: refuse it before the hardware gate,
        # so the message does not depend on the simulated/live device state.
        if self.survey.room is not None and not self.survey.room.contains(x, y):
            raise ValueError(
                "That spot is outside the room (or inside an obstacle). Click inside the room plan."
            )
        reason = self.can_record(now)
        if reason is not None:
            raise ValueError(reason)
        selected = self.devices.selected_source()
        if self.measure_mode == "router":
            # No P stream in router mode: the beacons arrive as windows.
            return self.survey.start_recording(
                now,
                x,
                y,
                seconds=seconds,
                rx_height_m=rx_height_m,
                expected=0,
                received=0,
                src_mac=None,
                point_id=point_id,
                channel=channel,
                bssid=bssid,
                source_type="router_beacon",
                target_samples=target_samples,
                timeout_s=timeout_s,
            )
        assert selected is not None
        snap = selected.tracker.snapshot(now)
        return self.survey.start_recording(
            now,
            x,
            y,
            seconds=seconds,
            rx_height_m=rx_height_m,
            expected=snap.expected,
            received=snap.received,
            src_mac=selected.mac,
            point_id=point_id,
            channel=channel,
            bssid=bssid,
            source_type=source_type,
            target_samples=target_samples,
            timeout_s=timeout_s,
        )

    # -- link -------------------------------------------------------------- #

    def esp_channel(self) -> int | None:
        rx = self.devices.rx
        return int(rx["channel"]) if rx and rx.get("channel") is not None else None

    def link_age_ms(self, now: float) -> float | None:
        selected = self.devices.selected_source()
        if selected is None:
            return None
        return round(max(0.0, (now - selected.last_seen) * 1000.0), 1)

    def link_health(self, now: float) -> tuple[str, str]:
        """Single backend rule for the status chip."""
        if self._serial_disconnected:
            return (
                "NO DATA",
                self.devices.port_error or "RX disconnected — check the USB cable and port",
            )
        if self.v2_source.get("desired") and not self.is_v2_source_verified():
            return "NO DATA", self.v2_source_reason() or "Configuring selected source"
        if self.measure_mode == "router":
            window = self.router_source.last_window
            if window is None:
                return "NO DATA", "No router window yet — check the source and the receiver"
            age = now - window
            if age * 1000.0 > NO_DATA_AFTER_MS:
                return (
                    "NO DATA",
                    f"No recent measurements ({age:.1f} s)",
                )
            if self._last_router_no_signal or self.router_source._all_recent_zero(now):
                return "NO SIGNAL", "No signal detected"
            rate = self.router_source.window_rate(now)
            return "OK", f"Router windows at {rate:.1f}/s, last {age:.1f} s ago"
        selected = self.devices.selected_source()
        if selected is None:
            return "NO DATA", "No P line for the selected transmitter in the last 2 s"
        age_ms = (now - selected.last_seen) * 1000.0
        if age_ms > NO_DATA_AFTER_MS:
            return "NO DATA", f"No P line for {selected.mac} in the last {age_ms / 1000.0:.1f} s"

        pps = selected.tracker.pps(now)
        loss_pct = selected.tracker.loss_pct(now)
        expected_rate = float(self._config.wifi.tx_rate_hz)
        if loss_pct > DEGRADED_LOSS_PCT:
            return (
                "DEGRADED",
                f"Packet loss {loss_pct:.1f}% exceeds {DEGRADED_LOSS_PCT:.0f}% (last 5 s)",
            )
        if pps < 0.5 * expected_rate:
            return (
                "DEGRADED",
                f"Rate {pps:.1f} pkt/s is below 50% of {expected_rate:.0f} Hz (last 5 s)",
            )
        return "OK", f"Healthy: {pps:.1f} pkt/s, {loss_pct:.1f}% loss (last 5 s)"

    def status_chip(self, now: float) -> dict[str, Any]:
        if self.source == contracts.SOURCE_SIMULATED:
            return {
                "state": "simulated",
                "label": "Simulated",
                "reason": "Generated data from the built-in simulator — not real measurements.",
            }
        if self.devices.rx is None:
            return {
                "state": "rx_missing",
                "label": "RX not found",
                "reason": self.devices.port_error
                or "No receiver heard. Check the USB cable and close Arduino Serial Monitor.",
            }
        status, reason = self.link_health(now)
        if status in ("NO DATA", "NO SIGNAL"):
            return {"state": "no_data", "label": "No data", "reason": reason}
        return {"state": "receiving", "label": "Receiving", "reason": reason}

    # [LIVE SNAPSHOT]
    # Builds the real-time JSON frame broadcast over /ws. Checks 2s freshness and
    # ensures Router mode always reads router_source (never ESP32 TX fallback).
    def snapshot(self, now: float, now_iso: str | None = None) -> dict[str, object]:
        stamp = now_iso or _iso_now()
        status, reason = self.link_health(now)
        selected = self.devices.selected_source()
        age_ms = (
            round(max(0.0, (now - self.router_source.last_window) * 1000.0), 1)
            if self.measure_mode == "router" and self.router_source.last_window is not None
            else self.link_age_ms(now)
        )
        stale = status in ("NO DATA", "NO SIGNAL")

        router_mode = self.measure_mode == "router"
        if stale or (selected is None and not router_mode):
            rssi_val = None
            pps_val = None
            loss_val = None
            med_2s, std_2s = None, None
            med_10s, std_10s = None, None
            min_10s, max_10s = None, None
            received_pkts = None
        elif router_mode:
            # Router mode: ALWAYS use the receiver's router windows, never ESP32 TX.
            windows = self.router_source.windows
            last = windows[-1] if windows else None
            rssi_val = (
                int(round(float(last["mean_dbm"])))
                if last is not None and int(last.get("count") or 0) > 0
                else None
            )
            pps_val = self.router_source.window_rate(now)
            loss_val = None  # only the recording knows the beacons it lost
            med_2s, std_2s = None, None
            med_10s, std_10s = None, None
            min_10s, max_10s = None, None
            received_pkts = None
        else:
            rssi_val = int(selected.rssi[-1]) if selected.rssi else None
            pps_val = selected.tracker.pps(now)
            loss_val = selected.tracker.loss_pct(now)
            snap_tr = selected.tracker.snapshot(now)
            received_pkts = snap_tr.received
            med_2s, std_2s = self._rssi_stats(2.0, now)
            med_10s, std_10s = self._rssi_stats(10.0, now)
            min_10s, max_10s = self._rssi_minmax(10.0, now)

        uptime = 0.0 if self._started_t is None else round(now - self._started_t, 1)
        survey = self.survey.snapshot(now)
        devices = self.devices_snapshot(now)

        return {
            "schema_version": contracts.WS_SCHEMA_VERSION,
            "ts": stamp,
            "source": self.source,
            "status": {
                **self.status_chip(now),
                "rssi": rssi_val,
                "pps": pps_val,
                "loss_pct": loss_val,
                "channel": self.esp_channel(),
                "age_ms": age_ms,
                "port": (devices.get("rx") or {}).get("port")
                if isinstance(devices.get("rx"), dict)
                else None,
                "rx_mac": (devices.get("rx") or {}).get("mac")
                if isinstance(devices.get("rx"), dict)
                else None,
            },
            "link": {
                "rssi": rssi_val,
                "pps": pps_val,
                "loss_pct": loss_val,
                "received_packets": received_pkts,
                "channel": self.esp_channel(),
                "age_ms": age_ms,
                "status": status,
                "reason": reason,
                "measure_mode": self.measure_mode,
                "source_verified": self.is_v2_source_verified(),
                "no_signal": status == "NO SIGNAL",
                "v2_source": self.v2_source,
                "rssi_median_2s": med_2s,
                "rssi_std_2s": std_2s,
                "rssi_median_10s": med_10s,
                "rssi_std_10s": std_10s,
                "rssi_min_10s": min_10s,
                "rssi_max_10s": max_10s,
            },
            **survey,
            "devices": devices,
            "wifi": self._wifi_summary,
            "sources": self.sources_snapshot(now),
            "debug": self._debug,
            "health": {
                "serial": self.source,
                "uptime_s": uptime,
                "reboots": selected.tracker.reboots if selected is not None else 0,
                "port_error": self.devices.port_error,
            },
        }
