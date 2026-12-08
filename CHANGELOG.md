# Changelog

All notable changes to AirTrace. Dates are the dates the work was done.

## 9.0.0 - P1: protocol v4, parser, adapters, fake board, schema 8

Firmware v4 is **NOT TESTED ON HARDWARE**. The RX gains a command parser, NVS
settings, the ATC1 config beacon, `SCAN` and `T`/`R` lines; the TX learns its
configuration from the beacon and summarises a router's beacons in ROUTER mode.
Every line and every assumption is in `docs/PROTOCOL.md`.

* Parser for `CFG`, `R`, `T`, `A`, `ACK`, with the SSID kept as the rest of the
  line (commas and UTF-8 survive) and malformed lines counted, never raised.
* `backend/sources.py`: `tx_probe_router`, `esp_now_link` and `laptop_scan`
  adapters, the health vocabulary (`TX searching`, `Router not heard at this
  spot`, ...) and the MODE/CH/BSSID handshake state machine.
* `backend/fake_board.py`: scripted RX board with an awkward scan list, the
  `cfg_id` echo, and link-loss / router-not-heard / config-not-acked episodes.
* Schema 8: `surveys`, `models`, `measurements`, `raw_logs`; existing points
  migrate into a first survey and nothing is deleted.
* `backend/rawlog.py`: gzipped raw serial log with laptop timestamps.
* `/api/surveys`, `/api/surveys/{id}`, `/api/surveys/{id}` PATCH and
  `/api/models`; the WS snapshot (schema 8) gains `sources`.

## 6.0.0 - 2026-12-07 (WS Schema 7)

The grid survey is gone. Room outline (polygon) + free recorded points + a smooth,
honest heatmap, behind a five-step guided workflow.

* **Schema bumped from `6` to `7`**; the WebSocket adds `points`, `recording`,
  `last_result`, `heatmap`, `analysis`, `suggest`, `settings` and `saved_at`, and
  drops the cell/layout/checklist fields.
* **New tables**: `survey_points` (`x, y, median_dbm, std_db, samples, loss_pct,
  rx_height_m, tx_mac, ts, timestamp, duration_s, note, migrated`). The v5
  `cell_measurements`/`cell_layout` tables are kept but no longer read or written.
* **Migration**: on first start every saved cell becomes a point at its centre,
  marked `migrated = 1`, guarded by the `points_migrated_v6_<source>` setting.
  Back up `data/airtrace.db` before upgrading.
* **Removed end to end**: grid cells, cell kind/access, the layout editor, position
  override, certainty selectors, cell size / Apply room, Blocks|Smooth, the cell
  checklist, Previous/Next stepping, the survey session box, Stability and
  Path-loss tabs, the Devices strip, mode A/B/C, Axes/Confidence/CSI, the 3D view
  and its bundled three.js, and the grid REST endpoints (`/api/cells*`,
  `/api/layout*`, `/api/shape*`).
* **Heatmap engine** (`backend/heatmap.py`): raster over the room bounding box
  (≤ 200 × 200), clipped to the outline minus obstacles, `null` beyond `max_gap`
  (default 2.0 m), confidence 1 at a point falling to 0 at `max_gap` and reduced
  outside the convex hull. Below 8 points IDW; from 8 the mean baseline, IDW, k-NN
  and a Gaussian process are compared by leave-one-out RMSE and the best is used.
* **Coverage** (`backend/coverage.py`): area percentages for strong/fair/weak plus
  unknown area and connected weak zones with their area and location label.
* **Recording** (`backend/points.py`): 2 s discard, Quick/Standard/Careful durations,
  refusal below 20 samples or above 15 % loss, unstable-reading warning, abort when
  data goes stale, re-record with `previous → new (Δ dB)`.
* **Room** (`backend/plan.py`): one polygon outline, optional obstacle polygons,
  optional sketch, plain-text quality note; rectangle, sketch trace and L/U/T presets.
