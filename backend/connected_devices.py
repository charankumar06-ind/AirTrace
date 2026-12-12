"""Connected devices discovery for a Wi-Fi network marked 'Mine'.

Reads only what the OS already knows (neighbour table) after a normal ping
sweep of the laptop's own subnet. No packet capture, no credential access,
no traffic content. MAC addresses are masked by default (AA:BB:CC:xx:xx:xx).
"""

from __future__ import annotations

import contextlib
import csv
import io
import ipaddress
import platform
import re
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from backend.wifi_networks import _split_nmcli, mine_key

MINE_GATE_MSG = (
    "Mark this network as Mine to list its devices. Only scan networks you own or may test."
)
NO_ADAPTER_MSG = "No Wi-Fi adapter found on this computer."
SCAN_BLOCKED_MSG = "Device scan was blocked by the operating system or permissions."
ZERO_DEVICES_MSG = (
    "No other devices found. Some routers isolate clients, "
    "so devices can be hidden from each other."
)

MAX_SUBNET_PREFIX = 22
SWEEP_THREADS = 64
PING_TIMEOUT_MS = 300
DNS_TIMEOUT_S = 0.3

_MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(?:[:-][0-9a-fA-F]{2}){5}$")
_WIN_ARP_ROW_RE = re.compile(
    r"^\s*(\d{1,3}(?:\.\d{1,3}){3})\s+([0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})\s+(\S+)",
)
_WIN_ARP_IFACE_RE = re.compile(r"^Interface:\s*(\d{1,3}(?:\.\d{1,3}){3})\s+---")
_LINUX_NEIGH_RE = re.compile(
    r"^(\d{1,3}(?:\.\d{1,3}){3})\s+dev\s+\S+.*?\blladdr\s+([0-9a-fA-F:]{17})\s+(\S+)"
)

_DATA_OUI_PATH = Path(__file__).resolve().parent.parent / "data" / "oui.csv"


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def normalise_mac(mac: str | None) -> str:
    """Return uppercase colon-separated MAC, or empty string if invalid."""
    if not mac:
        return ""
    cleaned = mac.strip().replace("-", ":").upper()
    if not _MAC_RE.fullmatch(cleaned):
        return ""
    return cleaned


def mask_mac(mac: str | None) -> str:
    """Hide the last 3 bytes of a MAC address (AA:BB:CC:xx:xx:xx)."""
    norm = normalise_mac(mac)
    if not norm:
        return ""
    parts = norm.split(":")
    return f"{parts[0]}:{parts[1]}:{parts[2]}:xx:xx:xx"


def is_private_mac(mac: str | None) -> bool:
    """Return True if the locally administered bit (0x02) of byte 0 is set."""
    norm = normalise_mac(mac)
    if not norm:
        return False
    first_byte = int(norm.split(":")[0], 16)
    return bool(first_byte & 0x02)


@lru_cache(maxsize=4)
def load_oui_table(path: Path | None = None) -> dict[str, str]:
    """Load IEEE OUI prefix -> vendor mapping from CSV."""
    target = path or _DATA_OUI_PATH
    table: dict[str, str] = {}
    if not target.exists():
        return table
    with target.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            prefix = (row.get("prefix") or "").strip().replace("-", ":").upper()
            vendor = (row.get("vendor") or "").strip()
            if prefix and vendor:
                table[prefix] = vendor
    return table


def lookup_vendor(mac: str | None, table: dict[str, str] | None = None) -> str:
    """Return vendor name from bundled OUI table, or 'Unknown vendor'."""
    norm = normalise_mac(mac)
    if not norm:
        return "Unknown vendor"
    oui_map = table if table is not None else load_oui_table()
    prefix = norm[:8]
    return oui_map.get(prefix, "Unknown vendor")


@dataclass(frozen=True)
class CurrentNetwork:
    ssid: str | None
    bssid: str | None
    state: str
    signal_pct: int | None = None
    adapter_present: bool = True
    error: str | None = None


