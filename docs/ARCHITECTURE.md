# Architecture

AirTrace runs on one Raspberry Pi 4B. Two ESP32 DevKit V1 boards provide a single
Wi-Fi link; the Pi does the parsing, the statistics, the models and the dashboard.

```
TX (ESP-NOW, HT20, MCS0, fixed channel)
   │  unicast to the RX MAC (broadcast optional), no encryption
   ▼
RX (CSI callback: memcpy into a queue item and return; writer task frames UART)
   │  USB-UART, 921600 8N1, [0xA5 0x5A][ver][type][len][payload][CRC16]
   ▼
laptop Wi-Fi scan (netsh/nmcli)  ─┐
                                  ├─►  environment.merge ─► aps[] (match table)
RX Wi-Fi scan (ATSCAN -> SCAN)  ──┘

serial_reader  ──►  protocol.FrameParser  ──►  recorder (frames.bin + meta.json)
   │                      │
   │                      ├──► replay (tools/replay.py, M3)
   │                      ▼
   └──────────────►  features (amplitude / window / feature v1)  ──►  inference
                          │                                            │
                          ▼                                            ▼
                    presence (rule-based)                      spatial model (Mode A)
                          │                                            │
                          └──────────────► RuntimeState ◄──────────────┘
                                                │
                                     api.py WebSocket @ 2 Hz
                                                │
                                     dashboard/ (static three.js)
```

## Modules

| Module | Responsibility | Must not |
|---|---|---|
| `backend/contracts.py` | every shared constant: frame layout, CRC, CSI geometry, subcarrier tables, feature version, WS keys, zones, coordinate mapping | contain I/O or fitted state |
| `backend/config.py` | validate `config.yaml`, reject unknown keys | invent defaults that hide a typo |
| `backend/protocol.py` | encode/decode frames, resynchronising stream parser, text mode | raise on bad input; the stream must survive one corrupt byte |
| `backend/features.py` | CSI bytes → complex → amplitude; window helpers; `extract_features` = the fixed v1 vector (221 floats) | fit anything or read files |
| `backend/presence.py` | empty-room baseline, adaptive threshold, hysteresis, motion score 0-100 | need training data |
| `backend/spatial_model.py` | Mode A grid regression, per-cell confidence, dead zones with advice | claim a position |
| `backend/security.py` | AP rules against the authorized set, stable alerts, evidence text | claim proof of attack |
| `backend/wifi_scanner.py` | laptop scan via netsh/nmcli, pure parsers, percentage-to-dBm estimate | invent a network when a scan fails |
| `backend/environment.py` | merge two scans per BSSID, name why a row is one-sided | merge by SSID |
| `backend/simulator.py` | deterministic physics + scripted scenario + deliberate faults, emitting real `CsiFrame`s | emit `source="live"` |
| `backend/state.py` | rolling window, link stats, presence/security/heatmap assembly, two scan views, one snapshot | fabricate a field it has no evidence for |
| `backend/link_stats.py` | pps and loss from sequence numbers, TX-reboot detection | subtract two boards' clocks |
| `backend/serial_reader.py` | open the RX port without DTR/RTS resets, resync through the boot banner, gate on HELLO, reconnect with backoff | trust bytes before HELLO |
| `backend/recorder.py` | exclusive append-only session (`frames.bin` + `meta.json`) with source, firmware and config | overwrite an existing session |
| `backend/schemas.py` | the WS payload as validated models | drift from the dashboard |
| `backend/api.py` | REST + WebSocket + static dashboard, broadcast loop | block the loop on slow clients |
| `backend/main.py` | CLI (`--simulate`, host, port) | contain business logic |
| `backend/provenance.py` | refuse metrics from simulated/replayed frames | be bypassable by a flag |
| `backend/model_loader.py` | verify SHA256 of supplied artifacts before unpickling | load an unlisted file |
| `backend/capture.py` | capture protocol (positions, orientation, doors, furniture) and the static-capture movement check | accept a session that cannot describe itself |
| `backend/sessions.py` | read a session directory back as a labelled object with its provenance and warnings | invent a missing label |
| `backend/dataset.py` | cell samples, window samples, leave-one-cell-out, corner block hold-out, sealed splits | split rows instead of places |
| `backend/evaluate.py` | Mode A/B/C metrics, always beside their baselines, session bootstrap | report a metric without a baseline |

## Design decisions worth defending

1. **One shared `CsiFrame`.** The simulator, the parser and replay all produce the
   same dataclass (defined in `contracts.py`). The dashboard demo therefore
   exercises the real pipeline, and a divergence is a type error rather than a
   silent behaviour change. `source` is part of the dataclass, so provenance
   cannot be lost by forgetting a field.
2. **The contract is generated for the browser.** The dashboard has no build step,
   so `tools/gen_contracts.py` renders `dashboard/js/contracts.js` from Python and
   the test suite fails when it is stale. Room size, channel, key names, the
   subcarrier tables and `toThree()` exist once.
3. **Simulation is a source, not a mock.** It produces frames, scans and a survey
   through the same code paths; only `source` differs. That is what makes
   `python tasks.py run-sim` a real integration test.
4. **Mode A is a map, Mode C is a zone.** The heatmap is signal strength in dBm
   with an uncertainty map and a measured mask; a position exists only when a
   trained model does, and it is labelled experimental. There is no bearing,
   angle or radar field anywhere in the contract.
5. **Presence ships rule-based.** An empty-room baseline plus hysteresis works
   with no training and no dataset mismatch; the supplied classifiers expect
   feature vectors an ESP32 cannot reproduce, so they stay reference material.
6. **Security rules are pure functions over observations.** They are unit-testable
   without hardware, produce evidence text, dedupe by `(rule, bssid)` with stable
   ids, and expire. The disclaimer is part of the payload, not the HTML.
7. **Failures are visible.** The simulator can be told to drop packets, stall or
   disconnect; the dashboard shows stale/disconnected overlays; the headless check
   asserts both the overlay and the rendered pixels.
8. **Splits remove places, not rows.** Every evaluation splits by cell, by corner
   block or by whole session, and every metric is printed next to the baseline it
   has to beat. A result that a baseline matches is reported as such rather than
   quietly dropped, and an interval is only reported when there is more than one
   independent session to resample.

## Milestone staging

| Milestone | State |
|---|---|
| M1 | contracts, config, model inspection, verification harness |
| M2 | simulator, protocol, presence, security, spatial model, API, dashboard, headless check |
| M3 | firmware TX/RX, `serial_reader`, `features.extract_features`, recorder, replay |
| M4 | collection protocol, static-capture check, Mode A/B/C evaluation with baselines, training tools |
| M5 | live inference, calibration flow, smoothing |
| M6 | AP scanner on the Pi, alert UI verification |
| M7 | docs, demo script, final report |

`backend/features.py` implements §2 of `docs/CONTRACTS.md` exactly. The golden
test pins a tiny window to hand-computed values, and `config.yaml` is validated
against the same constants, so an accidental change fails the suite instead of
training a different model quietly. Any deliberate change means bumping
`FEATURE_VERSION` and retraining.

## Threads and tasks

* One asyncio loop. A 20 ms timer advances the source, ingests frames and updates
  state; a separate 2 Hz schedule builds, validates and broadcasts the snapshot.
* The CSI callback on the RX board does no formatting or I/O: it copies into a
  queue item. The UART writer task is the only code that touches the port.
* WebSocket clients are a set; a failing send removes the client instead of
  stalling the loop.
