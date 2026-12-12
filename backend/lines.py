"""Parser for the AirTrace ASCII serial line contract.

Lines are ASCII, comma separated, newline terminated (``\\r`` tolerated):

``HELLO,<RX|TX>,<id>,<mac>,<channel>,<baud>,<fw>``
    Identity, at boot, periodically, and in reply to ``?``.

``P,<seq>,<rssi_dbm>,<tx_ms>,<rx_ms>,<src_mac>``
    One ESP-NOW packet. ``seq`` is the transmitter's sequence number, ``tx_ms`` and
    ``rx_ms`` are each board's own millisecond clock (never subtracted).

``S,RX,<rx_ms>,<packets>,<foreign>,<dropped>``
    The receiver's own counters, including foreign ESP-NOW packets.

``C,...``
    CSI summary lines from legacy sketches: silently ignored and counted as
    ``ignored`` in DEBUG.

The parser never raises from ``feed()``: malformed lines and binary noise are
counted and skipped; boot-ROM / banner text is ignored.
"""

from __future__ import annotations

import contextlib
from collections import deque
from dataclasses import dataclass

from backend.contracts import RSSI_MAX_DBM, RSSI_MIN_DBM

MAX_SEQ = 2**32 - 1
MAX_MS = 2**32 - 1


def normalise_mac(value: str) -> str:
    """``8C:94:DF:6D:A2:20`` or ``8c94df6da220`` -> ``8c:94:df:6d:a2:20``.

    Raises ``ValueError`` for anything that is not twelve hex characters.
    """
    compact = value.strip().lower().replace(":", "").replace("-", "")
    if len(compact) != 12 or any(character not in "0123456789abcdef" for character in compact):
        raise ValueError("MAC must be twelve hex characters")
    return ":".join(compact[index : index + 2] for index in range(0, 12, 2))


@dataclass(frozen=True, slots=True)
class LinkSummary:
    seq: int
    rssi: int
    tx_ms: int
    rx_ms: int
    src_mac: str
    tx_id: str | None = None
    source: str = "live"


@dataclass(frozen=True, slots=True)
class HelloLine:
    """Identity record; ``role`` is RX or TX and ``mac`` is the stable id."""

    role: str
    identifier: str
    mac: str
    channel: int
    baud: int
    firmware: str
    source: str = "live"


@dataclass(frozen=True, slots=True)
class DeviceStatsLine:
    """The receiver's own counters; ``foreign`` is other ESP-NOW traffic."""

    rx_ms: int
    packets: int
    foreign: int
    queue_dropped: int
    source: str = "live"


@dataclass(frozen=True, slots=True)
class TxStatsLine:
    """Optional TX USB counters: S,TX,<ms>,<sent_ok>,<failed>,<seq>."""

    tx_ms: int
    sent_ok: int
    failed: int
    seq: int
    source: str = "live"


@dataclass(frozen=True, slots=True)
class ErrorLine:
    """Hardware error line: ERR,<RX|TX>,<what>."""

    role: str
    message: str
    source: str = "live"


# --------------------------------------------------------------------------- #
# Firmware v4 records
# --------------------------------------------------------------------------- #


def _bssid(value: str) -> str:
    """Target BSSID, normalised, or the literal ``all`` when the target is ALL."""
    stripped = value.strip()
    if not stripped:
        return "all"
    if stripped.upper() == "ALL":
        return "all"
    return normalise_mac(stripped)


@dataclass(frozen=True, slots=True)
class RouterWindow:
    """One 250 ms TX router window.

    ``R,<seq>,<mean_x10>,<min>,<max>,<count>,<bssid>,<ch>,<tx_ms>,<rx_ms>,<link_rssi>,<src_mac>``

    ``mean_x10`` is the mean RSSI of the target beacons in tenths of a dB;
    ``count`` is how many target beacons the TX heard in that window (0 is sent
    too, meaning "TX alive, router not heard here"). ``link_rssi`` is the RSSI of
    the ESP-NOW relay packet at the RX and is health only, never plotted.
    """

    seq: int
    mean_dbm: float
    min_dbm: int
    max_dbm: int
    count: int
    bssid: str
    channel: int
    tx_ms: int
    rx_ms: int
    link_rssi: int
    src_mac: str
    source: str = "live"
    #: Beacons the receiver counted as lost in this window (v2 ``$SAMPLE`` only).
    lost: int = 0
    #: ``AP`` or ``ESPNOW`` for a v2 window; empty for a v4 ``R`` line.
    source_mode: str = ""


