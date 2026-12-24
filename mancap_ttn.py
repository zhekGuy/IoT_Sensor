#!/usr/bin/env python3
# TTN variant of mancap_arm.py: identical detection, counting, serial
# readers and SQLite storage (same SensorDB file and table), but each
# record is also packed into a 30-byte binary payload, printed, and
# forwarded as one ASCII hex line (">" + hex + newline) to the Arduino
# Uno over its USB serial port. The Uno transmits it to TTN over LoRaWAN.
# The hex payloads are also kept in a separate database, SensorHexDB.
# No HTTP upload.

import os
import sys
from pathlib import Path

# ============================================================
# LOCAL APPLICATION / ARM RUNTIME PATHS
# ============================================================

APP_DIR = Path(__file__).resolve().parent
ARM_ROOT = APP_DIR / "arm_runtime"
ARM_RUNTIME = ARM_ROOT / "dist/runtime/lib/libarm-yolo26n.so.0"
ARM_MODEL = ARM_ROOT / "dist/models/yolo26n-640"
ARM_LIBRARY_DIR = ARM_RUNTIME.parent

# LD_LIBRARY_PATH is read by the dynamic loader at process startup.
# Relaunch once with the local runtime directory added, before importing
# cv2, torch, or arm_yolo26n.
if os.environ.get("MANCAP_ARM_ENV_READY") != "1":
    env = os.environ.copy()
    old_ld = env.get("LD_LIBRARY_PATH", "")
    entries = [p for p in old_ld.split(":") if p]
    if str(ARM_LIBRARY_DIR) not in entries:
        env["LD_LIBRARY_PATH"] = ":".join([str(ARM_LIBRARY_DIR)] + entries)

    # Prevent the Arm example environment from overriding this venv's
    # GUI-enabled system OpenCV.
    env.pop("PYTHONPATH", None)
    env["MANCAP_ARM_ENV_READY"] = "1"
    os.execve(
        sys.executable,
        [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
        env,
    )

# ============================================================
# CPU CONFIGURATION AND IMPORTS
# ============================================================

CPU_THREADS = 4
os.environ["OMP_NUM_THREADS"] = str(CPU_THREADS)
os.environ["OPENBLAS_NUM_THREADS"] = str(CPU_THREADS)

import time
import threading
import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import serial
from collections import Counter
from types import SimpleNamespace

import cv2
import numpy as np
import torch

from flask import Flask, Response
from prometheus_client import Gauge, start_http_server
from ultralytics.engine.results import Boxes
from ultralytics.trackers.byte_tracker import BYTETracker
from arm_yolo26n import DetectorConfig, Yolo26Detector

# ============================================================
# VALIDATE LOCAL FILES
# ============================================================

if not ARM_RUNTIME.is_file():
    raise FileNotFoundError(
        f"Arm runtime library not found: {ARM_RUNTIME}"
    )
if not ARM_MODEL.exists():
    raise FileNotFoundError(
        f"YOLO26n model directory not found: {ARM_MODEL}"
    )

print(f"Application directory: {APP_DIR}", flush=True)
print(f"Arm runtime: {ARM_RUNTIME}", flush=True)
print(f"YOLO26n model: {ARM_MODEL}", flush=True)
print(f"OpenCV: {cv2.__version__} ({cv2.__file__})", flush=True)

# ============================================================
# DETECTOR / TRACKER CONFIGURATION
# ============================================================

DETECTOR_CONFIDENCE = 0.05
DETECTOR_IOU = 0.50
MAX_DETECTIONS = 300
MULTI_LABEL = False

TRACK_HIGH_THRESH = 0.35
TRACK_LOW_THRESH = 0.10
NEW_TRACK_THRESH = 0.35
TRACK_BUFFER = 30
TRACK_MATCH_THRESH = 0.80
TRACK_FUSE_SCORE = True

OBJECT_CLASSES = {
    1: "Bicycle",
    2: "Car",
    3: "Motorcycle",
    5: "Bus",
    7: "Truck",
}
CLASS_IDS = set(OBJECT_CLASSES)


def create_tracker():
    """Create a fresh Ultralytics 8.4.x ByteTrack tracker."""
    args = SimpleNamespace(
        tracker_type="bytetrack",
        track_high_thresh=TRACK_HIGH_THRESH,
        track_low_thresh=TRACK_LOW_THRESH,
        new_track_thresh=NEW_TRACK_THRESH,
        track_buffer=TRACK_BUFFER,
        match_thresh=TRACK_MATCH_THRESH,
        fuse_score=TRACK_FUSE_SCORE,
        mot20=False,
    )
    return BYTETracker(args)


def load_detector():
    config = DetectorConfig(
        confidence=DETECTOR_CONFIDENCE,
        iou=DETECTOR_IOU,
        max_detections=MAX_DETECTIONS,
        multi_label=MULTI_LABEL,
    )
    return Yolo26Detector(
        runtime=str(ARM_RUNTIME),
        model=str(ARM_MODEL),
        config=config,
    )


def arm_detections_to_boxes(detections, frame_shape):
    """Convert Arm detections to Ultralytics [xyxy, conf, cls] Boxes."""
    height, width = frame_shape[:2]
    rows = []
    for det in detections:
        class_id = int(det.class_id)
        if class_id not in CLASS_IDS:
            continue
        x1, y1, x2, y2 = det.box
        rows.append([
            float(x1), float(y1), float(x2), float(y2),
            float(det.confidence), float(class_id),
        ])

    array = (
        np.asarray(rows, dtype=np.float32)
        if rows else np.empty((0, 6), dtype=np.float32)
    )
    return Boxes(torch.from_numpy(array), orig_shape=(height, width))


# ============================================================
# CAMERA CONFIGURATION
# ============================================================

# "picamera" = Camera Module 3; 0 = USB; RTSP URL or video filename
SOURCE = "picamera"

PICAM_SIZE = (1280, 720)
PICAM_FPS = 30
PICAM_FOCUS_MODE = "continuous"  # continuous, manual, auto_lock
PICAM_FOCUS_DISTANCE_M = 2.5

CAPTURE_WIDTH = 1280
CAPTURE_HEIGHT = 720

# ============================================================
# VIDEO RECORDING
# ============================================================

SAVE_VIDEO = None
SAVE_FPS = 10

# ============================================================
# CLASS ORDER (used for the on-screen panel and Prometheus)
# ============================================================

OUTPUT_ORDER = [
    "Car", "Motorcycle", "Bus", "Truck",
    "Bicycle",
]

# ============================================================
# COUNTING LINE CONFIGURATION
# ============================================================

LINE_X_POSITION = 0.3
LINE_MARGIN = 10
DIRECTION_RIGHT = "Right"
DIRECTION_LEFT = "Left"
MIN_TRACK_HITS = 2
MAX_TRACK_AGE_SECONDS = 10

# ============================================================
# DISPLAY CONFIGURATION
# ============================================================

SHOW_DISPLAY = True
SHOW_LABELS = True
FONT_SCALE = 0.45
BOX_THICKNESS = 2

LINE_COLOR = (0, 0, 255)
VEHICLE_COLOR = (0, 255, 0)


# ============================================================
# GRAFANA MONITORING: VIDEO + PROMETHEUS
# ============================================================

GRAFANA_VIDEO_PORT = 8080
PROMETHEUS_PORT = 9101

# Publish every second processed frame to reduce CPU overhead
STREAM_EVERY_N_FRAMES = 2

# Prometheus metrics
METRIC_VEHICLE_COUNT = Gauge(
    "traffic_vehicle_count",
    "Cumulative line-crossing counts",
    ["class"]
)

METRIC_TOTAL_VEHICLES = Gauge(
    "traffic_total_vehicles",
    "Total cumulative vehicle crossings"
)

METRIC_PROCESSING_FPS = Gauge(
    "traffic_processing_fps",
    "End-to-end processing FPS"
)

METRIC_DETECTOR_FPS = Gauge(
    "traffic_detector_fps",
    "YOLO26n detector FPS"
)

METRIC_INFERENCE_MS = Gauge(
    "traffic_inference_ms",
    "YOLO26n inference time in milliseconds"
)

METRIC_ACTIVE_OBJECTS = Gauge(
    "traffic_active_objects",
    "Tracked objects currently visible"
)

METRIC_DIRECTION_COUNT = Gauge(
    "traffic_direction_count",
    "Cumulative line crossings by direction",
    ["direction"]
)

# Flask video server
video_app = Flask(__name__)

latest_jpeg = None
jpeg_lock = threading.Lock()
jpeg_sequence = 0


def publish_frame(frame):
    """Encode and publish an annotated OpenCV frame."""

    global latest_jpeg, jpeg_sequence

    height, width = frame.shape[:2]

    # Reduce stream bandwidth without changing detector resolution
    if width > 960:
        new_height = int(height * 960 / width)

        stream_frame = cv2.resize(
            frame,
            (960, new_height),
            interpolation=cv2.INTER_AREA,
        )
    else:
        stream_frame = frame

    success, encoded = cv2.imencode(
        ".jpg",
        stream_frame,
        [cv2.IMWRITE_JPEG_QUALITY, 70],
    )

    if success:
        with jpeg_lock:
            latest_jpeg = encoded.tobytes()
            jpeg_sequence += 1


@video_app.route("/video_feed")
def video_feed():

    def generate():
        last_sent = -1

        while True:
            with jpeg_lock:
                frame_data = latest_jpeg
                current_sequence = jpeg_sequence

            if frame_data is None or current_sequence == last_sent:
                time.sleep(0.02)
                continue

            last_sent = current_sequence

            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: "
                + str(len(frame_data)).encode()
                + b"\r\n\r\n"
                + frame_data
                + b"\r\n"
            )

    return Response(
        generate(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )


@video_app.route("/health")
def video_health():
    return "YOLO26n video stream running", 200


def update_grafana_metrics(
    counter,
    processing_fps,
    detector_fps,
    detector_ms,
    active_objects,
):
    """Update Prometheus with cumulative counts and live performance."""

    for name in OUTPUT_ORDER:
        METRIC_VEHICLE_COUNT.labels(
            **{"class": name.lower()}
        ).set(counter.totals.get(name, 0))

    METRIC_TOTAL_VEHICLES.set(counter.vehicle_total)

    METRIC_PROCESSING_FPS.set(processing_fps)
    METRIC_DETECTOR_FPS.set(detector_fps)
    METRIC_INFERENCE_MS.set(detector_ms)

    METRIC_ACTIVE_OBJECTS.set(active_objects)

    METRIC_DIRECTION_COUNT.labels(
        direction="right"
    ).set(counter.directions[DIRECTION_RIGHT])

    METRIC_DIRECTION_COUNT.labels(
        direction="left"
    ).set(counter.directions[DIRECTION_LEFT])


def start_grafana_services():

    # Prometheus endpoint, accessible locally
    start_http_server(
        PROMETHEUS_PORT,
        addr="127.0.0.1",
    )

    # MJPEG stream, accessible from your LAN
    server_thread = threading.Thread(
        target=lambda: video_app.run(
            host="0.0.0.0",
            port=GRAFANA_VIDEO_PORT,
            threaded=True,
            use_reloader=False,
        ),
        daemon=True,
    )

    server_thread.start()

    print(
        f"Grafana video: http://<PI-IP>:{GRAFANA_VIDEO_PORT}/video_feed",
        flush=True,
    )

    print(
        f"Prometheus metrics: http://127.0.0.1:{PROMETHEUS_PORT}/metrics",
        flush=True,
    )

torch.set_num_threads(CPU_THREADS)


def gui_available():
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    try:
        cv2.namedWindow("mancap_gui_probe", cv2.WINDOW_NORMAL)
        cv2.destroyWindow("mancap_gui_probe")
        cv2.waitKey(1)
        return True
    except cv2.error as exc:
        print(f"OpenCV GUI unavailable: {exc}", flush=True)
        return False


HAS_DISPLAY = SHOW_DISPLAY and gui_available()
print(f"Display enabled: {HAS_DISPLAY}", flush=True)

# ============================================================
# GENERIC VIDEO SOURCE
# ============================================================


class FrameSource:
    def __init__(self, source):
        self.source = source
        self.is_file = isinstance(source, str) and Path(source).is_file()
        self.is_live = not self.is_file
        self.cap = None
        self.frame = None
        self.sequence = 0
        self.last_sequence = -1
        self.stopped = False
        self.lock = threading.Lock()
        self._open()
        self.thread = None
        if self.is_live:
            self.thread = threading.Thread(target=self._reader, daemon=True)
            self.thread.start()

    def _open(self):
        if self.cap is not None:
            self.cap.release()
        self.cap = cv2.VideoCapture(self.source)
        if not self.cap.isOpened():
            raise RuntimeError(f"Cannot open source: {self.source}")
        if isinstance(self.source, int):
            self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAPTURE_WIDTH)
            self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAPTURE_HEIGHT)
        self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    def _reader(self):
        while not self.stopped:
            ok, frame = self.cap.read()
            if not ok:
                if self.is_file:
                    self.stopped = True
                    break
                time.sleep(0.5)
                try:
                    self._open()
                except Exception as exc:
                    print(f"Video source reconnect warning: {exc}", flush=True)
                    time.sleep(1)
                continue
            with self.lock:
                self.frame = frame
                self.sequence += 1

    def read(self):
        if not self.is_live:
            return self.cap.read()
        with self.lock:
            if self.frame is None or self.sequence == self.last_sequence:
                return True, None
            frame = self.frame.copy()
            self.last_sequence = self.sequence
            return True, frame

    def release(self):
        self.stopped = True
        if self.thread is not None:
            self.thread.join(timeout=2)
        if self.cap is not None:
            self.cap.release()


