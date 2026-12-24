#include <Arduino.h>
#include <ArduinoJson.h>
#include <ArduinoLog.h>
#include <rtl_433_ESP.h>
#include <math.h>

// ---------------- Settings ----------------
#define SOUND_PIN          32
#define SOUND_SAMPLE_MS    100UL
#define REPORT_INTERVAL    60000UL

#ifndef RF_MODULE_FREQUENCY
#  define RF_MODULE_FREQUENCY 868.35
#endif

#define JSON_MSG_BUFFER 512

char messageBuffer[JSON_MSG_BUFFER];
rtl_433_ESP rf;

// ---------------- Callback hand-off ----------------
// The callback runs from rf.loop() in the same task as handleWeather(),
// so a plain flag is sufficient (no atomics needed).
static char rxBuf[JSON_MSG_BUFFER];
static bool rxReady = false;

// Decoder callback: copy only, no parsing or printing
void rtl_433_Callback(char* message) {
  if (rxReady) return;

  strncpy(rxBuf, message, sizeof(rxBuf) - 1);
  rxBuf[sizeof(rxBuf) - 1] = '\0';

  rxReady = true;
}

// ---------------- 60-second weather aggregation ----------------
static float tempSum = 0;
static uint32_t tempCount = 0;

static uint32_t humSum = 0;
static uint32_t humCount = 0;

static float windSpeedSum = 0;
static uint32_t windSpeedCount = 0;

static float windGustMax = NAN;

// Circular mean of wind direction
static float windSinSum = 0;
static float windCosSum = 0;
static uint32_t windDirCount = 0;

// ---------------- Handle received weather ----------------
static void handleWeather() {
  if (!rxReady) return;

  StaticJsonDocument<768> doc;

  bool ok = !deserializeJson(doc, rxBuf);

  if (ok) {
    const char* model = doc["model"] | "";
    ok = (strncmp(model, "Fineoffset", 10) == 0);
  }

  float tempC     = NAN;
  int   hum       = -1;
  float windAvgMs = NAN;
  float windMaxMs = NAN;
  int   windDir   = -1;

  if (ok) {
    tempC     = doc["temperature_C"] | NAN;
    hum       = doc["humidity"] | -1;
    windAvgMs = doc["wind_avg_m_s"] | NAN;
    windMaxMs = doc["wind_max_m_s"] | NAN;
    windDir   = doc["wind_dir_deg"] | -1;
  }

  // Release the buffer after processing
  rxReady = false;

  if (!ok) return;

  // Temperature aggregation
  if (!isnan(tempC)) {
    tempSum += tempC;
    tempCount++;
  }

  // Humidity aggregation
  if (hum >= 0) {
    humSum += hum;
    humCount++;
  }

  // Average wind speed aggregation
  if (!isnan(windAvgMs)) {
    windSpeedSum += windAvgMs;
    windSpeedCount++;
  }

  // Maximum wind gust aggregation
  if (!isnan(windMaxMs)) {
    if (isnan(windGustMax) || windMaxMs > windGustMax) {
      windGustMax = windMaxMs;
    }
  }

  // Circular mean wind direction aggregation
  if (windDir >= 0 && windDir <= 360) {
    float angleRad = windDir * PI / 180.0f;

    windSinSum += sinf(angleRad);
    windCosSum += cosf(angleRad);
    windDirCount++;
  }
}

// ---------------- Sound sensor ----------------
// SEN0232: dBA = voltage x 50
// LAeq: energy averaging of sound level samples

static double soundEnergySum = 0;
static uint32_t soundCount = 0;
static uint32_t nextSound = 0;

static void sampleSound() {
  uint32_t now = millis();

  if ((int32_t)(now - nextSound) < 0) return;

  nextSound = now + SOUND_SAMPLE_MS;

  uint32_t mv = analogReadMilliVolts(SOUND_PIN);

  // Convert millivolts to dBA
  float dBA = mv * 0.05f;

  // Energy accumulation
  soundEnergySum += pow(10.0, dBA / 10.0);
  soundCount++;
}

