/*
 * AirTrace TX — ESP32 DevKit V1 (Arduino-ESP32 core 3.x) — firmware v4
 *
 * NOT TESTED ON HARDWARE. See docs/PROTOCOL.md for the full contract and the
 * list of assumptions. Every assumption in this file is marked "ASSUMPTION:".
 *
 * The transmitter runs on a power bank and is carried to each measuring spot.
 * It has no serial connection during a survey: it LEARNS its configuration from
 * the RX's ATC1 config beacon, so the mode, channel and target BSSID always
 * match what the app set.
 *
 *   SEARCH  — hopping channels 1..13 (300 ms each), trying the last good channel
 *             first, listening for ATC1. No measurement packets are sent.
 *   LOCKED  — on the RX's channel, in one of two modes:
 *             LINK   : 50 ATX1 packets/s, measured by the RX (v3 behaviour).
 *             ROUTER : promiscuous beacons of the target BSSID, summarised into
 *                      one ATB1 window every 250 ms (sent even with count 0).
 *
 * 1 Hz ATS1 status in every mode. On USB it also prints:
 *   HELLO,TX,<id>,<mac>,<channel>,<baud>,<fw>
 *   CFG,TX,<state>,<ch>,<mode>,<cfg_id>
 *   S,TX,<ms>,<sent_ok>,<failed>,<seq>
 *
 * Passive only. The only frames this board ever sends are its own ESP-NOW
 * packets. It never joins a network and never injects 802.11 frames.
 */

#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <esp_wifi_types.h>
#include <Preferences.h>
#include <math.h>

// ============================================================ configuration
#define BAUD                  115200
#define FW_VERSION            "4.1.0"
#define PACKET_INTERVAL_MS    20      // 50 packets/s in LINK mode
#define WINDOW_INTERVAL_MS    250     // 4 router windows/s
#define STATUS_INTERVAL_MS    1000    // 1 ATS1/s
#define TX_STATS_INTERVAL_MS  5000    // S,TX bench line on USB
#define HELLO_INTERVAL_MS     2000
#define SEARCH_DWELL_MS       300     // per channel while hopping
#define LOCK_TIMEOUT_MS       5000    // quiet this long -> back to SEARCH
#define TX_ID                 1
#define LED_PIN               2
#define TX_POWER_QDBM         60      // 60 * 0.25 = 15 dBm
// ASSUMPTION: esp_wifi_set_max_tx_power takes quarter-dBm units (60 = 15 dBm).

// Some power banks switch off at low current. Set the bank to "always on" /
// "low current mode", otherwise the TX dies a few seconds after unplugging.

#define MODE_LINK             0
#define MODE_ROUTER           1
#define STATE_SEARCH          0
#define STATE_LOCKED          1

// ============================================================ packet formats
// 32 bytes, magic at byte offset 8 (payload[0..3]), same as v3.
typedef struct __attribute__((packed)) {
  uint32_t seq;
  uint32_t tx_ms;
  uint8_t  payload[24];
} EspNowPacket;

