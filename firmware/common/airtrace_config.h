#ifndef AIRTRACE_CONFIG_H
#define AIRTRACE_CONFIG_H

#include <stdint.h>

/* Single source of truth for channel, baud rate, packet magic, and firmware metadata.
 * Both airtrace_tx.ino and airtrace_rx.ino must be flashed with matching settings.
 */
#define AIRTRACE_WIFI_CHANNEL       6
#define AIRTRACE_TX_INTERVAL_MS     20      /* 50 Hz packet rate */
#define AIRTRACE_STATUS_INTERVAL_MS 5000    /* 5 s HELLO (TX) / S,RX (RX) period */
#define AIRTRACE_BAUD               115200
#define AIRTRACE_MAGIC              0x41545243UL /* "ATRC" */
#define AIRTRACE_PROTO_VERSION      1
#define AIRTRACE_FW_VERSION         "2.0.0"

typedef struct __attribute__((packed)) {
  uint32_t magic;
  uint8_t  version;
  uint32_t seq;
  uint32_t tx_ms;
} AirtracePacket;

#endif /* AIRTRACE_CONFIG_H */
