# Setup

Target host: Raspberry Pi 4B (Raspberry Pi OS, 64-bit). Development also works on
Windows in Git Bash; nothing here depends on `make`.

## 1. Python

Python **3.12** is what this repository is developed and tested on (3.11+ is the
floor). At the time of writing the default Windows interpreter is 3.14, which has
no scikit-learn 1.6.1 wheels, so create the venv explicitly.

```bash
py -3.12 -m venv .venv              # Windows
python3.12 -m venv .venv            # Pi
.venv/Scripts/python -m pip install -r requirements.txt     # Windows
.venv/bin/python -m pip install -r requirements.txt         # Pi
```

`scikit-learn` is pinned to **1.6.1** because the supplied artifacts were pickled
with it; see `docs/MODEL_CONTRACTS.md`.

## 2. Tasks

One cross-platform entry point replaces a Makefile:

```bash
python tasks.py test
python tasks.py lint
python tasks.py fmt
python tasks.py run                # API + dashboard (live source arrives in M3)
python tasks.py run-sim            # API + dashboard, simulated CSI, no hardware
python tasks.py browser-check      # headless render + console-error check
python tasks.py bench-report --port COM5   # 30 s, one pass/fail table
data-manifest / data-verify / data-backup  # raw-data hashes and a verified copy
python tasks.py contracts          # regenerate dashboard/js/contracts.js
python tasks.py copy-models        # copy the supplied bundle + write checksums
python tasks.py inspect-models     # refresh docs/MODEL_CONTRACTS.md
```

Then open `http://127.0.0.1:8000`.

## 3. ESP-IDF (firmware)

Pinned target: **ESP-IDF v5.5.6**, target `esp32` (plain ESP32, DevKit V1).
Install with Espressif's Installer Manager (EIM) on Windows, or use the pinned
Docker image so the toolchain matches bit for bit:

```bash
# Windows: winget install Espressif.EIM  (then install ESP-IDF v5.5.6, target esp32)
# or Docker:
docker run --rm -it -v "$PWD:/project" -w /project espressif/idf:v5.5.6
```

The tag itself was checked, not assumed:

```bash
git ls-remote --tags https://github.com/espressif/esp-idf v5.5.6
# refs/tags/v5.5.6 -> 28871d80f730e6976c9bdc9c4cbff1c916e905a9
```

Build both projects and keep the full log (the size report and every warning are
part of the milestone evidence):

```bash
cd firmware/tx && idf.py set-target esp32 && idf.py build 2>&1 | tee ../../reports/build_tx.log
cd ../rx     && idf.py set-target esp32 && idf.py build 2>&1 | tee ../../reports/build_rx.log
```

Windows from Git Bash: `tools/idf_tools.py` and `tools/idf.py` exit with
`MSys/Mingw is not supported` because the MSYS runtime injects `MSYSTEM` into every
child process. Use the ESP-IDF PowerShell/cmd prompt, or run the venv interpreter
with those variables removed before `runpy` loads the script.

Verified API notes that shaped the firmware contract (line numbers from the
installed v5.5.6 tree under `components/esp_wifi`):

* `esp_wifi_config_espnow_rate()` is **deprecated**; the per-peer call is
  `esp_now_set_peer_rate_config(peer_addr, &esp_now_rate_config_t{...})` with
  `phymode = WIFI_PHY_MODE_HT20` and `rate = WIFI_PHY_RATE_MCS0_LGI`.
* In ESP-IDF 6.x, `ESP_IF_WIFI_STA` is replaced by `ESP_MAC_WIFI_STA`; the pinned
  5.5.6 toolchain is why the firmware does not carry both code paths.
* CSI is delivered through `wifi_csi_info_t`; the buffer is only valid inside the
  callback, so the callback copies and returns.
* `esp_now_rate_config_t` is a typedef of `wifi_tx_rate_config_t`
  (`esp_now.h:86`), whose fields are exactly `phymode`, `rate`, `ersu`, `dcm`
  (`esp_wifi_types_generic.h:1489`). `esp_now_set_peer_rate_config()` is declared
  at `esp_now.h:302`.
* The send callback signature in 5.5.6 is
  `void (*)(const esp_now_send_info_t *tx_info, esp_now_send_status_t status)`
  (`esp_now.h:127`), where `esp_now_send_info_t` is `wifi_tx_info_t`. The older
  `(const uint8_t *mac, status)` form no longer compiles against this header.
* `wifi_csi_info_t` (`local/esp_wifi_types_native.h:117`) carries `rx_ctrl`, `mac`,
  `dmac`, `first_word_invalid`, `buf`, `len`, `hdr`, `payload`, `payload_len` and
  `rx_seq`. The RX firmware uses `mac` for the sender filter, `len` for the 128-byte
  check, and `payload`/`payload_len` to find the TX sequence number.

### 3b. Arduino-ESP32 (the boards actually flashed)

The bench boards run `firmware/arduino/tx` and `firmware/arduino/rx` on
Arduino-ESP32 core 3.x, target `ESP32 Dev Module`, not the ESP-IDF projects above.
Both are ESP32-D0WD-V3 rev v3.1 (4 MB flash, 40 MHz crystal). Only one port was
visible during the original upload, so both were flashed on COM7 with esptool
v5.3.1; with both boards plugged in, TX is COM8 and RX is COM7. Confirm the ports
before flashing — the upload port is not stored in the firmware.