static const uint8_t BROADCAST_MAC[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

// ============================================================ radio state
static Preferences prefs;
static uint8_t  myMac[6] = {0};
static uint8_t  state = STATE_SEARCH;
static uint8_t  mode = MODE_ROUTER;      // ASSUMPTION: ROUTER until the RX says otherwise
static uint8_t  channel = 6;             // replaced by NVS, then by the beacon
static uint8_t  targetBssid[6] = {0, 0, 0, 0, 0, 0};
static bool     targetAll = true;
static uint32_t cfgId = 0;
static uint32_t seqNumber = 0;
static uint32_t windowSeq = 0;
static uint32_t lastBeaconMs = 0;
static uint8_t  lastBeaconChannel = 0;
static uint32_t lastGoodChannel = 6;
static bool     beaconEverHeard = false;
static uint32_t lockAtsMs = 0;

static uint32_t previousHello = 0;
static uint32_t previousStatus = 0;
static uint32_t previousTxStats = 0;
static uint32_t previousWindow = 0;
static uint32_t previousPacket = 0;
static uint32_t searchHopMs = 0;
static uint8_t  searchChannel = 1;

static volatile uint32_t packetsSent = 0;
static volatile uint32_t packetsFailed = 0;
static char lastError[48] = "";

// ============================================================ beacon capture
static portMUX_TYPE accMux = portMUX_INITIALIZER_UNLOCKED;
static volatile uint32_t accCount = 0;
static volatile int32_t  accSum = 0;
static volatile int32_t  accMin = 0;
static volatile int32_t  accMax = 0;
static volatile uint32_t accLastTargetMs = 0;
static volatile bool     accPromiscuousOn = false;

// ============================================================ helpers
static void setError(const char *what) {
  snprintf(lastError, sizeof(lastError), "%s", what);
}

static void macToStr(const uint8_t *m, char *out) {
  sprintf(out, "%02X:%02X:%02X:%02X:%02X:%02X", m[0], m[1], m[2], m[3], m[4], m[5]);
}

static const char *modeName(uint8_t value) {
  return value == MODE_ROUTER ? "ROUTER" : "LINK";
}

static const char *stateName(uint8_t value) {
  return value == STATE_LOCKED ? "LOCKED" : "SEARCH";
}

// ============================================================ printed lines
static void printCfg() {
  Serial.printf("CFG,TX,%s,%u,%s,%lu\n", stateName(state), (unsigned)channel,
                modeName(mode), (unsigned long)cfgId);
}

static void printHello() {
  Serial.printf("HELLO,TX,%d,%02X:%02X:%02X:%02X:%02X:%02X,%u,%d,%s\n", TX_ID, myMac[0],
                myMac[1], myMac[2], myMac[3], myMac[4], myMac[5], (unsigned)channel, BAUD,
                FW_VERSION);
  printCfg();
  if (lastError[0]) Serial.printf("ERR,TX,%s\n", lastError);
}

// ============================================================ LED
// Fast blink = searching, slow blink = locked, a short flash per window that
// actually heard the target router.
static void updateLed(uint32_t now) {
  bool on = false;
  if (state == STATE_SEARCH) {
    on = ((now / 120) % 2) == 0;
  } else {
    on = ((now / 900) % 2) == 0;
  }
  if ((uint32_t)(now - accLastTargetMs) < 40) on = true;  // heard the target
  digitalWrite(LED_PIN, on ? HIGH : LOW);
}

// ============================================================ ESP-NOW
static void onDataSent(
#if ESP_ARDUINO_VERSION >= ESP_ARDUINO_VERSION_VAL(3, 3, 0)
    const wifi_tx_info_t *txInfo,
#else
    const uint8_t *mac,
#endif
    esp_now_send_status_t status) {
  if (status == ESP_NOW_SEND_SUCCESS) packetsSent++;
  else packetsFailed++;
}

static void sendStatus(uint32_t now) {
  EspNowPacket pkt = {};
  memcpy(pkt.payload, "ATS1", 4);
  pkt.payload[4] = mode;
  pkt.payload[5] = state == STATE_LOCKED ? 1 : 0;
  pkt.payload[6] = channel;
  pkt.payload[7] = (uint8_t)TX_POWER_QDBM;
  memcpy(pkt.payload + 12, &cfgId, 4);
  pkt.payload[16] = (uint8_t)TX_ID;
  pkt.tx_ms = now;
  if (esp_now_send(BROADCAST_MAC, (uint8_t *)&pkt, sizeof(pkt)) != ESP_OK) packetsFailed++;
}

static void sendRouterWindow(uint32_t now, uint32_t count, int32_t meanX10, int8_t lo, int8_t hi) {
  EspNowPacket pkt = {};
  uint16_t c16 = (uint16_t)(count > 0xFFFF ? 0xFFFF : count);
  int16_t m16 = (int16_t)meanX10;
  memcpy(pkt.payload, "ATB1", 4);
  memcpy(pkt.payload + 4, &c16, 2);
  memcpy(pkt.payload + 6, &m16, 2);
  pkt.payload[8] = (uint8_t)lo;
  pkt.payload[9] = (uint8_t)hi;
  pkt.payload[10] = channel;
  memcpy(pkt.payload + 11, targetBssid, 6);
  pkt.seq = ++windowSeq;
  pkt.tx_ms = now;
  if (esp_now_send(BROADCAST_MAC, (uint8_t *)&pkt, sizeof(pkt)) != ESP_OK) packetsFailed++;
}

// ============================================================ beacon capture
// Runs in the Wi-Fi task. It must never print and never call esp_now_send:
// it only accumulates into the spinlocked counters that loop() drains.
static void promiscuousRx(void *buf, wifi_promiscuous_pkt_type_t type) {
  if (buf == nullptr) return;
  const wifi_promiscuous_pkt_t *pkt = (const wifi_promiscuous_pkt_t *)buf;
  const uint8_t *frame = pkt->payload;
  if (pkt->rx_ctrl.sig_len < 24) return;

  // 802.11 frame control byte 0: bits 4..7 are the subtype. 0x80 = beacon.
  if ((frame[0] & 0xF0) != 0x80) return;

  // ASSUMPTION: the beacon's BSSID is the transmitter address at bytes 10..15
  // (for a beacon, addr2 and addr3 are both the BSSID).
  if (memcmp(frame + 10, targetBssid, 6) != 0) return;

  int32_t rssi = (int32_t)pkt->rx_ctrl.rssi;
  portENTER_CRITICAL(&accMux);
  if (accCount == 0 || rssi < accMin) accMin = rssi;
  if (accCount == 0 || rssi > accMax) accMax = rssi;
  accSum += rssi;
  accCount++;
  portEXIT_CRITICAL(&accMux);

  accLastTargetMs = millis();
}

// ============================================================ config beacon
static bool parseBeaconMagic(const uint8_t *data) {
  return memcmp(data + 8, "ATC1", 4) == 0;
}

static void onConfigBeacon(const uint8_t *data) {
  uint8_t newMode = data[8 + 4];
  uint8_t newChannel = data[8 + 5];
  bool all = data[8 + 12] != 0;
  uint8_t bssid[6];
  memcpy(bssid, data + 8 + 6, 6);
  uint32_t newCfg = 0;
  memcpy(&newCfg, data + 8 + 16, 4);

  if (newChannel < 1 || newChannel > 13) return;
  lastBeaconChannel = newChannel;

  bool channelChanged = (newChannel != channel) || (state != STATE_LOCKED);
  bool modeChanged = (newMode != mode);
  bool targetChanged = (all != targetAll) || (!all && memcmp(bssid, targetBssid, 6) != 0);

  cfgId = newCfg;
  mode = (newMode == MODE_LINK) ? MODE_LINK : MODE_ROUTER;
  targetAll = all;
  memcpy(targetBssid, bssid, 6);

  if (channelChanged || modeChanged || targetChanged) {
    channel = newChannel;
    lastGoodChannel = channel;
    prefs.putUChar("lastch", lastGoodChannel);
    lockAtsMs = millis();
    // Applying the channel and mode is done in loop(), never in the callback.
  }
}

static void onEspNowRecv(const esp_now_recv_info_t *info, const uint8_t *data, int len) {
  if (info == nullptr || data == nullptr) return;
  if (len != 32) return;
  if (!parseBeaconMagic(data)) return;
  lastBeaconMs = millis();
  beaconEverHeard = true;
  onConfigBeacon(data);
}

// ============================================================ mode switching
static bool channelApplied = false;

static void enterSearch() {
  if (state == STATE_SEARCH) return;
  state = STATE_SEARCH;
  channelApplied = false;
  esp_wifi_set_promiscuous(false);
  accPromiscuousOn = false;
  beaconEverHeard = false;
  searchHopMs = 0;
  printCfg();
}

static void applyLock() {
  // Called from loop(): the callback only records the wanted values.
  if (!channelApplied) {
    esp_wifi_set_channel(channel, WIFI_SECOND_CHAN_NONE);
    channelApplied = true;
  }

  bool wantPromiscuous = (mode == MODE_ROUTER) && !targetAll;
  if (wantPromiscuous && !accPromiscuousOn) {
    // ASSUMPTION: promiscuous mode and ESP-NOW sending coexist on one radio.
    wifi_promiscuous_filter_t filter = {};
    filter.filter_mask = WIFI_PROMIS_FILTER_MASK_MGMT;
    esp_wifi_set_promiscuous_filter(&filter);
    esp_wifi_set_promiscuous_rx_cb(promiscuousRx);
    if (esp_wifi_set_promiscuous(true) == ESP_OK) {
      accPromiscuousOn = true;
    } else {
      setError("promiscuous failed");
    }
  } else if (!wantPromiscuous && accPromiscuousOn) {
    esp_wifi_set_promiscuous(false);
    accPromiscuousOn = false;
  }

  if (state != STATE_LOCKED) {
    state = STATE_LOCKED;
    lockAtsMs = millis();
    printCfg();
  }
}

// ============================================================ setup
void setup() {
  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LED_PIN, LOW);

  Serial.begin(BAUD);
  delay(300);

  WiFi.mode(WIFI_STA);
  WiFi.disconnect(false, true);
  esp_wifi_set_ps(WIFI_PS_NONE);
  esp_wifi_set_max_tx_power(TX_POWER_QDBM);

  esp_wifi_get_mac(WIFI_IF_STA, myMac);

  prefs.begin("airtrace", false);
  lastGoodChannel = prefs.getUChar("lastch", 6);
  if (lastGoodChannel < 1 || lastGoodChannel > 13) lastGoodChannel = 6;
  channel = lastGoodChannel;

  printHello();  // identify before anything else can fail

  esp_wifi_set_channel(channel, WIFI_SECOND_CHAN_NONE);

  esp_err_t e = esp_now_init();
  if (e != ESP_OK) {
    setError("esp_now_init");
  } else {
    esp_now_register_send_cb(onDataSent);
    esp_now_register_recv_cb(onEspNowRecv);

    esp_now_peer_info_t peer = {};
    memcpy(peer.peer_addr, BROADCAST_MAC, 6);
    peer.channel = 0;  // 0 = follow the current channel while hopping
    peer.ifidx = WIFI_IF_STA;
    peer.encrypt = false;
    e = esp_now_add_peer(&peer);
    if (e != ESP_OK) setError("add_peer");

    // Fixed MCS0 in LINK mode so the RX can take CSI (failure is not fatal).
    esp_now_rate_config_t rateConfig = {};
    rateConfig.phymode = WIFI_PHY_MODE_HT20;
    rateConfig.rate = WIFI_PHY_RATE_MCS0_LGI;
    rateConfig.ersu = false;
    rateConfig.dcm = false;
    esp_now_set_peer_rate_config(BROADCAST_MAC, &rateConfig);
  }

  if (!lastError[0]) Serial.println("TX_READY");

  previousHello = previousStatus = previousTxStats = millis();
  previousWindow = previousPacket = searchHopMs = millis();
  searchChannel = lastGoodChannel;
}

