# AIRTRACE 2.0 - audit of 1.0 and the implementation roadmap

This is the audit the 2.0 brief asks for, written after reading every module in
`backend/`, `dashboard/js/`, `firmware/arduino/` and running the test suite and the
running application. Each row states what exists, what the evidence is, and what
was therefore left alone or changed.

Nothing here is aspirational: a capability is only marked **implemented** when code
exists and a test or a measured run exercises it.

## 1. What AIRTRACE 1.0 genuinely implements

| Capability | State in 1.0 | Evidence |
|---|---|---|
| Binary UART framing with CRC-16/CCITT | implemented | `backend/protocol.py`, `tests/test_protocol.py` |
| Line mode (`P/C/R`) and tolerant parsing | implemented | `backend/lines.py`, `tests/test_lines.py` |
| Serial reconnect, HELLO gating, no DTR reset | implemented | `backend/serial_reader.py`, `tests/test_serial_reader.py` |
| SQLite persistence (samples, cells, sessions, analysis, settings) | implemented | `backend/store.py` |
| Survey grid, 45 s recording, discard window, sample/loss rejection | implemented | `backend/survey.py`, `tests/test_survey.py` |
| Spatial interpolation (IDW, k-NN, Gaussian process, extra trees) + hold-out comparison | implemented | `backend/spatial_model.py`, `backend/analysis.py` |
| Coverage classes, stability flags, path-loss fit, motion baseline | implemented | `backend/analysis.py`, `tests/test_analysis.py` |
| Rule-based presence with hysteresis | implemented | `backend/presence.py`, `tests/test_presence.py` |
| Per-BSSID laptop/ESP32 comparison with per-row reason | implemented | `backend/environment.py` |
| Defensive AP rules (evil twin, open net, hidden, channel change, weaker security, RSSI jump) | implemented | `backend/security.py`, `tests/test_security.py` |
| CSI feature v1 (221 floats, Hampel, fixed contract) | implemented | `backend/features.py`, `tests/test_features.py` |
| Recorder, capture protocol, sessions, dataset splits, evaluation | implemented | `backend/recorder.py`, `backend/capture.py`, `backend/dataset.py`, `backend/evaluate.py` |
| 3D room, heatmap, survey interaction, PNG export | implemented | `dashboard/js/scene.js`, `dashboard/js/survey.js` |
| Offline dashboard, generated contract | implemented | `tools/gen_contracts.py`, `tests/test_contracts.py` |

## 2. Partially implemented before 2.0

| Capability | What existed | What was missing |
|---|---|---|
| Wi-Fi environment intelligence | Per-BSSID merged table, match counts, hidden-AP rule, 5 GHz explanation | Channel distribution, congestion, duplicate-SSID grouping, per-AP history, appearance/disappearance events, strongest AP, stability ranking |
| Signal processing | Hampel filter inside feature v1; temporal variability; RSSI mean/std/min/max/slope | Separate raw/filtered views, moving average, EMA, explicit outlier count, baseline comparison, band split, phase stance |
| Movement detection | Binary presence + 0-100 motion score from one empty-room baseline | Categories, event counting, dwell/hysteresis states, detection latency, precision/recall/F1/FPR/FNR, labelling, training |
| Room mapping | 3D heatmap with measured mask, confidence, dead zones | Per-zone activity + confidence, zone trail, explicit uncertainty wording |
| Multi-node | HELLO carries the RX MAC; one serial port | Registry, identity by MAC, per-node health, heartbeats, ingest path, time-sync statement |
| Dashboard | One page with panels | Wi-Fi, Signal, AI, Device, Experiment pages; navigation |
| Experiments | A `sessions` table and a capture protocol | Experiment create/start/stop, templates A-G, baseline, observations kept apart from predictions, exports |
| Cybersecurity | CRC, length checks, duplicate/replay awareness in `LinkTracker` | Packet allowlist + ranges, per-node replay window, optional HMAC, counters, data deletion controls |
| Performance / health | `health` payload, log level flag | Diagnostics endpoint, guard counters, node health, explicit status vocabulary |

## 3. Missing entirely before 2.0

* A multi-node ingest endpoint and node registry.
* A movement model training/evaluation/persistence workflow.
* Experiment templates and an observation store separate from predictions.
* Data export/deletion controls beyond the analysis exports.
* Zone-level movement estimates with confidence and uncertainty.
* Explicit statement of what a scan does to sensing (channel + CSI restore).

## 4. Implementation roadmap (dependency order)

Each step lists what it depends on. Steps 1-8 were implemented in this build.

| # | Module | Depends on | State |
|---|---|---|---|
| 1 | `backend/signal.py` - raw/filtered pipelines, outlier mask, baseline | existing feature path | done |
| 2 | `backend/netintel.py` - channels, congestion, duplicates, history, events | `environment.merge` | done |
| 3 | `backend/movement.py` - categories, dwell, events, metrics | 1, existing presence baseline | done |
| 4 | `backend/zones.py` - per-zone activity/confidence, trail | 3, survey cells | done |
| 5 | `backend/nodes.py` - registry, heartbeats, health, time sync | `store.py` | done |
| 6 | `backend/guard.py` - allowlist, ranges, replay window, HMAC | `store.py`, config key | done |
| 7 | `backend/experiments.py` - templates A-G, observations, exports | `store.py`, `analysis.motion_baseline` | done |
| 8 | `backend/movement_model.py` - train, evaluate, save, load | 3, `sklearn`, `joblib` | done |
| 9 | Dashboard pages (7) | 1-8, WS schema 3 | done |
| 10 | Docs, changelog, acceptance checks | all | done |

Deliberately **not** done in this build (documented in `docs/KNOWN_LIMITATIONS.md`):

* ESP32 firmware changes (no C/C++ toolchain here; see section 6).
* 3D bars over the heatmap (optional in the brief).
* Wall/obstacle geometry editing: an obstacle can be described in experiment notes
  and measured through its attenuation, but the map does not draw walls the link
  cannot see.

## 5. What changed in this build

New backend modules: `signal.py`, `movement.py`, `movement_model.py`, `netintel.py`,
`zones.py`, `nodes.py`, `guard.py`, `experiments.py`.

Extended: `config.py`/`config.yaml` (four new sections), `store.py` (four new
tables and data controls), `state.py` (engines wired into one snapshot),
`api.py` (Wi-Fi/signal/movement/AI/nodes/ingest/experiments/data/diagnostics
routes and a no-store dashboard header), `schemas.py` (six new payloads),
`contracts.py` (schema 3, new keys and routes), `survey.py` (baseline samples
accessor), `experiments.py` (brief list rows so the WS payload stays small).

New tests: `tests/test_v2_core.py` (26 tests). Updated: `tests/test_contracts.py`
(schema 3 keys).

## 6. Hardware honesty

The two boards are not attached in this environment. This build therefore:

* did not compile or flash firmware, and did not change firmware source;
* documents the existing scan schedule and channel restore from the code that is on
  the boards (`firmware/arduino/rx/rx.ino`: scan, then
  `esp_wifi_set_channel(WIFI_CHANNEL, ...)` and `esp_wifi_set_csi(true)`);
* labels every simulated value as SIMULATED in the UI and in storage;
* reports movement as `unknown_disturbance` with a reason until an empty-room
  baseline exists, instead of inventing a category.

What remains unverified is listed in `docs/KNOWN_LIMITATIONS.md`.
