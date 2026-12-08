# Hardware checklist

Everything in this file is **NOT VERIFIED ON HARDWARE**. Nothing here has been run
on the bench yet, because the project has not been flashed. Do not copy any number
from this file into a report, README or slide as a measurement.

The order is deliberate: each step either passes and unlocks the next, or tells you
which assumption is wrong before you spend an hour capturing data on top of it.

## Identified boards (from the upload log)

| Item | TX board | RX board |
|---|---|---|
| Chip | ESP32-D0WD-V3 rev v3.1 | ESP32-D0WD-V3 rev v3.1 |
| Features | Wi-Fi, BT, dual core + LP core, 240 MHz | same |
| Crystal | 40 MHz | 40 MHz |
| Station MAC | `58:2A:BD:6F:C5:14` | `8C:94:DF:6D:A2:20` |
| Flash / partition | 4 MB, default 1.2 MB app | 4 MB, default 1.2 MB app |
| Upload | COM7, esptool v5.3.1, 921600 baud | COM7, esptool v5.3.1, 921600 baud |
| Firmware | `firmware/arduino/tx` (50 Hz, 32-byte payload) | `firmware/arduino/rx` (binary UART at 921600) |

Both sketches uploaded successfully. That proves the toolchain and the boards, not
the link: every runtime check below is still outstanding.

The Arduino RX now enables promiscuous mode before CSI, because an ESP-NOW frame
that is not addressed to the station is otherwise not delivered to the CSI hook —
which is exactly how a board reports `CSI: ENABLED` with zero samples. The TX is
unicast to the RX MAC by default, so its send callback reports a MAC-layer ACK.
Neither change has been run on the boards yet.

## 0. Before touching a board

| Check | Command | Pass condition |
|---|---|---|
| ESP-IDF tag exists | `git -C <esp-idf> ls-remote --tags origin 'v5.5.6'` | prints `refs/tags/v5.5.6` |
| Both projects build | `python tasks.py test` and the build logs | exit 0, zero warnings |
| Adapter visible | `python -m serial.tools.list_ports` | one CP210x/CH340 port |

**Label the boards with tape before anything else.** They look identical, and
swapping them is the most common way to lose an afternoon. Write `TX` / `RX` and the
MAC on the label once you read it in step 1.

Two cables, not one: many USB cables are charge-only and will never flash. If
`Connecting...` never finishes, hold **BOOT** on the DevKit V1 while it says
`Connecting...`, then release after `Writing at 0x...`. If that also fails, change
the cable before changing anything else.

## 1. TX alone: MAC first, then rate

The boards run the Arduino sketches, so flash those. `python tasks.py flash-tx`
drives the ESP-IDF projects instead and is not what is on the boards.

```bash
arduino-cli upload --fqbn esp32:esp32:esp32 -p COM8 firmware/arduino/tx
python -m serial.tools.miniterm COM8 115200
```

1. Read the MAC from the boot log and write it on both the label and the bench log.
2. Watch the 5-second status block.
3. Pass: `Sequence` advances by about 250 per block (50 Hz), and `ACK rate` is
   near 100 % once the RX is powered (it reads 0 % with only the TX on, because
   unicast has no peer to acknowledge).
4. If the sequence rate is far below 50, stop here: the rate config or the link
   budget is wrong, and every CSI timing statistic downstream would be meaningless.

## 2. RX with the TX MAC baked in

Put the TX MAC into the RX firmware **before** flashing: `TX_MAC` in
`firmware/arduino/rx/rx.ino` (Arduino path), or menuconfig *AirTrace RX* →
`ATRACE_TX_MAC` (ESP-IDF path). Then:

```bash
arduino-cli upload --fqbn esp32:esp32:esp32 -p COM7 firmware/arduino/rx
python -m serial.tools.miniterm COM7 921600
```

With both boards plugged in, the TX enumerates on COM8 and the RX on COM7; only
one port was visible during the original upload, which is why both read COM7 in
the firmware README history. Confirm with `python -m serial.tools.list_ports`.

A wrong MAC is visible and unmistakable: frames arrive, `rejected` climbs, accepted
CSI stays at zero. If you see that, the MAC is wrong or you flashed the wrong board —
check the label before changing code.

## 3. Text mode first

Set `#define ATRACE_TEXT_MODE 1` in `rx/rx.ino` (menuconfig equivalent: frame
format **Text**) and set `serial.frame_mode: text`, then read the raw lines:

* `ATHELLO` shows **channel 6** and the RX MAC.
* `ATSTATS` every second shows `rate` near 50 and `rejected` near 0.
* `ATCSI` lines have `len = 128`.
* The 5 s `# LINK` line is the health indicator: `accepted` near 50/s, `gaps` near
  0, `prr` near 100 %, `rejected` 0. `foreign` counts other transmitters' frames
  seen in promiscuous mode and is expected to be non-zero on a busy channel.
