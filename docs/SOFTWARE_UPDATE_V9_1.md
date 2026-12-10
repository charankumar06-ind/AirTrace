# AirTrace software update v9.1 — full description

This document describes the whole AirTrace software and the update now on branch
`v9-methods`. It is written as a brief for a new prompt: every fact here is
checked against the code. Nothing in this file claims hardware results.

---

## 1. What AirTrace is

AirTrace is a local indoor signal map. Two ESP32 boards make one Wi-Fi link: a
fixed transmitter (TX) and a receiver (RX) on USB. The host records the RSSI of
that link at places the user stands.

The user draws the room, clicks the TX position, then clicks a spot and records
for 15, 30 or 60 s. Each recording becomes one point
`{x, y, median dBm, std, samples, loss, height, time}`. The app interpolates a
heatmap over the room outline and exports PNG and CSV.

Stack: Python 3.12, FastAPI + uvicorn, pyserial, numpy, scikit-learn, SQLite, and
a static HTML/Canvas/three.js dashboard with no build step. It runs offline on
`http://127.0.0.1:8000`.

Repository layout:

| Path | Content |
|---|---|
| `backend/` | 27 modules: serial reading, line parsing, devices, survey, heatmap, points, API, storage |
| `dashboard/` | `index.html`, `css/app.css`, `js/app.js`, `js/map.js`, `js/map3d.js`, `js/wifi.js`, `js/contracts.js` |
| `firmware/` | `airtrace_tx/airtrace_tx.ino`, `airtrace_rx/airtrace_rx.ino` |
| `tests/` | 17 test files, 206 tests |
| `docs/` | `PROTOCOL.md`, `ARCHITECTURE.md`, `CONTRACTS.md`, `FIRMWARE_CHANGES_V9_1.md`, this file |

Current state: branch `v9-methods` (called v9.1 in the docs), WebSocket schema
**8**, firmware **v4.1.0** (source only, not flashed), plus read/write support
for **v2.0** boards. `GET /api/version` reports the name and the schema number,
not a release number.

---

## 2. What this update adds

Twelve commits on `v9-methods`, 27 files changed, +4016 / −339 lines, not pushed.

### 2.1 Survey methods v9.1 (`bbf4dde`)
- Continuous heatmap methods: `auto`, `direct`, `idw`, `rbf`,
  `gaussian_process`, `baseline`, `knn`. `auto` picks the best leave-one-out
  RMSE from baseline, IDW, k-NN and Gaussian process; from 8 points up.
- Survey versions: `GET /api/surveys`, `POST /api/surveys`,
  `PATCH|DELETE /api/surveys/{id}`; `POST /api/survey/new`,
  `POST /api/survey/reset`, `POST /api/survey/active`.
- Point provenance on every point and in the point list.
- Live TX–RX distance from mapped positions (`GET /api/distance`).
- New `backend/grid_survey.py`, new `tests/test_v9_methods.py`.

### 2.2 Measurement windows and honest loss (`ec0af2d`, `1be3d8a`)
- A recording is a window with an optional `target_samples` and `timeout_s`.
  It closes at `min(duration, timeout)`.
- The first `discard` seconds are dropped (default 2 s).
- Loss has four bases, and each is reported with the point:
  `link sequence numbers`, `estimated from 102.4 ms beacons`,
  `receiver beacon count`, `link packet counters`.
- A backwards sequence jump is a reboot, not loss: the old run closes and a new
  one starts. Duplicates are ignored.
- A missing signal saves nothing and says "No signal at this spot".
- A demo recording stays alive until its window ends.

### 2.3 Grid survey and page work (`f3ef04f`)
- A dense grid is a guide, not a measurement. A target counts as done only when
  a real point is recorded near it (`samples_per_point` 1–20, spacing 0.25 m and
  up, at most 400 targets).
- The page shows grid progress, point provenance and the 5 GHz note.

### 2.4 Firmware v4.1.0 (`5ddb235`, `53ee6bd`, `17d8758`)
- TX: `static bool channelApplied` moved above `enterSearch()`. The old source
  does not compile (`'channelApplied' was not declared in this scope`).
- TX: when the target BSSID is `ALL`, it now sends a count-0 `ATB1` window every
  250 ms instead of sending nothing.
- TX: prints `S,TX,<ms>,<sent_ok>,<failed>,<seq>` every 5 s on USB.
- TX and RX: `FW_VERSION "4.1.0"`.
- RX: `HELLO` every 1000 ms (was 2000 ms), so the 2 s liveness window does not
  flap.
- No serial field, line name, command or magic changed. Packet size stays 32 B.

