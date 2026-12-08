# AIRTRACE 2.0 architecture and methodology

This document covers the twelve areas the brief lists: system architecture, hardware
connections, firmware architecture, the ESP-NOW protocol, Wi-Fi scanning, RSSI/CSI
processing, movement detection, mapping, dataset structure, machine learning,
testing, and limitations.

---

## 1. System architecture

```
        ┌──────────────┐   ESP-NOW (2.4 GHz, HT20, MCS0, ch 6)
        │ TX ESP32     │───────────────┐
        │ (broadcast)  │               │
        └──────────────┘               ▼
                                ┌──────────────┐   USB-UART 921600 8N1
                                │ RX ESP32     │───────────────────────┐
                                │ CSI callback │  framed binary stream │
                                └──────────────┘                       │
                                                                       ▼
   laptop adapter ── netsh/nmcli ──┐                        ┌─────────────────────┐
                                   ├──► environment.merge   │ serial_reader       │
   ESP32 scan (ATSCAN → SCAN) ─────┘    (per BSSID)         │  → FrameParser      │
                                                            └─────────┬───────────┘
                                                                      │ CsiFrame / StatsFrame
                                                                      │ ScanFrame / HelloFrame
                                                                      ▼
   ┌──────────────────────────────────────────────────────────────────────────────┐
   │ RuntimeState (backend/state.py)                                              │
   │                                                                              │
   │  link_stats ──► presence ──► signal ──► movement ──► zones                   │
   │  survey ──► spatial_model ──► analysis          guard ──► nodes              │
   │  netintel (Wi-Fi environment)                    experiments ──► SQLite      │
   └───────────────────────────────┬──────────────────────────────────────────────┘
                                   │ one validated snapshot, ~10 Hz
                                   ▼
                    FastAPI  /ws  +  REST  +  static dashboard
                                   │
        ┌──────────────────────────┴──────────────────────────┐
        ▼                          ▼                          ▼
   Dashboard page             Signal lab                 Device manager
   Spatial page               AI lab                     Experiment manager
```

One process, one asyncio loop, one SQLite connection behind a lock. The serial
thread hands batches to the loop; the loop ingests, updates state and broadcasts.

### Data flow for one CSI frame

```
bytes → FrameParser (magic, length, CRC) → CsiFrame(seq, ts, rssi, 128-byte CSI)
      → frame_amplitude (52 used subcarriers)
      → survey.add (if recording) / signals.ingest / link.observe(seq)
      → snapshot: signal (raw+filtered), movement (category), zones, waterfall
      → SQLite samples row (batched ~1 Hz), labelled with source
```

Frames from the simulator, replay and the serial port are the same dataclass with a
different `source`; nothing downstream can mistake one for the other.

---

## 2. Hardware connections

| Board | Connection | Notes |
|---|---|---|
| TX ESP32 DevKit V1 | USB only for power/flashing | Sends ESP-NOW frames at 50 Hz; not connected to the Pi |
| RX ESP32 DevKit V1 | USB to the host | UART0 at 921600 baud, 8N1, binary frames; MAC `8C:94:DF:6D:A2:20` in this build |
| Host | Raspberry Pi 4B or a laptop | Runs the backend and serves the dashboard locally |

The RX must be the only process holding the serial port. The reader opens it without
asserting DTR/RTS, resynchronises through the boot banner, and only trusts frames
after a HELLO. Details: `docs/HARDWARE_CHECKLIST.md`, `docs/SETUP.md`.

---

## 3. Firmware architecture

`firmware/arduino/rx/rx.ino`:

* ESP-NOW receive callback: copies the CSI buffer into a queue item and returns. No
  formatting or I/O in the callback.
* A writer task is the only code that touches UART0. It emits CSI frames, a STATS
  frame at 1 Hz, a HELLO after boot, and a SCAN frame on the `ATSCAN` command.
* Rejection counters: last rejected length, an 8-slot length histogram and the last
  rejected sender MAC, so "everything is rejected" is diagnosable without a debugger.
* Promiscuous mode is enabled before CSI; without it an ESP-NOW frame addressed to
  the station can be discarded before the CSI hook runs.
* Two compile-time modes: binary (default) and line mode (`ATRACE_LINE_MODE`).

`firmware/arduino/tx/tx.ino`: fixed channel, HT20/MCS0 per-peer rate, 50 Hz, a
monotonic sequence number carried in the payload.

The firmware was **not modified** in this build because no C/C++ toolchain is
available here; anything unverified is listed in `docs/KNOWN_LIMITATIONS.md`.

---