* **Dashboard rewritten** (no build step, 2D canvas only): top bar with one status
  chip, five-step stepper, map at ~70 % width with fixed −90…−35 dBm legend and scale
  bar, 360 px step panel, Diagnostics and Advanced drawers, next-spot ring.
* **Exports** (`backend/export_v6.py`): PNG rendered from the data with the room
  outline, heatmap, points, transmitter, legend, scale bar, model, RX height,
  thresholds and quality note; CSV with one row per point and header comments.
* **Fixed** a silent freeze: an exception in the background loop ended the whole
  sampling/broadcast task. The loop now logs the traceback and keeps running.
* **Tests**: `tests/test_v6_heatmap.py`, `test_v6_recording.py`, `test_v6_export.py`
  and `test_v6_api.py` (101 tests in total pass).

## 5.0.0 - 2026-12-06 (WS Schema 6)

Room shape definition via Sketch Image (Method A), Wall-by-Wall Perimeter Solver (Method B), and Presets / Shape JSON Import-Export (Method C):

* **WebSocket Schema bumped from `5` to `6`**:
  * Added `room_shapes` and `shape_sketches` SQLite tables (migrated safely from schema 5 without modifying existing measurements or layouts).
  * `survey.shape` and `survey.layout_edited_manually`: exposes active room polygon (`outline`), `obstacles`, `source`, `scale_note`, and sketch metadata; `geometry.summary` includes the shape source/quality in the Room card, tooltip, PNG subtitle, and CSV header.
  * Added REST endpoints: `GET/PUT /api/shape`, `POST /api/shape/sketch`, `GET /api/shape/sketch/{id}`, `POST /api/shape/trace`, `POST /api/shape/solve-walls`, `POST /api/shape/preview`, `POST /api/shape/apply`, `POST /api/shape/regenerate`, `GET/PUT /api/shape/file`.
  * `simulator`: `--simulate-shape <shape.json>` initializes `--simulate` with a saved room shape JSON file.

## 4.0.0 - 2026-12-06 (WS Schema 5)

Partial-room mapping, geometry certainty, honest distance-gated/convex-hull estimates, smooth heatmap surface, and survey quality improvements:

* **WebSocket Schema bumped from `4` to `5`**:
  * Per-cell layout model persisted in SQLite (`cell_layout` table): `kind` (`room | outside`), `access` (`reachable | blocked`), `x`, `y`, `pos_source` (`grid | measured | estimated`).
  * `cell_measurements` migration: adds `pos_source` (`DEFAULT 'grid'`) and `rx_height_m` (`NULL` on pre-v4 rows, rendered as `—`).
  * `survey.layout`: per-cell metadata array, reachable count (`cells_reachable`), geometry certainty metadata (`room_certainty` / `tx_certainty`), and `rx_height_m`.
  * `heatmap`: adds per-cell `status` matrix (`measured | estimated_interpolated | estimated_extrapolated | no_estimate | blocked | outside`), `surface` (4×4 sub-cell interpolated values clipped to room + distance gate), `max_gap`, and `collinear` guard.
  * `analysis.coverage`: keeps measured-only percentages plus `including_estimates` over interpolated room cells only; `model_quality.typical_error_db` exposes the chosen model's hold-out RMSE.
  * `simulator`: `--simulate-room "<mask>"` supports masked L-shaped/blocked rooms using overridden cell `(x, y)` coordinates.

AIRTRACE 2.0 builds on the 1.0 pipeline instead of replacing it. Every 1.0 route,
payload key and widget still works; schema 3 only *adds* sections.

### Added

* **Signal engine** (`backend/signal.py`): separate raw and filtered RSSI and CSI
  variance series (trailing moving average, EMA), Hampel outlier mask and count,
  fluctuation, trend, amplitude bands, per-subcarrier means, an empty-room baseline
  and a baseline comparison. Phase is reported unavailable with the reason.