### 2.5 v2.0 (`$`) board support (`ba6a94a`, `4b09ce7`, `4b648d7`, `7f5948d`)
Older boards flash `AirTrace RX/TX firmware v2.0`. They speak a different
protocol: machine lines start with `$`, and the RX is silent until it is asked.
The host now drives and reads them. v4 behaviour is unchanged.

Mapping, done inside `parse_line`, so `devices.py`, `state.py` and `points.py`
keep the same shapes:

| v2.0 line | Becomes |
|---|---|
| `$BOOT,RX,<fw>,<mac>` | remembered: the board's own MAC |
| `$STATUS,RX,...` | `HELLO,RX` (1 Hz) |
| `$RX,...` | `P`, marked `source="v2"` |
| `$SAMPLE,...` with `src=AP` | `R`, `n` is `count`, `lost` is kept |
| `$SAMPLE,...` with `src=ESPNOW` | ignored (it repeats `$RX`) |
| `$AP,...` | `A` |
| `$ACK,...` / `$ERR,...` | `ACK` / `ERR,RX` |
| `$TXSTAT,...` | `S,TX` |

Host writes: `HELLO` once, `STATUS` every second, `STREAM 1` in ESPNOW mode, and
`SAMPLE <id> 10 2000` back to back in AP mode. The next `SAMPLE` goes out as soon
as the answer arrives, so no gap is counted as lost beacons.

Limits of v2:
1. `STREAM` sends at most 5 lines per second, so sequence gaps are not loss. A
   v2 stream shows `—` in Packet accuracy and records 0% loss from the counters.
   Only an AP `$SAMPLE` gives a true loss figure, and the recording uses the
   `lost` count the RX measured.
2. No `MODE`/`CH`/`BSSID`/`ATC1`: the host follows the RX's own `SOURCE`. Set
   `SOURCE AP <bssid> <ch>` in the Arduino Serial Monitor.
3. No `CFG`/`ACK` handshake and no `cfg_id`, so those panels stay empty.
4. `$STATUS` field 5 is the source MAC, not the board MAC. Only `$BOOT` has the
   board MAC.

---

## 3. Recording rules (current behaviour)

- A point is refused when it has fewer than `min_samples` (20) or more than
  `max_loss_pct` (15%) loss. The message names the reason, for example
  `Not saved: loss 40% is above 15%. Stand still and record again.`
- A point is kept with a warning when the std is above 6 dB, or when it differs
  from its previous recording by more than 5 dB.
- A recorded point cannot be moved. Delete it and record again, so a value
  always matches its place.
- A stored point carries: `median_dbm`, `std_db`, `mean_dbm`, `min_dbm`,
  `max_dbm`, `samples`, `loss_pct`, `loss_count`, `loss_estimated`,
  `loss_basis`, `duration_s`, `rx_height_m`, `tx_mac`, `source_type`,
  `channel`, `bssid`, `tx_alive`, `rx_alive`, `quality`, `warnings`.

---

## 4. TX–RX distance rule

The distance is never guessed from RSSI. It is the 2-D distance between the
mapped TX position and the mapped RX mark. If either is missing, it says so:
the large readout shows `place TX` or `mark RX`, and the results row shows
`place TX first` or `mark RX on map`. The 3-D value also needs the RX height.

---

## 5. Serial contract, v4 (unchanged)

115200 baud, ASCII, one line per record.

```text
HELLO,<RX|TX>,<id>,<mac>,<channel>,<baud>,<fw>
CFG,RX,<mode>,<ch>,<bssid|ALL>,<cfg_id>,<tx_heard>
CFG,TX,<state>,<ch>,<mode>,<cfg_id>
T,<rx_ms>,<src_mac>,<tx_id>,<cfg_id>,<ch>,<state>,<mode>,<tx_power_qdbm>,<link_rssi>
R,<seq>,<mean_x10>,<min>,<max>,<count>,<bssid>,<ch>,<tx_ms>,<rx_ms>,<link_rssi>,<src_mac>
P,<seq>,<rssi_dbm>,<tx_ms>,<rx_ms>,<src_mac>
A,<bssid>,<ch>,<rssi>,<ssid>
ACK,<CMD>,<value>
S,RX,<rx_ms>,<packets>,<csi>,<foreign>,<dropped>
S,TX,<ms>,<sent_ok>,<failed>,<seq>
ERR,<RX|TX>,<what>
```

Malformed lines are counted, never fatal. Command magics: `ATX1`, `ATS1`,
`ATB1`, `ATC1`. These names, the field order and the 32-byte packet must not
change.

