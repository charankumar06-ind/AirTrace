/*
 * AirTrace RX — ESP32 DevKit V1 (Arduino-ESP32 core 3.x)
 *
 * Receiver plugged into the host computer over USB serial (115200 baud).
 * The ESP-NOW receive callback ONLY pushes valid AirtracePackets to a FreeRTOS
 * queue; loop() formats and emits ASCII lines:
 *   HELLO,RX,<id>,<mac>,<channel>,<baud>,<fw>
 *   P,<seq>,<rssi_dbm>,<tx_ms>,<rx_ms>,<src_mac>
 *   S,RX,<rx_ms>,<packets>,<foreign>,<dropped>
 */

#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include "../common/airtrace_config.h"

#define RX_QUEUE_LENGTH 64

typedef struct {
  uint32_t seq;
  int32_t  rssi_dbm;
  uint32_t tx_ms;
  uint32_t rx_ms;
  uint8_t  src_mac[6];
} RxEvent;

static QueueHandle_t rxQueue = nullptr;
static portMUX_TYPE counterMux = portMUX_INITIALIZER_UNLOCKED;

static uint32_t packetCount = 0;
static volatile uint32_t foreignCount = 0;
static volatile uint32_t droppedCount = 0;

static char rxMacStr[18] = "00:00:00:00:00:00";
static char rxId[16] = "rx-0000";
static uint32_t lastStatusMs = 0;

static void printHello() {
  Serial.printf(
      "HELLO,RX,%s,%s,%u,%lu,%s\n",
      rxId,
      rxMacStr,
      (unsigned)AIRTRACE_WIFI_CHANNEL,
      (unsigned long)AIRTRACE_BAUD,
      AIRTRACE_FW_VERSION);
}

static void printStatus(uint32_t now) {
  uint32_t packetsSnap;
  uint32_t foreignSnap;
  uint32_t droppedSnap;
  portENTER_CRITICAL(&counterMux);
  packetsSnap = packetCount;
  foreignSnap = foreignCount;
  droppedSnap = droppedCount;
  portEXIT_CRITICAL(&counterMux);

  Serial.printf(
      "S,RX,%lu,%lu,%lu,%lu\n",
      (unsigned long)now,
      (unsigned long)packetsSnap,
      (unsigned long)foreignSnap,
      (unsigned long)droppedSnap);
}

static void onEspNowRecv(const esp_now_recv_info_t *info, const uint8_t *data, int len) {
  if (info == nullptr || info->rx_ctrl == nullptr || data == nullptr) {
    return;
  }

  if (len != (int)sizeof(AirtracePacket)) {
    portENTER_CRITICAL(&counterMux);
    foreignCount++;
    portEXIT_CRITICAL(&counterMux);
    return;
  }

  AirtracePacket pkt = {};
  memcpy(&pkt, data, sizeof(pkt));
  if (pkt.magic != AIRTRACE_MAGIC || pkt.version != AIRTRACE_PROTO_VERSION) {
    portENTER_CRITICAL(&counterMux);
    foreignCount++;
    portEXIT_CRITICAL(&counterMux);
    return;
  }

  RxEvent evt = {};
  evt.seq = pkt.seq;
  evt.rssi_dbm = (int32_t)info->rx_ctrl->rssi;
  evt.tx_ms = pkt.tx_ms;
  evt.rx_ms = millis();
  memcpy(evt.src_mac, info->src_addr, sizeof(evt.src_mac));

  if (rxQueue == nullptr || xQueueSend(rxQueue, &evt, 0) != pdTRUE) {
    portENTER_CRITICAL(&counterMux);
    droppedCount++;
    portEXIT_CRITICAL(&counterMux);
  }
}

static void initIds() {
  uint8_t mac[6] = {0};
  esp_wifi_get_mac(WIFI_IF_STA, mac);
  snprintf(rxMacStr, sizeof(rxMacStr), "%02x:%02x:%02x:%02x:%02x:%02x",
           mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
  snprintf(rxId, sizeof(rxId), "rx-%02x%02x", mac[4], mac[5]);
}

void setup() {
  Serial.begin(AIRTRACE_BAUD);
  delay(200);

  rxQueue = xQueueCreate(RX_QUEUE_LENGTH, sizeof(RxEvent));

  WiFi.mode(WIFI_STA);
  WiFi.disconnect(false, true);
  esp_wifi_set_ps(WIFI_PS_NONE);
  esp_wifi_set_channel(AIRTRACE_WIFI_CHANNEL, WIFI_SECOND_CHAN_NONE);

  initIds();

  if (esp_now_init() != ESP_OK) {
    Serial.println("# esp_now_init failed; rebooting");
    delay(1000);
    ESP.restart();
  }
  esp_now_register_recv_cb(onEspNowRecv);

  lastStatusMs = millis();
  printHello();
}

void loop() {
  while (Serial.available() > 0) {
    int ch = Serial.read();
    if (ch == '?') {
      printHello();
    }
  }

  RxEvent evt = {};
  while (rxQueue != nullptr && xQueueReceive(rxQueue, &evt, 0) == pdTRUE) {
    packetCount++;
    char srcMac[18];
    snprintf(srcMac, sizeof(srcMac), "%02x:%02x:%02x:%02x:%02x:%02x",
             evt.src_mac[0], evt.src_mac[1], evt.src_mac[2],
             evt.src_mac[3], evt.src_mac[4], evt.src_mac[5]);

    Serial.printf(
        "P,%lu,%ld,%lu,%lu,%s\n",
        (unsigned long)evt.seq,
        (long)evt.rssi_dbm,
        (unsigned long)evt.tx_ms,
        (unsigned long)evt.rx_ms,
        srcMac);
  }

  uint32_t now = millis();
  if ((uint32_t)(now - lastStatusMs) >= AIRTRACE_STATUS_INTERVAL_MS) {
    lastStatusMs = now;
    printStatus(now);
  }
}