# ============================================================
# SENSOR COLLECTION + LOCAL SQLITE RECORDS + HEX PAYLOAD
# ============================================================

ESP32_PORT = os.environ.get("ESP32_PORT", "/dev/ttyUSB0")
ARDUINO_PORT = os.environ.get("ARDUINO_PORT", "/dev/ttyACM0")
SERIAL_BAUD = 115200
DB_PATH = str(APP_DIR / "SensorDB")
HEX_DB_PATH = str(APP_DIR / "SensorHexDB")
LOCAL_TZ = ZoneInfo("Asia/Kuala_Lumpur")
TRAFFIC_FIELDS = ("Car", "Motorcycle", "Bus", "Truck", "Bicycle")
ARDUINO_STATUS = {
    0: "FORCE_SIGNAL", 1: "HIGH_POLLUTION", 2: "LOW_POLLUTION",
    3: "FRESH_AIR", 4: "UNKNOWN",
}

STATION_ID = os.environ.get("STATION_ID", "station_001")

# Minimum seconds between payloads forwarded to the Uno (0 = every record).
# TTN community fair-use limits airtime; records skipped here are still
# stored in SQLite but not sent over LoRaWAN.
LORA_MIN_INTERVAL_S = float(os.environ.get("LORA_MIN_INTERVAL_S", "0"))

