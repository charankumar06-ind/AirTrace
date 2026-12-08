"""Passive Wi-Fi scan for the "Wi-Fi networks" tab.

Scanning is strictly passive: the OS list is read, nothing is joined, no frame
is injected, and no credentials or traffic are captured.

Platforms:
* Windows: ``netsh wlan show networks mode=bssid`` after best-effort ``WlanScan``
  via ``wlanapi.dll`` ctypes.
* Linux / Raspberry Pi: ``nmcli -t -f SSID,BSSID,CHAN,FREQ,SIGNAL,SECURITY dev
  wifi list --rescan yes``, falling back to ``iw dev <iface> scan``.
* macOS: unsupported, reported plainly.

"My networks" marks and alert acknowledgements are persisted on the backend
(SQLite settings) so they survive restarts and work across LAN browsers.
"""

from __future__ import annotations

import contextlib
import ctypes
import locale
import platform
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any

FIVE_GHZ_MIN_CHANNEL = 15
DEFAULT_AUTO_SCAN_S = 10.0

_SSID_RE = re.compile(r"^SSID\s+\d+\s*:\s?(.*)$")
_BSSID_RE = re.compile(r"^\s*BSSID\s+\d+\s*:\s*([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})\s*$")
_SIGNAL_RE = re.compile(r"^\s*Signal\s*:\s*(\d{1,3})\s*%")
_CHANNEL_RE = re.compile(r"^\s*Channel\s*:\s*(\d{1,3})\s*$")
_BAND_RE = re.compile(r"^\s*Band\s*:\s*(.+?)\s*$")
_AUTH_RE = re.compile(r"^\s*(?:Authentication|Security)\s*:\s*(.+?)\s*$")
_IW_BSS_RE = re.compile(r"^BSS\s+([0-9a-fA-F:]{17})")
_IW_SIGNAL_RE = re.compile(r"^\s*signal:\s*(-?\d+(?:\.\d+)?)\s*dBm")
_IW_SSID_RE = re.compile(r"^\s*SSID:\s?(.*)$")
_IW_FREQ_RE = re.compile(r"^\s*freq:\s*(\d+(?:\.\d+)?)")
_IW_SECURITY_RE = re.compile(r"^\s*(RSN|WPA):")

_WINDOWS_LOCATION_HINT = (
    "Turn on Windows Settings > Privacy > Location, and allow desktop apps. Then press Rescan now."
)


def band_for_channel(channel: int | None) -> str | None:
    if channel is None or channel <= 0:
        return None
    return "2.4 GHz" if channel < FIVE_GHZ_MIN_CHANNEL else "5 GHz"


def percent_to_dbm(percent: int) -> int:
    """Windows/nmcli signal percentage -> approximate dBm (documented estimate)."""
    return int(round(max(0, min(100, percent)) / 2.0 - 100.0))


def normalise_security(text: str) -> str:
    lowered = text.strip().lower()
    if not lowered or lowered in ("--", "none") or "open" in lowered:
        return "open"
    if "wep" in lowered:
        return "wep"
    if "enterprise" in lowered or "802.1x" in lowered:
        return "enterprise"
    if "wpa3" in lowered and "wpa2" in lowered:
        return "wpa2/wpa3"
    if "wpa3" in lowered:
        return "wpa3"
    if "wpa2" in lowered:
        return "wpa2"
    if "wpa" in lowered:
        return "wpa"
    return lowered


@dataclass(frozen=True)
class WifiNetwork:
    ssid: str | None
    bssid: str
    channel: int
    band: str | None
    signal_dbm: int | None
    signal_pct: int | None
    security: str
    approximate: bool = False

    def key(self) -> str:
        return self.bssid.lower()

    def to_dict(self, stamp: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ssid": self.ssid,
            "bssid": self.bssid,
            "channel": self.channel,
            "band": self.band,
            "signal_dbm": self.signal_dbm,
            "signal_pct": self.signal_pct,
            "security": self.security,
            "approximate": self.approximate,
        }
        if stamp is not None:
            payload["first_seen"] = stamp
            payload["last_seen"] = stamp
        return payload


def mine_key(ssid: str | None, bssid: str) -> str:
    return f"{ssid or ''}|{bssid.strip().lower()}"


# --------------------------------------------------------------------------- #
# Parsers (pure functions, fed fixture text by tests)
# --------------------------------------------------------------------------- #


