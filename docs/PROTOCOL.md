# AirTrace serial protocol — firmware v4

Two ESP32 DevKit V1 boards, Arduino-ESP32 core 3.x.

* **RX** — on the laptop by USB. The only board the app talks to. Anchor,
  command port, SSID scanner, receiver.
* **TX** — on a power bank, carried to each measuring spot. No USB during a
  survey. Learns its configuration from the RX over ESP-NOW.

Everything is ASCII, comma separated, `\n` terminated (`\r` tolerated), 115200
baud. Any TCP/HTTP path is 127.0.0.1 only. Nothing leaves the machine.

> **Status: NOT TESTED ON HARDWARE.** The sketches in `firmware/` were written
> against the v3 sketches and the ESP-IDF 5.x / Arduino core 3.x API. Every
> assumption is marked `ASSUMPTION:` in the sketch source and listed at the end
> of this file. Nothing below has been run on a real board.

---

## 1. Node → host lines (what the app parses)

### `HELLO,<RX|TX>,<id>,<mac>,<channel>,<baud>,<fw>`

Identity. At boot, every 2 s, and in reply to `?`.

```
HELLO,RX,0,8C:94:DF:6D:A2:20,6,115200,4.0.0
```

Legacy: unchanged from v2/v3, exactly 7 fields.

### `CFG,RX,<mode>,<ch>,<bssid|ALL>,<cfg_id>,<tx_heard>`

The RX's own configuration. Printed with `HELLO` and on every accepted change.

```
CFG,RX,ROUTER,6,58:2a:bd:6f:c5:14,7,1
```

* `mode` — `LINK` or `ROUTER`
* `ch` — 1..13
* `bssid` — target access point, or `ALL`
* `cfg_id` — increments on every config change; the config handshake key
* `tx_heard` — `1` if an `ATS1` status packet was seen in the last 6 s

### `CFG,TX,<state>,<ch>,<mode>,<cfg_id>`

The TX's learned configuration. **Only** printed when the TX is on USB (bench
use); a carried TX has no serial connection.

```
CFG,TX,LOCKED,6,ROUTER,7
```

### `T,<rx_ms>,<src_mac>,<tx_id>,<cfg_id>,<ch>,<state>,<mode>,<tx_power_qdbm>,<link_rssi>`

The TX's 1 Hz status packet (`ATS1`, 32 bytes) as echoed by the RX. This is the
**config ACK**: the app treats a configuration as applied when the `cfg_id`
echoed here matches the one it set.

```
T,41230,58:2a:bd:6f:c5:14,1,7,6,LOCKED,ROUTER,60,-61
```

* `state` — `SEARCH` (hopping channels, no RX beacon heard) or `LOCKED`
* `mode` — `LINK` or `ROUTER`
* `tx_power_qdbm` — TX power in 0.25 dBm units, same unit as
  `esp_wifi_set_max_tx_power` (60 = 15 dBm)
* `link_rssi` — RSSI of the ESP-NOW packet at the RX. Health only, never plotted.

### `R,<seq>,<mean_x10>,<min>,<max>,<count>,<bssid>,<ch>,<tx_ms>,<rx_ms>,<link_rssi>,<src_mac>`

One 250 ms router window (`ATB1`): the target access point's beacons as heard by
the TX at its spot. 4 per second.

```
R,1024,-612,-640,-590,18,58:2a:bd:6f:c5:14,6,88120,88340,-60,58:2a:bd:6f:c5:14
```

* `mean_x10` — mean RSSI in **tenths of a dB** (`-612` = −61.2 dBm)
* `count` — target beacons heard in the window. `0` is sent too: "TX alive,
  router not heard here". A zero-count window carries no signal value and must
  not enter the map.
* `link_rssi` — relay health, never plotted.

### `P,<seq>,<rssi_dbm>,<tx_ms>,<rx_ms>,<src_mac>`

One ESP-NOW packet in **LINK** mode. Unchanged from v2/v3. Legacy v3 TX streams
parse into this same record.

```
P,8412,-67,120040,120058,58:2a:bd:6f:c5:14
```

### `A,<bssid>,<ch>,<rssi>,<ssid>`

One network from `SCAN`. **The SSID is the rest of the line** and may contain
commas and UTF-8; an empty SSID is a hidden network. The BSSID is the identity.

```
A,58:2a:bd:6f:c5:14,6,-58,My Home, 5G
A,aa:bb:cc:dd:ee:01,11,-81,
```