@dataclass(frozen=True)
class InterfaceInfo:
    ip: str
    netmask: str
    prefixlen: int
    network: ipaddress.IPv4Network
    gateway: str | None = None
    mac: str | None = None


@dataclass(frozen=True)
class NeighbourEntry:
    ip: str
    mac: str


def not_connected_message(ssid: str | None, bssid: str | None = None) -> str:
    label = ssid or bssid or "the selected network"
    return f"Connect this laptop to {label} in your Wi-Fi menu, then press Find devices."


def matches_target_network(
    current: CurrentNetwork,
    target_ssid: str | None,
    target_bssid: str | None,
) -> bool:
    """True when the laptop is currently associated with the selected router."""
    if not current.adapter_present or current.state != "connected":
        return False
    norm_target_bssid = normalise_mac(target_bssid)
    norm_cur_bssid = normalise_mac(current.bssid)
    if norm_target_bssid and norm_cur_bssid:
        return norm_cur_bssid == norm_target_bssid
    if target_ssid and current.ssid:
        return current.ssid.strip() == target_ssid.strip()
    return False


# --------------------------------------------------------------------------- #
# Pure OS-output parsers (fed fixture text in tests)
# --------------------------------------------------------------------------- #


def parse_netsh_interfaces(text: str) -> CurrentNetwork:
    """Parse ``netsh wlan show interfaces`` output."""
    low = text.lower()
    if "no wireless interface" in low:
        return CurrentNetwork(
            ssid=None,
            bssid=None,
            state="no_adapter",
            adapter_present=False,
            error=NO_ADAPTER_MSG,
        )

    ssid: str | None = None
    bssid: str | None = None
    state = "disconnected"
    signal_pct: int | None = None

    for raw in text.splitlines():
        line = raw.strip()
        if not line or ":" not in line:
            continue
        key, _, val = line.partition(":")
        key_low = key.strip().lower()
        val_str = val.strip()
        if key_low == "state":
            state = val_str.lower()
        elif key_low == "ssid":
            ssid = val_str or None
        elif key_low in ("bssid", "ap bssid"):
            norm = normalise_mac(val_str)
            if norm:
                bssid = norm
        elif key_low == "signal":
            m = re.match(r"(\d{1,3})\s*%", val_str)
            if m:
                signal_pct = int(m.group(1))

    return CurrentNetwork(
        ssid=ssid,
        bssid=bssid,
        state="connected" if state == "connected" else "disconnected",
        signal_pct=signal_pct,
        adapter_present=True,
    )


def parse_nmcli_active(text: str) -> CurrentNetwork:
    """Parse ``nmcli -t -f ACTIVE,SSID,BSSID dev wifi`` (escaped colons)."""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        fields = _split_nmcli(line)
        if len(fields) < 3:
            continue
        active = fields[0].strip().lower()
        if active in ("yes", "true", "*"):
            ssid = fields[1].strip() or None
            bssid = normalise_mac(fields[2]) or None
            return CurrentNetwork(
                ssid=ssid,
                bssid=bssid,
                state="connected",
                adapter_present=True,
            )
    return CurrentNetwork(ssid=None, bssid=None, state="disconnected", adapter_present=True)


def parse_iwgetid(ssid_text: str, bssid_text: str = "") -> CurrentNetwork:
    """Parse ``iwgetid -r`` and optional ``iwgetid -ar`` output."""
    ssid = ssid_text.strip() or None
    bssid = normalise_mac(bssid_text.strip()) or None
    if not ssid and not bssid:
        return CurrentNetwork(ssid=None, bssid=None, state="disconnected", adapter_present=True)
    return CurrentNetwork(ssid=ssid, bssid=bssid, state="connected", adapter_present=True)


def validate_subnet_size(network: ipaddress.IPv4Network) -> str | None:
    """Refuse subnets larger than /22 (i.e. prefixlen < 22)."""
    if network.prefixlen < MAX_SUBNET_PREFIX:
        return (
            f"Subnet /{network.prefixlen} is too large to scan "
            f"(maximum supported is /{MAX_SUBNET_PREFIX})."
        )
    return None


