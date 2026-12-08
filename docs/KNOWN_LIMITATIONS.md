# Known limitations

Everything in this file is a real gap, not a placeholder. Each entry says what is
missing, why, and what would close it. Hardware-dependent items stay
**NOT VERIFIED ON HARDWARE** until the bench checklist is run and signed off.

Status legend: `open` (not done), `blocked` (needs hardware / data / decision),
`unverified` (implemented but never exercised on real hardware).

## Firmware

| ID | Limitation | Status | Closes when |
|---|---|---|---|
| HW-1 | Two firmware paths exist. (a) `firmware/arduino/tx` and `firmware/arduino/rx` are the sketches on the actual boards: both uploaded to the two ESP32-D0WD-V3 boards on COM7, but only the boot log/MAC was observed, so no runtime behaviour of them is verified. (b) The ESP-IDF v5.5.6 projects **build** (TX image 740,493 B, RX image 757,017 B, zero warnings; `reports/build_tx.log`, `reports/build_rx.log`) and have never been flashed. | unverified | `docs/HARDWARE_CHECKLIST.md` steps 1-3 |
| HW-6 | The Arduino RX pins `htltf_en = false` / `stbc_htltf2_en = false` so the CSI buffer is 128 bytes, and now enables promiscuous mode before CSI. The earlier build did not, which is the most likely reason a board could report `CSI: ENABLED` while capturing nothing; whether that was the actual cause on these two boards is still unmeasured. If `len` comes back 256 the length contract has to change before any capture is meaningful. | unverified | Checklist step 3: `ATCSI len = 128`, `rejected` near 0 |
| HW-7 | A Wi-Fi scan takes the radio off channel 6, so CSI stops for the 2-4 s the scan needs. That gap is deliberate and visible in `health.esp32_scan_age_s`, but the loss figure for a window containing it will spike; do not read a scan-induced gap as a link fault. | unverified | A live scan while a capture is running |
| HW-2 | CSI null-subcarrier **array offset** is an assumption (index `i` = subcarrier `i - 32`). Byte order (imaginary first) is confirmed from the esp-csi parser; the offset is not. | blocked | Checklist item "null subcarrier placement" on a quiet channel |
| HW-3 | Achieved packet rate, packet loss and serial headroom at 100 Hz are theoretical (16.2 % of 92,160 B/s). Real CH340/CP2102 throughput is unmeasured. | unverified | Checklist items "pps stable" and "serial headroom" |
| HW-4 | ESP-NOW HT20 + MCS0 stability over hours, and whether the OFDM rate survives peer re-addition, is unmeasured. | unverified | 1 h capture with loss < 5 % |
| HW-5 | TX and RX clock alignment is not synchronised; `tx_time_us` and `rx_ts_us` come from independent timers, so only differences within one board are meaningful. | open | Documented as accepted; no cross-board timing feature is used |

## Models

| ID | Limitation | Status | Closes when |
|---|---|---|---|
| ML-1 | The five supplied models were trained on **public datasets** (UJIIndoorLoc phone RSSI, a public CSI activity set). They are benchmark prototypes, not this room's system. No supplied model is wired into live inference. | blocked | A model trained on ESP32 data exists in `models/trained/` |
| ML-2 | The supplied lofi localization reports 1.3 cm mean error with R² 0.997, which is not physically plausible for Wi-Fi and is treated as suspected train/test leakage until the M4 audit reproduces or withdraws it. | open | `tools/evaluate.py` leakage audit is reported |
| ML-3 | Mode C training and evaluation exist (`tools/train_localization.py`, `tools/evaluate.py`) but have never been run on measured data: no model is in `models/trained/`, so `/api/models` reports `unavailable` and the dashboard shows no position. | blocked | An empty room on the bench and two days of survey sessions |
| ML-4 | Mode A heatmaps need a survey. Without one, `heatmap` is `null` rather than a fabricated map. | blocked | A completed survey session with `tools/collect_data.py` |
| ML-5 | Activity classification is optional and unavailable by default; there is no compatible live feature path for the supplied 10-class model. | blocked | Feature adapters or a retrained model with `FEATURE_VERSION` recorded |
| ML-6 | Mode C's `min_samples_leaf` is selected by session-grouped cross-validation inside the training sessions only (the sealed day is never an input), but that selection has never run on measured data: with one training day it has 12 sessions and 5 folds to choose from. The chosen value and scores are recorded in `models/trained/zone_classifier.json`. | blocked | Day-1 data, then `python tasks.py train --mode c` |

