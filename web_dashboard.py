#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Flask dashboard cho he thong bai do xe thong minh.

API:
    start_web_server(plate_system=None, host='0.0.0.0', port=5000)
    update_web_state(**kwargs)
    format_ts(timestamp)
"""

import copy
import threading
import time
from datetime import datetime

import cv2
import numpy as np
from flask import Flask, Response, jsonify, render_template
from config import ROI_REFERENCE_WIDTH, ROI_REFERENCE_HEIGHT, FEE_PER_HOUR

app = Flask(__name__, template_folder="templates")

_state_lock = threading.RLock()
_plate_system_lock = threading.RLock()
_plate_system_ref = None
_server_thread = None
_server_started = False
_control_lock = threading.RLock()
_on_start = None
_on_stop = None
_status_provider = None

_web_state = {
    "occupied_count": 0,
    "total_slots": 4,
    "slot_names": ["P1", "P2", "P3", "P4"],
    "slots": [False, False, False, False],
    "entry_plate": "",
    "entry_rfid": "",
    "exit_plate": "",
    "exit_rfid": "",
    "last_entry_time": "",
    "last_exit_time": "",
    "last_duration": "",
    "last_fee": "0 VND",
    "exit_slot": "",
    "receipt_plate": "",
    "receipt_rfid": "",
    "receipt_slot": "",
    "receipt_entry_time": "",
    "receipt_exit_time": "",
    "receipt_duration": "",
    "receipt_fee": "0 VND",
    "is_exiting": False,
    "fee_per_hour": int(FEE_PER_HOUR),
    "system_status": "Dashboard san sang",
    "controller_status": "STOPPED",
    "controller_running": False,
    "controller_error": "",
}


def update_web_state(**kwargs):
    """Cap nhat du lieu dashboard an toan giua main loop va Flask threads."""
    allowed = set(_web_state)
    clean = {key: value for key, value in kwargs.items() if key in allowed}
    with _state_lock:
        _web_state.update(clean)


def format_ts(ts):
    """Dinh dang Unix timestamp theo gio dia phuong cua Raspberry Pi."""
    if ts in (None, ""):
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%H:%M:%S - %d/%m/%Y")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _make_blank_jpeg(width=480, height=320, color=(30, 35, 42), message="Dang cho hinh anh"):
    image = np.full((height, width, 3), color, dtype=np.uint8)
    cv2.putText(
        image, message, (18, height // 2), cv2.FONT_HERSHEY_SIMPLEX,
        0.65, (235, 235, 235), 2, cv2.LINE_AA,
    )
    ok, buffer = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 78])
    return buffer.tobytes() if ok else b""


_BLANK_CAM = _make_blank_jpeg()
_BLANK_PLATE = _make_blank_jpeg(480, 180, (245, 245, 245), "Chua co vung bien so")


def _get_gate_frame(gate, kind="frame"):
    """Lay frame camera hoac anh debug/crop tu PlateRecognitionSystem."""
    with _plate_system_lock:
        plate_system = _plate_system_ref

    if plate_system is None or gate not in ("VAO", "RA"):
        return None

    try:
        if kind == "crop":
            state = plate_system.states.get(gate, {})
            debug_image = state.get("debug_strip")
            if debug_image is not None and getattr(debug_image, "size", 0) > 0:
                return debug_image.copy()

        camera = plate_system.cameras.get(gate)
        if camera is None:
            return None

        frame, _frame_time = camera.get_frame()
        if frame is None or getattr(frame, "size", 0) == 0:
            return None

        if kind == "crop":
            roi = plate_system.config.get(gate, {}).get("roi")
            if roi and len(roi) == 4:
                x1, y1, x2, y2 = roi
                height, width = frame.shape[:2]
                ref_w = max(1, int(ROI_REFERENCE_WIDTH))
                ref_h = max(1, int(ROI_REFERENCE_HEIGHT))
                sx = width / float(ref_w)
                sy = height / float(ref_h)
                x1, x2 = int(x1 * sx), int(x2 * sx)
                y1, y2 = int(y1 * sy), int(y2 * sy)
                x1 = max(0, min(width - 1, x1))
                x2 = max(x1 + 1, min(width, x2))
                y1 = max(0, min(height - 1, y1))
                y2 = max(y1 + 1, min(height, y2))
                crop = frame[y1:y2, x1:x2]
                if crop.size:
                    return crop
        return frame
    except Exception:
        return None


def _encode_frame(image, fallback, quality=75):
    if image is None or getattr(image, "size", 0) == 0:
        return fallback
    try:
        if len(image.shape) == 2:
            image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        ok, buffer = cv2.imencode(
            ".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), quality]
        )
        return buffer.tobytes() if ok else fallback
    except Exception:
        return fallback


def _mjpeg_generator(gate, kind="frame"):
    fallback = _BLANK_CAM if kind == "frame" else _BLANK_PLATE
    while True:
        image = _get_gate_frame(gate, kind)
        frame_bytes = _encode_frame(image, fallback)
        yield (
            b"--frame\r\n"
            b"Content-Type: image/jpeg\r\n"
            b"Cache-Control: no-cache\r\n\r\n" + frame_bytes + b"\r\n"
        )
        time.sleep(0.10)


@app.route("/")
def index():
    return render_template("index.html")


def _money_text(value):
    return "{:,} VND".format(max(0, int(value or 0))).replace(",", ".")


@app.route("/api/status")
def api_status():
    with _state_lock:
        data = copy.deepcopy(_web_state)
    with _control_lock:
        provider = _status_provider
    if provider is not None:
        try:
            data.update(provider())
        except Exception as exc:
            data["controller_error"] = str(exc)

    total_slots = max(1, int(data.get("total_slots", 4) or 4))
    raw_slots = list(data.get("slots") or [])
    normalized_slots = [
        bool(raw_slots[i]) if i < len(raw_slots) else False
        for i in range(total_slots)
    ]
    data["slots"] = normalized_slots
    data["occupied_count"] = sum(1 for item in normalized_slots if item)
    data["free_count"] = total_slots - data["occupied_count"]

    hourly_rate = max(0, int(data.get("fee_per_hour", FEE_PER_HOUR) or 0))
    data["fee_per_hour"] = hourly_rate
    data["fee_per_hour_text"] = _money_text(hourly_rate) + "/gio"
    data["server_time"] = datetime.now().strftime("%H:%M:%S - %d/%m/%Y")
    return jsonify(data)


@app.route("/api/control/start", methods=["POST"])
def api_control_start():
    with _control_lock:
        callback = _on_start
    if callback is None:
        return jsonify({"ok": False, "message": "Chua cau hinh lenh khoi chay"}), 503
    try:
        result = callback()
        status = 200 if result.get("ok") else 409
        return jsonify(result), status
    except Exception as exc:
        return jsonify({"ok": False, "message": str(exc)}), 500


@app.route("/api/control/stop", methods=["POST"])
def api_control_stop():
    with _control_lock:
        callback = _on_stop
    if callback is None:
        return jsonify({"ok": False, "message": "Chua cau hinh lenh dung"}), 503
    try:
        result = callback()
        return jsonify(result), 200
    except Exception as exc:
        return jsonify({"ok": False, "message": str(exc)}), 500


@app.route("/video_feed/<gate>")
def video_feed(gate):
    gate = gate.upper()
    if gate not in ("VAO", "RA"):
        return "Cong camera khong hop le", 404
    return Response(
        _mjpeg_generator(gate, "frame"),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.route("/plate_crop/<gate>")
def plate_crop(gate):
    gate = gate.upper()
    if gate not in ("VAO", "RA"):
        return "Cong camera khong hop le", 404
    return Response(
        _mjpeg_generator(gate, "crop"),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


def set_plate_system(plate_system):
    """Gan/bo doi tuong ANPR dang chay de dashboard lay khung hinh camera."""
    global _plate_system_ref
    with _plate_system_lock:
        _plate_system_ref = plate_system


def start_web_server(
    plate_system=None, host="0.0.0.0", port=5000,
    on_start=None, on_stop=None, status_provider=None,
):
    """Khoi dong Flask nen va dang ky callback dieu khien controller."""
    global _plate_system_ref, _server_thread, _server_started
    global _on_start, _on_stop, _status_provider

    with _plate_system_lock:
        _plate_system_ref = plate_system
    with _control_lock:
        _on_start = on_start
        _on_stop = on_stop
        _status_provider = status_provider

    if _server_started and _server_thread is not None and _server_thread.is_alive():
        print("[WEB] Dashboard da chay tren cong {}".format(port), flush=True)
        return _server_thread

    def run_server():
        app.run(
            host=host,
            port=int(port),
            debug=False,
            use_reloader=False,
            threaded=True,
        )

    _server_thread = threading.Thread(
        target=run_server, name="FLASK-DASHBOARD", daemon=True
    )
    _server_thread.start()
    _server_started = True
    print(
        "[WEB] Dashboard dang chay tai http://<IP-RASPBERRY-PI>:{}".format(port),
        flush=True,
    )
    return _server_thread