def parse_netsh(text: str) -> list[WifiNetwork]:
    """Parse ``netsh wlan show networks mode=bssid``."""
    networks: list[WifiNetwork] = []
    ssid: str | None = None
    security = "unknown"
    pending: dict[str, Any] | None = None

    def flush() -> None:
        nonlocal pending
        if pending is None:
            return
        channel = pending.get("channel")
        bssid = pending.get("bssid")
        if isinstance(bssid, str) and isinstance(channel, int) and channel > 0:
            percent = pending.get("signal") if isinstance(pending.get("signal"), int) else None
            networks.append(
                WifiNetwork(
                    ssid=pending.get("ssid") if isinstance(pending.get("ssid"), str) else None,
                    bssid=bssid.lower(),
                    channel=channel,
                    band=pending.get("band")
                    if isinstance(pending.get("band"), str)
                    else band_for_channel(channel),
                    signal_dbm=percent_to_dbm(percent) if percent is not None else None,
                    signal_pct=percent,
                    security=str(pending.get("security") or "unknown"),
                    approximate=True,
                )
            )
        pending = None

    for raw in text.splitlines():
        line = raw.rstrip()
        ssid_match = _SSID_RE.match(line)
        if ssid_match:
            flush()
            name = ssid_match.group(1).strip()
            ssid = name or None
            security = "unknown"
            continue
        bssid_match = _BSSID_RE.match(line)
        if bssid_match:
            flush()
            pending = {"bssid": bssid_match.group(1), "ssid": ssid, "security": security}
            continue
        auth_match = _AUTH_RE.match(line)
        if auth_match and pending is None:
            security = normalise_security(auth_match.group(1))
            continue
        if pending is None:
            continue
        signal_match = _SIGNAL_RE.match(line)
        if signal_match:
            pending["signal"] = int(signal_match.group(1))
            continue
        channel_match = _CHANNEL_RE.match(line)
        if channel_match:
            pending["channel"] = int(channel_match.group(1))
            continue
        band_match = _BAND_RE.match(line)
        if band_match:
            pending["band"] = band_match.group(1).strip()
    flush()
    return networks


def _split_nmcli(line: str) -> list[str]:
    """Split a terse nmcli line on unescaped colons (``AA\\:BB\\:...``)."""
    fields: list[str] = []
    current: list[str] = []
    escaped = False
    for char in line:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(char)
    fields.append("".join(current))
    return fields


def channel_from_freq(freq_mhz: float | None) -> int | None:
    if freq_mhz is None or freq_mhz <= 0:
        return None
    if freq_mhz == 2484:
        return 14
    if 2400 <= freq_mhz < 2500:
        return int((freq_mhz - 2407) / 5)
    if 4900 <= freq_mhz < 5900:
        return int((freq_mhz - 5000) / 5)
    if 5900 <= freq_mhz < 6000:
        return int((freq_mhz - 5950) / 5)
    return None


def _is_number(value: str) -> bool:
    try:
        float(value)
    except (TypeError, ValueError):
        return False
    return True


def parse_nmcli(text: str) -> list[WifiNetwork]:
    """Parse ``nmcli -t -f SSID,BSSID,CHAN,FREQ,SIGNAL,SECURITY`` output."""
    networks: list[WifiNetwork] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = _split_nmcli(line)
        if len(fields) < 5:
            continue
        ssid, bssid, channel_text = fields[0], fields[1], fields[2]
        if not re.fullmatch(r"[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}", bssid):
            continue
        try:
            channel = int(channel_text)
        except ValueError:
            channel = channel_from_freq(float(fields[3])) if _is_number(fields[3]) else None
        if channel is None or channel <= 0:
            continue
        signal = int(fields[4]) if _is_number(fields[4]) else None
        if signal is not None:
            signal = max(0, min(100, signal))
        security = fields[5] if len(fields) > 5 else "unknown"
        networks.append(
            WifiNetwork(
                ssid=ssid or None,
                bssid=bssid.lower(),
                channel=channel,
                band=band_for_channel(channel),
                signal_dbm=percent_to_dbm(signal) if signal is not None else None,
                signal_pct=signal,
                security=normalise_security(security),
                approximate=True,
            )
        )
    return networks