### `ACK,<CMD>,<value>`

Reply to an accepted command: `ACK,MODE,ROUTER`, `ACK,CH,6`,
`ACK,BSSID,58:2a:bd:6f:c5:14`, `ACK,SCAN,start`, `ACK,SCAN,done`,
`ACK,STATUS,ROUTER`. The RX answers within 200 ms.

### `S,RX,<rx_ms>,<packets>,<csi>,<foreign>,<dropped>`

The RX's counters, every 5 s (7 fields, as v3). A 6-field
`S,RX,<rx_ms>,<packets>,<foreign>,<dropped>` is also accepted.

### `S,TX,<ms>,<sent_ok>,<failed>,<seq>`

TX counters, only when the TX is on USB.

### `ERR,<RX|TX>,<what>`

A failure. `what` is free text (no commas).

```
ERR,RX,scan running
ERR,RX,bad CH value
```

### Ignored

`C,...` CSI summaries (counted, kept in the raw log for next semester),
`RX_READY`, `TX_READY`, boot-ROM banners, blank lines, and anything that does not
match above. Malformed record-shaped lines are counted as **malformed** and never
raise.

---

## 2. Host → RX commands

Lines written to the RX serial port, `\n` terminated. Bounded 96-byte line
buffer; garbage is discarded without a reply storm.

| Command | Reply | Effect |
| --- | --- | --- |
| `?` | `HELLO` + `CFG` | Identify; a bare `?` with no newline also works |
| `MODE,LINK` / `MODE,ROUTER` | `ACK,MODE,<mode>` | Set mode, save to NVS, bump `cfg_id` |
| `CH,<1-13>` | `ACK,CH,<n>` | Set channel, save, bump `cfg_id` |
| `BSSID,<mac>` / `BSSID,ALL` | `ACK,BSSID,<mac>` | Target access point, save, bump `cfg_id` |
| `SCAN` | `ACK,SCAN,start`, `A` lines, `ACK,SCAN,done` | Asynchronous scan, hidden included |
| `STATUS` | `ACK,STATUS,<mode>` + `CFG` | Reprint configuration |

Bad input: `ERR,RX,<what>` and **no** `cfg_id` bump. `SCAN` while scanning:
`ERR,RX,scan running`.

A `cfg_id` changes only when a setting actually changes, so re-sending the same
`MODE,ROUTER` does not invalidate an in-flight handshake.

---

## 3. ESP-NOW packets (32 bytes each)

All packets are ESP-NOW broadcasts on the configured channel with a 4-byte magic
at offset 8, which lets a single receive callback route them by type and lets a
v3 RX see a v4 TX.

| Magic | Direction | Rate | Meaning |
| --- | --- | --- | --- |
| `ATX1` | TX → RX | 50/s in LINK | Legacy measurement packet. `seq(4)`, `tx_ms(4)`, payload 24; payload[0..3] = `ATX1`. v4 adds version/channel/tx-power in payload bytes 4..6; a v3 RX ignores them. |
| `ATC1` | RX → TX | 4/s | Config beacon: `mode`, `channel`, `target BSSID`, `cfg_id`. |
| `ATS1` | TX → RX | 1/s | Status: `tx_id`, echoed `cfg_id`, `channel`, `state`, `mode`, `tx_power`. |
| `ATB1` | TX → RX | 4/s in ROUTER | Router window: `seq`, `mean_x10`, `min`, `max`, `count`, `bssid`, `ch`. |

A v3 RX ignores `ATC1`/`ATS1`/`ATB1` (wrong magic) and still maps a v4 TX in
LINK mode. A v4 RX still parses a v3 TX's `ATX1` packets.

---

## 4. Configuration handshake

1. App writes `MODE`, `CH`, `BSSID` (only those that change) to the RX.
2. Waits for `ACK,<CMD>,...` — 2 s timeout, 2 retries.
3. Waits for a `T` line whose `cfg_id` matches the `ACK`/`CFG` value — up to 10 s,
   because the TX may still be hopping channels looking for the beacon.
4. Waits for the first `R` line (ROUTER mode) — 3 s.

Each failure has its own message:

| Failure | Message | Fix shown |
| --- | --- | --- |
| No `ACK` | `Config not acknowledged` | Check the RX USB cable |
| `T` never matches | `Config not acknowledged` | TX is out of range or off |
| No `R` after match | `Router not heard at this spot` | Move closer, check the BSSID |

