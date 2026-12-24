# IoT_Sensor
LoRaWAN IoT monitoring platform using TTN, Next.js, Vercel and Neon PostgreSQL

main.cpp & platformio.ini - ESP32 firmware and other library dependencies

IoT_Sensor-main: contains application server endpoints for TTN webhook/Wifi upload to upload to NEON PostgreSQL & partner API to read from the database

JSPayloadFormatter.js - script to convert byte payload from end node to JSON payload to be forwarded to app server and database

LoRaV2.ino - firmware sketch for Uno R3 to initialize LoRaWAN connection and gas sensor

mancap_ttn.py - py script to run vehicle counting, consolidate readings from both MCUs and forward to Uno for LoRaWAN transmission, as well as local storage of sensor data in microSD card

LoRaWAN_Test_Packets.txt - test packets from TTN to test LoRaWAN transmission performance

SensorRecords_Dataset.csv - Dataset containing sensor readings collected over a period of 5 days in 3am-6am, 7am-3pm & 5pm-1am intervals