def parse_iw(text: str) -> list[WifiNetwork]:
    """Parse ``iw dev <iface> scan`` output (Linux fallback)."""
    networks: list[WifiNetwork] = []
    current: dict[str, Any] | None = None

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        channel = (
            channel_from_freq(current.get("freq")) if current.get("freq") is not None else None
        )
        dbm = current.get("signal")
        if channel and dbm is not None:
            networks.append(
                WifiNetwork(
                    ssid=current.get("ssid") or None,
                    bssid=str(current["bssid"]).lower(),
                    channel=channel,
                    band=band_for_channel(channel),
                    signal_dbm=int(round(float(dbm))),
                    signal_pct=None,
                    security=str(current.get("security") or "open"),
                    approximate=False,
                )
            )
        current = None

    for raw in text.splitlines():
        line = raw.rstrip()
        bss = _IW_BSS_RE.match(line)
        if bss:
            flush()
            current = {"bssid": bss.group(1)}
            continue
        if current is None:
            continue
        signal = _IW_SIGNAL_RE.match(line)
        if signal:
            current["signal"] = float(signal.group(1))
            continue
        freq = _IW_FREQ_RE.match(line)
        if freq:
            current["freq"] = float(freq.group(1))
            continue
        ssid = _IW_SSID_RE.match(line)
        if ssid:
            current["ssid"] = ssid.group(1).strip()
            continue
        if _IW_SECURITY_RE.match(line):
            current["security"] = "wpa2" if "RSN" in line else "wpa"
    flush()
    return networks


# --------------------------------------------------------------------------- #
# Platform scanning
# --------------------------------------------------------------------------- #


def _decode(data: bytes) -> str:
    encoding = locale.getpreferredencoding(False) or "utf-8"
    return data.decode(encoding, errors="replace")


