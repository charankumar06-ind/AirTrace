/*
 * AirTrace RX — ESP32 DevKit V1 (Arduino-ESP32 core 3.x) — firmware v4
 *
 * NOT TESTED ON HARDWARE. See docs/PROTOCOL.md for the full contract and the
 * list of assumptions. Every assumption in this file is marked "ASSUMPTION:".
 *
 * The receiver stays on the laptop over USB and is the only board the app talks
 * to. It is the anchor, the command port, the SSID scanner and the receiver of
 * three ESP-NOW packet types (ATX1 measurement, ATS1 TX status, ATB1 router
 * window). It also broadcasts the ATC1 config beacon the TX locks onto.
 *
 * Serial lines (115200, ASCII, one per line):
 *   HELLO,RX,<id>,<mac>,<channel>,<baud>,<fw>
 *   CFG,RX,<mode>,<ch>,<bssid|ALL>,<cfg_id>,<tx_heard>
 *   P,<seq>,<rssi>,<tx_ms>,<rx_ms>,<src_mac>            one ESP-NOW packet (LINK)
 *   R,<seq>,<mean_x10>,<min>,<max>,<count>,<bssid>,<ch>,<tx_ms>,<rx_ms>,<link_rssi>,<src_mac>
 *   T,<rx_ms>,<src_mac>,<tx_id>,<cfg_id>,<ch>,<state>,<mode>,<tx_power_qdbm>,<link_rssi>
 *   C,<rx_ms>,<rssi>,<csi_len>,<src_mac>                every 10th CSI sample
 *   S,RX,<rx_ms>,<packets>,<csi>,<foreign>,<dropped>    every 5 s
 *   A,<bssid>,<ch>,<rssi>,<ssid>                        one scan result
 *   ACK,<CMD>,<value> / ERR,RX,<what>
 *
 * Commands: ?  MODE,LINK|ROUTER  CH,<1-13>  BSSID,<mac|ALL>  SCAN  STATUS
 *
 * Passive only: never joins a network, never injects frames beyond this board's
 * own ESP-NOW packets, never captures traffic or credentials.
 */

#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <esp_wifi_types.h>
#include <Preferences.h>

// ============================================================ configuration
#define BAUD                 115200
#define FW_VERSION           "4.1.0"
#define HELLO_INTERVAL_MS    1000    // shorter than the host's 2 s liveness window
#define STATUS_INTERVAL_MS   5000
#define BEACON_INTERVAL_MS   250     // ATC1 config beacon, 4 per second
#define CMD_TIMEOUT_MS       2000    // a half-typed command is discarded
#define LINE_MAX             96      // bounded command buffer
#define DEFAULT_CHANNEL      6       // first boot only; NVS wins afterwards
#define CFG_DEFAULT_ID       1

// Queue: 50 packets/s in LINK mode plus 4 windows/s and 1 status/s. loop()
// drains up to 64 events per pass and the radio ISR drops rather than blocks,
// so 128 entries covers a 2.5 s stall without touching the RSSI path.
#define RX_QUEUE_LENGTH      128

#define ENABLE_CSI           1
// Compile-time only. Off. Reserved for next semester's dataset work; nothing
// in this firmware reads it, and turning it on does not change any line.
#define CSI_RAW              0

#define MODE_LINK            0
#define MODE_ROUTER          1

// ============================================================ packet formats
// Every packet is 32 bytes with a 4-byte magic at byte offset 8, exactly like
// the v3 ATX1 packet, so a v3 receiver ignores the new types and a v4 receiver
// still understands a v3 transmitter.
// ASSUMPTION: payload byte 8 is where the v3 sketches put the magic.
typedef struct __attribute__((packed)) {
  uint32_t seq;
  uint32_t tx_ms;
  uint8_t  payload[24];
} EspNowPacket;

#define KIND_P  0
#define KIND_T  1
#define KIND_R  2

typedef struct {
  uint8_t  kind;
  uint32_t seq;
  uint32_t tx_ms;
  uint32_t rx_ms;
  int32_t  v1, v2, v3, v4, v5;
  int8_t   s1, s2, s3;
  uint8_t  mac[6];
  uint8_t  bssid[6];
} RxEvent;

