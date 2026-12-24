// Arduino Uno R3 + Cytron LoRa shield (RFM95W)
//
// 1) Reads the Grove air-quality sensor on A0 and sends a 3-byte frame to
//    the Raspberry Pi over USB serial once per second (unchanged protocol):
//      [value high byte][value low byte][status 0..4]
//
// 2) Receives the complete mancap payload from the Pi as ONE ASCII line:
//      ">" + hex digits (even count, 2..64, no spaces) + newline
//    e.g. >010007003C000C000500000001000000FD02A8007C00C90A8C0228019C03
//    and transmits it over LoRaWAN (OTAA, port 1, unconfirmed). The newest
//    payload wins if a newer one arrives before the previous one has been
//    queued. You can test it by typing such a line in the Serial Monitor.
//
// Nothing here blocks: the original delay() calls were removed because
// LMIC needs os_runloop_once() to run continuously for its RX windows.

#include <lmic.h>
#include <hal/hal.h>
#include <SPI.h>
#include <string.h>
#include <stdint.h>
#include "Air_Quality_Sensor.h"

// =================================
// SETTINGS
// =================================

// 1 = print progress text on Serial (join, queue, TX). The Pi's gas reader
// ignores printable text, so this is safe while the Pi is connected, but it
// costs a little loop time. Set to 0 for production.
#define DEBUG_SERIAL 1

#define GAS_PIN        A0
#define GAS_WARMUP_MS  20000UL   // sensor warm-up, now non-blocking
#define GAS_PERIOD_MS  1000UL

#define MAX_PAYLOAD    32        // bytes accepted from the Pi (30 used)
#define LORA_PORT      1
#define MIN_TX_GAP_MS  10000UL   // safety: never queue faster than this

#if DEBUG_SERIAL
  #define DBG(x)   Serial.print(x)
  #define DBGLN(x) Serial.println(x)
#else
  #define DBG(x)
  #define DBGLN(x)
#endif

// =================================
// TTS OTAA CREDENTIALS
// =================================

static const u1_t PROGMEM APPEUI[8] = {
 };

static const u1_t PROGMEM DEVEUI[8] = {

};

static const u1_t PROGMEM APPKEY[16] = {
 };

void os_getArtEui(u1_t* buf) {
  memcpy_P(buf, APPEUI, 8);
}

void os_getDevEui(u1_t* buf) {
  memcpy_P(buf, DEVEUI, 8);
}

void os_getDevKey(u1_t* buf) {
  memcpy_P(buf, APPKEY, 16);
}

// =================================
// RFM95W PIN CONFIGURATION
// =================================

const lmic_pinmap lmic_pins = {
  .nss = 10,
  .rxtx = LMIC_UNUSED_PIN,
  .rst = 7,
  .dio = {2, 5, 6}
};

static osjob_t sendjob;
static osjob_t joinjob;

// =================================
// STATE
// =================================

AirQualitySensor sensor(GAS_PIN);
static bool gasStarted = false;
static uint32_t nextGasMs = 0;

static char rxLine[2 * MAX_PAYLOAD];   // hex characters of the current line
static uint8_t rxPos = 0;
static bool rxActive = false;

static uint8_t pendingBuf[MAX_PAYLOAD];
static uint8_t pendingLen = 0;         // 0 = nothing waiting to be sent

static bool joined = false;
static bool sendScheduled = false;
static bool everQueued = false;
static uint32_t lastQueueMs = 0;

// =================================
// GAS SENSOR -> PI (3-byte frames)
// =================================

static void pollGas() {

  uint32_t now = millis();

  if (!gasStarted) {

    if (now < GAS_WARMUP_MS) return;

    sensor.init();
    gasStarted = true;
    nextGasMs = now;
  }

  if ((int32_t)(now - nextGasMs) < 0) return;

  nextGasMs = now + GAS_PERIOD_MS;

  int quality = sensor.slope();
  uint16_t value = (uint16_t)sensor.getValue();

  uint8_t status = 4;

  if (quality == AirQualitySensor::FORCE_SIGNAL) {
    status = 0;
  } else if (quality == AirQualitySensor::HIGH_POLLUTION) {
    status = 1;
  } else if (quality == AirQualitySensor::LOW_POLLUTION) {
    status = 2;
  } else if (quality == AirQualitySensor::FRESH_AIR) {
    status = 3;
  }

  uint8_t frame[3];

  frame[0] = (value >> 8) & 0xFF;
  frame[1] = value & 0xFF;
  frame[2] = status;

  Serial.write(frame, sizeof(frame));
}

// =================================
// PI -> UNO: HEX LINE PARSER
// =================================