@dataclass(frozen=True, slots=True)
class TxStatusLine:
    """TX status packet echoed by the RX (1 Hz).

    ``T,<rx_ms>,<src_mac>,<tx_id>,<cfg_id>,<ch>,<state>,<mode>,<tx_power_qdbm>,<link_rssi>``

    ``state`` is SEARCH or LOCKED. A matching ``cfg_id`` is the config ACK the
    dashboard waits for after sending MODE/CH/BSSID to the RX.
    """

    rx_ms: int
    src_mac: str
    tx_id: str
    cfg_id: int
    channel: int
    state: str
    mode: str
    tx_power_qdbm: int
    link_rssi: int
    source: str = "live"


@dataclass(frozen=True, slots=True)
class CfgRxLine:
    """The RX's own configuration.

    ``CFG,RX,<mode>,<ch>,<bssid|ALL>,<cfg_id>,<tx_heard 0|1>``
    """

    mode: str
    channel: int
    bssid: str
    cfg_id: int
    tx_heard: bool
    source: str = "live"


@dataclass(frozen=True, slots=True)
class CfgTxLine:
    """The TX's learned configuration, only when the TX is on USB (bench use).

    ``CFG,TX,<state>,<ch>,<mode>,<cfg_id>``
    """

    state: str
    channel: int
    mode: str
    cfg_id: int
    source: str = "live"


@dataclass(frozen=True, slots=True)
class AckLine:
    """A command reply: ``ACK,<CMD>,<value>``."""

    command: str
    value: str
    source: str = "live"


@dataclass(frozen=True, slots=True)
class ApScanLine:
    """One network from ``SCAN``: ``A,<bssid>,<ch>,<rssi>,<ssid>``
    or ``$AP,<ssid>,<bssid>,<rssi>,<ch>,<auth>``."""

    bssid: str
    channel: int
    rssi: int
    ssid: str
    source: str = "live"


@dataclass(frozen=True, slots=True)
class TrackRssiLine:
    """One fresh RSSI sample from ``TRACK``: ``$RSSI,<bssid>,<rssi>,<ch>,<ms>,<seq>``."""

    bssid: str
    rssi: int
    channel: int
    uptime_ms: int
    seq: int


@dataclass(frozen=True, slots=True)
class TrackMissLine:
    """One missed sample from ``TRACK``: ``$MISS,<seq>``."""

    seq: int


@dataclass(frozen=True, slots=True)
class TrackEndLine:
    """End of ``TRACK`` burst: ``$TRACK_END,<received>,<missed>,<total_ms>``."""

    received: int
    missed: int
    total_ms: int


@dataclass(frozen=True, slots=True)
class StatusExtLine:
    """Extended status: ``$STATUS_EXT,<fw>,<uptime_ms>,<last_rssi_ms>``."""

    firmware: str
    uptime_ms: int
    last_rssi_ms: int


Line = (
    LinkSummary
    | HelloLine
    | DeviceStatsLine
    | TxStatsLine
    | ErrorLine
    | RouterWindow
    | TxStatusLine
    | CfgRxLine
    | CfgTxLine
    | AckLine
    | ApScanLine
    | TrackRssiLine
    | TrackMissLine
    | TrackEndLine
    | StatusExtLine
)

MODES = ("LINK", "ROUTER")
TX_STATES = ("SEARCH", "LOCKED", "MISSING", "UNKNOWN")