The TX itself learns the config: it boots into `SEARCH`, tries its last good
channel from NVS, then hops 1..13 at 300 ms per channel listening for `ATC1`. On
hearing the beacon it locks to that channel, mode and BSSID. No `ATX1` packet is
sent while searching. If no beacon is heard for 5 s it returns to `SEARCH`.

---

## 5. Health vocabulary

The dashboard shows exactly one of these:

| State | Meaning |
| --- | --- |
| `RX connected` | RX serial lines arriving, no TX heard yet |
| `TX searching` | `T` says `SEARCH` |
| `TX locked: link −60 dBm` | `T` says `LOCKED`, with the relay RSSI |
| `TX not heard — switch it on and keep it near the RX` | No `T` for > 6 s |
| `Router not heard at this spot` | `R` windows with `count=0` |
| `TX link lost` | `T` was arriving, stopped mid-recording |
| `Scan running` | `SCAN` in progress |
| `Config not acknowledged` | Handshake step 2 or 3 failed |

---

## 6. Assumptions (must be verified on hardware)

1. `esp_now_register_recv_cb` with the `esp_now_recv_info_t *` signature (core
   3.x) and `esp_now_register_send_cb` with `wifi_tx_info_t *` on core ≥ 3.3.
2. Promiscuous mode and ESP-NOW can run on the same radio at the same time on
   the same channel. **This is the highest-risk assumption in v4.**
3. Beacon frames are delivered to the promiscuous callback with subtype `0x80`
   and the BSSID in the management header at bytes 10..15.
4. `esp_wifi_set_channel` succeeds while promiscuous mode is enabled, and the
   channel survives a scan (`SCAN` restores the saved channel afterwards).
5. `WiFi.scanNetworks(true /* async */, true /* show hidden */)` completes in
   under 25 s and does not disturb ESP-NOW reception for more than that window.
6. `esp_wifi_set_max_tx_power` uses 0.25 dBm units (60 = 15 dBm).
7. NVS `Preferences` survives a power cycle and tolerates a rewrite every config
   change.
8. A power bank keeps the TX alive at ~80 mA average; some switch off at low
   current and need "always on" / low-current mode.
9. `esp_now_send` to the broadcast peer accepts a 32-byte payload at 4 Hz while
   promiscuous mode is on.
10. The RX's 128-entry queue is enough at 50 packets/s with a 50-per-loop drain.

---

## 7. v2.0 firmware (legacy `$` protocol)

Boards flashed with the older `AirTrace RX/TX firmware v2.0` speak a different
protocol: every machine line starts with `$`, and the receiver is silent until it
is asked. The host keeps working with them; nothing on the v4 side changes.

### Reading

| v2.0 line | Becomes | Notes |
|---|---|---|
| `$BOOT,RX,<fw>,<mac>` | — | Only the board's own MAC is remembered here |
| `$STATUS,RX,...` | `HELLO,RX` | 1 Hz; keeps the RX `ONLINE` |
| `$RX,...` | `P` | One link packet |
| `$SAMPLE,...` with `src=AP` | `R` | One router window; `n` is `count`, `lost` is kept, `NA` fields mean `count=0` |
| `$SAMPLE,...` with `src=ESPNOW` | — | Repeats packets that already arrive as `$RX` |
| `$AP,...` | `A` | One network from `SCAN` |
| `$ACK,...` / `$ERR,...` | `ACK` / `ERR,RX` | |
| `$TXSTAT,...` | `S,TX` | Only when the TX is on USB |

### Writing

The host sends: `HELLO` once, `STATUS` every second, `STREAM 1` in ESPNOW mode,
and one `SAMPLE <id> 10 2000` after another in AP mode. The next `SAMPLE` goes out
as soon as the answer arrives, so no gap is counted as lost beacons.

### Limits

1. `STREAM` sends at most 5 lines per second, so the sequence numbers have
   gaps that are not lost packets. The app therefore shows no link loss for a
   v2 stream (`—` in Packet accuracy), and a recording reports 0% loss from the
   packet counters. Only an AP `$SAMPLE` carries a true loss figure: the
   recording uses the `lost` count the RX measured, not an estimate.
2. v2.0 has no `MODE`/`CH`/`BSSID` commands for the host and no `ATC1` config
   beacon. The host follows the RX's own `SOURCE`: set `SOURCE AP <bssid> <ch>`
   on the RX with the Arduino Serial Monitor, then the host samples it.
3. There is no `CFG`/`ACK` handshake, no TX state, mode or power, and no
   `cfg_id`, so those panels stay empty.
