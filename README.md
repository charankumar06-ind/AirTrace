# AirTrace

Live indoor signal map for two ESP32 boards (ESP-NOW RSSI) plus a passive Wi-Fi network monitor on the host computer. Python (FastAPI + pyserial + scikit-learn), SQLite, and a static HTML5/Canvas dashboard with no build step. It works offline on a local network.

You stand where you want to measure, click that place on the room plan, and record. AirTrace stores the median signal at that **point** and interpolates a smooth heatmap over the room outline. There is no grid to walk and no cell to classify.

## The five steps

The app has **two tabs** — `Map` and `Wi-Fi networks` — and the Map tab is one guided workflow:

1. **Connect** — `Scan devices` finds the RX board on USB serial (`Receiver found on COM4 · channel 6 · fw 1.0.0`). If more than one transmitter is heard you pick which one; with one it is chosen for you. Live RSSI and packets/s are shown big. This step is done when the receiver is found and the transmitter is heard. The **Signal source** card at the top of this step chooses what the receiver measures (see below), and the optional **Transmitter on USB** card sends bench commands to a TX on USB.
2. **Room** — `Rectangle` (type width × depth) or `Trace a sketch` (upload a photo/scan, click two points and type their real distance, then click the outline and add obstacles). `More ways…` holds the L/U/T presets. Room quality is a plain-text note, for example `scale from one 3.20 m reference, ±2 %`.
3. **Transmitter** — click the map where the transmitter sits (or type x, y). Keep it fixed for the whole survey.
4. **Survey** — stand where you will measure, click that spot on the map, then press **Record 30 s**. Quick (15 s) and Careful (60 s) are in Advanced. The first 2 s are discarded. A point is refused if it has fewer than 20 samples or more than 15 % loss; it is kept with a warning if the reading is unstable. Re-recording an existing point shows `previous −52 dBm → new −55 dBm (Δ 3 dB)` and warns above 5 dB. Moving a recorded point is not possible — delete and record again, so a stored value always matches its place.
5. **Results** — coverage of the room **area** as strong (≥ −60 dBm), fair (−60 … −70) and weak (< −70), plus unknown area; connected weak zones with their area and location; the model comparison table with the chosen model marked; `Heatmap PNG` and `Points CSV`.

The stepper never blocks navigation, but the right panel always shows the current step's one primary action first.

### Survey tips (also in the app under `Tips`)

* Keep the receiver height and antenna direction the same at every point.
* Do not walk or move during a recording.
* Stay out of the straight line between receiver and transmitter; the body and the line itself change the reading.
* 2.4 GHz has a wavelength of about 12 cm, so small differences between nearby points are normal.
* Aim for at least 12 points; the heatmap needs 3 and the coverage numbers need 8.

## What the heatmap means — and does not

* RSSI is a property of a **place**. Each recording is one point `{x, y, median, std, samples, loss, height, time}`.
* The raster covers the room's bounding box and is clipped to the outline minus obstacles. Values are `null` farther than `max_gap` (default 2.0 m) from the nearest point, and those areas are left uncoloured rather than guessed.
* Confidence is 1 at a measured point, falls linearly to 0 at `max_gap`, and is reduced outside the convex hull of the points. On the map it is drawn as fading opacity.
* With fewer than 8 points the map uses IDW and says so. From 8 points up, mean baseline, IDW, k-NN (k = 3) and a Gaussian process are compared by leave-one-out RMSE and the best model is used; its LOO RMSE is the `± dB` shown when you hover.
* Fewer than 3 points: no heatmap, only the point markers. Points almost in a line: the map asks for points elsewhere in the room.

## Install and run

### Windows

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt

# Run with real ESP32 hardware over USB serial:
.venv\Scripts\python -m backend.main

# Run with the built-in serial simulator (always labelled SIMULATED):
.venv\Scripts\python -m backend.main --simulate
```

Open `http://127.0.0.1:8000`. The simulator follows the pin/the active recording position, so the map changes as you click around.

> On Python 3.12 (`py -3.12 -m venv .venv`) every pin in `requirements.txt` installs directly. On newer Python versions, install without the strict `==` pins if a wheel is missing.

### Raspberry Pi (Raspberry Pi OS 64-bit)

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

# Serial access once (log out and back in afterwards):
sudo usermod -aG dialout "$USER"

.venv/bin/python -m backend.main          # live
.venv/bin/python -m backend.main --simulate
```

`python tasks.py test`, `python tasks.py lint`, `python tasks.py run` and `python tasks.py run-sim` do the same things.

On Windows, double-click **`run.bat`**. On the Pi, run **`./run.sh`**. Both make `.venv` on the first run, install the packages and start the live app. `run.sh --simulate` starts the simulator.

## Review Edition (BCS586)

A simplified 4-step Wi-Fi-only heatmap for a review panel, served at `/review/`. It reuses the same backend and serial code; Demo Mode runs fully in the browser and is labelled "Simulated".

Run:

```powershell
.venv\Scripts\python -m backend.main
```

Open `http://127.0.0.1:8000/review/`. Demo Mode needs no hardware.