@dataclass
class LineStats:
    lines: int = 0
    link: int = 0
    hello: int = 0
    device_stats: int = 0
    router_windows: int = 0
    tx_status: int = 0
    cfg: int = 0
    ack: int = 0
    scan_entries: int = 0
    malformed: int = 0
    ignored: int = 0
    c_lines: int = 0
    last_error: str | None = None

    @property
    def parsed(self) -> int:
        return (
            self.link
            + self.hello
            + self.device_stats
            + self.router_windows
            + self.tx_status
            + self.cfg
            + self.ack
            + self.scan_entries
        )


def _integer(value: str, low: int, high: int) -> int:
    stripped = value.strip()
    if not stripped or (stripped[0] not in "+-" and not stripped[0].isdigit()):
        raise ValueError(f"not an integer: {value!r}")
    number = int(stripped)
    if not low <= number <= high:
        raise ValueError(f"{number} out of range [{low}, {high}]")
    return number


def _mode(value: str) -> str:
    mode = value.strip().upper()
    if mode not in MODES:
        raise ValueError(f"mode must be LINK or ROUTER, not {value!r}")
    return mode


def _state(value: str) -> str:
    state = value.strip().upper()
    if state not in TX_STATES:
        raise ValueError(f"state must be SEARCH or LOCKED, not {value!r}")
    return state


def _flag(value: str) -> bool:
    stripped = value.strip()
    if stripped in ("1", "true", "TRUE", "yes"):
        return True
    if stripped in ("0", "false", "FALSE", "no"):
        return False
    raise ValueError(f"flag must be 0 or 1, not {value!r}")


def _has_binary_noise(text: str, *, allow_unicode: bool = False) -> bool:
    """True for control characters and replacement characters.

    ``A,`` scan lines carry the SSID as UTF-8, so non-ASCII is allowed there; a
    replacement character still means the bytes were not valid text.
    """
    for ch in text:
        code = ord(ch)
        if code == 0xFFFD:
            return True
        if ch in ("\t", "\r", "\n"):
            continue
        if code < 0x20:
            return True
        if code >= 0x7F and not allow_unicode:
            return True
    return False


# --------------------------------------------------------------------------- #
# Firmware v2 records (``$`` protocol, kept for boards already in the field)
# --------------------------------------------------------------------------- #

#: The v2 sketches always report this rate; the port is opened at the same rate.
V2_BAUD = 115200
#: ``$STATUS`` reports the *source* MAC, not the board's own MAC. Only ``$BOOT``
#: carries the board MAC, so remember it between the two lines.
_V2_OWN_MAC: str | None = None


def reset_v2_state() -> None:
    """Forget the remembered v2 board MAC (tests and reconnect)."""
    global _V2_OWN_MAC
    _V2_OWN_MAC = None


def _v2_sample(fields: list[str]) -> Line | None:
    """``$SAMPLE,<id>,<src>,<ch>,<mac>,<n>,<avg>,<min>,<max>,<lost>,<loss_pct>,
    <quality>,<alive>,<dur_ms>,<uptime_ms>,<status>``

    Both sources become a router window: one sample is one measurement of one
    peer (a router in AP mode, the transmitter in ESPNOW mode), which is what
    ``R`` carries. In ESPNOW mode ``lost`` counts the sequence gaps that the
    receiver measured, so the window still gives an honest loss figure.
    """
    if len(fields) != 16:
        raise ValueError("$SAMPLE needs 16 fields")
    source = fields[2].strip().upper()
    if source not in ("AP", "ESPNOW"):
        return None
    count = _integer(fields[5], 0, MAX_SEQ)
    if count == 0:
        mean = 0.0
        low = high = 0
        link_rssi = RSSI_MIN_DBM
    else:
        mean = float(fields[6])
        low = _integer(fields[7], RSSI_MIN_DBM, RSSI_MAX_DBM)
        high = _integer(fields[8], RSSI_MIN_DBM, RSSI_MAX_DBM)
        link_rssi = max(RSSI_MIN_DBM, min(RSSI_MAX_DBM, int(round(mean))))
    return RouterWindow(
        seq=_integer(fields[1], 0, MAX_SEQ),
        mean_dbm=mean,
        min_dbm=low,
        max_dbm=high,
        count=count,
        bssid=normalise_mac(fields[4]),
        channel=_integer(fields[3], 1, 14),
        tx_ms=_integer(fields[13], 0, MAX_MS),
        rx_ms=_integer(fields[14], 0, MAX_MS),
        link_rssi=link_rssi,
        src_mac=normalise_mac(fields[4]),
        lost=_integer(fields[9], 0, MAX_SEQ),
        source_mode=source,
    )