| Role | TX MAC | RX MAC |
|---|---|---|
| Board | ESP32-D0WD-V3 | ESP32-D0WD-V3 |
| Station MAC | `58:2A:BD:6F:C5:14` | `8C:94:DF:6D:A2:20` |

The RX sketch writes the binary serial contract at 921600 baud, so it drops into
`backend/serial_reader.py` with no translation. The TX MAC is compiled into the RX
sketch as the sender filter. Details, including the text-mode switch, are in
`firmware/arduino/README.md`.

## 4. Serial device on the Pi

The RX board enumerates as CP2102 or CH340. Prefer the stable `by-id` path over
`/dev/ttyUSB0`, which can swap between boards on replug:

```bash
ls -l /dev/serial/by-id/
# usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0 -> ../../ttyUSB0
```

Put that path in `config.yaml` (`serial.port`) or leave it `null` for auto-detect.

Bench-testing from the Windows laptop works too — the reader takes a Windows port
name unchanged, so nothing on the Pi is needed to verify the link:

```yaml
serial:
  port: COM7          # the RX board; null = auto-detect a CP210x/CH340
  baud: 115200
  frame_mode: binary  # text for the first look at the raw lines
```

Find the port with `python -m serial.tools.list_ports`.

Permission setup (no root needed at runtime):

```bash
sudo usermod -aG dialout "$USER"   # log out and back in afterwards
```

If you skip this, opening the port raises `PermissionError`; the reader reports
it in `/api/health` instead of crashing.

## 5. Collect, train, evaluate

The full day plan - what to record, in which order, and what the result may and may
not claim - is `docs/DATA_DAYS.md`. The commands it uses:

```bash
# is the link ready? 30 s, one table, including the null-subcarrier verdict
python tasks.py bench-report --port COM5

# one 30 s session per grid cell; the RX never moves during a survey day
python tools/collect_data.py --port COM5 --plan grid --seconds 30 --day 2026-12-02 \
    --rx-x 3.0 --rx-y 2.5 --rx-z 1.1 --tx-x 0.5 --tx-y 0.5 --tx-z 1.2 \
    --doors closed --furniture "desk at south wall"

# a second pass on the same day, without colliding session ids
python tools/collect_data.py --port COM5 --plan grid --seconds 30 --day 2026-12-01 \
    --tag -pass2 ...same coordinates, doors and furniture...

# labelled presence sessions for the detector evaluation
python tools/collect_data.py --port COM5 --plan presence --kind empty --seconds 900 --day 2026-12-02 \
    --tag -empty1 \
    --rx-x 3.0 --rx-y 2.5 --rx-z 1.1 --tx-x 0.5 --tx-y 0.5 --tx-z 1.2

# hash the recordings, then copy them somewhere that is not this laptop
python tasks.py data-manifest
python tasks.py data-verify
python tasks.py data-backup D:/airtrace-raw

# Mode A map, Mode C zones; seal a whole day before looking at it
python tools/train_localization.py --data data/raw --mode all --sealed 2026-12-02
python tools/evaluate.py --data data/raw --sealed 2026-12-02 \
    --presence-calibration 2026-12-01-empty1-101500
```

The collector warns when doors or furniture differ from sessions already recorded on
that day, and records the conflict in the new session's warnings, so a survey cannot
quietly become two rooms. The evaluation refuses simulated data, prints every metric
next to its baseline and writes `reports/m4_evaluation.md`. A session with no capture
protocol or no label is skipped with a printed reason, never silently included.

## 6. AP scanning on the Pi

`nmcli` is the primary backend, `iw` the fallback, both run without root for
normal scans:

```bash
nmcli -t -f SSID,BSSID,CHAN,SECURITY,SIGNAL dev wifi list --rescan yes
iw dev wlan0 scan
```

`scanner: netsh` exists only for Windows development and is not a Pi path.
Scanning is **never** run on the RX board: a scan hops channels and destroys the
CSI stream.

## 7. Dashboard assets

three.js **r169** (`three@0.169.0`) is vendored under `dashboard/vendor/three/`
as `three.module.js` plus `OrbitControls.js`, with its MIT licence. There are no
external requests at runtime, so the dashboard works on a LAN with no internet.
No build step and no `npm install`; the import map in `index.html` resolves
`three` to the local file.

### Headless verification (development only)

```bash
.venv/Scripts/python -m playwright install chromium   # once, ~150 MB
python tasks.py browser-check
```

It starts the simulator on a loopback port, opens the dashboard in headless
Chromium, waits for real WebSocket snapshots, asserts the WebGL canvas produced
non-uniform pixels, forces a dropout to check the stale overlay, fails on any
console error, and writes `reports/dashboard_m2.png` and
`reports/dashboard_m2_stale.png`. The Pi does not need Playwright.

## 8. Offline check

```bash
# after M2: open http://127.0.0.1:8000 with the network cable unplugged
```
