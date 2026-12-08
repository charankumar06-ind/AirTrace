/*
 * AirTrace TX — ESP32 DevKit V1 (Arduino-ESP32 core 3.x)
 *
 * Fixed transmitter powered by USB or a power bank.
 * Broadcasts a packed AirtracePacket every 20 ms (50 Hz) via ESP-NOW on
 * AIRTRACE_WIFI_CHANNEL and prints HELLO,TX lines on boot, every 5 s, and on '?'.
 */

#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include "../common/airtrace_config.h"

static const uint8_t BROADCAST_MAC[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

static char txMacStr[18] = "00:00:00:00:00:00";
static char txId[16] = "tx-0000";
static uint32_t seqCounter = 0;
static uint32_t lastTxMs = 0;
static uint32_t lastHelloMs = 0;

static void printHello() {
  Serial.printf(
      "HELLO,TX,%s,%s,%u,%lu,%s\n",
      txId,
      txMacStr,
      (unsigned)AIRTRACE_WIFI_CHANNEL,
      (unsigned long)AIRTRACE_BAUD,
      AIRTRACE_FW_VERSION);
}

static void initIds() {
  uint8_t mac[6] = {0};
  esp_wifi_get_mac(WIFI_IF_STA, mac);
  snprintf(txMacStr, sizeof(txMacStr), "%02x:%02x:%02x:%02x:%02x:%02x",
           mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
  snprintf(txId, sizeof(txId), "tx-%02x%02x", mac[4], mac[5]);
}

void setup() {
  Serial.begin(AIRTRACE_BAUD);
  delay(200);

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

  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, BROADCAST_MAC, sizeof(BROADCAST_MAC));
  peer.channel = AIRTRACE_WIFI_CHANNEL;
  peer.encrypt = false;
  if (esp_now_add_peer(&peer) != ESP_OK) {
    Serial.println("# esp_now_add_peer failed; rebooting");
    delay(1000);
    ESP.restart();
  }

  uint32_t now = millis();
  lastTxMs = now;
  lastHelloMs = now;
  printHello();
}

void loop() {
  while (Serial.available() > 0) {
    int ch = Serial.read();
    if (ch == '?') {
      printHello();
    }
  }

  uint32_t now = millis();
  if ((uint32_t)(now - lastTxMs) >= AIRTRACE_TX_INTERVAL_MS) {
    lastTxMs += AIRTRACE_TX_INTERVAL_MS;
    if ((uint32_t)(now - lastTxMs) >= AIRTRACE_TX_INTERVAL_MS * 4U) {
      lastTxMs = now;
    }

    AirtracePacket pkt = {};
    pkt.magic = AIRTRACE_MAGIC;
    pkt.version = AIRTRACE_PROTO_VERSION;
    pkt.seq = ++seqCounter;
    pkt.tx_ms = now;

    esp_now_send(BROADCAST_MAC, reinterpret_cast<const uint8_t *>(&pkt), sizeof(pkt));
  }

  if ((uint32_t)(now - lastHelloMs) >= AIRTRACE_STATUS_INTERVAL_MS) {
    lastHelloMs = now;
    printHello();
  }
}