* **Movement detection** (`backend/movement.py`): the seven categories from the brief
  (empty, stable, possible, movement, continuous, multiple events, unknown
  disturbance), hysteresis, dwell, event counting and detection latency.
  Precision/recall/F1/FPR/FNR and a multi-class confusion matrix.
* **Movement model workflow** (`backend/movement_model.py` + `/api/ai/*`): label the
  current window, train on a stratified hold-out, score it, save a joblib model with
  a JSON sidecar, load it at startup and report its output as evidence beside the
  rules. `DELETE /api/ai/model` returns to rules.
* **Wi-Fi environment intelligence** (`backend/netintel.py`): total/both/one-sided
  counts, channel distribution, 20 MHz overlap congestion score, non-overlapping
  channel counts, duplicate SSIDs, hidden BSSIDs, strongest AP, per-AP RSSI
  stability, appearance/disappearance events.
* **Zone estimates** (`backend/zones.py`): per-zone activity and confidence from
  measured cell baselines, capped at 0.35 for a single link, with an explicit
  "not a position" statement and a zone trail.
* **Multi-node registry** (`backend/nodes.py`): identity by MAC, roles, firmware,
  heartbeat age, per-node frames and loss, computed status, time-offset estimate and
  a stated time-sync strategy. `GET/POST/DELETE /api/nodes` and `POST /api/ingest`.
* **Packet guard** (`backend/guard.py`): field allowlist and value ranges for node
  packets, per-node replay window, optional HMAC-SHA256 (`AIRTRACE_NODE_KEY` or the
  configured key file), counters and recent rejections. No attack capability.
* **Experiment manager** (`backend/experiments.py`): templates A-G, create/start/stop/
  delete, empty-room baseline stored per experiment, observations with the model
  prediction in a separate column, CSV/JSON/Markdown export.
* **Data controls**: `GET /api/data/summary`, `POST /api/data/delete` (scope +
  explicit `confirm`), `GET /api/diagnostics`.
* **Dashboard pages**: Dashboard, Spatial (the 1.0 view), Wi-Fi, Signal lab, AI lab,
  Device manager, Experiment manager, with a page nav and no build step.
* **Tests**: `tests/test_v2_core.py` (26 tests) covering every new module.

### Changed

* WebSocket schema **2 -> 3**: new top-level sections `signal`, `movement`, `zones`,
  `wifi`, `nodes`, `experiments`; `health.guard`. All schema-2 keys are unchanged.
* `POST /api/motion/calibrate` now also starts the signal engine's baseline, so one
  button calibrates both views of the same empty room.
* `config.yaml` gains `signal:`, `movement:`, `nodes:` and `experiments:` sections
  (unknown keys are still rejected).
* SQLite gains `nodes`, `experiments`, `observations` and `training_samples`.
* The dashboard is served with `Cache-Control: no-store`, so an edited module can
  never be masked by a cached copy.
* `ExperimentManager.summary()` returns brief rows (counts only), keeping the 10 Hz
  snapshot small regardless of how many observations exist.

### Fixed

* A perfectly constant signal window could never flag an outlier, because the Hampel
  MAD is zero; the filter now falls back to an absolute deviation in that case.

### Not verified in this release

* Firmware was not compiled or flashed here, and no firmware source changed. The
  existing scan schedule and channel restore are documented, not measured.
* No real CSI, real packet loss, or hand-carried grid walk.
* The dashboard was checked in Chromium at 1440 x 900 only; the Pi browser and the
  narrow layout were not observed.

## 1.x - earlier

The 1.0 work is summarised in `README.md` and audited in `docs/AUDIT_V2.md`:
framed protocol and parser, serial reconnect, SQLite store, survey + spatial models,
coverage/stability/model-quality/path-loss/motion analysis, rule-based presence,
BSSID-keyed scan comparison, defensive AP rules, feature v1, recorder and dataset
splits, 3D dashboard, exports, tests and docs.