# Binary payload for TTN (30 bytes, big-endian). Layout:
#   0      version (1)
#   1-2    seq        uint16  SQLite row id mod 65536
#   3-4    window_s   uint16  seconds covered by this record
#   5-14   car, motorcycle, bus, truck, bicycle   5 x uint16
#   15-26  ESP32 payload, 12 bytes exactly as received
#   27-28  gas sensor_value_adc x10, uint16 (0xFFFF = missing)
#   29     gas status_code (0xFF = missing)
PAYLOAD_VERSION = 1
PAYLOAD_LENGTH = 30


def encode_payload(seq, window_s, traffic, esp32_raw, gas):
    """Pack one record into the 30-byte TTN payload; returns hex string."""
    out = bytearray()
    out.append(PAYLOAD_VERSION)
    out += (int(seq) & 0xFFFF).to_bytes(2, "big")
    out += max(0, min(int(window_s), 0xFFFF)).to_bytes(2, "big")
    for name in TRAFFIC_FIELDS:
        count = max(0, min(int(traffic.get(name.lower(), 0)), 0xFFFF))
        out += count.to_bytes(2, "big")
    if len(esp32_raw) != 12:
        raise ValueError("ESP32 payload must be 12 bytes")
    out += bytes(esp32_raw)
    value = gas.get("sensor_value_adc")
    if value is None:
        out += (0xFFFF).to_bytes(2, "big")
    else:
        scaled = max(0, min(int(round(value * 10)), 0xFFFE))
        out += scaled.to_bytes(2, "big")
    code = gas.get("status_code")
    out.append(0xFF if code is None else int(code) & 0xFF)
    if len(out) != PAYLOAD_LENGTH:
        raise ValueError(f"payload length {len(out)} != {PAYLOAD_LENGTH}")
    return out.hex().upper()