## Choose what the receiver measures

The **Signal source** card is the first card of step 1. It writes the source to the RX, which keeps it in flash, and AirTrace sends it again after every reconnect.

| Choice | What the RX does | Loss comes from |
|---|---|---|
| `Link · two boards` | Measures the ESP-NOW packets of your TX. | The sequence numbers of the link. |
| `Router · one board` | Measures the beacons of one Wi-Fi router. Type the BSSID and the channel, or pick a row from `Scan Wi-Fi`. | The RX's own beacon count. |

* `Scan Wi-Fi` asks the **board** for the networks it hears, not the computer. Tap a row to fill the BSSID and channel.
* `Save as favourite` keeps routers in the browser, so the next demo is two clicks.
* In router mode the transmitter steps are not used: step 3 and 4 are relabelled and the TX is not required.
* `CH` is refused by the board while it measures a router, because the channel must follow the router.

The **Transmitter on USB** card sends `CH 1-14`, `RATE 20-2000` (ms), `PWR 2-20` (dBm), `PAUSE` and `RESUME` to a TX on USB. It is a bench tool only; the survey never needs it.

## Backup and restore

`Export backup` in Settings writes one zip: the database, a manifest with the version, schema and row counts, and the floor-plan sketches. **Restore** reads the zip first and shows what it holds. Nothing is written until you confirm. The app also writes one automatic backup per day to `data/backups` and keeps the newest seven.

`About` (bottom of the page) shows the app version, the git commit, the data schema and the firmware versions it has heard. `P` (or the `Present` button) hides the panels for a clean projector view; `Escape` returns.

## Data model and endpoints

SQLite `data/airtrace.db`:

* `survey_points` — one row per recording: `id, source, x, y, median_dbm, std_db, samples, loss_pct, rx_height_m, tx_mac, ts, timestamp, duration_s, note, migrated`.
* `settings` — the room plan (`room_v6`), transmitter (`tx_v6`), thresholds, survey settings and the one-shot migration flag.
* The old v5 tables (`cell_measurements`, `cell_layout`) are **kept, never deleted, and no longer read or written**. On first start each saved cell becomes a point at its centre, marked `migrated = 1` (a `data/airtrace.db.bak` copy should be made before upgrading, and the app makes none for you).

REST (all bodies Pydantic-validated): `GET/PUT /api/room`, `POST /api/room/preset`, `POST /api/room/sketch`, `GET /api/room/sketch/{id}`, `PUT /api/tx`, `GET /api/points`, `POST /api/points/record`, `POST /api/points/cancel`, `PATCH|DELETE /api/points/{id}`, `POST /api/points/clear`, `GET /api/points/suggest`, `GET /api/heatmap?res=`, `GET /api/analysis`, `GET /api/export/png`, `GET /api/export/csv`, `POST /api/settings`, `POST /api/settings/thresholds/reset`, `GET/POST /api/source/v2`, `GET/POST /api/source/v2/scan`, `GET/POST /api/tx/v2`, `GET /api/backup/export`, `GET /api/backup/list`, `POST /api/backup/restore`, plus the device, Wi-Fi, simulator and version routes. The dashboard reads one WebSocket (`/ws`, 10 Hz, schema 8).

CSV columns: `id, x_m, y_m, median_dbm, std_db, samples, loss_pct, rx_height_m, tx_mac, timestamp`, preceded by comment lines with the room size, transmitter position and room quality note. The PNG is rendered from the data (not a screenshot) and carries the room outline, heatmap, points with values, transmitter, legend with units, scale bar, date, room size, point count, model, RX height, thresholds and quality note.

## Settings

Tunables live in [`config.yaml`](config.yaml); edits made in the UI's Advanced drawer are stored in SQLite.

| Setting | Default | Meaning |
|---|---|---|
| `serial.port` | `null` | Serial port (`null` = auto-detect via `HELLO,RX`) |
| `serial.baud` | `115200` | UART baud rate |
| `room.width_m`, `depth_m` | `6.0, 5.0` | Room used only until you draw the real outline |
| `tx.x`, `y`, `z` | `0.5, 0.5, 1.2` | Starting transmitter position (step 3 moves it) |
| `survey.record_seconds` | `30` | Recording length; Quick 15 / Standard 30 / Careful 60 |
| `survey.min_samples`, `max_loss_pct` | `20`, `15` | A point below these is refused, with the reason |
| `survey.unstable_std_db`, `rerecord_warn_db` | `6`, `5` | Warn (without refusing) above these |
| `survey.strong_dbm`, `weak_below_dbm` | `-60`, `-70` | Coverage thresholds |
| `survey.max_gap_m` | `2.0` | No estimate farther than this from a recorded point |
| `spatial.min_points_for_model` | `8` | Below this: IDW only and no coverage numbers |
| `wifi_panel.auto_scan_s` | `10` | Passive Wi-Fi scan interval |

## Serial line contract

Both ESP32 boards use UART at **115200 baud**, ASCII, newline-terminated:

```text
HELLO,<RX|TX>,<id>,<mac>,<channel>,<baud>,<fw>   # boot, every 5 s from TX, and on '?'
P,<seq>,<rssi_dbm>,<tx_ms>,<rx_ms>,<src_mac>      # one per AirTrace packet (used for the map)
C,<rx_ms>,<rssi>,<csi_len>,<src_mac>              # CSI summary (ignored for the map, counted in Diagnostics)
S,RX,<rx_ms>,<packets>,<csi>,<foreign>,<dropped>  # RX status every 5 s
```

Malformed lines are skipped and counted, never fatal. Freshness uses arrival time: after 2 s without a `P` line the status chip shows `No data` and every value becomes `—`. The ESP-NOW channel comes strictly from the RX `HELLO` line.

## Wi-Fi networks tab

A passive scan of what the computer sees (it never connects, injects frames or captures traffic): SSID/BSSID/channel list, 2.4 GHz channel occupancy with the ESP-NOW channel marked, overlap warnings, `My networks` persistence and alerts. On Windows 11 `netsh` needs Location permission and the tab says so instead of showing an empty list.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| **No COM port / no receiver found** | Use a USB **data** cable (not charge-only), install the CP210x or CH340 driver, click `Scan devices`. On Linux/Pi add your user to `dialout`. |
| **Port busy / access denied** | Another program holds the port — most often the **Arduino Serial Monitor**. Close it and scan again. |
| **No data (—) after 2 s** | No `P` lines from the selected transmitter: check TX power, that both boards are on the same channel, and the baud rate. The Diagnostics drawer shows the raw lines and malformed count. |
| **Channel mismatch** | The channel comes from the RX `HELLO` line. Flash or configure the TX with the same channel; the Wi-Fi tab marks the ESP-NOW channel on the occupancy strip. |
| **Outline refused: "needs at least 3 corners" / "crosses itself"** | A polygon needs three or more corners in perimeter order. Drag the crossed corner back, or redraw. |
| **Heatmap says "Record at least 3 points"** | No interpolation is possible with fewer than three places. Click the map and record. |
| **Heatmap says "Points are almost in a line"** | All points sit on one line, so a 2-D estimate would be invented. Add points elsewhere in the room; `Take me to the next spot` suggests where. |
| **Results say "Need at least 8 points"** | Model comparison and coverage percentages start at 8 points (`spatial.min_points_for_model`). |
| **A recording is refused** | Too few samples or too much loss — the panel states which and the limit. Stand still, keep the antenna orientation, record again. |
| **Windows Wi-Fi scan empty** | Turn on Settings → Privacy & security → Location and allow desktop apps, then rescan. |
| **`Use this source` does nothing** | The status line under the card names the reason. The BSSID must be six hex pairs (`aa:bb:cc:dd:ee:ff`) and the channel 1-14. |
| **`Scan Wi-Fi` stays empty** | The board heard no network. Move nearer the router, or type the BSSID and channel by hand. |
| **Board answers `$ERR` to `CH`** | The receiver measures a router, so its channel follows that router. Set the source back to `Link · two boards` first. |
| **TX command refused** | The TX is not on USB, or the value is outside `CH 1-14`, `RATE 20-2000` ms, `PWR 2-20` dBm. |
| **Restore refused** | The zip has no `manifest.json` or `airtrace.db`, or its data schema is newer than this app. Nothing was changed. |

## Demo day checklist

1. Start the app: `run.bat` (Windows) or `./run.sh` (Pi). Open `http://127.0.0.1:8000`.
2. Plug in the RX. `Scan devices`. Check the RX firmware in the readout.
3. Power the TX. Wait for `TX heard` and a live RSSI. If not, see Troubleshooting.
4. Set the **Signal source** for this room. For a router demo, type the BSSID and channel, or `Scan Wi-Fi`.
5. Draw the room and place the transmitter (not used in router mode).
6. Record one test point and look at the result. Delete it before the demo if you want a clean map.
7. Press `P` for presentation mode. `Escape` returns.
8. `Export backup` at the end of the day. One zip holds everything.

## Tests and honesty note

* `python -m pytest` covers the line parser, device table, serial reconnect, the 2 s `NO DATA` rule, the v6 point recorder (discard window, refusals, warnings, re-record delta), point-in-polygon/obstacle clipping, IDW/k-NN/GP hand values, leave-one-out selection, `max_gap` nulls and confidence falloff, maximin next-point choice, migration from v5 cells, the REST endpoints and the CSV/PNG contracts.
* **Hardware disclaimer:** no real ESP32 TX/RX boards and no real room were available. Everything above was exercised in the simulator and in unit tests; physical accuracy is unverified. Check it in your own room (see below).

## Must test in the real room

1. Draw the real room (sketch or measured rectangle) and place the real transmitter.
2. Record at least 12 points spread over the room, with the same receiver height and antenna direction.
3. Re-record 3 of them and read the `previous → new (Δ dB)` message.
4. Once the heatmap exists, measure 2 extra points and compare the estimate under the cursor with what you record there.