def _build_interface_info(
    ip_str: str,
    mask_or_prefix: str | int | None,
    gateway: str | None = None,
    mac: str | None = None,
) -> InterfaceInfo | None:
    try:
        ip_obj = ipaddress.IPv4Address(ip_str.strip())
    except ipaddress.AddressValueError:
        return None
    if mask_or_prefix is None or mask_or_prefix == "":
        net = ipaddress.IPv4Network(f"{ip_obj}/24", strict=False)
    else:
        try:
            net = ipaddress.IPv4Network(f"{ip_obj}/{mask_or_prefix}", strict=False)
        except ValueError:
            net = ipaddress.IPv4Network(f"{ip_obj}/24", strict=False)
    return InterfaceInfo(
        ip=str(ip_obj),
        netmask=str(net.netmask),
        prefixlen=net.prefixlen,
        network=net,
        gateway=gateway,
        mac=normalise_mac(mac) or None,
    )


def parse_windows_ipconfig(text: str) -> InterfaceInfo | None:
    """Parse ``ipconfig`` or ``ipconfig /all`` for active IPv4 interface."""
    sections: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    last_key = ""

    for raw in text.splitlines():
        if raw and not raw[0].isspace() and raw.rstrip().endswith(":"):
            current = {"_header": raw.strip().rstrip(":")}
            sections.append(current)
            last_key = ""
            continue
        if current is None:
            continue
        if ":" not in raw:
            val_cont = raw.strip()
            if (
                last_key == "default gateway"
                and val_cont
                and "gateway" not in current
                and re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", val_cont)
            ):
                current["gateway"] = val_cont
            continue
        key, _, val = raw.partition(":")
        key_clean = re.sub(r"\s*\.\s*", " ", key).strip().lower()
        last_key = key_clean
        val_clean = re.sub(r"\(Preferred\)", "", val, flags=re.IGNORECASE).strip()
        if "ipv4 address" in key_clean and "ip" not in current:
            current["ip"] = val_clean
        elif "subnet mask" in key_clean and "mask" not in current:
            current["mask"] = val_clean
        elif "default gateway" in key_clean and val_clean and "gateway" not in current:
            if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", val_clean):
                current["gateway"] = val_clean
        elif "physical address" in key_clean and "mac" not in current:
            current["mac"] = val_clean

    # Prefer a Wi-Fi / Wireless adapter with IP + gateway, else any adapter with IP + gateway
    candidates = [s for s in sections if "ip" in s and "gateway" in s]
    if not candidates:
        candidates = [s for s in sections if "ip" in s]
    if not candidates:
        return None
    wifi_first = sorted(
        candidates,
        key=lambda s: (
            0
            if any(
                tok in s.get("_header", "").lower() for tok in ("wi-fi", "wireless", "wlan")
            )
            else 1
        ),
    )
    chosen = wifi_first[0]
    return _build_interface_info(
        chosen["ip"],
        chosen.get("mask"),
        gateway=chosen.get("gateway"),
        mac=chosen.get("mac"),
    )


def parse_linux_ip_info(addr_text: str, route_text: str) -> InterfaceInfo | None:
    """Parse ``ip -4 addr show`` and ``ip route show default``."""
    gateway: str | None = None
    default_dev: str | None = None
    for line in route_text.splitlines():
        m = re.search(r"\bdefault\s+via\s+(\d{1,3}(?:\.\d{1,3}){3})(?:\s+dev\s+(\S+))?", line)
        if m:
            gateway = m.group(1)
            default_dev = m.group(2)
            break

    entries: list[tuple[str, str, str]] = []
    cur_dev = ""
    for line in addr_text.splitlines():
        dev_m = re.match(r"^\d+:\s+([^:@\s]+)", line)
        if dev_m:
            cur_dev = dev_m.group(1)
        inet_m = re.search(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})/(\d{1,2})\b", line)
        if inet_m and cur_dev != "lo":
            entries.append((cur_dev, inet_m.group(1), inet_m.group(2)))

    if not entries:
        return None
    chosen = next((e for e in entries if default_dev and e[0] == default_dev), entries[0])
    return _build_interface_info(chosen[1], chosen[2], gateway=gateway)