static int8_t hexVal(char c) {

  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;

  return -1;
}

// Called when a full line has been received (rxPos hex characters)
static void handleLine() {

  if (rxPos < 2 || (rxPos & 1) || rxPos > 2 * MAX_PAYLOAD) {
    DBGLN(F("RX rejected: bad length"));
    return;
  }

  uint8_t tmp[MAX_PAYLOAD];
  uint8_t n = rxPos / 2;

  for (uint8_t i = 0; i < n; i++) {

    int8_t hi = hexVal(rxLine[2 * i]);
    int8_t lo = hexVal(rxLine[2 * i + 1]);

    if (hi < 0 || lo < 0) {
      DBGLN(F("RX rejected: non-hex character"));
      return;
    }

    tmp[i] = (uint8_t)((hi << 4) | lo);
  }

  if (pendingLen != 0) {
    DBGLN(F("RX: replacing unsent payload"));
  }

  memcpy(pendingBuf, tmp, n);
  pendingLen = n;

  DBG(F("RX payload bytes: "));
  DBGLN(n);
}

static void pollSerialRx() {

  while (Serial.available() > 0) {

    char c = (char)Serial.read();

    if (c == '>') {
      rxPos = 0;
      rxActive = true;
      continue;
    }

    if (!rxActive) continue;

    if (c == '\n' || c == '\r') {
      handleLine();
      rxActive = false;
      rxPos = 0;
      continue;
    }

    if (rxPos < sizeof(rxLine)) {
      rxLine[rxPos++] = c;
    } else {
      // Too long: discard until the next '>'
      rxActive = false;
      rxPos = 0;
      DBGLN(F("RX rejected: line too long"));
    }
  }
}

// =================================
// LORAWAN SEND
// =================================

void do_send(osjob_t* j) {

  sendScheduled = false;

  if (pendingLen == 0) return;

  if (LMIC.opmode & (OP_TXDATA | OP_TXRXPEND)) {
    DBGLN(F("TX busy, will retry"));
    return;
  }

  // LMIC copies the data, so the buffer is free again right after this call
  LMIC_setTxData2(LORA_PORT, pendingBuf, pendingLen, 0);

  lastQueueMs = millis();
  everQueued = true;

  DBG(F("Uplink queued, bytes: "));
  DBGLN(pendingLen);

  pendingLen = 0;
}

static void trySend() {

  if (pendingLen == 0 || !joined || sendScheduled) return;

  if (LMIC.opmode & (OP_TXDATA | OP_TXRXPEND)) return;

  if (everQueued && (uint32_t)(millis() - lastQueueMs) < MIN_TX_GAP_MS) return;

  sendScheduled = true;
  os_setCallback(&sendjob, do_send);
}

// =================================
// RETRY OTAA JOIN
// =================================

void retryJoin(osjob_t* j) {

  DBGLN(F("Retrying OTAA join"));

  LMIC_startJoining();
}

// =================================
// LMIC EVENT HANDLER
// =================================

void onEvent(ev_t ev) {

  DBG(F("LMIC event: "));
  DBGLN((uint8_t)ev);

  switch (ev) {

    case EV_JOINING:

      joined = false;
      DBGLN(F("Joining TTS"));

      break;

    case EV_JOINED:

      joined = true;

      DBGLN(F("JOIN SUCCESS"));

      // Enable ADR
      LMIC_setAdrMode(1);

      // Disable link check
      LMIC_setLinkCheckMode(0);

      break;

    case EV_JOIN_FAILED:

      joined = false;

      DBGLN(F("JOIN FAILED"));

      os_setTimedCallback(
        &joinjob,
        os_getTime() + sec2osticks(30),
        retryJoin
      );

      break;

    case EV_TXSTART:

      DBGLN(F("Transmitting"));

      break;

    case EV_TXCOMPLETE:

      DBGLN(F("Uplink complete"));

      break;

    default:

      break;
  }
}

// =================================
// SETUP
// =================================

void setup() {

  uint8_t resetCause = MCUSR;

  MCUSR = 0;

  Serial.begin(115200);

  DBGLN(F("BOOT: gas sensor + LoRaWAN bridge"));

#if DEBUG_SERIAL
  Serial.print(F("Reset cause: "));
  Serial.println(resetCause, HEX);
#endif

  os_init();

  LMIC_reset();

  // Enable ADR
  LMIC_setAdrMode(1);

  // Disable link check
  LMIC_setLinkCheckMode(0);

  DBGLN(F("Starting OTAA"));

  LMIC_startJoining();
}

// =================================
// MAIN LOOP
// =================================

void loop() {

  os_runloop_once();

  pollGas();

  pollSerialRx();

  trySend();
}