# [LINE PARSER]
# Converts raw ASCII lines from the ESP32 ($BOOT, $STATUS, $SAMPLE, $RX, $AP)
# into typed Python dataclasses while rejecting binary noise and malformed lines.
def _parse_v2(line: str) -> Line | None:
    """Translate one ``$`` line from the v2.0 sketches into a v4 record."""
    global _V2_OWN_MAC
    fields = [part.strip() for part in line.split(",")]
    tag = fields[0].upper()

    if tag == "$BOOT" and len(fields) >= 4 and fields[1].upper() == "RX":
        with contextlib.suppress(ValueError):
            _V2_OWN_MAC = normalise_mac(fields[3])
        return None

    if tag == "$STATUS" and len(fields) == 12 and fields[1].upper() == "RX":
        # The board's own MAC when $BOOT was seen; the source MAC otherwise.
        mac = _V2_OWN_MAC or normalise_mac(fields[5])
        return HelloLine(
            role="RX",
            identifier=mac,
            mac=mac,
            channel=_integer(fields[4], 1, 14),
            baud=V2_BAUD,
            firmware=fields[2] or "v2",
        )

    if tag == "$RX" and len(fields) == 7:
        # ``source="v2"``: the stream is capped at 5 lines/s, so a gap in the
        # sequence numbers is not a lost packet. Do not count it as loss.
        return LinkSummary(
            seq=_integer(fields[5], 0, MAX_SEQ),
            rssi=_integer(fields[6], RSSI_MIN_DBM, RSSI_MAX_DBM),
            tx_ms=0,
            rx_ms=_integer(fields[1], 0, MAX_MS),
            src_mac=normalise_mac(fields[4]),
            source="v2",
        )

    if tag == "$SAMPLE":
        return _v2_sample(fields)

    if tag == "$AP":
        if "," not in line:
            raise ValueError("$AP needs 6 fields")
        _, rest = line.split(",", 1)
        parts = rest.rsplit(",", 4)
        if len(parts) != 5:
            raise ValueError("$AP needs 6 fields")
        ssid, bssid_raw, rssi_raw, ch_raw, _auth = [p.strip() for p in parts]
        return ApScanLine(
            bssid=normalise_mac(bssid_raw),
            channel=_integer(ch_raw, 1, 196),
            rssi=_integer(rssi_raw, -95, -20),
            ssid=ssid,
        )

    if tag == "$RSSI":
        if len(fields) != 6:
            raise ValueError("$RSSI needs 6 fields")
        return TrackRssiLine(
            bssid=normalise_mac(fields[1]),
            rssi=_integer(fields[2], -95, -20),
            channel=_integer(fields[3], 1, 14),
            uptime_ms=_integer(fields[4], 0, MAX_MS),
            seq=_integer(fields[5], 0, MAX_SEQ),
        )

    if tag == "$MISS":
        if len(fields) != 2:
            raise ValueError("$MISS needs 2 fields")
        return TrackMissLine(seq=_integer(fields[1], 0, MAX_SEQ))

    if tag == "$TRACK_END":
        if len(fields) != 4:
            raise ValueError("$TRACK_END needs 4 fields")
        return TrackEndLine(
            received=_integer(fields[1], 0, MAX_SEQ),
            missed=_integer(fields[2], 0, MAX_SEQ),
            total_ms=_integer(fields[3], 0, MAX_MS),
        )

    if tag == "$STATUS_EXT" and len(fields) == 4:
        return StatusExtLine(
            firmware=fields[1],
            uptime_ms=_integer(fields[2], 0, MAX_MS),
            last_rssi_ms=_integer(fields[3], 0, MAX_MS),
        )

    if tag == "$ACK" and len(fields) == 3 and fields[1]:
        return AckLine(command=fields[1].upper(), value=fields[2])

    if tag == "$ERR" and len(fields) == 3 and fields[1]:
        return ErrorLine(role="RX", message=f"{fields[1]}: {fields[2]}")

    if tag == "$TXSTAT" and len(fields) == 9:
        return TxStatsLine(
            tx_ms=_integer(fields[1], 0, MAX_MS),
            sent_ok=_integer(fields[6], 0, MAX_SEQ),
            failed=_integer(fields[7], 0, MAX_SEQ),
            seq=_integer(fields[2], 0, MAX_SEQ),
        )

    # $BOOT, $SCAN_BEGIN and $SCAN_END carry nothing the v4 records need.
    return None