def _is_ignored_neighbour(
    ip_str: str,
    mac_str: str,
    network: ipaddress.IPv4Network | None = None,
) -> bool:
    try:
        ip_obj = ipaddress.IPv4Address(ip_str)
    except ipaddress.AddressValueError:
        return True
    if ip_obj.is_multicast or ip_obj.is_unspecified or ip_str == "255.255.255.255":
        return True
    if network is not None:
        if ip_obj not in network:
            return True
        if ip_obj == network.broadcast_address:
            return True
    norm = normalise_mac(mac_str)
    return bool(not norm or norm in ("FF:FF:FF:FF:FF:FF", "00:00:00:00:00:00"))


def parse_windows_arp(
    text: str,
    network: ipaddress.IPv4Network | None = None,
    *,
    local_ip: str | None = None,
) -> list[NeighbourEntry]:
    """Parse ``arp -a`` output, filtering multicast, broadcast, and incomplete rows."""
    results: list[NeighbourEntry] = []
    seen_ips: set[str] = set()
    active_section = True

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        iface_m = _WIN_ARP_IFACE_RE.match(line)
        if iface_m:
            iface_ip = iface_m.group(1)
            if local_ip:
                active_section = iface_ip == local_ip
            elif network is not None:
                with contextlib.suppress(ValueError):
                    active_section = ipaddress.IPv4Address(iface_ip) in network
            else:
                active_section = True
            continue
        if not active_section:
            continue
        row_m = _WIN_ARP_ROW_RE.match(line)
        if not row_m:
            continue
        ip_str, mac_raw, kind = row_m.group(1), row_m.group(2), row_m.group(3).lower()
        if kind in ("invalid", "incomplete"):
            continue
        if _is_ignored_neighbour(ip_str, mac_raw, network):
            continue
        if ip_str in seen_ips:
            continue
        seen_ips.add(ip_str)
        results.append(NeighbourEntry(ip=ip_str, mac=normalise_mac(mac_raw)))
    return results


def parse_linux_ip_neigh(
    text: str,
    network: ipaddress.IPv4Network | None = None,
) -> list[NeighbourEntry]:
    """Parse ``ip neigh`` output, filtering incomplete/failed/multicast/broadcast rows."""
    results: list[NeighbourEntry] = []
    seen_ips: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _LINUX_NEIGH_RE.match(line)
        if not m:
            continue
        ip_str, mac_raw, state = m.group(1), m.group(2), m.group(3).upper()
        if state in ("FAILED", "INCOMPLETE"):
            continue
        if _is_ignored_neighbour(ip_str, mac_raw, network):
            continue
        if ip_str in seen_ips:
            continue
        seen_ips.add(ip_str)
        results.append(NeighbourEntry(ip=ip_str, mac=normalise_mac(mac_raw)))
    return results


# --------------------------------------------------------------------------- #
# Live OS helpers
# --------------------------------------------------------------------------- #


def _run_cmd(args: list[str], timeout_s: float = 5.0) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout_s,
        "errors": "replace",
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(args, **kwargs)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError:
        return 127, "", "command not found"
    except PermissionError as exc:
        return 13, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