static QueueHandle_t eventQueue = nullptr;
static portMUX_TYPE counterMux = portMUX_INITIALIZER_UNLOCKED;
static portMUX_TYPE csiMux = portMUX_INITIALIZER_UNLOCKED;

static volatile uint32_t receivedPackets = 0;
static volatile uint32_t foreignPackets = 0;
static volatile uint32_t droppedEvents = 0;
static volatile uint32_t csiPackets = 0;

static volatile int32_t latestCsiRssi = 0;
static volatile int32_t latestCsiLen = 0;
static uint8_t latestCsiMac[6] = {0};
static uint32_t displayedCsi = 0;

// ============================================================ configuration
static Preferences prefs;
static uint8_t  cfgMode = MODE_ROUTER;      // ASSUMPTION: ROUTER is the default
static uint8_t  cfgChannel = DEFAULT_CHANNEL;
static uint8_t  cfgBssid[6] = {0, 0, 0, 0, 0, 0};
static bool     cfgBssidAll = true;
static uint32_t cfgId = CFG_DEFAULT_ID;

static uint8_t myMac[6] = {0};
static char lastError[48] = "";

static uint32_t previousHello = 0;
static uint32_t previousStatus = 0;
static uint32_t previousBeacon = 0;
static uint32_t txHeardMs = 0;
static bool     txHeardEver = false;

static bool     scanRunning = false;
static uint32_t scanStarted = 0;

static char  cmdBuf[LINE_MAX];
static size_t cmdLen = 0;
static uint32_t lastCmdByteMs = 0;

// ============================================================ helpers
static void setError(const char *what) {
  snprintf(lastError, sizeof(lastError), "%s", what);
}

static void macToStr(const uint8_t *m, char *out) {
  sprintf(out, "%02X:%02X:%02X:%02X:%02X:%02X", m[0], m[1], m[2], m[3], m[4], m[5]);
}

static bool parseMac(const char *text, uint8_t *out) {
  unsigned v[6];
  if (sscanf(text, "%2x:%2x:%2x:%2x:%2x:%2x", &v[0], &v[1], &v[2], &v[3], &v[4], &v[5]) == 6) {
    for (int i = 0; i < 6; i++) out[i] = (uint8_t)v[i];
    return true;
  }
  if (sscanf(text, "%2x-%2x-%2x-%2x-%2x-%2x", &v[0], &v[1], &v[2], &v[3], &v[4], &v[5]) == 6) {
    for (int i = 0; i < 6; i++) out[i] = (uint8_t)v[i];
    return true;
  }
  return false;
}

static const char *modeName(uint8_t mode) {
  return mode == MODE_ROUTER ? "ROUTER" : "LINK";
}

// ============================================================ NVS
static void loadConfig() {
  prefs.begin("airtrace", false);
  cfgMode = prefs.getUChar("mode", MODE_ROUTER);
  cfgChannel = prefs.getUChar("ch", DEFAULT_CHANNEL);
  cfgId = prefs.getUInt("cfg", CFG_DEFAULT_ID);
  cfgBssidAll = prefs.getBool("all", true);
  size_t got = prefs.getBytes("bssid", cfgBssid, 6);
  if (got != 6) cfgBssidAll = true;
  if (cfgChannel < 1 || cfgChannel > 13) cfgChannel = DEFAULT_CHANNEL;
  if (cfgMode != MODE_LINK && cfgMode != MODE_ROUTER) cfgMode = MODE_ROUTER;
  if (cfgId == 0) cfgId = CFG_DEFAULT_ID;
}

static void saveConfig() {
  prefs.putUChar("mode", cfgMode);
  prefs.putUChar("ch", cfgChannel);
  prefs.putUInt("cfg", cfgId);
  prefs.putBool("all", cfgBssidAll);
  prefs.putBytes("bssid", cfgBssid, 6);
}

// ============================================================ printed lines
static void printCfg() {
  char bssid[18] = "ALL";
  if (!cfgBssidAll) macToStr(cfgBssid, bssid);
  bool heard = txHeardEver && (uint32_t)(millis() - txHeardMs) < 6000;
  Serial.printf("CFG,RX,%s,%u,%s,%lu,%d\n", modeName(cfgMode), (unsigned)cfgChannel,
                bssid, (unsigned long)cfgId, heard ? 1 : 0);
}

