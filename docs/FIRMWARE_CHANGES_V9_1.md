# Firmware changes for host v9.1 — TX and RX

Status: **description only**. Nothing here was compiled or flashed. There is no
board and no `arduino-cli` on this machine.

Scope: the host (app v9.1) adds measurement windows, loss accounting, TX/RX
liveness and the "no signal" rule. It reads **existing v4 fields**. No new serial
field and no new ESP-NOW field is needed. The changes below make the boards send
what the host now depends on, and fix one TX compile error.

Keep all line types, commands, sources, magics and the 32-byte packet size as
they are. `HELLO`, `S`, `T`, `R`, `A`, `ACK`, `ATX1`, `ATS1`, `ATB1`, `ATC1`.

---

## 1. What the host reads now

| Wire field | Host use in v9.1 |
| --- | --- |
| `ATX1.seq` → `P.seq` | Loss from sequence gaps. A backwards jump means TX or RX reboot, so it starts a new run and is not counted as loss. Duplicates are ignored. |
| `ATB1.count` → `R.count` | `0` means "TX is alive, the router was not heard here". A zero-count window never becomes a map sample. |
| `ATB1.seq` → `R.seq` | Counted as gaps between windows. It must go up by 1 for each sent window. |
| `ATS1` → `T` at 1 Hz | TX alive (window 2 s) and the config ACK (`cfg_id`). |
| `R`, `P` or `T` in the last 2 s | TX alive. |
| Any serial line in the last 2 s | RX alive. |
| `R.bssid`, `R.ch`, `T.link_rssi` | Point summary: BSSID, channel, relay health. `link_rssi` is never plotted. |

Router loss is estimated from a 102.4 ms beacon interval. The host needs no extra
field for this. It only needs the window rate to stay 4/s.

---

## 2. TX changes (`firmware/airtrace_tx/airtrace_tx.ino`)

### 2.1 Fix the compile error — `channelApplied` is used before it is declared

`enterSearch()` sets `channelApplied = false;`, but
`static bool channelApplied = false;` is declared **after** that function. The
sketch does not compile as it stands. Move the declaration above
`enterSearch()`:

```cpp
static bool channelApplied = false;

static void enterSearch() {
  ...
```

This must be fixed before any other change can be flashed.

### 2.2 Send router windows when the target is `ALL`

Today the TX sends no `ATB1` at all when the target BSSID is `ALL`:

```cpp
if (!targetAll) sendRouterWindow(now, count, meanX10, lo8, hi8);
```

Remove that guard. With `ALL` there is no target to count, so send a window with
`count = 0` every 250 ms:

```cpp
sendRouterWindow(now, targetAll ? 0 : count, meanX10, lo8, hi8);
```

Why: the host uses `R` as the liveness signal in ROUTER mode and shows "Router
not heard at this spot". With no windows the app cannot tell "TX on, nothing
heard" from "TX off".

### 2.3 Print the TX counters on USB (`S,TX`)

The contract (`docs/PROTOCOL.md` §1) lists
`S,TX,<ms>,<sent_ok>,<failed>,<seq>`, and the host parses it into the
transmitter panel. The sketch never prints it. Add a 5 s print in `loop()`:

```cpp
#define TX_STATS_INTERVAL_MS 5000
static uint32_t previousTxStats = 0;
...
if ((uint32_t)(now - previousTxStats) >= TX_STATS_INTERVAL_MS) {
  previousTxStats = now;
  Serial.printf("S,TX,%lu,%lu,%lu,%lu\n", (unsigned long)now,
                (unsigned long)packetsSent, (unsigned long)packetsFailed,
                (unsigned long)seqNumber);
}
```

A TX on a power bank has no serial link, so this line only appears on the bench.
That is correct. The RX does not relay it.

### 2.4 Keep the sequence numbers that the host trusts

Do not change these:

* `ATX1.seq` goes up by 1 for each measurement packet. Reset it **only** at boot.
  A mode change, a re-lock or a channel hop must not reset it, because the host
  reads a backwards jump as a reboot.
* `ATB1.seq` goes up by 1 for each sent window, zero-count windows included.
* `ATS1` stays at 1 Hz in `SEARCH` and in `LOCKED`. Do not send it only when
  locked: the app shows "TX searching" from this line.

### 2.5 Bump the firmware version

Change `FW_VERSION` from `"4.0.0"` to `"4.1.0"`. `HELLO` shows it in the app, so
the bench can confirm which build is flashed.

---

## 3. RX changes (`firmware/airtrace_rx/airtrace_rx.ino`)

### 3.1 Make `HELLO` faster than the liveness window

The host treats the RX as online if **any** line arrived in the last 2.0 s. The
RX prints `HELLO` every 2000 ms, exactly the window, so its state can flap
between ONLINE and STALE when the TX is off. Change:

```cpp
#define HELLO_INTERVAL_MS 1000
```

`HELLO` also prints `CFG,RX`, so this adds one short line per second. It does not
touch ESP-NOW reception.

### 3.2 Forward every TX packet type, unchanged

Keep this behaviour, which the host needs:

* Every `ATB1` becomes one `R` line, `count = 0` included. Do not filter zero
  windows.
* Every `ATS1` becomes one `T` line at once. This is the 2 s TX heartbeat and the
  config ACK.
* `S,RX` stays at 5 s with 7 fields. It is a counter line, not the heartbeat.

### 3.3 Keep the scan contract

* `A,<bssid>,<ch>,<rssi>,<ssid>`: the SSID is the rest of the line. It may be
  empty, and it may contain commas.
* The ESP32 radio is 2.4 GHz only. Do not add 5 GHz handling. The app hides
  5 GHz networks in the router picker.

---

## 4. Compatibility

* No serial line format changes. A v3 TX (`ATX1` only) still maps in LINK mode.
* A v3 RX ignores `ATB1`/`ATS1` and still maps a v4 TX.
* If the boards keep the current `4.0.0` build, the app still works: it falls
  back to the device packet counters for loss, but TX liveness in ROUTER mode
  with `BSSID,ALL` stays unknown, and router loss stays an estimate.

---

## 5. Acceptance checks (on hardware)

No board was available, so none of these were run.

1. Flash both boards with `4.1.0`. The app shows firmware `4.1.0` for RX and TX.
2. `MODE,LINK`, `CH,6`, `BSSID,ALL`: the app shows LINK samples and a loss
   percentage with basis "link sequence numbers".
3. Unplug the TX for 5 s and plug it in again: the loss must not jump by a huge
   number. The host starts a new run at the backwards sequence jump.
4. `MODE,ROUTER`, `CH,6`, `BSSID,<ap>`: 4 `R` lines per second, `count` above
   zero near the AP. Walk out of range: `count = 0` and "Router not heard at this
   spot".
5. `BSSID,ALL` in ROUTER mode: `R` lines still arrive with `count = 0`. The app
   shows the TX as alive.
6. Record one point for 8 s. The summary shows mean, min, max, samples, loss,
   loss %, channel, BSSID, source type, TX alive and RX alive.
7. On the TX bench serial: `S,TX` appears every 5 s.
8. Pull the RX USB cable during a recording. Nothing is saved and the app says
   so.

---

## 6. Not verified

* The sketches were not compiled. The `channelApplied` order error was found by
  reading the source.
* No board, so every timing assumption (250 ms window, 1 Hz status, 2 s
  liveness) is untested on hardware.
* Whether the RX `HELLO` at 1 s disturbs ESP-NOW reception was not measured.