def detect_current_network() -> CurrentNetwork:
    """Detect the laptop's current Wi-Fi association."""
    system = platform.system().lower()
    if system == "windows":
        rc, out, err = _run_cmd(["netsh", "wlan", "show", "interfaces"])
        if rc == 13 or "access is denied" in (out + err).lower():
            return CurrentNetwork(
                None, None, "blocked", adapter_present=True, error=SCAN_BLOCKED_MSG
            )
        if rc != 0 and not out.strip():
            return CurrentNetwork(
                None, None, "no_adapter", adapter_present=False, error=NO_ADAPTER_MSG
            )
        return parse_netsh_interfaces(out)
    if system == "linux":
        rc, out, err = _run_cmd(["nmcli", "-t", "-f", "ACTIVE,SSID,BSSID", "dev", "wifi"])
        if rc == 0 and out.strip():
            return parse_nmcli_active(out)
        rc_ssid, out_ssid, _ = _run_cmd(["iwgetid", "-r"])
        rc_bssid, out_bssid, _ = _run_cmd(["iwgetid", "-ar"])
        if rc_ssid == 0 or rc_bssid == 0:
            return parse_iwgetid(out_ssid, out_bssid)
        if rc == 13 or "permission" in err.lower():
            return CurrentNetwork(
                None, None, "blocked", adapter_present=True, error=SCAN_BLOCKED_MSG
            )
        return CurrentNetwork(
            None, None, "no_adapter", adapter_present=False, error=NO_ADAPTER_MSG
        )
    return CurrentNetwork(
        None, None, "unsupported", adapter_present=False, error=NO_ADAPTER_MSG
    )


def detect_interface_info() -> InterfaceInfo | None:
    """Detect active IPv4 address, subnet mask, and default gateway."""
    system = platform.system().lower()
    if system == "windows":
        _, out, _ = _run_cmd(["ipconfig", "/all"])
        return parse_windows_ipconfig(out)
    if system == "linux":
        _, addr_out, _ = _run_cmd(["ip", "-4", "addr", "show"])
        _, route_out, _ = _run_cmd(["ip", "route", "show", "default"])
        return parse_linux_ip_info(addr_out, route_out)
    return None


def ping_host(ip: str, timeout_ms: int = PING_TIMEOUT_MS) -> None:
    """Send a single ICMP echo request to populate the OS neighbour table."""
    system = platform.system().lower()
    if system == "windows":
        args = ["ping", "-n", "1", "-w", str(timeout_ms), ip]
    else:
        secs = max(1, int(round(timeout_ms / 1000.0)))
        args = ["ping", "-c", "1", "-W", str(secs), ip]
    _run_cmd(args, timeout_s=max(1.5, timeout_ms / 1000.0 + 0.5))


def sweep_subnet(
    network: ipaddress.IPv4Network,
    *,
    max_workers: int = SWEEP_THREADS,
    timeout_ms: int = PING_TIMEOUT_MS,
    ping_fn: Callable[[str, int], None] = ping_host,
    progress_cb: Callable[[int, int], None] | None = None,
) -> None:
    """Ping every host in the subnet using 64 threads and 300 ms timeout."""
    hosts = [str(host) for host in network.hosts()]
    total = len(hosts)
    if progress_cb:
        progress_cb(0, total)
    if total == 0:
        return
    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(ping_fn, ip, timeout_ms) for ip in hosts]
        for future in as_completed(futures):
            with contextlib.suppress(Exception):
                future.result()
            done += 1
            if progress_cb and (done % 16 == 0 or done == total):
                progress_cb(done, total)


def read_neighbour_table(
    network: ipaddress.IPv4Network | None = None,
    *,
    local_ip: str | None = None,
) -> list[NeighbourEntry]:
    """Read OS neighbour table (arp -a on Windows, ip neigh on Linux)."""
    system = platform.system().lower()
    if system == "windows":
        rc, out, err = _run_cmd(["arp", "-a"])
        if rc == 13 or "access is denied" in err.lower():
            raise PermissionError(SCAN_BLOCKED_MSG)
        return parse_windows_arp(out, network, local_ip=local_ip)
    if system == "linux":
        rc, out, err = _run_cmd(["ip", "neigh"])
        if rc == 13 or "permission" in err.lower():
            raise PermissionError(SCAN_BLOCKED_MSG)
        return parse_linux_ip_neigh(out, network)
    return []