## 4. ESP-NOW communication protocol

| Property | Value | Why |
|---|---|---|
| Channel | 6 (configurable) | Must match the RX; a scan temporarily leaves it |
| Bandwidth / rate | HT20, MCS0 LGI | Deterministic CSI; a fixed rate keeps the channel estimate comparable |
| Payload prefix | `ATX1` + sequence | Lets the RX accept TX frames and count loss |
| Sequence | u32, incrementing | Loss is computed from sequence gaps, never from clocks |
| Rate | 50 Hz | ~1.5 KB/s of CSI after framing |

The UART side is the documented contract in `docs/CONTRACTS.md` §1: `[0xA5 0x5A]
[version] [type] [len LE16] [payload] [CRC16/CCITT-FALSE]`, with CSI, STATS, HELLO
and SCAN payloads.

---

## 5. Wi-Fi scanning process

Two radios scan independently and their views are merged by **BSSID**:

* **Laptop** (`netsh` on Windows, `nmcli` on the Pi) runs in a worker thread, so it
  never blocks the snapshot loop. Its percentage-to-dBm conversion is an estimate.
* **ESP32** scans only on request (`ATSCAN`), because a scan stops CSI for 2-4 s.

### Schedule and channel restore

```
t=0s      sensing on channel 6, CSI streaming
t=30s     host requests a scan
          ├─ laptop scan starts in a thread (independent of the radio)
          └─ ESP32: scan all channels
                ├─ CSI pauses for the scan (2-4 s)
                └─ esp_wifi_set_channel(6); esp_wifi_set_csi(true)
t=34s     sensing resumes on channel 6
```

The firmware restores the channel and re-enables CSI after every scan, and resets its
STATS timer so the pause does not look like a stalled loop. The backend reports
`health.esp32_scan_age_s`; a loss spike in a window containing a scan is expected and
must not be read as a link fault.

### Intelligence derived from the merged table

* Counts: total, seen by both radios, ESP32-only, laptop-only (with the reason).
* Channel distribution and a congestion score: the mean 20 MHz overlap between every
  pair of 2.4 GHz APs, plus counts on the non-overlapping channels 1/6/11.
* Duplicate SSIDs: one SSID on several BSSIDs is several APs with one name.
* Hidden BSSIDs, strongest AP, per-AP RSSI stability, appearance/disappearance events.

5 GHz rows can never appear from the ESP32; the radio is 2.4 GHz only. This is stated
in the payload, the table reason and the page.

---

## 6. RSSI and CSI processing

Two pipelines run over the same samples and are published side by side:

| Stage | Raw | Filtered |
|---|---|---|
| RSSI | last sample | trailing moving average (`moving_average_samples`) and EMA (`ema_alpha`) |
| CSI amplitude variance | last sample | moving average and EMA of the per-frame variance |
| Outliers | - | Hampel mask (local median, `outlier_sigma`), counted and shown |
| Spread | std, variance, min/max | same, plus fluctuation and least-squares trend |
| Baseline | - | empty-room median and spread; RSSI delta and CSI ratio |

A perfectly constant window has no MAD to normalise against, so the Hampel filter
falls back to an absolute deviation in sample units; otherwise one spike in a flat
series could never be flagged.

**Phase** is reported as unavailable, with the reason: the receiver gives raw CSI
phase without a calibrated hardware phase offset, so absolute phase is meaningless.
No phase curve is drawn from data that cannot support one.

---

## 7. Movement detection methodology

Rule first, model second, and the model never silently replaces the rules.

```
variability = median(CSI amplitude variance over the feature window)
ratio       = variability / empty-room baseline median

link degraded?  ── yes ──► unknown_disturbance (loss > disturbance_loss_pct)
no baseline?    ── yes ──► unknown_disturbance ("calibrate first")

ratio ≥ 3.0 (release at 2.4)  ──► movement family
   3+ events in 30 s          ──► multiple_events
   held ≥ 3 s                 ──► continuous_movement
   otherwise                  ──► movement
ratio ≥ 1.5                    ──► possible_movement
otherwise: presence?           ──► stable : empty
```

* Hysteresis (release at 0.8 × threshold) prevents chatter at the boundary.
* An event starts only after a quiet gap of `event_gap_seconds`.
* Confidence is the distance above the threshold scaled by link quality (loss).
* Detection latency is measured from the onset sample to the first decision; the
  engine records it per event and the snapshot reports median/max.

### Metrics

`movement.evaluate()` computes precision, recall, F1, false-positive rate,
false-negative rate, accuracy and the confusion counts. `possible_movement` counts as
"still" (it is a hint, not a detection) and `unknown_disturbance` truth is skipped,
not scored. `evaluate(exact=True)` gives per-category precision/recall/F1.