static void printHello() {
  char mac[18];
  macToStr(myMac, mac);
  Serial.printf("HELLO,RX,0,%s,%u,%d,%s\n", mac, (unsigned)cfgChannel, BAUD, FW_VERSION);
  printCfg();
  if (lastError[0]) {
    Serial.printf("ERR,RX,%s\n", lastError);
  }
}

// ============================================================ ESP-NOW receive
static void onDataReceive(const esp_now_recv_info_t *recvInfo, const uint8_t *data, int len) {
  if (recvInfo == nullptr || recvInfo->rx_ctrl == nullptr || data == nullptr) return;
  if (len != 32) {
    portENTER_CRITICAL(&counterMux);
    foreignPackets++;
    portEXIT_CRITICAL(&counterMux);
    return;
  }

  const uint8_t *magic = data + 8;
  RxEvent ev = {};
  ev.rx_ms = millis();
  memcpy(ev.mac, recvInfo->src_addr, 6);
  int32_t rssi = (int32_t)recvInfo->rx_ctrl->rssi;

  if (memcmp(magic, "ATX1", 4) == 0) {
    uint32_t seq = 0, txMs = 0;
    memcpy(&seq, data, 4);
    memcpy(&txMs, data + 4, 4);
    ev.kind = KIND_P;
    ev.seq = seq;
    ev.tx_ms = txMs;
    ev.v1 = rssi;
  } else if (memcmp(magic, "ATS1", 4) == 0) {
    // payload: magic(4) mode(1) state(1) channel(1) power_qdbm(1) cfg_id(4) tx_id(1)
    const uint8_t *p = data + 8;
    ev.kind = KIND_T;
    ev.v1 = rssi;                 // link_rssi
    ev.v2 = p[4];                 // mode
    ev.v3 = p[5];                 // state: 0 SEARCH, 1 LOCKED
    ev.v4 = p[6];                 // channel
    ev.v5 = p[7];                 // tx power, quarter dBm
    uint32_t cfg = 0;
    memcpy(&cfg, p + 12, 4);      // cfg_id lives at payload offset 12
    ev.seq = cfg;
    ev.s1 = (int8_t)p[16];        // tx_id
  } else if (memcmp(magic, "ATB1", 4) == 0) {
    // payload: magic(4) count(2) mean_x10(2) min(1) max(1) channel(1) bssid(6)
    const uint8_t *p = data + 8;
    uint16_t count = 0;
    int16_t meanX10 = 0;
    memcpy(&count, p + 4, 2);
    memcpy(&meanX10, p + 6, 2);
    uint32_t seq = 0, txMs = 0;
    memcpy(&seq, data, 4);
    memcpy(&txMs, data + 4, 4);
    ev.kind = KIND_R;
    ev.seq = seq;
    ev.tx_ms = txMs;
    ev.v1 = meanX10;
    ev.v2 = count;
    ev.v4 = rssi;                 // link_rssi: relay health, never plotted
    ev.s1 = (int8_t)p[8];
    ev.s2 = (int8_t)p[9];
    ev.v3 = p[10];
    memcpy(ev.bssid, p + 11, 6);
  } else {
    portENTER_CRITICAL(&counterMux);
    foreignPackets++;
    portEXIT_CRITICAL(&counterMux);
    return;
  }

  if (ev.kind == KIND_P) {
    portENTER_CRITICAL(&counterMux);
    receivedPackets++;
    portEXIT_CRITICAL(&counterMux);
  }

  if (eventQueue == nullptr || xQueueSend(eventQueue, &ev, 0) != pdTRUE) {
    portENTER_CRITICAL(&counterMux);
    droppedEvents++;
    portEXIT_CRITICAL(&counterMux);
  }
}

#if ENABLE_CSI
static void onCSIReceive(void *ctx, wifi_csi_info_t *info) {
  if (info == nullptr || info->buf == nullptr) return;
  portENTER_CRITICAL(&csiMux);
  csiPackets++;
  latestCsiRssi = info->rx_ctrl.rssi;
  latestCsiLen = info->len;
  memcpy(latestCsiMac, info->mac, 6);
  portEXIT_CRITICAL(&csiMux);
}
#endif