## Software

| ID | Limitation | Status | Closes when |
|---|---|---|---|
| SW-1 | `python tasks.py run` now opens the RX board through `backend/serial_reader.py` (DTR/RTS held low, HELLO-gated, auto-reconnect). It has never been run against a real board, so the live path is unverified end to end. | unverified | Bench: text mode then binary mode |
| SW-2 | The laptop scanner exists (`backend/wifi_scanner.py`: `netsh` on Windows, `nmcli` on the Pi) and the ESP32 scanner exists (`ATSCAN` -> SCAN frame). Neither has run against the real boards, and the Windows percentage-to-dBm conversion is an estimate, not a measurement. The netsh parser only understands English field labels. | unverified | A live scan on the bench that matches a phone's network list |
| SW-3 | There is no estimated-position marker to look at: `position` is `null` until a model trained on this room exists (M4/M5). The marker, trail and confidence ring are implemented but have never been exercised with a real payload. | blocked | M5 |
| SW-4 | The heatmap needs a survey. `run-sim` fits one from the simulator's own survey (labelled simulated). Live mode records one cell at a time through `/api/survey/cell` + `/api/survey/record`, which is a manual walk: nothing moves the receiver or checks that you actually did. A recorded cell is only as good as the samples taken while it was held still. | unverified | Bench walk of a full grid, compared with a phone's own signal readings |
| SW-5 | The dashboard was verified at 1440×900 in headless Chromium only. The responsive layout below 980 px and the WebGL-failure panel have not been seen on a real projector or the Pi's browser. | unverified | Bench/demo check |
| SW-6 | `tools/ui_check.py` needs Playwright and its Chromium. It drives the simulator backend at 1366x768. | open | Accepted |
| SW-7 | Python 3.14 cannot install scikit-learn 1.6.1; the project uses 3.12. This is a deliberate pin, not a bug. | open | Accepted; documented in `docs/SETUP.md` |
| SW-8 | `legacy/` holds the earlier prototype (FastAPI + SQLite + React). It is archived for reference only and is not part of the build, the tests or the deployment. | open | Never; delete when the report is submitted |
| SW-9 | Replay exists (`tools/replay.py`) and relabels frames `replay` for demos, but it is not yet wired into the API as a source, so the dashboard cannot be driven from a recording without code changes. | open | M5 (`run --replay <session>`) |
| SW-10 | If the RX cannot find the TX header (`ATX1`) inside a frame's 802.11 payload it still forwards the CSI, using its own sequence counter, and counts the frame in `unparsed_frames`. Loss figures that include such frames are not meaningful; the counter is exposed precisely so this is visible. | unverified | Bench: `unparsed_frames` stays 0 in binary mode |
| SW-14 | Rejected-frame diagnostics (last rejected length, 8-slot length histogram, last rejected sender MAC) are implemented in the RX and parsed by the backend, but the histogram holds at most 8 distinct lengths and counts anything beyond that in `rejected_other`. | unverified | Bench: wrong-MAC and wrong-length cases produce the expected values |
| SW-15 | `tasks.py flash-tx` / `flash-rx` resolve ESP-IDF from `IDF_PATH` or common install locations and run `idf.py` with `MSYSTEM` removed. Never executed against a board yet. | unverified | First successful flash |
| SW-16 | The M4 tools (`collect_data`, `train_localization`, `evaluate`) are exercised only on constructed sessions in tests. `collect_data` has never opened a serial port in this configuration; the training and evaluation code has never seen measured frames. | unverified | Bench: checklist step 5, then one survey day |
| SW-17 | The collector compares doors and furniture with every session already recorded on the same day, warns before the next cell, and records the conflict in the new session's warnings so the trainers skip it. A change that leaves no later session to compare against (the door moved after the last cell) cannot be detected, and the comparison trusts the text typed into `--furniture`. | unverified | A survey day where the warning fires |
| SW-18 | `tasks.py data-manifest` writes `data/raw/MANIFEST.sha256` and `data-backup <dest>` copies then re-hashes the copy. Nothing schedules either of them, and nothing verifies that the destination really is another device. | open | Accepted; the day plan in `docs/DATA_DAYS.md` makes the backup a numbered step |
| SW-11 | A recording is one session directory, written once, with no rotation, compression or deletion. A long capture is one large `frames.bin` plus `meta.json`; there is no retention policy. | open | Accepted for the project's data volumes (~1.5 KB/s) |
| SW-12 | `tools/plot_subcarriers.py` needs matplotlib (pinned in `requirements.txt`) and produces one PNG per recording; it does not compare sessions or track a null-table change over time. | open | Accepted; the verdict line is the check |
| SW-13 | Feature v1 pins its Hampel settings in code and `config.yaml` is validated against them, so the tunables cannot silently change a model's input. Changing them requires a `FEATURE_VERSION` bump. | open | Deliberate design, documented |