def _run(command: list[str], timeout: float) -> tuple[str | None, str | None]:
    try:
        completed = subprocess.run(command, capture_output=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return None, f"{command[0]} is not installed"
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"{command[0]} failed: {error}"
    stdout = _decode(completed.stdout)
    stderr = _decode(completed.stderr).strip()
    if completed.returncode != 0:
        return None, stderr or stdout.strip() or f"{command[0]} exited {completed.returncode}"
    return stdout, None


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _WLAN_INTERFACE_INFO(ctypes.Structure):
    _fields_ = [
        ("InterfaceGuid", _GUID),
        ("strInterfaceDescription", ctypes.c_wchar * 256),
        ("isState", ctypes.c_uint),
    ]


class _WLAN_INTERFACE_INFO_LIST(ctypes.Structure):
    _fields_ = [
        ("dwNumberOfItems", ctypes.c_ulong),
        ("dwIndex", ctypes.c_ulong),
        ("InterfaceInfo", _WLAN_INTERFACE_INFO * 1),
    ]


def trigger_windows_scan() -> bool:
    """Ask the WLAN service to refresh its list via WlanScan (best effort)."""
    if not sys.platform.startswith("win"):
        return False
    try:
        wlanapi = ctypes.windll.wlanapi  # type: ignore[attr-defined]
        handle = ctypes.c_void_p()
        negotiated = ctypes.c_ulong()
        if wlanapi.WlanOpenHandle(2, None, ctypes.byref(negotiated), ctypes.byref(handle)) != 0:
            return False
        try:
            interfaces = ctypes.POINTER(_WLAN_INTERFACE_INFO_LIST)()
            if (
                wlanapi.WlanEnumInterfaces(handle, None, ctypes.byref(interfaces)) != 0
                or not interfaces
            ):
                return False
            try:
                count = interfaces.contents.dwNumberOfItems
                array_type = _WLAN_INTERFACE_INFO * count
                array = ctypes.cast(
                    ctypes.addressof(interfaces.contents)
                    + _WLAN_INTERFACE_INFO_LIST.InterfaceInfo.offset,
                    ctypes.POINTER(array_type),
                ).contents
                for index in range(count):
                    wlanapi.WlanScan(
                        handle, ctypes.byref(array[index].InterfaceGuid), None, None, None
                    )
                return count > 0
            finally:
                wlanapi.WlanFreeMemory(interfaces)
        finally:
            wlanapi.WlanCloseHandle(handle, None)
    except Exception:  # noqa: BLE001
        return False


def _linux_interfaces() -> list[str]:
    try:
        completed = subprocess.run(["iw", "dev"], capture_output=True, timeout=5, check=False)
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return []
    return re.findall(r"^\s*Interface\s+(\S+)", _decode(completed.stdout), flags=re.MULTILINE)


def scan() -> dict[str, Any]:
    """Run one passive scan now and return rows plus the exact command used."""
    started = time.monotonic()
    host = socket.gethostname()
    os_name = platform.system()
    result: dict[str, Any] = {
        "at": _iso_now(),
        "host": host,
        "os": f"{os_name} {platform.release()}".strip(),
        "tool": None,
        "command": None,
        "networks": [],
        "error": None,
        "raw": None,
        "location_hint": None,
        "elapsed_s": 0.0,
        "approximate": os_name == "Windows",
    }

    if os_name == "Windows":
        trigger_windows_scan()
        time.sleep(0.4)
        command = ["netsh", "wlan", "show", "networks", "mode=bssid"]
        stdout, error = _run(command, 25.0)
        result["tool"] = "netsh"
        result["command"] = " ".join(command)
        if stdout is None:
            msg = error or "netsh failed"
            lowered = msg.lower()
            if (
                "no wireless interface" in lowered
                or "command was not found" in lowered
                or "wlansvc" in lowered
            ):
                result["error"] = f"No Wi-Fi adapter available or WLAN service is off ({msg})."
            elif "location" in lowered or "privacy-location" in lowered:
                result["error"] = (
                    "Windows Location Services are off — Wi-Fi scanning "
                    "requires location permission."
                )
                result["location_hint"] = _WINDOWS_LOCATION_HINT
            else:
                result["error"] = msg
                result["location_hint"] = _WINDOWS_LOCATION_HINT
            result["elapsed_s"] = round(time.monotonic() - started, 2)
            return result
        result["raw"] = stdout[-8000:]
        rows = parse_netsh(stdout)
        if not rows:
            lowered_out = stdout.lower()
            if "no wireless interface" in lowered_out or "powered down" in lowered_out:
                result["error"] = "Wi-Fi adapter is off or unavailable."
            elif "location" in lowered_out or not stdout.strip():
                result["error"] = _WINDOWS_LOCATION_HINT
                result["location_hint"] = _WINDOWS_LOCATION_HINT
            else:
                result["error"] = (
                    "netsh returned output but no network rows could be parsed; "
                    "raw output is below."
                )
                result["location_hint"] = _WINDOWS_LOCATION_HINT
        result["networks"] = [_row(row, result["at"]) for row in rows]
        result["elapsed_s"] = round(time.monotonic() - started, 2)
        return result

    if os_name == "Darwin":
        result["error"] = "Wi-Fi scan not supported on this OS"
        result["elapsed_s"] = round(time.monotonic() - started, 2)
        return result

    command = [
        "nmcli",
        "-t",
        "-f",
        "SSID,BSSID,CHAN,FREQ,SIGNAL,SECURITY",
        "dev",
        "wifi",
        "list",
        "--rescan",
        "yes",
    ]
    stdout, error = _run(command, 30.0)
    result["tool"] = "nmcli"
    result["command"] = " ".join(command)
    if stdout is not None:
        result["raw"] = stdout[-8000:]
        rows = parse_nmcli(stdout)
        if rows:
            result["networks"] = [_row(row, result["at"]) for row in rows]
            result["elapsed_s"] = round(time.monotonic() - started, 2)
            return result
        result["error"] = "nmcli returned output but no network rows could be parsed"
    else:
        result["error"] = error

    interfaces = _linux_interfaces() or ["wlan0"]
    interface = interfaces[0]
    iw_command = ["iw", "dev", interface, "scan"]
    iw_out, iw_error = _run(iw_command, 30.0)
    result["tool"] = "iw"
    result["command"] = " ".join(iw_command)
    if iw_out is not None:
        result["raw"] = iw_out[-8000:]
        rows = parse_iw(iw_out)
        if rows:
            result["networks"] = [_row(row, result["at"]) for row in rows]
            result["error"] = None
        else:
            result["error"] = result["error"] or "no networks parsed from iw scan"
    else:
        result["error"] = result["error"] or iw_error
    result["elapsed_s"] = round(time.monotonic() - started, 2)
    return result


def _row(network: WifiNetwork, stamp: str) -> dict[str, Any]:
    return {
        "ssid": network.ssid,
        "bssid": network.bssid,
        "channel": network.channel,
        "band": network.band,
        "signal_dbm": network.signal_dbm,
        "signal_pct": network.signal_pct,
        "security": network.security,
        "approximate": network.approximate,
        "first_seen": stamp,
        "last_seen": stamp,
    }


def _iso_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# Alert evaluation (runs only once >= 1 network is marked as mine)
# --------------------------------------------------------------------------- #


def evaluate_alerts(
    networks: list[dict[str, Any]],
    mine: set[str],
    acknowledged: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Compute security alerts from scanned networks and marked-mine keys."""
    if not mine:
        return []
    acked = acknowledged or set()
    mine_rows = [row for row in networks if mine_key(row.get("ssid"), str(row["bssid"])) in mine]
    mine_ssids: set[str] = set()
    for entry in mine:
        ssid_part = entry.split("|", 1)[0]
        if ssid_part:
            mine_ssids.add(ssid_part)

    alerts: list[dict[str, Any]] = []

    # HIGH: my SSID seen with an unknown BSSID (possible evil twin).
    for ssid in sorted(mine_ssids):
        foreign = [
            row
            for row in networks
            if row.get("ssid") == ssid and mine_key(row.get("ssid"), str(row["bssid"])) not in mine
        ]
        if foreign:
            bssids = ", ".join(str(row["bssid"]) for row in foreign)
            alert_id = f"high:evil_twin:{ssid}:{bssids}"
            alerts.append(
                {
                    "id": alert_id,
                    "level": "HIGH",
                    "rule": "evil_twin",
                    "text": (
                        f'SSID "{ssid}" is also seen on unknown BSSID ({bssids}). '
                        "Possible evil twin — tick every BSSID of a dual-band router."
                    ),
                    "acknowledged": alert_id in acked,
                }
            )

    # HIGH: my network is now open.
    for row in mine_rows:
        if row.get("security") == "open":
            alert_id = f"high:mine_open:{row['bssid']}"
            alerts.append(
                {
                    "id": alert_id,
                    "level": "HIGH",
                    "rule": "mine_open",
                    "text": (
                        f'Your network "{row.get("ssid") or "<hidden>"}" '
                        f'({row["bssid"]}) is now open.'
                    ),
                    "acknowledged": alert_id in acked,
                }
            )

    # MEDIUM: unknown open network nearby.
    for row in networks:
        key = mine_key(row.get("ssid"), str(row["bssid"]))
        if row.get("security") == "open" and key not in mine and row.get("ssid") not in mine_ssids:
            alert_id = f"medium:open_nearby:{row['bssid']}"
            alerts.append(
                {
                    "id": alert_id,
                    "level": "MEDIUM",
                    "rule": "open_nearby",
                    "text": (
                        f'Unknown open network nearby: "{row.get("ssid") or "<hidden>"}" '
                        f'({row["bssid"]}).'
                    ),
                    "acknowledged": alert_id in acked,
                }
            )

    # LOW: hidden network.
    for row in networks:
        if row.get("ssid") is None:
            alert_id = f"low:hidden:{row['bssid']}"
            alerts.append(
                {
                    "id": alert_id,
                    "level": "LOW",
                    "rule": "hidden",
                    "text": f"Hidden network ({row['bssid']}) on channel {row.get('channel')}.",
                    "acknowledged": alert_id in acked,
                }
            )

    return alerts


def channel_overlap_summary(
    networks: list[dict[str, Any]], esp_channel: int | None
) -> tuple[int | None, bool | None]:
    """Return ``(overlap_count, router_clear)`` for 2.4 GHz networks within 4 channels."""
    if esp_channel is None:
        return None, None
    close = sum(
        1
        for row in networks
        if row.get("band") == "2.4 GHz"
        and row.get("channel") is not None
        and abs(int(row["channel"]) - int(esp_channel)) <= 4
    )
    return close, close == 0


# --------------------------------------------------------------------------- #
# Service: latest scan, first/last seen, backend-persisted "My networks" & acks
# --------------------------------------------------------------------------- #


class WifiNetworkService:
    """Holds the newest scan, per-BSSID timestamps, and persisted My networks."""

    def __init__(self, *, auto_scan_s: float = DEFAULT_AUTO_SCAN_S, store: Any = None) -> None:
        self.auto_scan_s = auto_scan_s
        self._store = store
        self._lock = threading.Lock()
        self._latest: dict[str, Any] | None = None
        self._seen: dict[str, dict[str, str]] = {}
        self._mine: set[str] = self._load_set("wifi_my_networks")
        self._acked: set[str] = self._load_set("wifi_acknowledged_alerts")

    def _load_set(self, key: str) -> set[str]:
        if self._store is None:
            return set()
        try:
            raw = self._store.get_setting(key)
            if isinstance(raw, list):
                return {str(item) for item in raw if isinstance(item, str)}
        except Exception:  # noqa: BLE001
            pass
        return set()

    def _save_set(self, key: str, values: set[str]) -> None:
        if self._store is None:
            return
        with contextlib.suppress(Exception):
            self._store.set_setting(key, sorted(values))

    def set_mine(
        self, ssid: str | None, bssid: str, mine: bool, *, esp_channel: int | None = None
    ) -> dict[str, Any]:
        key = mine_key(ssid, bssid)
        with self._lock:
            if mine:
                self._mine.add(key)
            else:
                self._mine.discard(key)
            self._save_set("wifi_my_networks", self._mine)
        return self.snapshot(esp_channel)

    def merge_mine(
        self, entries: list[tuple[str | None, str]], *, esp_channel: int | None = None
    ) -> dict[str, Any]:
        """One-time migration from legacy browser localStorage."""
        with self._lock:
            changed = False
            for ssid, bssid in entries:
                key = mine_key(ssid, bssid)
                if key not in self._mine:
                    self._mine.add(key)
                    changed = True
            if changed:
                self._save_set("wifi_my_networks", self._mine)
        return self.snapshot(esp_channel)

    def acknowledge_alert(self, alert_id: str, *, esp_channel: int | None = None) -> dict[str, Any]:
        with self._lock:
            self._acked.add(alert_id)
            self._save_set("wifi_acknowledged_alerts", self._acked)
        return self.snapshot(esp_channel)

    def remember(self, result: dict[str, Any]) -> dict[str, Any]:
        stamp = str(result.get("at") or _iso_now())
        with self._lock:
            rows = []
            for row in result.get("networks", []):
                key = str(row.get("bssid") or "").lower()
                if not key:
                    continue
                history = self._seen.setdefault(key, {"first_seen": stamp, "last_seen": stamp})
                history["last_seen"] = stamp
                rows.append({**row, **history})
            self._latest = {
                **result,
                "networks": rows,
                "count": len(rows),
                "auto_scan_s": self.auto_scan_s,
                "scanned_by": f"{result.get('host')} · {result.get('os')}",
            }
            return self._decorate(self._latest)

    def _decorate(self, payload: dict[str, Any], esp_channel: int | None = None) -> dict[str, Any]:
        networks = payload.get("networks", [])
        alerts = evaluate_alerts(networks, self._mine, self._acked)
        overlap_count, router_clear = channel_overlap_summary(networks, esp_channel)
        return {
            **payload,
            "mine": sorted(self._mine),
            "alerts": alerts,
            "esp_channel": esp_channel,
            "overlap_count": overlap_count,
            "router_clear": router_clear,
        }

    def snapshot(self, esp_channel: int | None = None) -> dict[str, Any]:
        with self._lock:
            if self._latest is None:
                base = {
                    "at": None,
                    "host": socket.gethostname(),
                    "os": platform.system(),
                    "tool": None,
                    "command": None,
                    "networks": [],
                    "count": 0,
                    "error": "no scan yet; press Rescan now",
                    "location_hint": None,
                    "auto_scan_s": self.auto_scan_s,
                    "scanned_by": f"{socket.gethostname()} · {platform.system()}",
                    "approximate": platform.system() == "Windows",
                }
                return {
                    **base,
                    "mine": sorted(self._mine),
                    "alerts": [],
                    "esp_channel": esp_channel,
                    "overlap_count": None,
                    "router_clear": None,
                }
            return self._decorate(self._latest, esp_channel)

    def summary(self, esp_channel: int | None = None) -> dict[str, Any]:
        with self._lock:
            if self._latest is None:
                return {
                    "count": None,
                    "alerts": None,
                    "esp_channel": esp_channel,
                    "overlap_count": None,
                    "router_clear": None,
                    "scanned": False,
                }
            networks = self._latest.get("networks", [])
            alerts = evaluate_alerts(networks, self._mine, self._acked)
            active_alerts = sum(1 for a in alerts if not a["acknowledged"])
            overlap_count, router_clear = channel_overlap_summary(networks, esp_channel)
            return {
                "count": len(networks),
                "alerts": active_alerts,
                "esp_channel": esp_channel,
                "overlap_count": overlap_count,
                "router_clear": router_clear,
                "scanned": True,
            }

    def scan(self, esp_channel: int | None = None) -> dict[str, Any]:
        remembered = self.remember(scan())
        with self._lock:
            return self._decorate(remembered, esp_channel)


__all__ = [
    "DEFAULT_AUTO_SCAN_S",
    "WifiNetwork",
    "WifiNetworkService",
    "band_for_channel",
    "channel_from_freq",
    "channel_overlap_summary",
    "evaluate_alerts",
    "mine_key",
    "normalise_security",
    "parse_iw",
    "parse_netsh",
    "parse_nmcli",
    "percent_to_dbm",
    "scan",
    "trigger_windows_scan",
]