// ============================================================ config beacon
static void sendConfigBeacon() {
  EspNowPacket pkt = {};
  memcpy(pkt.payload, "ATC1", 4);
  pkt.payload[4] = cfgMode;
  pkt.payload[5] = cfgChannel;
  if (cfgBssidAll) {
    memset(pkt.payload + 6, 0, 6);
  } else {
    memcpy(pkt.payload + 6, cfgBssid, 6);
  }
  pkt.payload[12] = cfgBssidAll ? 1 : 0;
  memcpy(pkt.payload + 16, &cfgId, 4);
  const uint8_t broadcast[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};
  esp_now_send(broadcast, (uint8_t *)&pkt, sizeof(pkt));
}

// ============================================================ scan
static void startScan() {
  if (scanRunning) {
    Serial.println("ERR,RX,scan running");
    return;
  }
  scanRunning = true;
  scanStarted = millis();
  WiFi.scanDelete();
  // ASSUMPTION: an asynchronous scan with hidden networks does not stop ESP-NOW
  // reception for longer than the scan itself, and the channel is restored below.
  int16_t started = WiFi.scanNetworks(true, true);
  if (started == WIFI_SCAN_FAILED) {
    scanRunning = false;
    Serial.println("ERR,RX,scan failed to start");
    return;
  }
  Serial.println("ACK,SCAN,start");
}

static void sanitizeSsid(char *text) {
  for (char *c = text; *c; ++c) {
    unsigned char v = (unsigned char)*c;
    if (v < 0x20 || v == 0x7F) *c = '?';
  }
}

static void pollScan() {
  if (!scanRunning) return;
  int16_t found = WiFi.scanComplete();
  if (found == WIFI_SCAN_RUNNING) {
    // ASSUMPTION: 25 s is enough for 13 channels; after that we abandon it.
    if ((uint32_t)(millis() - scanStarted) > 25000) {
      WiFi.scanDelete();
      scanRunning = false;
      esp_wifi_set_channel(cfgChannel, WIFI_SECOND_CHAN_NONE);
      Serial.println("ERR,RX,scan timed out");
    }
    return;
  }
  if (found == WIFI_SCAN_FAILED) {
    scanRunning = false;
    esp_wifi_set_channel(cfgChannel, WIFI_SECOND_CHAN_NONE);
    Serial.println("ERR,RX,scan failed");
    return;
  }

  for (int16_t i = 0; i < found; i++) {
    uint8_t bssid[6] = {0};
    const uint8_t *raw = WiFi.BSSID(i);
    if (raw != nullptr) memcpy(bssid, raw, 6);
    char mac[18];
    macToStr(bssid, mac);
    char ssid[36];
    String name = WiFi.SSID(i);
    strncpy(ssid, name.c_str(), sizeof(ssid) - 1);
    ssid[sizeof(ssid) - 1] = '\0';
    sanitizeSsid(ssid);
    Serial.printf("A,%s,%d,%d,%s\n", mac, (int)WiFi.channel(i), (int)WiFi.RSSI(i), ssid);
  }
  WiFi.scanDelete();
  scanRunning = false;
  // Restore the working channel: a scan hops every channel.
  esp_wifi_set_channel(cfgChannel, WIFI_SECOND_CHAN_NONE);
  Serial.println("ACK,SCAN,done");
}

// ============================================================ commands
static void applyChannel() {
  esp_err_t e = esp_wifi_set_channel(cfgChannel, WIFI_SECOND_CHAN_NONE);
  if (e != ESP_OK) setError("channel");
}