class TrafficWindow:
    """New line crossings since the last record. Independent of the
    lifetime counters, so the 'r' reset key cannot affect it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.counts = Counter()

    def add(self, name):
        if name in TRAFFIC_FIELDS:
            with self.lock:
                self.counts[name] += 1

    def take(self):
        with self.lock:
            snap, self.counts = self.counts, Counter()
        return {n.lower(): snap.get(n, 0) for n in TRAFFIC_FIELDS}


TRAFFIC_WINDOW = TrafficWindow()


def decode_esp32(p):
    """Port of the ESP32 JavaScript Decoder (12 bytes, big-endian)."""
    def u16(o):
        return (p[o] << 8) | p[o + 1]

    def meas(o):
        v = u16(o)
        return None if v == 0xFFFF else v / 10

    t = u16(0)
    if t == 0x8000:
        temp = None
    else:
        temp = (t - 65536 if t & 0x8000 else t) / 10
    return {
        "temp_c": temp,
        "humid_percent": meas(2),
        "wind_avg_ms": meas(4),
        "wind_max_ms": meas(6),
        "wind_dir_degree": meas(8),
        "noise_dba": meas(10),
    }


class ESP32SerialReader(threading.Thread):
    """Reads AA 55 + 12 bytes. Calls on_packet(fields, raw12) per packet."""

    def __init__(self, on_packet):
        super().__init__(daemon=True, name="esp32-reader")
        self.on_packet = on_packet
        self.stop_event = threading.Event()

    def run(self):
        while not self.stop_event.is_set():
            ser = None
            try:
                ser = serial.Serial()
                ser.port = ESP32_PORT
                ser.baudrate = SERIAL_BAUD
                ser.timeout = 1
                ser.dtr = False   # avoid resetting the ESP32 on open
                ser.rts = False
                ser.open()
                print(f"ESP32 connected: {ESP32_PORT}", flush=True)
                time.sleep(1)
                ser.reset_input_buffer()
                buf = bytearray()
                while not self.stop_event.is_set():
                    chunk = ser.read(ser.in_waiting or 1)
                    if chunk:
                        buf.extend(chunk)
                    while True:
                        i = buf.find(b"\xAA\x55")
                        if i < 0:
                            del buf[:-1]          # keep a possible lone 0xAA
                            break
                        if len(buf) - i < 14:
                            del buf[:i]
                            break
                        payload = bytes(buf[i + 2:i + 14])
                        del buf[:i + 14]
                        try:
                            self.on_packet(decode_esp32(payload), payload)
                        except Exception as exc:
                            print(f"ESP32 packet handler error: {exc}",
                                  flush=True)
            except (serial.SerialException, OSError) as exc:
                print(f"ESP32 serial warning: {exc}", flush=True)
            finally:
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:
                        pass
            self.stop_event.wait(3)

    def stop(self):
        self.stop_event.set()
        self.join(timeout=3)


class ArduinoSerialReader(threading.Thread):
    """Reads 3-byte frames (uint16 value, status). Collects samples
    until take() is called."""

    def __init__(self):
        super().__init__(daemon=True, name="arduino-reader")
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.samples = []
        self.ser = None                  # set only while the port is ready
        self.write_lock = threading.Lock()

    @staticmethod
    def _valid(b):
        # analogRead is 10-bit (<=1023 -> high byte <=3); status 0..4
        return b[0] <= 3 and b[2] <= 4

    def run(self):
        while not self.stop_event.is_set():
            ser = None
            try:
                ser = serial.Serial(ARDUINO_PORT, SERIAL_BAUD, timeout=1)
                print(f"Arduino connected: {ARDUINO_PORT}", flush=True)
                time.sleep(2)               # Uno resets when opened
                ser.reset_input_buffer()
                buf = bytearray()
                self.ser = ser              # port ready: allow send()
                while not self.stop_event.is_set():
                    chunk = ser.read(ser.in_waiting or 1)
                    if chunk:
                        buf.extend(chunk)
                    while len(buf) >= 3:
                        if self._valid(buf):
                            value = (buf[0] << 8) | buf[1]
                            status = buf[2]
                            del buf[:3]
                            with self.lock:
                                self.samples.append((value, status))
                        else:
                            del buf[:1]     # resync
            except (serial.SerialException, OSError) as exc:
                print(f"Arduino serial warning: {exc}", flush=True)
            finally:
                self.ser = None
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:
                        pass
            self.stop_event.wait(3)

    def send(self, data):
        """Write bytes to the Uno. Returns True if written, False if the
        port is not ready or the write failed. Never blocks the camera
        loop for long and never raises."""
        with self.write_lock:
            ser = self.ser
            if ser is None:
                return False
            try:
                ser.write(data)
                ser.flush()
                return True
            except (serial.SerialException, OSError, ValueError) as exc:
                print(f"Arduino write warning: {exc}", flush=True)
                return False

    def take(self):
        with self.lock:
            samples, self.samples = self.samples, []
        if not samples:
            return {"sensor_value_adc": None, "status_code": None, "status": None}
        values = [s[0] for s in samples]
        code = min(s[1] for s in samples)   # most severe status in window
        return {
            "sensor_value_adc": round(sum(values) / len(values), 1),
            "status_code": code,
            "status": ARDUINO_STATUS.get(code, "UNKNOWN"),
        }

    def stop(self):
        self.stop_event.set()
        self.join(timeout=3)


class RecordStore:
    """SQLite store. uploaded: 0 = pending, 1 = uploaded, 2 = rejected."""

    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS records ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "recorded_at TEXT NOT NULL, "
            "data TEXT NOT NULL)"
        )
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(records)")]
        if "uploaded" not in cols:
            self.db.execute(
                "ALTER TABLE records ADD COLUMN uploaded "
                "INTEGER NOT NULL DEFAULT 0"
            )
        self.db.commit()

    def save(self, record):
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO records (recorded_at, data) VALUES (?, ?)",
                (record["recorded_at"], json.dumps(record)),
            )
            self.db.commit()
            return cur.lastrowid

    def close(self):
        with self.lock:
            self.db.close()


class HexStore:
    """Separate SQLite file for the LoRaWAN payloads. record_id matches
    records.id in SensorDB. uno_sent: 0 = not forwarded, 1 = written to
    the Uno, 2 = skipped (throttle)."""

    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS payloads ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "record_id INTEGER NOT NULL, "
            "recorded_at TEXT NOT NULL, "
            "payload_hex TEXT NOT NULL, "
            "uno_sent INTEGER NOT NULL)"
        )
        self.db.commit()

    def save(self, record_id, recorded_at, payload_hex, uno_sent):
        with self.lock:
            self.db.execute(
                "INSERT INTO payloads "
                "(record_id, recorded_at, payload_hex, uno_sent) "
                "VALUES (?, ?, ?, ?)",
                (record_id, recorded_at, payload_hex, uno_sent),
            )
            self.db.commit()

    def close(self):
        with self.lock:
            self.db.close()


# ============================================================
# RASPBERRY PI CAMERA MODULE 3
# ============================================================


class PiCameraSource:
    def __init__(self):
        from picamera2 import Picamera2
        from libcamera import controls

        self.picam2 = Picamera2()
        self.frame = None
        self.sequence = 0
        self.last_sequence = -1
        self.stopped = False
        self.lock = threading.Lock()

        mode = PICAM_FOCUS_MODE.lower()
        if mode == "manual":
            focus = {
                "AfMode": controls.AfModeEnum.Manual,
                "LensPosition": 1.0 / PICAM_FOCUS_DISTANCE_M,
            }
        else:
            focus = {
                "AfMode": controls.AfModeEnum.Continuous,
                "AfSpeed": controls.AfSpeedEnum.Fast,
            }

        config = self.picam2.create_video_configuration(
            main={"size": PICAM_SIZE, "format": "RGB888"},
            controls={"FrameRate": PICAM_FPS, **focus},
        )
        self.picam2.configure(config)
        self.picam2.start()
        time.sleep(2)

        if mode == "auto_lock":
            try:
                self.picam2.autofocus_cycle()
                lens = self.picam2.capture_metadata().get("LensPosition")
                if lens is not None:
                    self.picam2.set_controls({
                        "AfMode": controls.AfModeEnum.Manual,
                        "LensPosition": lens,
                    })
            except Exception as exc:
                print(f"Autofocus warning: {exc}", flush=True)

        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()

    def _reader(self):
        while not self.stopped:
            try:
                # Matches the previously tested Arm camera example's
                # RGB888 buffer / pixel_format="BGR" convention.
                frame = self.picam2.capture_array()
            except Exception as exc:
                print(f"Camera capture warning: {exc}", flush=True)
                time.sleep(0.1)
                continue
            with self.lock:
                self.frame = frame
                self.sequence += 1

    def read(self):
        with self.lock:
            if self.frame is None or self.sequence == self.last_sequence:
                return True, None
            frame = self.frame.copy()
            self.last_sequence = self.sequence
            return True, frame

    def release(self):
        self.stopped = True
        self.thread.join(timeout=2)
        try:
            self.picam2.stop()
            self.picam2.close()
        except Exception:
            pass


# ============================================================
# LINE COUNTER
# ============================================================


class LineCounter:
    def __init__(self):
        self.last_side = {}
        self.last_seen = {}
        self.hits = {}
        self.class_votes = {}
        self.counted = set()
        self.totals = Counter()
        self.directions = Counter()
        self.frame_no = 0

    def reset(self):
        self.__init__()

    def update(self, track_id, class_name, cx, line_x):
        now = time.monotonic()
        self.last_seen[track_id] = now
        self.hits[track_id] = self.hits.get(track_id, 0) + 1
        votes = self.class_votes.setdefault(track_id, Counter())
        votes[class_name] += 1
        stable_class = votes.most_common(1)[0][0]

        if self.hits[track_id] < MIN_TRACK_HITS:
            return
        if cx < line_x - LINE_MARGIN:
            current_side = -1
        elif cx > line_x + LINE_MARGIN:
            current_side = 1
        else:
            return

        previous_side = self.last_side.get(track_id)
        self.last_side[track_id] = current_side
        if previous_side is None or track_id in self.counted:
            return

        if previous_side == -1 and current_side == 1:
            direction = DIRECTION_RIGHT
        elif previous_side == 1 and current_side == -1:
            direction = DIRECTION_LEFT
        else:
            return

        self.counted.add(track_id)
        self.totals[stable_class] += 1
        TRAFFIC_WINDOW.add(stable_class)
        self.directions[direction] += 1

    def cleanup(self):
        now = time.monotonic()
        stale = [
            tid for tid, last_time in self.last_seen.items()
            if now - last_time > MAX_TRACK_AGE_SECONDS
        ]
        for tid in stale:
            self.last_side.pop(tid, None)
            self.last_seen.pop(tid, None)
            self.hits.pop(tid, None)
            self.class_votes.pop(tid, None)
            self.counted.discard(tid)

    @property
    def total(self):
        return sum(self.totals.values())

    @property
    def vehicle_total(self):
        return sum(
            self.totals.get(name, 0)
            for name in ("Car", "Motorcycle", "Bus", "Truck", "Bicycle")
        )


# ============================================================
# DRAWING / TIMING HELPERS
# ============================================================


def draw_panel(img, lines):
    height = 22 * len(lines) + 12
    width = 330
    cv2.rectangle(img, (8, 8), (8 + width, 8 + height), (0, 0, 0), -1)
    for i, text in enumerate(lines):
        cv2.putText(
            img, text, (16, 28 + i * 22),
            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1,
            cv2.LINE_AA,
        )


def get_track_timing_ms(detection_result):
    timings = getattr(detection_result, "timings", None)
    if timings is None:
        return None
    value = getattr(timings, "inference_ms", None)
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


# ============================================================
# MAIN
# ============================================================


def main():
    detector = load_detector()
    tracker = create_tracker()
    source = None
    writer = None
    counter = LineCounter()

    processing_fps = 0.0
    detector_fps = 0.0
    camera_fps = 0.0
    detector_ms = 0.0
    previous_capture_time = None
    esp32_reader = None
    arduino_reader = None
    store = None
    hex_store = None

    try:
        source = PiCameraSource() if SOURCE == "picamera" else FrameSource(SOURCE)
        start_grafana_services()
        store = RecordStore(DB_PATH)
        hex_store = HexStore(HEX_DB_PATH)

        arduino_reader = ArduinoSerialReader()

        last_record_t = time.monotonic()
        last_forward_t = None

        def on_esp32_packet(esp32_fields, esp32_raw):
            # An ESP32 packet closes the window: attach traffic and Arduino
            # data collected since the previous record, then pack to hex.
            nonlocal last_record_t, last_forward_t
            now_t = time.monotonic()
            window_s = round(now_t - last_record_t)
            last_record_t = now_t

            traffic = TRAFFIC_WINDOW.take()
            gas = arduino_reader.take()
            record = {
                "station_id": STATION_ID,
                "recorded_at": datetime.now(LOCAL_TZ).isoformat(
                    timespec="seconds"),
                **traffic,                 # car, motorcycle, bus, truck, bicycle
                **esp32_fields,            # temp_c, humid_percent, wind_*, noise_dba
                **gas,                     # sensor_value_adc, status_code, status
            }
            row_id = store.save(record)
            print("Record saved:", json.dumps(record), flush=True)
            payload_hex = encode_payload(
                row_id, window_s, traffic, esp32_raw, gas)
            print(f"TTN payload ({PAYLOAD_LENGTH} B, seq {row_id & 0xFFFF}, "
                  f"{window_s} s): {payload_hex}", flush=True)

            uno_sent = 0

            # Forward to the Uno as one line: ">" + hex + newline
            if (LORA_MIN_INTERVAL_S <= 0 or last_forward_t is None
                    or now_t - last_forward_t >= LORA_MIN_INTERVAL_S):
                if arduino_reader.send(f">{payload_hex}\n".encode("ascii")):
                    last_forward_t = now_t
                    uno_sent = 1
                    print("Forwarded to Uno.", flush=True)
                else:
                    print("Uno not ready: payload kept in SQLite only.",
                          flush=True)
            else:
                uno_sent = 2
                print("Not forwarded (LORA_MIN_INTERVAL_S throttle).",
                      flush=True)

            hex_store.save(
                row_id, record["recorded_at"], payload_hex, uno_sent)

        esp32_reader = ESP32SerialReader(on_esp32_packet)
        arduino_reader.start()
        esp32_reader.start()

        print("Arm YOLO26n vehicle detection started.", flush=True)

        while True:
            ok, frame = source.read()
            if not ok:
                break
            if frame is None:
                time.sleep(0.001)
                continue

            capture_time = time.perf_counter()
            if previous_capture_time is not None:
                dt = capture_time - previous_capture_time
                if dt > 0:
                    measured_fps = 1.0 / dt
                    camera_fps = (
                        0.9 * camera_fps + 0.1 * measured_fps
                        if camera_fps else measured_fps
                    )
            previous_capture_time = capture_time
            frame_start = time.perf_counter()

            counter.frame_no += 1
            height, width = frame.shape[:2]
            line_x = int(width * LINE_X_POSITION)

            # Arm YOLO26n inference
            detect_start = time.perf_counter()
            detection_result = detector.detect(frame, pixel_format="BGR")
            detect_elapsed = time.perf_counter() - detect_start
            reported_ms = get_track_timing_ms(detection_result)
            detector_ms = (
                reported_ms if reported_ms is not None
                else detect_elapsed * 1000.0
            )
            if detect_elapsed > 0:
                measured_fps = 1.0 / detect_elapsed
                detector_fps = (
                    0.9 * detector_fps + 0.1 * measured_fps
                    if detector_fps else measured_fps
                )

            # ByteTrack
            boxes = arm_detections_to_boxes(
                detection_result.detections, frame.shape
            )
            tracks = tracker.update(boxes, img=frame)
            display = frame.copy()
            in_frame = Counter()

            # ByteTrack rows: x1,y1,x2,y2,track_id,score,class_id,index
            if tracks is not None and len(tracks) > 0:
                for row in np.asarray(tracks):
                    x1, y1, x2, y2 = map(int, row[:4])
                    track_id = int(row[4])
                    confidence = float(row[5])
                    class_id = int(row[6])
                    name = OBJECT_CLASSES.get(class_id)
                    if name is None:
                        continue

                    in_frame[name] += 1
                    cx = (x1 + x2) // 2
                    cy = (y1 + y2) // 2
                    counter.update(track_id, name, cx, line_x)

                    color = VEHICLE_COLOR

                    cv2.rectangle(
                        display, (x1, y1), (x2, y2),
                        color, BOX_THICKNESS,
                    )
                    cv2.circle(display, (cx, cy), 3, (0, 255, 255), -1)

                    if SHOW_LABELS:
                        label = f"{name} #{track_id} {confidence:.2f}"
                        cv2.putText(
                            display, label, (x1, max(y1 - 5, 15)),
                            cv2.FONT_HERSHEY_SIMPLEX, FONT_SCALE,
                            color, 1, cv2.LINE_AA,
                        )

            counter.cleanup()

            # Counting line and margin
            cv2.line(display, (line_x, 0), (line_x, height), LINE_COLOR, 2)
            cv2.line(
                display, (line_x - LINE_MARGIN, 0),
                (line_x - LINE_MARGIN, height), (0, 180, 255), 1,
            )
            cv2.line(
                display, (line_x + LINE_MARGIN, 0),
                (line_x + LINE_MARGIN, height), (0, 180, 255), 1,
            )

            # FPS calculations
            processing_time = time.perf_counter() - frame_start
            if processing_time > 0:
                measured_fps = 1.0 / processing_time
                processing_fps = (
                    0.9 * processing_fps + 0.1 * measured_fps
                    if processing_fps else measured_fps
                )

            vehicles_in_frame = sum(
                in_frame[name]
                for name in ("Car", "Motorcycle", "Bus", "Truck", "Bicycle")
            )
            panel = [
                f"Processing FPS: {processing_fps:.1f}",
                f"Detector FPS: {detector_fps:.1f}",
                f"Detector time: {detector_ms:.1f} ms",
                f"Camera FPS: {camera_fps:.1f}",
                f"Objects in frame: {sum(in_frame.values())}",
                f"Vehicles in frame: {vehicles_in_frame}",
                f"Total vehicles: {counter.vehicle_total}",
                f"Right: {counter.directions[DIRECTION_RIGHT]}",
                f"Left: {counter.directions[DIRECTION_LEFT]}",
            ]
            for name in OUTPUT_ORDER:
                panel.append(f"{name}: {counter.totals.get(name, 0)}")
            draw_panel(display, panel)

            # Publish every second frame to Grafana
            if counter.frame_no % STREAM_EVERY_N_FRAMES == 0:
                publish_frame(display)

            # Update Grafana / Prometheus metrics
            update_grafana_metrics(
                counter=counter,
                processing_fps=processing_fps,
                detector_fps=detector_fps,
                detector_ms=detector_ms,
                active_objects=sum(in_frame.values()),
            )

            # Optional annotated video recording
            if SAVE_VIDEO:
                if writer is None:
                    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                    writer = cv2.VideoWriter(
                        SAVE_VIDEO, fourcc, SAVE_FPS, (width, height)
                    )
                    if not writer.isOpened():
                        raise RuntimeError("Cannot open video writer")
                writer.write(display)

            # Live display
            if HAS_DISPLAY:
                cv2.imshow(
                    "Raspberry Pi 5 Arm YOLO26n Vehicle Counter",
                    display,
                )
                key = cv2.waitKey(1) & 0xFF
                if key == ord("q"):
                    break
                if key == ord("r"):
                    counter.reset()
                    tracker = create_tracker()
                    print("All counts and tracks reset.", flush=True)

    except KeyboardInterrupt:
        print("\nStopping detection...", flush=True)

    finally:
        if esp32_reader is not None:
            esp32_reader.stop()
        if arduino_reader is not None:
            arduino_reader.stop()
        if store is not None:
            store.close()
        if hex_store is not None:
            hex_store.close()
        if source is not None:
            source.release()
        if writer is not None:
            writer.release()
        if HAS_DISPLAY:
            try:
                cv2.destroyAllWindows()
            except cv2.error:
                pass


if __name__ == "__main__":
    main()