// ---------------- Binary encoding ----------------

// Big-endian unsigned 16-bit
static void putU16(uint8_t* buf, uint8_t pos, uint16_t value) {
  buf[pos]     = (value >> 8) & 0xFF;
  buf[pos + 1] = value & 0xFF;
}

// Temperature: signed int16, scaled x10
// 0x8000 reserved for missing data
static uint16_t encodeTemp(float value) {
  if (isnan(value)) return 0x8000;

  int32_t scaled = lroundf(value * 10.0f);

  if (scaled < -32767) scaled = -32767;
  if (scaled > 32767) scaled = 32767;

  return (uint16_t)(int16_t)scaled;
}

// Other measurements: unsigned int16, scaled x10
// 0xFFFF reserved for missing data
static uint16_t encodeValue(float value) {
  if (isnan(value) || value < 0) return 0xFFFF;

  uint32_t scaled = lroundf(value * 10.0f);

  if (scaled > 65534) scaled = 65534;

  return (uint16_t)scaled;
}

// ---------------- 60-second binary report ----------------
static uint32_t lastReport = 0;

static void report() {

  float temperature = NAN;
  float humidity = NAN;
  float windAvg = NAN;
  float windMax = NAN;
  float windDir = NAN;
  float dBA = NAN;

  // Average temperature
  if (tempCount > 0) {
    temperature = tempSum / tempCount;
  }

  // Average humidity
  if (humCount > 0) {
    humidity = (float)humSum / humCount;
  }

  // Average wind speed (m/s)
  if (windSpeedCount > 0) {
    windAvg = (windSpeedSum / windSpeedCount);
  }

  // Maximum wind gust (m/s)
  if (!isnan(windGustMax)) {
    windMax = windGustMax;
  }

  // Circular mean wind direction
  if (windDirCount > 0) {
    windDir = atan2f(windSinSum, windCosSum) * 180.0f / PI;

    if (windDir < 0) windDir += 360.0f;
  }

  // Equivalent continuous sound level (LAeq)
  if (soundCount > 0) {
    dBA = 10.0 * log10(soundEnergySum / soundCount);
  }

  // Build 12-byte measurement payload
  uint8_t payload[12];

  putU16(payload, 0,  encodeTemp(temperature));
  putU16(payload, 2,  encodeValue(humidity));
  putU16(payload, 4,  encodeValue(windAvg));
  putU16(payload, 6,  encodeValue(windMax));
  putU16(payload, 8,  encodeValue(windDir));
  putU16(payload, 10, encodeValue(dBA));

  // Build 14-byte packet
  uint8_t packet[14];

  packet[0] = 0xAA;
  packet[1] = 0x55;

  memcpy(&packet[2], payload, sizeof(payload));

  Serial.write(packet, sizeof(packet));

  // Reset aggregation for next 60-second window
  tempSum = 0;
  tempCount = 0;

  humSum = 0;
  humCount = 0;

  windSpeedSum = 0;
  windSpeedCount = 0;

  windGustMax = NAN;

  windSinSum = 0;
  windCosSum = 0;
  windDirCount = 0;

  soundEnergySum = 0;
  soundCount = 0;
}

// ---------------- Setup ----------------
void setup() {
  Serial.begin(115200);
  delay(1000);

  Log.begin(LOG_LEVEL_SILENT, &Serial);

  analogReadResolution(12);
  analogSetPinAttenuation(SOUND_PIN, ADC_11db);

  rf.initReceiver(RF_MODULE_RECEIVER_GPIO,
                  RF_MODULE_FREQUENCY);

  rf.setCallback(rtl_433_Callback,
                 messageBuffer,
                 JSON_MSG_BUFFER);

  rf.enableReceiver();

  nextSound = millis();
  lastReport = millis();
}

// ---------------- Main loop ----------------
void loop() {
  rf.loop();

  handleWeather();

  sampleSound();

  uint32_t now = millis();

  if (now - lastReport >= REPORT_INTERVAL) {
    lastReport = now;
    report();
  }
}