static void handleCommand(char *line) {
  while (*line == ' ') line++;
  if (*line == '\0') return;

  if (*line == '?') {
    printHello();
    return;
  }
  if (strncmp(line, "MODE,", 5) == 0) {
    uint8_t wanted = MODE_ROUTER;
    if (strcasecmp(line + 5, "LINK") == 0) wanted = MODE_LINK;
    else if (strcasecmp(line + 5, "ROUTER") == 0) wanted = MODE_ROUTER;
    else {
      Serial.println("ERR,RX,bad MODE value");
      return;
    }
    if (wanted != cfgMode) {
      cfgMode = wanted;
      cfgId++;
      saveConfig();
      printCfg();
    }
    Serial.printf("ACK,MODE,%s\n", modeName(cfgMode));
    return;
  }
  if (strncmp(line, "CH,", 3) == 0) {
    int channel = atoi(line + 3);
    if (channel < 1 || channel > 13) {
      Serial.println("ERR,RX,bad CH value");
      return;
    }
    if ((uint8_t)channel != cfgChannel) {
      cfgChannel = (uint8_t)channel;
      cfgId++;
      saveConfig();
      applyChannel();
      printCfg();
    }
    Serial.printf("ACK,CH,%u\n", (unsigned)cfgChannel);
    return;
  }
  if (strncmp(line, "BSSID,", 6) == 0) {
    char *value = line + 6;
    if (strcasecmp(value, "ALL") == 0) {
      if (!cfgBssidAll) {
        cfgBssidAll = true;
        cfgId++;
        saveConfig();
        printCfg();
      }
      Serial.println("ACK,BSSID,ALL");
      return;
    }
    uint8_t mac[6];
    if (!parseMac(value, mac)) {
      Serial.println("ERR,RX,bad BSSID value");
      return;
    }
    bool same = !cfgBssidAll && memcmp(mac, cfgBssid, 6) == 0;
    if (!same) {
      memcpy(cfgBssid, mac, 6);
      cfgBssidAll = false;
      cfgId++;
      saveConfig();
      printCfg();
    }
    char out[18];
    macToStr(cfgBssid, out);
    Serial.printf("ACK,BSSID,%s\n", out);
    return;
  }
  if (strcasecmp(line, "SCAN") == 0) {
    startScan();
    return;
  }
  if (strcasecmp(line, "STATUS") == 0) {
    Serial.printf("ACK,STATUS,%s\n", modeName(cfgMode));
    printCfg();
    return;
  }
  Serial.printf("ERR,RX,unknown command %s\n", line);
}

static void readSerialCommands() {
  while (Serial.available() > 0) {
    int ch = Serial.read();
    if ((uint32_t)(millis() - lastCmdByteMs) > CMD_TIMEOUT_MS) cmdLen = 0;
    lastCmdByteMs = millis();

    if (ch == '\r') continue;
    if (ch == '\n') {
      cmdBuf[cmdLen] = '\0';
      if (cmdLen > 0) handleCommand(cmdBuf);
      cmdLen = 0;
      continue;
    }
    if (ch == '?' && cmdLen == 0) {  // bare '?' with no newline identifies us
      printHello();
      continue;
    }
    if (cmdLen >= LINE_MAX - 1) {  // bounded: garbage can never grow it
      cmdLen = 0;
      continue;
    }
    cmdBuf[cmdLen++] = (char)ch;
  }
}

// ============================================================ setup
static void initIds() {
  esp_err_t e = esp_wifi_get_mac(WIFI_IF_STA, myMac);
  if (e != ESP_OK) setError("mac");
}

void setup() {
  Serial.setTxBufferSize(2048);
  Serial.begin(BAUD);
  delay(300);

  eventQueue = xQueueCreate(RX_QUEUE_LENGTH, sizeof(RxEvent));

  WiFi.mode(WIFI_STA);
  WiFi.disconnect(false, true);
  esp_wifi_set_ps(WIFI_PS_NONE);

  initIds();
  loadConfig();
  printHello();  // identify before anything else can fail

  applyChannel();

  esp_err_t e = esp_now_init();
  if (e != ESP_OK) {
    setError("esp_now_init");
  } else {
    e = esp_now_register_recv_cb(onDataReceive);
    if (e != ESP_OK) setError("recv_cb");

    esp_now_peer_info_t peer = {};
    const uint8_t broadcast[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};
    memcpy(peer.peer_addr, broadcast, 6);
    peer.channel = 0;  // 0 = follow the current channel
    peer.ifidx = WIFI_IF_STA;
    peer.encrypt = false;
    e = esp_now_add_peer(&peer);
    if (e != ESP_OK) setError("add_peer");
  }

#if ENABLE_CSI
  wifi_csi_config_t csiConfig = {};
  csiConfig.lltf_en = true;
  csiConfig.htltf_en = true;
  csiConfig.stbc_htltf2_en = true;
  csiConfig.ltf_merge_en = true;
  csiConfig.channel_filter_en = false;
  csiConfig.manu_scale = false;
  csiConfig.shift = false;
  if (esp_wifi_set_csi_config(&csiConfig) != ESP_OK ||
      esp_wifi_set_csi_rx_cb(onCSIReceive, nullptr) != ESP_OK ||
      esp_wifi_set_csi(true) != ESP_OK) {
    Serial.println("CSI: DISABLED");  // not fatal: the map only needs RSSI
  }
#endif

  if (!lastError[0]) Serial.println("RX_READY");

  previousHello = previousStatus = previousBeacon = millis();
}