// ============================================================ loop
void loop() {
  uint32_t now = millis();

  while (Serial.available() > 0) {
    if (Serial.read() == '?') printHello();
  }

  // -- lock supervision ------------------------------------------------
  if (state == STATE_LOCKED) {
    if (!beaconEverHeard || (uint32_t)(now - lastBeaconMs) > LOCK_TIMEOUT_MS) {
      enterSearch();
    }
  } else {
    // SEARCH: try the last good channel first, then hop 1..13.
    if ((uint32_t)(now - searchHopMs) >= SEARCH_DWELL_MS) {
      searchHopMs = now;
      searchChannel = (uint8_t)(searchChannel >= 13 ? 1 : searchChannel + 1);
      channel = searchChannel;
      channelApplied = false;
      esp_wifi_set_channel(channel, WIFI_SECOND_CHAN_NONE);
      channelApplied = true;
    }
    // A beacon in the last second means the RX is on this channel.
    if (beaconEverHeard && (uint32_t)(now - lastBeaconMs) < 1000) {
      channel = (uint8_t)(lastBeaconChannel > 0 ? lastBeaconChannel : channel);
      channelApplied = false;
      state = STATE_LOCKED;
      lockAtsMs = now;
      printCfg();
    }
  }

  if (state == STATE_LOCKED) applyLock();

  // -- LINK mode: 50 packets/s ----------------------------------------
  if (state == STATE_LOCKED && mode == MODE_LINK) {
    if ((uint32_t)(now - previousPacket) >= PACKET_INTERVAL_MS) {
      previousPacket += PACKET_INTERVAL_MS;
      if ((uint32_t)(now - previousPacket) > 100) previousPacket = now;
      EspNowPacket pkt = {};
      memset(pkt.payload, 0xAA, sizeof(pkt.payload));
      memcpy(pkt.payload, "ATX1", 4);
      pkt.payload[4] = 4;                          // protocol version, ignored by v3 RX
      pkt.payload[5] = channel;                    // channel, ignored by v3 RX
      pkt.payload[6] = (uint8_t)TX_POWER_QDBM;     // tx power, ignored by v3 RX
      pkt.seq = ++seqNumber;
      pkt.tx_ms = now;
      if (esp_now_send(BROADCAST_MAC, (uint8_t *)&pkt, sizeof(pkt)) != ESP_OK) packetsFailed++;
    }
  }

  // -- ROUTER mode: one window per 250 ms, count 0 included -------------
  if (state == STATE_LOCKED && mode == MODE_ROUTER) {
    if ((uint32_t)(now - previousWindow) >= WINDOW_INTERVAL_MS) {
      previousWindow = now;
      uint32_t count;
      int32_t sum;
      int32_t lo;
      int32_t hi;
      portENTER_CRITICAL(&accMux);
      count = accCount;
      sum = accSum;
      lo = accMin;
      hi = accMax;
      accCount = 0;
      accSum = 0;
      accMin = 0;
      accMax = 0;
      portEXIT_CRITICAL(&accMux);

      int32_t meanX10 = 0;
      int8_t lo8 = 0;
      int8_t hi8 = 0;
      if (count > 0) {
        meanX10 = (int32_t)lround((double)sum / (double)count * 10.0);
        lo8 = (int8_t)lo;
        hi8 = (int8_t)hi;
      }
      // The target ALL has no BSSID to count, but the zero-count window still
      // tells the host "TX on, router not heard".
      sendRouterWindow(now, targetAll ? 0 : count, meanX10, lo8, hi8);
    }
  }

  // -- 1 Hz status -----------------------------------------------------
  if ((uint32_t)(now - previousStatus) >= STATUS_INTERVAL_MS) {
    previousStatus = now;
    sendStatus(now);
  }

  // -- USB bench lines -------------------------------------------------
  if ((uint32_t)(now - previousHello) >= HELLO_INTERVAL_MS) {
    previousHello = now;
    printHello();
  }

  if ((uint32_t)(now - previousTxStats) >= TX_STATS_INTERVAL_MS) {
    previousTxStats = now;
    Serial.printf("S,TX,%lu,%lu,%lu,%lu\n", (unsigned long)now,
                  (unsigned long)packetsSent, (unsigned long)packetsFailed,
                  (unsigned long)seqNumber);
  }

  updateLed(now);
  delay(1);
}