Host to RX: `?`, `MODE,LINK|ROUTER`, `CH,<1-13>`, `BSSID,<mac>|ALL`, `SCAN`,
`STATUS`. A setting change bumps `cfg_id`; a `T` line that echoes the new
`cfg_id` is the config ACK.

---

## 6. HTTP and WebSocket surface

- `GET /api/config`, `/api/health`, `/api/version`, `/api/devices`, `/api/distance`,
  `/api/method`, `/api/survey`, `/api/grid`, `/api/points`, `/api/points/suggest`,
  `/api/heatmap`, `/api/analysis`, `/api/surveys`, `/api/surveys/{id}`,
  `/api/models`, `/api/wifi/networks`, `/api/wifi/scan`,
  `/api/export/csv`, `/api/export/png`, `/api/room`,
  `/api/room/sketch/{id}`.
- `POST /api/devices/scan`, `/api/mode`, `/api/devices/select`,
  `/api/devices/serial`, `/api/wifi/mine`, `/api/wifi/alerts/ack`,
  `/api/wifi/autoscan`, `/api/room/preset`, `/api/room/sketch`,
  `/api/method`, `/api/survey/new`, `/api/survey/reset`, `/api/survey/active`,
  `/api/grid`, `/api/points/record`, `/api/points/cancel`, `/api/points/clear`,
  `/api/surveys`, `/api/settings`, `/api/settings/thresholds/reset`,
  `/api/simulate/impairment`, `/api/simulate/position`.
- `PUT /api/room`, `/api/tx`, `/api/rx`. `PATCH|DELETE /api/points/{id}`.
  `PATCH|DELETE /api/surveys/{id}`. `DELETE /api/grid`.
- One WebSocket `/ws` at 10 Hz, schema 8, keys: `schema_version, ts, source,
  status, link, tx, room, survey, distance, points, recording, last_result,
  heatmap, analysis, suggest, settings`.

---

## 7. Storage

SQLite `data/airtrace.db`:
- `survey_points` — one row per recording, with `survey_id`, `source_type` and a
  JSON `flags` blob for provenance.
- `settings` — room plan, TX position, thresholds, survey settings, grid spec
  per survey, method per survey, `last_rx_port`.
- Old v5 tables (`cell_measurements`, `cell_layout`) are kept and no longer used.

---

## 8. Dashboard

Two tabs: `Map` and `Wi-Fi networks`. The Map tab has five steps: Connect, Room,
Transmitter, Survey, Results. The stepper never blocks navigation.

Panels show: RX found/online, firmware, live RSSI, packets/s, Packet accuracy
(`—` when it cannot be known), TX–RX distance, room quality, TX position, point
list with provenance, recording progress, last result, coverage by area, weak
zones, model table, export buttons.

---

## 9. Checks done

- `python -m pytest` → **206 passed** (1 warning from starlette/httpx).
- `ruff check backend tests` → clean.
- `node --check dashboard/js/app.js` → OK.
- Both sketches compiled with `arduino-cli 1.6.0`, core `esp32:esp32@3.3.12`,
  FQBN `esp32:esp32:esp32`: TX 892072 B (68%), RX 908836 B (69%), exit 0.
- Server runs on `127.0.0.1:8000` and answers HTTP 200.

## 10. Not verified

- No firmware was flashed. The v4.1.0 boards are not on the hardware.
- No board was connected for the v2 work beyond one earlier session: RX on COM3,
  firmware 2.0, MAC `8c:94:df:6d:a2:20`, channel 1, ONLINE at 5.1 pkt/s; TX
  `58:2a:bd:6f:c5:14`. The page showed a distance of 13.52 m when both positions
  were marked.
- The new fix for the false loss in AP mode (back-to-back `SAMPLE`, measured
  `lost`) was not seen on a live recording: the boards were unplugged.
- Router-loss estimates assume one beacon per 102.4 ms. Real routers differ.

---

## 11. Run

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
.venv/Scripts/python -m backend.main            # live
.venv/Scripts/python -m backend.main --simulate # simulator, labelled SIMULATED
.venv/Scripts/python -m pytest -q
.venv/Scripts/python -m ruff check backend tests
```

---

## 12. Rules for future changes

1. Do not rename or reorder v4 lines, fields, commands, magics or the 32-byte
   packet. New output goes at the end of a line, as the docs describe.
2. Keep all 206 tests green; run `ruff` and `node --check` too.
3. Never invent a value: show `—`, or name what is missing. No RSSI-based
   distance, no guessed loss basis.
4. Keep the v2 mapping inside `parse_line`, so the rest of the host does not
   learn a second protocol.
5. Commit small, on `v9-methods`. Do not push unless asked.