def reverse_dns(ip: str, timeout_s: float = DNS_TIMEOUT_S) -> str:
    """Best-effort reverse DNS lookup with a 300 ms timeout; blank if none."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(socket.gethostbyaddr, ip)
        try:
            host, _, _ = future.result(timeout=timeout_s)
            return str(host).strip()
        except Exception:
            return ""


# --------------------------------------------------------------------------- #
# Service: Mine gate, sweep, per-survey history, masking, CSV export
# --------------------------------------------------------------------------- #


class ConnectedDevicesService:
    """Manages connected-device sweeps, per-survey state, and CSV export."""

    def __init__(
        self,
        *,
        store: Any = None,
        wifi_service: Any = None,
        oui_table: dict[str, str] | None = None,
        detect_network_fn: Callable[[], CurrentNetwork] = detect_current_network,
        detect_iface_fn: Callable[[], InterfaceInfo | None] = detect_interface_info,
        sweep_fn: Callable[..., None] = sweep_subnet,
        read_neigh_fn: Callable[..., list[NeighbourEntry]] = read_neighbour_table,
        rdns_fn: Callable[[str], str] = reverse_dns,
        now_fn: Callable[[], str] = _utc_now_iso,
    ) -> None:
        self._store = store
        self._wifi = wifi_service
        self._oui = oui_table if oui_table is not None else load_oui_table()
        self._detect_network = detect_network_fn
        self._detect_iface = detect_iface_fn
        self._sweep = sweep_fn
        self._read_neigh = read_neigh_fn
        self._rdns = rdns_fn
        self._now = now_fn
        self._lock = threading.Lock()
        self._history: dict[int, dict[str, dict[str, dict[str, Any]]]] = {}
        self._progress: dict[str, Any] = {"running": False, "done": 0, "total": 0}

    def progress(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._progress)

    def _setting_key(self, survey_id: int) -> str:
        return f"connected_devices:survey:{survey_id}"

    def _load_survey_map(self, survey_id: int) -> dict[str, dict[str, dict[str, Any]]]:
        with self._lock:
            if survey_id in self._history:
                return self._history[survey_id]
        loaded: dict[str, dict[str, dict[str, Any]]] = {}
        if self._store is not None:
            raw = self._store.get_setting(self._setting_key(survey_id))
            if isinstance(raw, dict):
                loaded = raw
        with self._lock:
            self._history[survey_id] = loaded
            return loaded

    def _save_survey_map(
        self, survey_id: int, data: dict[str, dict[str, dict[str, Any]]]
    ) -> None:
        with self._lock:
            self._history[survey_id] = data
        if self._store is not None:
            self._store.set_setting(self._setting_key(survey_id), data)

    def _is_mine(self, ssid: str | None, bssid: str | None) -> bool:
        if self._wifi is None or not bssid:
            return False
        snap = self._wifi.snapshot(None)
        mine_set = set(snap.get("mine") or [])
        if mine_key(ssid, bssid) in mine_set:
            return True
        norm_b = normalise_mac(bssid).lower()
        return any(entry.endswith(f"|{norm_b}") for entry in mine_set)

    def _format_devices(
        self,
        records: dict[str, dict[str, Any]],
        *,
        full_mac: bool,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for rec in records.values():
            raw_mac = rec.get("mac", "")
            masked = mask_mac(raw_mac)
            rows.append(
                {
                    "device": rec.get("device") or "Unknown device",
                    "hostname": rec.get("hostname") or "",
                    "vendor": rec.get("vendor") or "Unknown vendor",
                    "ip": rec.get("ip") or "",
                    "mac": raw_mac if full_mac else masked,
                    "mac_masked": masked,
                    "private_address": bool(rec.get("private_address")),
                    "is_this_laptop": bool(rec.get("is_this_laptop")),
                    "is_router": bool(rec.get("is_router")),
                    "status": rec.get("status") or "Offline",
                    "first_seen": rec.get("first_seen") or "",
                    "last_seen": rec.get("last_seen") or "",
                }
            )
        rows.sort(
            key=lambda r: (
                0 if r["status"] == "Online" else 1,
                0 if r["is_router"] else (1 if r["is_this_laptop"] else 2),
                tuple(int(p) for p in r["ip"].split(".")) if r["ip"] else (999,),
            )
        )
        return rows

    def snapshot(
        self,
        *,
        survey_id: int,
        ssid: str | None,
        bssid: str | None,
        full_mac: bool = False,
    ) -> dict[str, Any]:
        """Return saved connected devices for this survey & router without scanning."""
        if not ssid and not bssid:
            return {
                "allowed": False,
                "state": "no_network",
                "message": "Select a Wi-Fi network first.",
                "ssid": ssid,
                "bssid": normalise_mac(bssid),
                "gateway": None,
                "online_count": 0,
                "devices": [],
            }
        if not self._is_mine(ssid, bssid):
            return {
                "allowed": False,
                "state": "not_mine",
                "message": MINE_GATE_MSG,
                "ssid": ssid,
                "bssid": normalise_mac(bssid),
                "gateway": None,
                "online_count": 0,
                "devices": [],
            }

        router_key = mine_key(ssid, bssid or "")
        survey_map = self._load_survey_map(survey_id)
        router_bucket = survey_map.get(router_key) or {}
        records = router_bucket.get("devices") or {}
        gateway = router_bucket.get("gateway")
        devices = self._format_devices(records, full_mac=full_mac)
        online_count = sum(1 for d in devices if d["status"] == "Online")
        return {
            "allowed": True,
            "state": "ready" if devices else "idle",
            "message": "",
            "ssid": ssid,
            "bssid": normalise_mac(bssid),
            "gateway": gateway,
            "online_count": online_count,
            "devices": devices,
        }

    def scan(
        self,
        *,
        survey_id: int,
        ssid: str | None,
        bssid: str | None,
        full_mac: bool = False,
    ) -> dict[str, Any]:
        """Verify Mine gate, current Wi-Fi, subnet size, then sweep & update history."""
        if not self._is_mine(ssid, bssid):
            return {
                "allowed": False,
                "state": "not_mine",
                "message": MINE_GATE_MSG,
                "ssid": ssid,
                "bssid": normalise_mac(bssid),
                "gateway": None,
                "online_count": 0,
                "devices": [],
            }

        current = self._detect_network()
        if not current.adapter_present:
            return {
                "allowed": True,
                "state": "no_adapter",
                "message": current.error or NO_ADAPTER_MSG,
                "ssid": ssid,
                "bssid": normalise_mac(bssid),
                "gateway": None,
                "online_count": 0,
                "devices": [],
            }
        if current.state == "blocked":
            return {
                "allowed": True,
                "state": "blocked",
                "message": current.error or SCAN_BLOCKED_MSG,
                "ssid": ssid,
                "bssid": normalise_mac(bssid),
                "gateway": None,
                "online_count": 0,
                "devices": [],
            }
        if not matches_target_network(current, ssid, bssid):
            return {
                "allowed": True,
                "state": "not_connected",
                "message": not_connected_message(ssid, bssid),
                "ssid": ssid,
                "bssid": normalise_mac(bssid),
                "gateway": None,
                "online_count": 0,
                "devices": [],
            }

        iface = self._detect_iface()
        if iface is None:
            return {
                "allowed": True,
                "state": "blocked",
                "message": "Could not read this computer's network address.",
                "ssid": ssid,
                "bssid": normalise_mac(bssid),
                "gateway": None,
                "online_count": 0,
                "devices": [],
            }

        size_err = validate_subnet_size(iface.network)
        if size_err is not None:
            return {
                "allowed": True,
                "state": "subnet_too_large",
                "message": size_err,
                "ssid": ssid,
                "bssid": normalise_mac(bssid),
                "gateway": iface.gateway,
                "online_count": 0,
                "devices": [],
            }

        def _on_progress(done: int, total: int) -> None:
            with self._lock:
                self._progress = {"running": True, "done": done, "total": total}

        try:
            _on_progress(0, iface.network.num_addresses)
            self._sweep(
                iface.network,
                max_workers=SWEEP_THREADS,
                timeout_ms=PING_TIMEOUT_MS,
                progress_cb=_on_progress,
            )
            neighbours = self._read_neigh(iface.network, local_ip=iface.ip)
        except PermissionError as exc:
            return {
                "allowed": True,
                "state": "blocked",
                "message": str(exc) or SCAN_BLOCKED_MSG,
                "ssid": ssid,
                "bssid": normalise_mac(bssid),
                "gateway": iface.gateway,
                "online_count": 0,
                "devices": [],
            }
        finally:
            with self._lock:
                self._progress = {"running": False, "done": 0, "total": 0}

        now_iso = self._now()
        router_key = mine_key(ssid, bssid or "")
        survey_map = dict(self._load_survey_map(survey_id))
        prev_bucket = survey_map.get(router_key) or {}
        prev_devices: dict[str, dict[str, Any]] = dict(prev_bucket.get("devices") or {})

        # Mark all previously known devices Offline before applying this sweep
        updated: dict[str, dict[str, Any]] = {}
        for mac_key, prev in prev_devices.items():
            updated[mac_key] = {**prev, "status": "Offline"}

        # Ensure this laptop appears if it has a MAC, or include neighbour entries
        seen_entries: list[NeighbourEntry] = list(neighbours)
        if iface.mac and not any(e.ip == iface.ip for e in seen_entries):
            seen_entries.append(NeighbourEntry(ip=iface.ip, mac=iface.mac))

        for entry in seen_entries:
            mac_norm = normalise_mac(entry.mac)
            if not mac_norm:
                continue
            hostname = self._rdns(entry.ip)
            vendor = lookup_vendor(mac_norm, self._oui)
            priv = is_private_mac(mac_norm)
            is_laptop = entry.ip == iface.ip or (iface.mac is not None and mac_norm == iface.mac)
            is_router = iface.gateway is not None and entry.ip == iface.gateway
            display_name = (
                hostname
                or (vendor if vendor != "Unknown vendor" else "")
                or ("Router" if is_router else ("This laptop" if is_laptop else "Unknown device"))
            )
            prev = updated.get(mac_norm)
            updated[mac_norm] = {
                "device": display_name,
                "hostname": hostname,
                "vendor": vendor,
                "ip": entry.ip,
                "mac": mac_norm,
                "private_address": priv,
                "is_this_laptop": is_laptop,
                "is_router": is_router,
                "status": "Online",
                "first_seen": prev["first_seen"] if prev and prev.get("first_seen") else now_iso,
                "last_seen": now_iso,
            }

        survey_map[router_key] = {
            "gateway": iface.gateway,
            "last_scan": now_iso,
            "devices": updated,
        }
        self._save_survey_map(survey_id, survey_map)

        devices = self._format_devices(updated, full_mac=full_mac)
        online_count = sum(1 for d in devices if d["status"] == "Online")
        other_online = sum(
            1
            for d in devices
            if d["status"] == "Online" and not d["is_this_laptop"] and not d["is_router"]
        )
        msg = ZERO_DEVICES_MSG if other_online == 0 else ""

        return {
            "allowed": True,
            "state": "empty" if other_online == 0 else "ok",
            "message": msg,
            "ssid": ssid,
            "bssid": normalise_mac(bssid),
            "gateway": iface.gateway,
            "online_count": online_count,
            "devices": devices,
        }

    def export_csv(
        self,
        *,
        survey_id: int,
        ssid: str | None,
        bssid: str | None,
        full_mac: bool = False,
    ) -> str:
        """Export the survey's device list as CSV (MACs masked unless full_mac=True)."""
        snap = self.snapshot(survey_id=survey_id, ssid=ssid, bssid=bssid, full_mac=full_mac)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Device",
                "IP",
                "MAC",
                "Vendor",
                "Private address",
                "Role",
                "Status",
                "First seen",
                "Last seen",
            ]
        )
        for row in snap["devices"]:
            role = (
                "Router"
                if row["is_router"]
                else ("This laptop" if row["is_this_laptop"] else "")
            )
            writer.writerow(
                [
                    row["device"],
                    row["ip"],
                    row["mac"] if full_mac else row["mac_masked"],
                    row["vendor"],
                    "Yes" if row["private_address"] else "No",
                    role,
                    row["status"],
                    row["first_seen"],
                    row["last_seen"],
                ]
            )
        return buf.getvalue()