### What it does not claim

No people count, no identity, no coordinate. Category G exists to test whether two
movers differ from one in the distribution, not to count them.

---

## 8. Mapping algorithm

* The room, cell size, TX position and coverage thresholds are **user input**. One
  TX-RX link measures signal, not geometry.
* Every grid cell holds: measured RSSI median and std, CSI variance, sample count,
  loss, and (through the spatial model) an interpolated value, a confidence and a
  measured flag.
* Interpolation: IDW, k-NN, ExtraTrees (per-tree spread) or a Gaussian process
  (predictive std). Unmeasured cells stay grey unless estimates are switched on.
* Analysis: coverage classes, weak cells, stability flags, a repeated 30 % hold-out
  comparison of mean baseline / IDW / k-NN / GP, a path-loss fit `A - 10 n log10 d`
  with shadowed cells, and the motion baseline.
* **Zones**: 2 × 2 m zones get an activity index from their own measured CSI variance
  versus the live variability, and a confidence capped at 0.35 for a single link. The
  map names at most one zone, states the uncertainty verbatim, and keeps a trail of
  *zone* estimates - never points.

---

## 9. Dataset structure (SQLite)

| Table | Holds | Kept apart because |
|---|---|---|
| `samples` | one P/C summary or CSI frame: ts, source, seq, rssi, csi stats | the raw record for offline work |
| `cell_measurements` | one surveyed cell: room, index, rssi median/std, csi var, samples, loss | a cell is only valid for the grid it was measured on |
| `sessions` | capture sessions | the recorder's own grouping |
| `analysis` | latest analysis payloads | reports are reproducible from cells |
| `settings` | room, TX, thresholds | a restart must not forget user input |
| `nodes` | node id (MAC), role, firmware, last heartbeat, frames, loss, offset | one sick node must not hide the others |
| `experiments` | id, name, kind A-G, status, room, baseline | a controlled run is not a live session |
| `observations` | label, metrics, **prediction in its own column** | predictions must not become ground truth |
| `training_samples` | feature vector + label + source | the movement model's training set |

Every row carries `source` (`live`, `simulated`, `replay`).

---

## 10. Machine learning methodology

1. Collect: label the current window in the AI Lab (`/api/ai/label`).
2. Preprocess: the same `build_vector()` the live pipeline uses (9 features).
3. Split: stratified 70/30 hold-out, fixed seed.
4. Train: StandardScaler + logistic regression, balanced class weights.
5. Evaluate: binary movement metrics and a multi-class confusion matrix.
6. Save: `models/trained/movement.joblib` + sidecar JSON (`movement.json`).
7. Inference: loaded at startup; its category and confidence are recorded **as
   evidence** next to the rule-based category, never as a replacement.
8. Remove: `DELETE /api/ai/model` returns to rules only.

Honest limits: overlapping windows make a random split optimistic (the sidecar says
so), minimum 30 windows with 5 per category, and no claim beyond movement category.

---

## 11. Testing procedure

```bash
python tasks.py test                     # full suite
python -m pytest tests/test_v2_core.py -q # the 2.0 engines
python tasks.py check-contracts          # generated dashboard contract is current
python tasks.py run-sim                  # http://127.0.0.1:8000
```

What the tests cover: signal maths (MA/EMA/Hampel/stats/baseline), movement
categories, events, metrics and latency, guard validation/replay/HMAC, Wi-Fi
intelligence counts/duplicates/congestion/events, zone caps, node registry statuses,
experiment lifecycle and exports, model training refusal and round-trip, and the
schema-3 snapshot.

Manual acceptance checks for 2.0 are in `README.md`; hardware checks remain in
`docs/HARDWARE_CHECKLIST.md` and are **not** run here.

---

## 12. Limitations and future scope

* No hardware run: firmware never compiled/flashed here; no real CSI, loss or walk.
* Single link: zones are estimates with low confidence; no coordinates.
* Phase: not used, because the offset is uncalibrated.
* Node ingest is HTTP summaries, not a time-synchronised multi-node CSI stream; a
  shared clock would need hardware timestamping or PTP-like discipline.
* Scan pauses sensing for 2-4 s; the UI reports scan age rather than hiding the gap.
* Walls are not drawn: an obstacle is measured through its attenuation, not imaged.
* Future: a second RX for triangulation-style zone refinement (still not bearing),
  hardware timestamping, and a per-node CSI stream over Wi-Fi instead of UART.