## AIRTRACE 2.0 additions

| ID | Limitation | Status | Closes when |
|---|---|---|---|
| V2-1 | No firmware source changed in 2.0 and nothing was compiled or flashed. The scan schedule and channel restore described in `docs/ARCHITECTURE_V2.md` are read from the source on the boards, not measured here. | unverified | Bench: a scan while sensing, then CSI resumes on channel 6 |
| V2-2 | Movement categories need an empty-room calibration. Without one the engine reports `unknown_disturbance` with the reason rather than `empty`; in `--simulate` the same rule applies. The categories and metrics are unit-tested, not observed on hardware. | blocked | Bench calibration, then experiments A-D |
| V2-3 | The movement model is trained here only on synthetic test vectors. A real score needs labelled windows from this room, and overlapping windows make the random split optimistic (the sidecar says so). | blocked | 30+ labelled windows per category set |
| V2-4 | Node ingest (`/api/ingest`) is exercised over loopback only. HMAC was unit-tested, never run with a real deployed key; per-node timing is arrival-ordered because the nodes share no clock. | unverified | A second ESP32 posting summaries, with and without a key |
| V2-5 | Zone estimates stay capped at 35 % confidence and name at most one zone. They are not a position, and the dashboard says so; whether the activity index separates zones usefully is unmeasured. | unverified | A two-zone walking experiment |
| V2-6 | Experiments were created, observed and exported against the simulator only. Templates A-G describe procedures that have not been run. | unverified | One bench session per template |
| V2-7 | The seven-page dashboard was checked in Chromium at 1440 x 900. Narrow layouts, the Pi browser and the WebGL-failure panel on the new pages were not observed. | unverified | Bench/demo check |
| V2-8 | The Wi-Fi intelligence page reads the laptop scan and the ESP32 scan; on this machine the laptop scan is `netsh` with an estimated dBm conversion, and no real ESP32 scan was compared against a phone. | unverified | A live scan on the bench |
| V2-9 | Data deletion is permanent and local; there is no undo and no backup schedule. `confirm: true` is required so a typo cannot wipe a room, but nothing encrypts the SQLite file at rest. | open | Accepted; document the backup step in the operation notes |

## Claims deliberately not made

* No angle of arrival, direction finding, bearing or radar. A single antenna
  cannot measure angle; the UI says so permanently.
* No centimetre accuracy. Mode A reports grid/interpolated quality in dBm; Mode C
  reports zone accuracy and mean error in metres, with `experimental` set.
* No accuracy number appears anywhere that was not produced by
  `tools/evaluate.py` on data described in `reports/`.