* On the TX side, `ACK rate` should be near 100 %. A rate near 0 % means the RX is
  off, on another channel, or `RX_MAC` is wrong — not that the CSI is broken.

If `ATCSI` never appears, read the reject fields on `ATSTATS` (`rej_len`, `rej_mac`,
histogram) before touching the parser: they say whether frames are absent or being
refused.

## 3b. Wi-Fi scan and the laptop comparison

With the RX still in text mode and the TX powered:

```bash
curl -X POST http://127.0.0.1:8000/api/wifi/scan
```

* Serial Monitor shows `# SCAN n AP(s)` and one `# AP <bssid> ch=<n> rssi=<dbm> <ssid>`
  line per network.
* The dashboard's **Wi-Fi environment** table shows MATCH / ESP32 ONLY / LAPTOP ONLY.
* Pass: the 5 GHz networks of the room appear as LAPTOP ONLY with the reason naming
  the 2.4 GHz limit. If a 2.4 GHz network is LAPTOP ONLY, rescan once (timing); if it
  stays one-sided, the ESP32 radio or the antenna is the suspect.
* Expect a 2-4 s CSI gap during the scan (HW-7). It is not link loss.

## 4. Binary mode on the laptop

Set the format back to **Binary**, flash, and point the reader at the Windows port
so the Pi is not needed yet:

```yaml
serial:
  port: COM7
  baud: 921600
  frame_mode: binary
```

```bash
python tasks.py run
```

Then check these numbers (5 minutes of sitting still is enough):

| Check | Expected | If not |
|---|---|---|
| Accepted CSI length | 128 | read `rejected_len` / the histogram in `health.device` |
| pps at 50 Hz | ~45–50 | TX log rate, then channel mismatch |
| `unparsed_frames` | 0 | the RX stops headerless frames instead of forwarding them, so a non-zero value means the binary layout changed |
| `rejected` | 0 | an AirTrace frame was refused: `rejected_len`/histogram means wrong CSI geometry, `rejected_mac` means a wrong board or MAC |
| CRC errors | ~0 | baud or cable, then try a lower baud |
| Loss | < 5 % | move the boards apart or change channel |

The same numbers, in one command (30 s, one table, and it fails any row that is
outside the table above):

```bash
python tasks.py bench-report --port COM7
```

Exit 0 means the link is ready for the survey day. It also prints the
null-subcarrier verdict, which is the step-5 check: run it in an empty room before
treating a verdict from this step as final. The output is the `bench report` section
of the bench log.

## 5. CSI geometry: 60 s of an empty room

1. Empty room, door closed, both boards still and powered.
2. Record 60 s with `source=live` (`backend/recorder.py`; one session directory).
3. Plot: `python tasks.py plot-subcarriers data/raw/<session>`.

Pass: the 12 indices in `NULL_SUBCARRIER_INDICES` (0–5, 32, 59–63) sit near zero and
the 52 used ones carry real amplitude.

**If the flat bins are anywhere else, stop.** The offset assumption in
`docs/CONTRACTS.md` is wrong, and every feature vector after it is describing the
wrong subcarriers. The recorded bytes stay usable (raw CSI is recorded in full):
correct `LLTF_BIN_OFFSET`/`NULL_SUBCARRIER_INDICES`, re-run
`python tasks.py contracts`, re-plot, and only then collect training data.

## 6. Only then: 100 Hz

100 Hz needs ~16 % of the theoretical 921600 baud capacity, and real adapters are
slower than theoretical. Set `CONFIG_ATRACE_TX_RATE_HZ=100` and
`wifi.tx_rate_hz: 100`, then watch `dropped_frames`, CRC errors and loss for five
minutes. If any of them move, go back to 50 Hz and record the ceiling you measured
rather than the theoretical one.

## 7. Direction, once and for all

A single receive antenna measures **no angle of arrival**. The dashboard shows a
zone, never a bearing, and `docs/KNOWN_LIMITATIONS.md` (HW-2) records why. Do not
"fix" this by adding an arrow to the UI.

## Bench log template

```
date:
board TX (model, MAC, firmware, tape label):
board RX (model, MAC, firmware, tape label):
IDF version:
channel / bandwidth / rate config:
cable used for flashing (and whether BOOT was needed):
TX measured rate (step 1):
text mode HELLO channel + STATS rate (step 3):
binary counters after 5 min (step 4): accepted_len= pps= unparsed= rejected= crc= loss=
rejected_len / histogram / mac if anything was rejected:
subcarrier plot verdict (step 5): flat bins at 0-5/32/59-63? yes/no
corrected null table if no:
100 Hz result (step 6), if attempted:
anything unexpected:
```