// ============================================================ loop
static void drainEvents() {
  RxEvent ev;
  int n = 0;
  while (n < 64 && xQueueReceive(eventQueue, &ev, 0) == pdTRUE) {
    char mac[18];
    macToStr(ev.mac, mac);
    switch (ev.kind) {
      case KIND_P:
        Serial.printf("P,%lu,%ld,%lu,%lu,%s\n", (unsigned long)ev.seq, (long)ev.v1,
                      (unsigned long)ev.tx_ms, (unsigned long)ev.rx_ms, mac);
        break;
      case KIND_T:
        txHeardEver = true;
        txHeardMs = ev.rx_ms;
        Serial.printf("T,%lu,%s,%d,%lu,%d,%s,%s,%d,%ld\n", (unsigned long)ev.rx_ms, mac,
                      (int)ev.s1, (unsigned long)ev.seq, (int)ev.v4,
                      ev.v3 == 1 ? "LOCKED" : "SEARCH",
                      ev.v2 == MODE_ROUTER ? "ROUTER" : "LINK", (int)ev.v5, (long)ev.v1);
        break;
      case KIND_R: {
        char bssid[18] = "ALL";
        if (!(ev.bssid[0] == 0 && ev.bssid[1] == 0 && ev.bssid[2] == 0 &&
              ev.bssid[3] == 0 && ev.bssid[4] == 0 && ev.bssid[5] == 0)) {
          macToStr(ev.bssid, bssid);
        }
        Serial.printf("R,%lu,%ld,%d,%d,%ld,%s,%d,%lu,%lu,%ld,%s\n", (unsigned long)ev.seq,
                      (long)ev.v1, (int)ev.s1, (int)ev.s2, (long)ev.v2, bssid, (int)ev.v3,
                      (unsigned long)ev.tx_ms, (unsigned long)ev.rx_ms, (long)ev.v4, mac);
        break;
      }
      default:
        break;
    }
    n++;
  }
}

void loop() {
  readSerialCommands();
  drainEvents();
  pollScan();

  uint32_t now = millis();

#if ENABLE_CSI
  uint32_t csi;
  int32_t rssi;
  int32_t clen;
  uint8_t cmac[6];
  portENTER_CRITICAL(&csiMux);
  csi = csiPackets;
  rssi = latestCsiRssi;
  clen = latestCsiLen;
  memcpy(cmac, latestCsiMac, 6);
  portEXIT_CRITICAL(&csiMux);
  if (csi >= displayedCsi + 10) {
    displayedCsi = csi;
    char mac[18];
    macToStr(cmac, mac);
    Serial.printf("C,%lu,%ld,%ld,%s\n", (unsigned long)now, (long)rssi, (long)clen, mac);
  }
#else
  uint32_t csi = 0;
#endif

  if ((uint32_t)(now - previousBeacon) >= BEACON_INTERVAL_MS) {
    previousBeacon = now;
    sendConfigBeacon();
  }

  if ((uint32_t)(now - previousHello) >= HELLO_INTERVAL_MS) {
    previousHello = now;
    printHello();
  }

  if ((uint32_t)(now - previousStatus) >= STATUS_INTERVAL_MS) {
    previousStatus = now;
    uint32_t packets, foreign, dropped;
    portENTER_CRITICAL(&counterMux);
    packets = receivedPackets;
    foreign = foreignPackets;
    dropped = droppedEvents;
    portEXIT_CRITICAL(&counterMux);
    Serial.printf("S,RX,%lu,%lu,%lu,%lu,%lu\n", (unsigned long)now, (unsigned long)packets,
                  (unsigned long)csi, (unsigned long)foreign, (unsigned long)dropped);
  }

  delay(2);
}