def parse_line(text: str) -> Line | None:
    """Parse one line; ``None`` means the line is ignored (banner, blank, or ``C,``).

    Raises ``ValueError`` for malformed record-shaped lines or binary noise.
    """
    cleaned = text.rstrip("\r\n")
    if _has_binary_noise(cleaned, allow_unicode=cleaned.startswith("A,")):
        raise ValueError("binary noise in line")

    line = cleaned.strip()
    if not line:
        return None

    # C, lines are silently ignored (counted as ignored in DEBUG).
    if line.startswith("C,"):
        return None

    # v2.0 sketches: every machine line starts with '$'.
    if line.startswith("$"):
        return _parse_v2(line)

    if line.startswith("HELLO,"):
        fields = [part.strip() for part in line.split(",")]
        if len(fields) != 7:
            raise ValueError("HELLO needs 7 fields")
        role = fields[1].upper()
        if role not in ("RX", "TX"):
            raise ValueError("HELLO role must be RX or TX")
        identifier = fields[2]
        if not identifier:
            raise ValueError("HELLO needs an id")
        firmware = fields[6]
        if not firmware or len(firmware) > 32:
            raise ValueError("HELLO firmware missing or too long")
        return HelloLine(
            role=role,
            identifier=identifier,
            mac=normalise_mac(fields[3]),
            channel=_integer(fields[4], 1, 14),
            baud=_integer(fields[5], 9600, 3_000_000),
            firmware=firmware,
        )

    if line.startswith("CFG,"):
        fields = [part.strip() for part in line.split(",")]
        role = fields[1].upper() if len(fields) > 1 else ""
        if role == "RX":
            if len(fields) != 7:
                raise ValueError("CFG,RX needs 7 fields")
            return CfgRxLine(
                mode=_mode(fields[2]),
                channel=_integer(fields[3], 1, 14),
                bssid=_bssid(fields[4]),
                cfg_id=_integer(fields[5], 0, MAX_SEQ),
                tx_heard=_flag(fields[6]),
            )
        if role == "TX":
            if len(fields) != 6:
                raise ValueError("CFG,TX needs 6 fields")
            return CfgTxLine(
                state=_state(fields[2]),
                channel=_integer(fields[3], 1, 14),
                mode=_mode(fields[4]),
                cfg_id=_integer(fields[5], 0, MAX_SEQ),
            )
        raise ValueError("CFG role must be RX or TX")

    if line.startswith("R,"):
        fields = [part.strip() for part in line.split(",")]
        if len(fields) != 12:
            raise ValueError(
                "R needs 12 fields: R,<seq>,<mean_x10>,<min>,<max>,<count>,<bssid>,"
                "<ch>,<tx_ms>,<rx_ms>,<link_rssi>,<src_mac>"
            )
        return RouterWindow(
            seq=_integer(fields[1], 0, MAX_SEQ),
            # mean is in tenths of a dB; min and max are whole dBm (int8 on the
            # wire, matching the TX payload), so the three never disagree.
            mean_dbm=_integer(fields[2], RSSI_MIN_DBM * 10, RSSI_MAX_DBM * 10) / 10.0,
            min_dbm=_integer(fields[3], RSSI_MIN_DBM, RSSI_MAX_DBM),
            max_dbm=_integer(fields[4], RSSI_MIN_DBM, RSSI_MAX_DBM),
            count=_integer(fields[5], 0, MAX_SEQ),
            bssid=_bssid(fields[6]),
            channel=_integer(fields[7], 1, 14),
            tx_ms=_integer(fields[8], 0, MAX_MS),
            rx_ms=_integer(fields[9], 0, MAX_MS),
            link_rssi=_integer(fields[10], RSSI_MIN_DBM, RSSI_MAX_DBM),
            src_mac=normalise_mac(fields[11]),
        )

    if line.startswith("T,"):
        fields = [part.strip() for part in line.split(",")]
        if len(fields) != 10:
            raise ValueError(
                "T needs 10 fields: T,<rx_ms>,<src_mac>,<tx_id>,<cfg_id>,<ch>,"
                "<state>,<mode>,<tx_power_qdbm>,<link_rssi>"
            )
        return TxStatusLine(
            rx_ms=_integer(fields[1], 0, MAX_MS),
            src_mac=normalise_mac(fields[2]),
            tx_id=fields[3],
            cfg_id=_integer(fields[4], 0, MAX_SEQ),
            channel=_integer(fields[5], 1, 14),
            state=_state(fields[6]),
            mode=_mode(fields[7]),
            tx_power_qdbm=_integer(fields[8], 0, 84),
            link_rssi=_integer(fields[9], RSSI_MIN_DBM, RSSI_MAX_DBM),
        )

    if line.startswith("A,"):
        # SSID is the rest of the line: it may contain commas and UTF-8.
        fields = line.split(",", 4)
        if len(fields) != 5:
            raise ValueError("A needs 5 fields: A,<bssid>,<ch>,<rssi>,<ssid>")
        return ApScanLine(
            bssid=normalise_mac(fields[1]),
            channel=_integer(fields[2], 1, 196),
            rssi=_integer(fields[3], RSSI_MIN_DBM, RSSI_MAX_DBM),
            ssid=fields[4].strip("\t"),
        )

    if line.startswith("ACK,"):
        fields = line.split(",", 2)
        if len(fields) != 3 or not fields[1].strip():
            raise ValueError("ACK needs 3 fields: ACK,<CMD>,<value>")
        return AckLine(command=fields[1].strip().upper(), value=fields[2].strip())

    if line.startswith("P,"):
        fields = [part.strip() for part in line.split(",")]
        if len(fields) not in (6, 7):
            raise ValueError("P needs 6 fields: P,<seq>,<rssi_dbm>,<tx_ms>,<rx_ms>,<src_mac>")
        src_mac = normalise_mac(fields[5])
        tx_id = (fields[6] or None) if len(fields) == 7 else None
        return LinkSummary(
            seq=_integer(fields[1], 0, MAX_SEQ),
            rssi=_integer(fields[2], RSSI_MIN_DBM, RSSI_MAX_DBM),
            tx_ms=_integer(fields[3], 0, MAX_MS),
            rx_ms=_integer(fields[4], 0, MAX_MS),
            src_mac=src_mac,
            tx_id=tx_id,
        )

    if line.startswith("S,"):
        fields = [part.strip() for part in line.split(",")]
        if len(fields) == 6 and fields[1].upper() == "RX":
            return DeviceStatsLine(
                rx_ms=_integer(fields[2], 0, MAX_MS),
                packets=_integer(fields[3], 0, MAX_SEQ),
                foreign=_integer(fields[4], 0, MAX_SEQ),
                queue_dropped=_integer(fields[5], 0, MAX_SEQ),
            )
        if len(fields) == 7 and fields[1].upper() == "RX":
            # Tolerate 7-field S,RX,<rx_ms>,<packets>,<csi>,<foreign>,<dropped>
            return DeviceStatsLine(
                rx_ms=_integer(fields[2], 0, MAX_MS),
                packets=_integer(fields[3], 0, MAX_SEQ),
                foreign=_integer(fields[5], 0, MAX_SEQ),
                queue_dropped=_integer(fields[6], 0, MAX_SEQ),
            )
        if len(fields) == 6 and fields[1].upper() == "TX":
            return TxStatsLine(
                tx_ms=_integer(fields[2], 0, MAX_MS),
                sent_ok=_integer(fields[3], 0, MAX_SEQ),
                failed=_integer(fields[4], 0, MAX_SEQ),
                seq=_integer(fields[5], 0, MAX_SEQ),
            )
        raise ValueError("S needs S,RX,... or S,TX,<ms>,<sent_ok>,<failed>,<seq>")

    if line.startswith("ERR,"):
        fields = [part.strip() for part in line.split(",", 2)]
        if len(fields) != 3 or fields[1].upper() not in ("RX", "TX") or not fields[2]:
            raise ValueError("ERR needs 3 fields: ERR,<RX|TX>,<what>")
        return ErrorLine(role=fields[1].upper(), message=fields[2])

    # Boot-ROM / banner / debug comment lines are ignored cleanly.
    return None


class LineParser:
    """Incremental, resynchronising line parser for a serial stream."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self.stats = LineStats()
        #: The last raw lines, including rejected/ignored ones, for the DEBUG card.
        self.recent: deque[tuple[str, str]] = deque(maxlen=20)

    def feed(self, data: bytes) -> list[Line]:
        self._buffer.extend(data)
        out: list[Line] = []
        while True:
            newline = self._buffer.find(b"\n")
            if newline < 0:
                if len(self._buffer) > 8192:
                    del self._buffer[:-1024]
                return out
            raw_bytes = bytes(self._buffer[:newline]).rstrip(b"\r")
            del self._buffer[: newline + 1]
            raw_line = raw_bytes.decode("ascii", errors="replace")
            self.stats.lines += 1
            try:
                parsed = parse_line(raw_line)
            except (ValueError, TypeError) as error:
                self.stats.malformed += 1
                self.stats.last_error = f"{error}: {raw_line[:80]}"
                self.recent.append(("malformed", raw_line[:160]))
                continue
            if parsed is None:
                self.stats.ignored += 1
                if raw_line.strip().startswith("C,"):
                    self.stats.c_lines += 1
                self.recent.append(("ignored", raw_line[:160]))
                continue
            self.recent.append(("ok", raw_line[:160]))
            if isinstance(parsed, LinkSummary):
                self.stats.link += 1
            elif isinstance(parsed, HelloLine):
                self.stats.hello += 1
            elif isinstance(parsed, (DeviceStatsLine, TxStatsLine)):
                self.stats.device_stats += 1
            elif isinstance(parsed, RouterWindow):
                self.stats.router_windows += 1
            elif isinstance(parsed, TxStatusLine):
                self.stats.tx_status += 1
            elif isinstance(parsed, (CfgRxLine, CfgTxLine)):
                self.stats.cfg += 1
            elif isinstance(parsed, AckLine):
                self.stats.ack += 1
            elif isinstance(parsed, ApScanLine):
                self.stats.scan_entries += 1
            out.append(parsed)
        return out

    def reset(self) -> None:
        self._buffer.clear()


__all__ = [
    "AckLine",
    "ApScanLine",
    "CfgRxLine",
    "CfgTxLine",
    "DeviceStatsLine",
    "ErrorLine",
    "HelloLine",
    "Line",
    "LineParser",
    "LineStats",
    "LinkSummary",
    "MODES",
    "RouterWindow",
    "TX_STATES",
    "TxStatsLine",
    "TxStatusLine",
    "normalise_mac",
    "parse_line",
    "reset_v2_state",
]
