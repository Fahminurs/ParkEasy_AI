# ============================================================
#  gate_server.py - ParkEasy Web Gate Server
#  Menggantikan main_app.py (Tkinter) dengan FastAPI + WebSocket
#
#  Cara menjalankan:
#      python gate_server.py
#
#  Dependensi tambahan:
#      pip install fastapi uvicorn[standard] websockets
# ============================================================

import asyncio
import base64
import json
import os
import re
import sys
import threading
import time
from datetime import datetime

import cv2
import numpy as np
import serial
import uvicorn
from fastapi import Body, FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from config import (
    SERIAL_PORT, BAUD_RATE, SERIAL_TIMEOUT,
    GATE_ID_MASUK, GATE_ID_KELUAR,
    CAMERA_INDEX_MASUK, CAMERA_INDEX_KELUAR,
    SERVER_HOST, SERVER_PORT
)
from supabase_client import (
    find_vehicle,
    get_latest_session,
    create_session,
    insert_gate_log,
    calculate_bill,
    update_parking_slot,
    update_session_photos,
    update_session_exit,
    is_parking_full
)
from anpr_service import run_anpr_on_image

# â"€â"€ App â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
app = FastAPI(title="ParkEasy Gate Server")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# â"€â"€ Global State â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
ser = None
cap_masuk = None
cap_keluar = None
cap_masuk_lock = threading.Lock()
cap_keluar_lock = threading.Lock()
running = True

def get_cap_lock(gate: str) -> threading.Lock:
    """cv2.VideoCapture.read() tidak aman dipanggil dari >1 thread bersamaan pada objek yang
    sama — lock ini dipakai bersama oleh capture loop, health-check, dan foto darurat."""
    return cap_masuk_lock if gate == "MASUK" else cap_keluar_lock


# ── Buffer frame kamera (dipisah dari thread pool FastAPI) ─────────────────
# PENTING: kalau driver webcam macet (misal setelah kabel USB dicabut-colok
# berkali-kali), cv2.VideoCapture.read()/isOpened() bisa HANG selamanya di level
# driver — Python tidak bisa membatalkan panggilan native yang macet itu.
# Kalau baca kamera dilakukan langsung di endpoint HTTP (yang dijalankan lewat
# thread pool FastAPI), 1 kamera yang macet bisa menghabiskan semua worker thread
# sehingga endpoint LAIN yang tidak berhubungan (/status, /system/reset, dst) ikut
# ngehang. Makanya baca kamera HANYA dilakukan di thread khusus (camera_capture_loop)
# yang berjalan terus di background; endpoint HTTP cuma baca frame terakhir dari
# buffer ini — jadi walau 1 kamera macet total, endpoint lain tetap responsif.
_camera_frame_buffer_lock = threading.Lock()
_camera_last_frame = {"MASUK": None, "KELUAR": None}
_camera_last_frame_ts = {"MASUK": 0.0, "KELUAR": 0.0}
CAMERA_STALE_SECONDS = 5.0  # tidak ada frame baru > 5 detik -> anggap kamera itu mati


def set_latest_frame(gate: str, frame_bytes: bytes | None):
    with _camera_frame_buffer_lock:
        _camera_last_frame[gate] = frame_bytes
        _camera_last_frame_ts[gate] = time.time()


def get_latest_frame(gate: str) -> bytes | None:
    with _camera_frame_buffer_lock:
        if (time.time() - _camera_last_frame_ts[gate]) > CAMERA_STALE_SECONDS:
            return None  # frame terlalu basi, anggap tidak ada stream
        return _camera_last_frame[gate]


def is_camera_fresh(gate: str) -> bool:
    with _camera_frame_buffer_lock:
        return (time.time() - _camera_last_frame_ts[gate]) < CAMERA_STALE_SECONDS

is_processing_masuk = False
is_processing_keluar = False
consecutive_masuk = 0
consecutive_keluar = 0
pending_photos_masuk = {}
pending_photos_keluar = {}
pending_manual_actions = {}
recent_gate_events = {}
recent_gate_events_lock = threading.Lock()

distance_masuk = 0.0
distance_keluar = 0.0

# Status kapasitas parkir yang terakhir dikirim ke ESP32 (untuk LCD gerbang masuk).
# Dipakai supaya UART "STATUS:PARKIR_PENUH/TERSEDIA" hanya dikirim saat statusnya
# benar-benar berubah, bukan berulang setiap kali sensor slot melapor.
parkir_penuh_state = False

# Sensor status yang dikirim ke web
sensor_state = {
    "hcsr04": {"status": "ok", "units": [
        {"name": "Sensor Masuk",  "value": "---", "unit": "cm", "status": "ok"},
        {"name": "Sensor Keluar", "value": "---", "unit": "cm", "status": "ok"},
    ]},
    "lcd": {"status": "ok", "units": [
        {"name": "LCD Masuk",  "value": "Siap", "unit": "", "status": "ok"},
        {"name": "LCD Keluar", "value": "Siap", "unit": "", "status": "ok"},
    ]},
    "buzzer": {"status": "ok", "units": [
        {"name": "Buzzer Masuk",  "value": "Aktif", "unit": "", "status": "ok"},
        {"name": "Buzzer Keluar", "value": "Aktif", "unit": "", "status": "ok"},
    ]},
    "servo": {"status": "ok", "units": [
        {"name": "Servo Masuk",  "value": "Tutup", "unit": "", "status": "ok"},
        {"name": "Servo Keluar", "value": "Tutup", "unit": "", "status": "ok"},
    ]},
    "tca": {"status": "ok", "units": [
        {"name": "VL53L1X - Slot A1", "value": "Terhubung", "unit": "", "status": "ok"},
        {"name": "VL53L1X - Slot A2", "value": "Terhubung", "unit": "", "status": "ok"},
        {"name": "VL53L1X - Slot B1", "value": "Terhubung", "unit": "", "status": "ok"},
    ]},
    "camera": {"status": "ok", "units": [
        {"name": "Kamera Masuk",  "value": "Terhubung", "unit": "", "status": "ok"},
        {"name": "Kamera Keluar", "value": "Terhubung", "unit": "", "status": "ok"},
    ]},
}

FOTO_DIR = r"D:\Website\Park Easy\Back-End\Foto_Parkir_Deteksi"
os.makedirs(FOTO_DIR, exist_ok=True)

# â"€â"€ WebSocket Connection Manager â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
class ConnectionManager:
    def __init__(self):
        self.active: list[WebSocket] = []
        self._lock = asyncio.Lock()

    async def connect(self, ws: WebSocket):
        await ws.accept()
        async with self._lock:
            self.active.append(ws)

    async def disconnect(self, ws: WebSocket):
        async with self._lock:
            if ws in self.active:
                self.active.remove(ws)

    async def broadcast(self, data: dict):
        msg = json.dumps(data, ensure_ascii=False)
        dead = []
        for ws in list(self.active):
            try:
                await ws.send_text(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            await self.disconnect(ws)

manager = ConnectionManager()

# â"€â"€ Event loop helper (broadcast dari thread) â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
_loop: asyncio.AbstractEventLoop | None = None

def broadcast_from_thread(data: dict):
    """Kirim pesan WebSocket dari background thread."""
    if _loop and _loop.is_running():
        asyncio.run_coroutine_threadsafe(manager.broadcast(data), _loop)

def log_broadcast(msg: str, level: str = "info"):
    """Kirim log ke semua web client."""
    timestamp = datetime.now().strftime("%H:%M:%S")
    print(f"[{timestamp}] {msg}")
    broadcast_from_thread({"type": "log", "time": timestamp, "msg": msg, "level": level})

def broadcast_hcsr04():
    broadcast_from_thread({
        "type": "hcsr04",
        "masuk": distance_masuk,
        "keluar": distance_keluar
    })

def broadcast_sensors():
    broadcast_from_thread({"type": "sensors", "data": sensor_state})


def mark_manual_action(gate: str, plate: str):
    """Simpan konteks aksi darurat hingga ESP32 mengirim status selesai."""
    pending_manual_actions[f"{gate}|{plate}"] = time.time()


def consume_manual_action(gate: str, plate: str) -> bool:
    """Ambil dan hapus penanda aksi darurat yang sudah dipicu sebelumnya."""
    return pending_manual_actions.pop(f"{gate}|{plate}", None) is not None


def should_skip_duplicate_gate_event(gate: str, plate: str, window_seconds: int = 5) -> bool:
    """Cegah event selesai yang sama diproses dua kali dalam waktu singkat."""
    now = time.time()
    key = f"{gate}|{plate}"
    with recent_gate_events_lock:
        last_time = recent_gate_events.get(key)
        recent_gate_events[key] = now

        # Bersihkan cache lama agar tidak terus membesar
        expired_keys = [k for k, ts in recent_gate_events.items() if now - ts > 60]
        for expired_key in expired_keys:
            if expired_key != key:
                recent_gate_events.pop(expired_key, None)

    return last_time is not None and (now - last_time) < window_seconds


def encode_frame_to_b64(frame, quality: int = 85) -> str:
    """Encode frame OpenCV menjadi base64 JPEG untuk disimpan sementara."""
    ok, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise RuntimeError('Gagal encode frame JPEG')
    return base64.b64encode(buf.tobytes()).decode('ascii')


def capture_manual_photos(gate: str, plate: str):
    """Ambil foto terkini dari kamera gerbang untuk mode darurat.

    Diambil dari buffer frame terakhir milik camera_capture_loop (BUKAN baca cv2
    langsung) — supaya endpoint /manual/open tidak ikut macet kalau device kamera
    sedang wedge/tidak merespons.
    """
    global pending_photos_masuk, pending_photos_keluar

    frame_bytes = get_latest_frame(gate)
    if frame_bytes is None:
        log_broadcast(f'[WARN] Kamera {gate.lower()} tidak aktif, foto darurat untuk {plate} dilewati.', 'warn')
        return

    frame = cv2.imdecode(np.frombuffer(frame_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)

    if frame is None:
        log_broadcast(f'[WARN] Gagal mengambil foto darurat dari kamera {gate.lower()} untuk {plate}.', 'warn')
        return

    crop_b64 = ''
    proc_b64 = ''

    try:
        anpr_result = run_anpr_on_image(frame)
        plates = anpr_result.get('plates') or []
        if plates:
            best_plate = plates[0]
            crop_b64 = best_plate.get('crop_image') or ''
            proc_b64 = best_plate.get('processed_image') or ''
    except Exception as e:
        log_broadcast(f'[WARN] ANPR darurat gagal untuk {plate}: {e}', 'warn')

    if not crop_b64:
        crop_b64 = encode_frame_to_b64(frame)
    if not proc_b64:
        proc_b64 = crop_b64

    photo_payload = {
        'crop': crop_b64,
        'proc': proc_b64,
    }

    if gate == 'MASUK':
        pending_photos_masuk[plate] = photo_payload
    else:
        pending_photos_keluar[plate] = photo_payload

    log_broadcast(f'[OK] Foto darurat {gate.lower()} untuk {plate} berhasil diambil.', 'ok')


def restart_gate_server_process():
    """Restart proses gate_server.py setelah resource dilepas dengan aman."""
    global running, ser, cap_masuk, cap_keluar
    running = False

    try:
        if ser and ser.is_open:
            ser.close()
    except Exception:
        pass

    try:
        if cap_masuk and cap_masuk.isOpened():
            cap_masuk.release()
    except Exception:
        pass

    try:
        if cap_keluar and cap_keluar.isOpened():
            cap_keluar.release()
    except Exception:
        pass

    time.sleep(1.0)
    python_exe = sys.executable
    script_path = os.path.abspath(__file__)
    os.execv(python_exe, [python_exe, script_path])


# Nama device yang TIDAK BOLEH pernah dipakai jadi kamera gerbang: webcam bawaan
# laptop dan kamera virtual (OBS, dll). Dicek dari nama asli device via DirectShow,
# bukan cuma index — supaya tidak salah buka biarpun index bergeser setelah reboot/replug.
CAMERA_BLOCKED_KEYWORDS = ("integrated", "built-in", "built in", "internal", "virtual")


def list_camera_devices() -> list[tuple[int, str]]:
    """Enumerasi semua device kamera via DirectShow: [(index, nama), ...]."""
    try:
        from pygrabber.dshow_graph import FilterGraph
        return list(enumerate(FilterGraph().get_input_devices()))
    except Exception as e:
        print(f"[WARN] Gagal enumerasi device kamera (pygrabber tidak tersedia?): {e}")
        return []


def get_camera_device_name(camera_index: int) -> str | None:
    for idx, name in list_camera_devices():
        if idx == camera_index:
            return name
    return None


def open_camera(camera_index: int, gate: str = ""):
    """Buka 1 device kamera pada index yang SUDAH ditentukan (tanpa fallback ke index lain,
    karena index lain bisa jadi device yang salah/tidak terkait dan menghasilkan
    stream duplikat atau gambar acak/noise). Frame divalidasi benar-benar bisa dibaca.

    Sebelum dibuka, nama device dicek dulu — kalau ternyata webcam bawaan laptop atau
    kamera virtual (bukan webcam eksternal gerbang), kamera ini DIBLOKIR dan tidak
    pernah dibuka sama sekali, apa pun isi config.py-nya.
    """
    label = gate.lower() or f"index {camera_index}"
    device_name = get_camera_device_name(camera_index)
    if device_name and any(kw in device_name.lower() for kw in CAMERA_BLOCKED_KEYWORDS):
        print(
            f"[ERROR] Kamera {label} (index {camera_index}) = '{device_name}' — ini webcam "
            "bawaan laptop / kamera virtual, BUKAN webcam eksternal gerbang. Dilewati, tidak dibuka."
        )
        return None

    candidate = cv2.VideoCapture(camera_index, cv2.CAP_DSHOW)
    if candidate.isOpened():
        ok_frame, _ = candidate.read()
        if ok_frame:
            return candidate
    candidate.release()
    return None


def set_camera_sensor_status(gate: str, ok: bool):
    """Update sensor_state['camera'] & broadcast hanya jika statusnya berubah."""
    idx = 0 if gate == "MASUK" else 1
    unit = sensor_state["camera"]["units"][idx]
    new_status = "ok" if ok else "error"
    if unit["status"] == new_status:
        return
    unit["status"] = new_status
    unit["value"] = "Terhubung" if ok else "Terputus"
    sensor_state["camera"]["status"] = (
        "ok" if all(u["status"] == "ok" for u in sensor_state["camera"]["units"]) else "error"
    )
    broadcast_sensors()


def restart_camera(gate: str) -> tuple[bool, str]:
    """Release lalu buka ulang VideoCapture 1 kamera saja (tanpa restart ESP32/serial/kamera lain).

    Port USB kamera keluar diketahui sensitif (gampang lepas-sambung sedikit saja), jadi
    reopen dicoba beberapa kali dengan jeda agar Windows sempat mengenali ulang device-nya.

    Returns:
        (berhasil, pesan) — pesan selalu diisi agar bisa ditampilkan ke user.
    """
    global cap_masuk, cap_keluar
    gate = (gate or "").strip().upper()
    if gate not in {"MASUK", "KELUAR"}:
        raise ValueError("Gate tidak valid. Gunakan MASUK atau KELUAR.")

    camera_index = CAMERA_INDEX_MASUK if gate == "MASUK" else CAMERA_INDEX_KELUAR
    lock = get_cap_lock(gate)

    # Pakai timeout, BUKAN `with lock:` — kalau camera_capture_loop sedang macet total
    # di tengah cv2.VideoCapture.read() (device driver wedge), lock itu tidak akan
    # pernah dilepas. Endpoint /camera/restart dipanggil dari request HTTP, jadi kalau
    # sampai nunggu lock tanpa batas waktu, worker thread FastAPI ikut ke-block selamanya
    # dan bisa menghabiskan thread pool (persis masalah yang bikin /system/reset ikut hang).
    if not lock.acquire(timeout=3.0):
        return False, (
            f"Kamera {gate.lower()} sedang macet total (device driver tidak merespons). "
            "Restart gate_server diperlukan untuk memulihkannya."
        )

    try:
        old_cap = cap_masuk if gate == "MASUK" else cap_keluar
        try:
            if old_cap and old_cap.isOpened():
                old_cap.release()
        except Exception:
            pass

        new_cap = None
        attempts = 4
        for attempt in range(attempts):
            time.sleep(0.5)  # jeda agar OS melepas & mengenali ulang device USB
            new_cap = open_camera(camera_index, gate)
            if new_cap:
                break

        if gate == "MASUK":
            cap_masuk = new_cap
        else:
            cap_keluar = new_cap
    finally:
        lock.release()

    set_camera_sensor_status(gate, bool(new_cap))

    if new_cap:
        return True, f"Kamera {gate.lower()} berhasil direfresh."
    return False, (
        f"Kamera {gate.lower()} tidak merespons setelah {attempts}x percobaan. "
        "Cek koneksi kabel USB kamera tersebut."
    )


CAMERA_HEALTHCHECK_INTERVAL = 3.0  # detik, samakan dengan pola reconnect TOF di ESP32
CAMERA_CAPTURE_INTERVAL = 0.033  # ~30 fps


def camera_capture_loop(gate: str):
    """Satu-satunya thread yang boleh memanggil cv2.VideoCapture.read() untuk gate ini.

    Berjalan terus di background, menulis frame JPEG terbaru ke buffer bersama.
    Kalau device driver-nya wedge, HANYA thread ini yang ikut macet — endpoint HTTP
    (stream, /status, /system/reset, dst) tidak pernah menyentuh cv2 secara langsung
    lagi, jadi tidak akan ikut ke-block walau kamera ini benar-benar tidak merespons.
    """
    lock = get_cap_lock(gate)
    while running:
        cap = cap_masuk if gate == "MASUK" else cap_keluar
        frame_bytes = None
        if cap and cap.isOpened():
            try:
                with lock:
                    ret, raw = cap.read()
                if ret:
                    ok, buf = cv2.imencode(".jpg", raw, [cv2.IMWRITE_JPEG_QUALITY, 70])
                    if ok:
                        frame_bytes = buf.tobytes()
            except Exception:
                frame_bytes = None
        if frame_bytes is not None:
            set_latest_frame(gate, frame_bytes)
        time.sleep(CAMERA_CAPTURE_INTERVAL)


def camera_health_loop():
    """Thread background: pantau kesegaran frame tiap kamera (bukan baca cv2 langsung —
    itu tugas camera_capture_loop) & auto-reconnect jika device kembali terpasang,
    supaya tidak perlu klik tombol refresh manual saat kabel USB sempat lepas."""
    global cap_masuk, cap_keluar

    while running:
        time.sleep(CAMERA_HEALTHCHECK_INTERVAL)

        for gate in ("MASUK", "KELUAR"):
            camera_index = CAMERA_INDEX_MASUK if gate == "MASUK" else CAMERA_INDEX_KELUAR

            if is_camera_fresh(gate):
                set_camera_sensor_status(gate, True)
                continue

            # Frame terakhir sudah basi -> anggap kamera mati, coba reconnect.
            # Pakai timeout supaya kalau capture_loop lagi macet total memegang lock
            # ini, health-check untuk kamera SATUNYA tetap bisa lanjut jalan tiap siklus.
            lock = get_cap_lock(gate)
            if not lock.acquire(timeout=2.0):
                set_camera_sensor_status(gate, False)
                continue

            try:
                cap = cap_masuk if gate == "MASUK" else cap_keluar
                try:
                    if cap:
                        cap.release()
                except Exception:
                    pass

                new_cap = open_camera(camera_index, gate)
                if gate == "MASUK":
                    cap_masuk = new_cap
                else:
                    cap_keluar = new_cap
            finally:
                lock.release()

            set_camera_sensor_status(gate, bool(new_cap))


def schedule_full_system_reset():
    """Reset ESP32 lalu restart ulang gate server di Laptop."""
    def worker():
        try:
            log_broadcast('[WARN] Reset sistem dimulai. Mengirim perintah reset ke ESP32...', 'warn')
            send_uart('reset')
            time.sleep(1.5)
            log_broadcast('[WARN] Merestart gate server di Laptop...', 'warn')
            restart_gate_server_process()
        except Exception as e:
            log_broadcast(f'[ERROR] Reset sistem gagal: {e}', 'error')

    threading.Thread(target=worker, daemon=True).start()


def trigger_manual_gate(gate: str, plate: str):
    """Trigger buka palang manual ke ESP32 melalui UART."""
    gate = (gate or "").strip().upper()
    plate = format_plate((plate or "").strip().upper())
    if gate not in {"MASUK", "KELUAR"}:
        raise ValueError("Gate tidak valid. Gunakan MASUK atau KELUAR.")
    if not plate:
        raise ValueError("Plat nomor wajib diisi.")
    if not ser or not ser.is_open:
        raise RuntimeError("Serial ESP32 tidak terhubung.")

    mark_manual_action(gate, plate)
    capture_manual_photos(gate, plate)

    now_str = datetime.now().strftime("%H:%M:%S")
    if gate == "MASUK":
        sensor_state["servo"]["units"][0]["value"] = "Buka"
        sensor_state["servo"]["status"] = "ok"
        broadcast_sensors()
        log_broadcast(f"[DARURAT] Membuka gerbang masuk untuk {plate}.", "warn")
        send_uart(f"MASUK:DARURAT|{plate}|{now_str}")
    else:
        sensor_state["servo"]["units"][1]["value"] = "Buka"
        sensor_state["servo"]["status"] = "ok"
        broadcast_sensors()
        log_broadcast(f"[DARURAT] Membuka gerbang keluar untuk {plate}.", "warn")
        send_uart(f"KELUAR:DARURAT|{plate}")


# â"€â"€ Helper: Format Plate â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
def format_plate(text: str) -> str:
    text = text.replace(" ", "").replace("-", "")
    match = re.match(r'^([A-Z]{1,2})(\d{1,4})([A-Z]{1,3})$', text)
    if match:
        return f"{match.group(1)} {match.group(2)} {match.group(3)}"
    return text

# â"€â"€ Helper: UART Send â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
def send_uart(command: str):
    global ser
    if ser and ser.is_open:
        try:
            ser.write((command.strip() + "\n").encode("utf-8"))
            log_broadcast(f"-> ESP32: {command}", "uart")
        except Exception as e:
            log_broadcast(f"[ERROR] UART Error: {e}", "error")

# ── Sinkronisasi Status Parkir Penuh ke LCD Gerbang Masuk ─────────────────
def sync_parkir_penuh_status():
    """Cek kapasitas parkir ke Supabase, lalu beri tahu ESP32 lewat UART agar
    LCD gerbang masuk menampilkan "PARKIR PENUH!" — tapi HANYA kirim UART kalau
    statusnya berubah dari sebelumnya, supaya tidak mengganggu animasi LCD yang
    sedang berjalan tiap kali ada update sensor slot."""
    global parkir_penuh_state
    try:
        full = is_parking_full()
    except Exception as e:
        log_broadcast(f"[WARN] Gagal cek kapasitas parkir: {e}", "warn")
        return

    if full == parkir_penuh_state:
        return

    parkir_penuh_state = full
    if full:
        log_broadcast("[INFO] Parkir penuh — gerbang masuk akan menolak kendaraan baru.", "warn")
        send_uart("STATUS:PARKIR_PENUH")
    else:
        log_broadcast("[INFO] Parkir tersedia kembali — gerbang masuk normal.", "ok")
        send_uart("STATUS:PARKIR_TERSEDIA")


def esp32_log_level(line: str) -> str:
    """Deteksi level log otomatis dari isi pesan ESP32."""
    l = line.lower()
    if "gagal" in l or "error" in l or "fail" in l:
        return "error"
    if "[ok]" in l or "siap" in l or "berhasil" in l:
        return "ok"
    if "[WARN]" in l or "peringatan" in l or "warn" in l:
        return "warn"
    return "info"

# â"€â"€ Sensor state update helper â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
def update_sensor_from_esp(line: str):
    """
    Parse pesan inisialisasi ESP32 dan update sensor_state.
    Contoh pesan:
      [OK] Buzzer siap          -> buzzer semua unit OK
      [OK] Servo siap           -> servo semua unit OK
      [OK] LCD siap             -> lcd semua unit OK
      [OK] HCSR04 siap          -> hcsr04 semua unit OK
      [TOF] Gagal init sensor slot A2  -> tca channel 0 (Slot A) error
      [TOF] Gagal init sensor slot B1  -> tca channel 1 (Slot B) error
      [TOF] Gagal init sensor slot B2  -> tca channel 1 (Slot B) error
      [OK] TOF sensor siap      -> tca: channel yang belum error = ok
    """
    lower = line.lower()
    changed = False

    # â"€â"€ Deteksi jenis sensor â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
    if "buzzer" in lower:
        key = "buzzer"
        if "[ok]" in lower:
            sensor_state[key]["status"] = "ok"
            for u in sensor_state[key]["units"]:
                u["status"] = "ok"
                u["value"]  = "Aktif"
            changed = True
        elif "gagal" in lower:
            sensor_state[key]["status"] = "error"
            for u in sensor_state[key]["units"]:
                u["status"] = "error"
                u["value"]  = "Gagal"
            changed = True

    elif "servo" in lower:
        key = "servo"
        if "[ok]" in lower:
            sensor_state[key]["status"] = "ok"
            for u in sensor_state[key]["units"]:
                u["status"] = "ok"
            changed = True
        elif "gagal" in lower or "rusak" in lower:
            sensor_state[key]["status"] = "error"
            for u in sensor_state[key]["units"]:
                u["status"] = "error"
            changed = True

    elif "lcd" in lower:
        key = "lcd"
        if "[ok]" in lower:
            sensor_state[key]["status"] = "ok"
            for u in sensor_state[key]["units"]:
                u["status"] = "ok"
                u["value"]  = "Siap"
            changed = True
        elif "gagal" in lower:
            sensor_state[key]["status"] = "error"
            for u in sensor_state[key]["units"]:
                u["status"] = "error"
                u["value"]  = "Gagal"
            changed = True

    elif "hcsr04" in lower:
        key = "hcsr04"
        if "[ok]" in lower:
            sensor_state[key]["status"] = "ok"
            for u in sensor_state[key]["units"]:
                u["status"] = "ok"
            changed = True
        elif "gagal" in lower:
            sensor_state[key]["status"] = "error"
            for u in sensor_state[key]["units"]:
                u["status"] = "error"
            changed = True

    elif "tof" in lower or "slot" in lower:
        key = "tca"
        # Mapping nama slot ESP32 -> index unit dalam tca.units
        # ESP32: slotCodes = {"A1", "A2", "B1"} pada channel TCA 2,3,4
        # Di sini index 0-2 mewakili Slot A1-A2 & B1 sesuai tof_sensor.h
        SLOT_CHANNEL = {
            "a1": 0, "a2": 1,
            "b1": 2,
        }

        if "gagal" in lower:
            # Cari nama slot spesifik: pola "slot XN" (contoh: slot A2, slot B1)
            m = re.search(r'slot\s+([a-d]\d)', lower)
            if m:
                slot_name = m.group(1)  # contoh: "a2", "b1"
                ch = SLOT_CHANNEL.get(slot_name)
                if ch is not None and ch < len(sensor_state[key]["units"]):
                    sensor_state[key]["units"][ch]["status"] = "error"
                    sensor_state[key]["units"][ch]["value"]  = "Gagal"
            else:
                # Tidak ada info slot spesifik -> error semua TOF unit
                for u in sensor_state[key]["units"]:
                    u["status"] = "error"
                    u["value"]  = "Gagal"
            sensor_state[key]["status"] = "error"
            changed = True

        elif "ok" in lower and "sensor slot" in lower:
            # "[TOF] OK sensor slot A2" - sensor kembali terhubung saat runtime
            m = re.search(r'slot\s+([a-d]\d)', lower)
            if m:
                slot_name = m.group(1)
                ch = {"a1": 0, "a2": 1, "b1": 2}.get(slot_name)
                if ch is not None and ch < len(sensor_state[key]["units"]):
                    sensor_state[key]["units"][ch]["status"] = "ok"
                    sensor_state[key]["units"][ch]["value"]  = "Terhubung"
            # Sync parent status
            tof_statuses = [u["status"] for u in sensor_state[key]["units"]]
            if all(s == "ok" for s in tof_statuses):
                sensor_state[key]["status"] = "ok"
            elif all(s == "error" for s in tof_statuses):
                sensor_state[key]["status"] = "error"
            else:
                sensor_state[key]["status"] = "warn"
            changed = True

        elif "[ok]" in lower and "siap" in lower:
            # "[OK] TOF sensor siap" - pesan akhir inisialisasi: unit yg belum error = ok
            for u in sensor_state[key]["units"]:
                if u["status"] != "error":
                    u["status"] = "ok"
                    u["value"]  = "Terhubung"
            tof_statuses = [u["status"] for u in sensor_state[key]["units"]]
            if all(s == "ok" for s in tof_statuses):
                sensor_state[key]["status"] = "ok"
            elif all(s == "error" for s in tof_statuses):
                sensor_state[key]["status"] = "error"
            else:
                sensor_state[key]["status"] = "warn"
            changed = True

    if changed:
        broadcast_sensors()

# â"€â"€ Logika Gerbang Masuk â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
def proses_masuk_auto():
    global is_processing_masuk
    is_processing_masuk = True
    log_broadcast("[Gerbang Masuk] Mendeteksi kendaraan...", "info")
    send_uart("ANIM_KAMERA:MASUK")

    # Update servo state
    sensor_state["servo"]["units"][0]["value"] = "Buka"
    broadcast_sensors()

    def finish_task():
        global is_processing_masuk
        time.sleep(4)
        is_processing_masuk = False
        sensor_state["servo"]["units"][0]["value"] = "Tutup"
        broadcast_sensors()

    def db_task():
        time.sleep(1)

        # Cek kapasitas parkir DULU, sebelum kamera/OCR dijalankan — kalau sudah
        # penuh, tidak ada gunanya scan plat karena palang tidak akan dibuka.
        try:
            parkir_penuh = is_parking_full()
        except Exception as e:
            log_broadcast(f"[ERROR] [Masuk] Gagal cek kapasitas parkir: {e}", "error")
            send_uart("MASUK:GAGAL|-|Error Database!      ")
            threading.Thread(target=finish_task, daemon=True).start()
            return

        if parkir_penuh:
            log_broadcast("[WARN] [Masuk] Parkir penuh, kendaraan ditolak sebelum scan plat.", "warn")
            send_uart("MASUK:PENUH")
            threading.Thread(target=finish_task, daemon=True).start()
            return

        if not cap_masuk or not cap_masuk.isOpened():
            log_broadcast("[ERROR] [Masuk] Kamera tidak aktif.", "error")
            send_uart("MASUK:TIDAK_TERDETEKSI")
            threading.Thread(target=finish_task, daemon=True).start()
            return

        ret, frame = cap_masuk.read()
        if not ret:
            log_broadcast("[ERROR] [Masuk] Gagal mengambil foto.", "error")
            send_uart("MASUK:TIDAK_TERDETEKSI")
            threading.Thread(target=finish_task, daemon=True).start()
            return

        anpr_result = run_anpr_on_image(frame)
        plates = anpr_result.get("plates", [])

        if not plates:
            log_broadcast("[ERROR] [Masuk] Tidak Terdeteksi Plat Nomor. Coba mundur atau maju.", "warn")
            send_uart("MASUK:TIDAK_TERDETEKSI")
            threading.Thread(target=finish_task, daemon=True).start()
            return

        plate_text = plates[0].get("plate_text", "")
        if not plate_text:
            log_broadcast("[ERROR] [Masuk] Plat terdeteksi YOLO tapi OCR gagal.", "warn")
            send_uart("MASUK:TIDAK_TERDETEKSI")
            threading.Thread(target=finish_task, daemon=True).start()
            return

        plate = format_plate(plate_text)
        log_broadcast(f"[OK] [Masuk] OCR Terbaca: {plate}", "ok")

        pending_photos_masuk[plate] = {
            "crop": plates[0].get("crop_image", ""),
            "proc": plates[0].get("processed_image", "")
        }

        send_uart("ANIM_DATABASE:MASUK")
        time.sleep(1)

        try:
            vehicle = find_vehicle(plate)
            if not vehicle:
                log_broadcast(f"[ERROR] [Masuk] {plate} Belum Terdaftar.", "error")
                send_uart(f"MASUK:GAGAL|{plate}|Belum Terdaftar!    ")
                threading.Thread(target=finish_task, daemon=True).start()
                return

            vehicle_id = vehicle["vehicle_id"]
            latest = get_latest_session(vehicle_id)
            if latest and latest["status"] == "aktif":
                log_broadcast(f"[WARN] [Masuk] {plate} Masih terdata di dalam (sesi aktif)!", "warn")
                send_uart(f"MASUK:GAGAL|{plate}|Sesi Masih Aktif!   ")
                threading.Thread(target=finish_task, daemon=True).start()
                return

            now_str = datetime.now().strftime("%H:%M:%S")
            log_broadcast(f"[OK] [Masuk] {plate} Valid! Palang dibuka. Menunggu mobil lewat...", "ok")
            send_uart(f"MASUK:BERHASIL|{plate}|{now_str}")

        except Exception as e:
            log_broadcast(f"[ERROR] [Masuk DB Err] {e}", "error")
            send_uart(f"MASUK:GAGAL|{plate}|Error Database!     ")

        threading.Thread(target=finish_task, daemon=True).start()

    threading.Thread(target=db_task, daemon=True).start()

# â"€â"€ Logika Gerbang Keluar â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
def proses_keluar_auto():
    global is_processing_keluar
    is_processing_keluar = True
    log_broadcast("[Gerbang Keluar] Mendeteksi kendaraan...", "info")
    send_uart("ANIM_KAMERA:KELUAR")

    sensor_state["servo"]["units"][1]["value"] = "Buka"
    broadcast_sensors()

    def finish_task():
        global is_processing_keluar
        time.sleep(4)
        is_processing_keluar = False
        sensor_state["servo"]["units"][1]["value"] = "Tutup"
        broadcast_sensors()

    def db_task():
        time.sleep(1)

        if not cap_keluar or not cap_keluar.isOpened():
            log_broadcast("[ERROR] [Keluar] Kamera tidak aktif.", "error")
            send_uart("KELUAR:TIDAK_TERDETEKSI")
            threading.Thread(target=finish_task, daemon=True).start()
            return

        ret, frame = cap_keluar.read()
        if not ret:
            log_broadcast("[ERROR] [Keluar] Gagal mengambil foto.", "error")
            send_uart("KELUAR:TIDAK_TERDETEKSI")
            threading.Thread(target=finish_task, daemon=True).start()
            return

        anpr_result = run_anpr_on_image(frame)
        plates = anpr_result.get("plates", [])

        if not plates:
            log_broadcast("[ERROR] [Keluar] Tidak Terdeteksi Plat Nomor. Coba mundur atau maju.", "warn")
            send_uart("KELUAR:TIDAK_TERDETEKSI")
            threading.Thread(target=finish_task, daemon=True).start()
            return

        plate_text = plates[0].get("plate_text", "")
        if not plate_text:
            log_broadcast("[ERROR] [Keluar] Plat terdeteksi YOLO tapi OCR gagal.", "warn")
            send_uart("KELUAR:TIDAK_TERDETEKSI")
            threading.Thread(target=finish_task, daemon=True).start()
            return

        plate = format_plate(plate_text)
        log_broadcast(f"[OK] [Keluar] OCR Terbaca: {plate}", "ok")

        pending_photos_keluar[plate] = {
            "crop": plates[0].get("crop_image", ""),
            "proc": plates[0].get("processed_image", "")
        }

        send_uart("ANIM_DATABASE:KELUAR")
        time.sleep(1)

        try:
            vehicle = find_vehicle(plate)
            if not vehicle:
                log_broadcast(f"[ERROR] [Keluar] {plate} Tidak Dikenali.", "error")
                send_uart(f"KELUAR:GAGAL|{plate}|Tidak Terdaftar!    ")
                threading.Thread(target=finish_task, daemon=True).start()
                return

            vehicle_id = vehicle["vehicle_id"]
            latest = get_latest_session(vehicle_id)

            if not latest:
                log_broadcast(f"[ERROR] [Keluar] {plate} Tidak ada sesi sama sekali.", "error")
                send_uart(f"KELUAR:GAGAL|{plate}|Belum Ada Sesi!     ")
                threading.Thread(target=finish_task, daemon=True).start()
                return

            if latest["status"] == "selesai":
                log_broadcast(f"[OK] [Keluar] {plate} Sudah Bayar! Palang dibuka.", "ok")
                send_uart(f"KELUAR:BERHASIL|{plate}")
                threading.Thread(target=finish_task, daemon=True).start()
                return

            if latest["status"] == "aktif":
                total_minutes, duration_hours, total_price = calculate_bill(latest["entry_time"])
                log_broadcast(f"[WARN] [Keluar] {plate} Belum Bayar. Tagihan: Rp {total_price}", "warn")
                send_uart(f"KELUAR:BELUM_BAYAR|{plate}|{total_price}")
                threading.Thread(target=finish_task, daemon=True).start()
                return

        except Exception as e:
            log_broadcast(f"[ERROR] [Keluar DB Err] {e}", "error")
            send_uart(f"KELUAR:GAGAL|{plate}|Error Database!     ")

        threading.Thread(target=finish_task, daemon=True).start()

    threading.Thread(target=db_task, daemon=True).start()

# â"€â"€ Background Thread: UART Listener â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
def uart_listener():
    global ser, consecutive_masuk, consecutive_keluar, distance_masuk, distance_keluar

    while running:
        if ser and ser.is_open:
            try:
                line = ser.readline().decode("utf-8").strip()
                if not line:
                    continue

                # â"€ LCD ERR/OK (I2C Ping) â"€
                if line == "[LCD_MASUK] ERR":
                    sensor_state["lcd"]["units"][0]["status"] = "error"
                    sensor_state["lcd"]["units"][0]["value"]  = "Gagal I2C"
                    sensor_state["lcd"]["status"] = "error"
                    broadcast_sensors()
                    log_broadcast("LCD Masuk: Terputus dari I2C!", "error")
                    continue
                if line == "[LCD_MASUK] OK":
                    sensor_state["lcd"]["units"][0]["status"] = "ok"
                    sensor_state["lcd"]["units"][0]["value"]  = "Siap"
                    all_ok = all(u["status"] == "ok" for u in sensor_state["lcd"]["units"])
                    sensor_state["lcd"]["status"] = "ok" if all_ok else "warn"
                    broadcast_sensors()
                    log_broadcast("LCD Masuk: Kembali Terhubung.", "ok")
                    continue
                if line == "[LCD_KELUAR] ERR":
                    sensor_state["lcd"]["units"][1]["status"] = "error"
                    sensor_state["lcd"]["units"][1]["value"]  = "Gagal I2C"
                    sensor_state["lcd"]["status"] = "error"
                    broadcast_sensors()
                    log_broadcast("LCD Keluar: Terputus dari I2C!", "error")
                    continue
                if line == "[LCD_KELUAR] OK":
                    sensor_state["lcd"]["units"][1]["status"] = "ok"
                    sensor_state["lcd"]["units"][1]["value"]  = "Siap"
                    all_ok = all(u["status"] == "ok" for u in sensor_state["lcd"]["units"])
                    sensor_state["lcd"]["status"] = "ok" if all_ok else "warn"
                    broadcast_sensors()
                    log_broadcast("LCD Keluar: Kembali Terhubung.", "ok")
                    continue

                # â"€ BUZZER MASUK ERR/OK (Koneksi Hardware) â"€
                if line == "[BUZZER_MASUK] ERR":
                    sensor_state["buzzer"]["units"][0]["status"] = "error"
                    sensor_state["buzzer"]["units"][0]["value"]  = "Disconnect"
                    sensor_state["buzzer"]["status"] = "error"
                    broadcast_sensors()
                    log_broadcast("Buzzer Masuk: Koneksi terputus / rusak!", "error")
                    continue
                if line == "[BUZZER_MASUK] OK":
                    sensor_state["buzzer"]["units"][0]["status"] = "ok"
                    sensor_state["buzzer"]["units"][0]["value"]  = "Aktif"
                    all_ok = all(u["status"] == "ok" for u in sensor_state["buzzer"]["units"])
                    sensor_state["buzzer"]["status"] = "ok" if all_ok else "warn"
                    broadcast_sensors()
                    log_broadcast("Buzzer Masuk: Terhubung.", "ok")
                    continue

                # â"€ BUZZER KELUAR ERR/OK (Koneksi Hardware) â"€
                if line == "[BUZZER_KELUAR] ERR":
                    sensor_state["buzzer"]["units"][1]["status"] = "error"
                    sensor_state["buzzer"]["units"][1]["value"]  = "Disconnect"
                    sensor_state["buzzer"]["status"] = "error"
                    broadcast_sensors()
                    log_broadcast("Buzzer Keluar: Koneksi terputus / rusak!", "error")
                    continue
                if line == "[BUZZER_KELUAR] OK":
                    sensor_state["buzzer"]["units"][1]["status"] = "ok"
                    sensor_state["buzzer"]["units"][1]["value"]  = "Aktif"
                    all_ok = all(u["status"] == "ok" for u in sensor_state["buzzer"]["units"])
                    sensor_state["buzzer"]["status"] = "ok" if all_ok else "warn"
                    broadcast_sensors()
                    log_broadcast("Buzzer Keluar: Terhubung.", "ok")
                    continue

                # SERVO Masuk Error/OK
                if "SERVO_MASUK" in line:
                    if "RUSAK" in line:
                        sensor_state["servo"]["units"][0]["status"] = "error"
                        sensor_state["servo"]["units"][0]["value"]  = "Lepas"
                        sensor_state["servo"]["status"] = "error"
                        broadcast_sensors()
                        log_broadcast("SERVO Masuk: Tidak terhubung - kabel servo dicabut atau rusak.", "error")
                    elif "Terhubung" in line:
                        sensor_state["servo"]["units"][0]["status"] = "ok"
                        sensor_state["servo"]["units"][0]["value"]  = "Tutup"
                        all_ok = all(u["status"] == "ok" for u in sensor_state["servo"]["units"])
                        sensor_state["servo"]["status"] = "ok" if all_ok else "warn"
                        broadcast_sensors()
                        if "KEMBALI" in line:
                            log_broadcast("SERVO Masuk: Terhubung kembali.", "ok")
                        else:
                            log_broadcast("SERVO Masuk: Terhubung.", "ok")
                    elif "Berfungsi normal" in line:
                        # Heartbeat periodik — hanya update jika belum ok
                        if sensor_state["servo"]["units"][0]["status"] != "ok":
                            sensor_state["servo"]["units"][0]["status"] = "ok"
                            sensor_state["servo"]["units"][0]["value"]  = "Tutup"
                            all_ok = all(u["status"] == "ok" for u in sensor_state["servo"]["units"])
                            sensor_state["servo"]["status"] = "ok" if all_ok else "warn"
                            broadcast_sensors()
                        log_broadcast("SERVO Masuk: Berfungsi normal.", "ok")
                    continue

                # SERVO Keluar Error/OK
                if "SERVO_KELUAR" in line:
                    if "RUSAK" in line:
                        sensor_state["servo"]["units"][1]["status"] = "error"
                        sensor_state["servo"]["units"][1]["value"]  = "Lepas"
                        sensor_state["servo"]["status"] = "error"
                        broadcast_sensors()
                        log_broadcast("SERVO Keluar: Tidak terhubung - kabel servo dicabut atau rusak.", "error")
                    elif "Terhubung" in line:
                        sensor_state["servo"]["units"][1]["status"] = "ok"
                        sensor_state["servo"]["units"][1]["value"]  = "Tutup"
                        all_ok = all(u["status"] == "ok" for u in sensor_state["servo"]["units"])
                        sensor_state["servo"]["status"] = "ok" if all_ok else "warn"
                        broadcast_sensors()
                        if "KEMBALI" in line:
                            log_broadcast("SERVO Keluar: Terhubung kembali.", "ok")
                        else:
                            log_broadcast("SERVO Keluar: Terhubung.", "ok")
                    elif "Berfungsi normal" in line:
                        # Heartbeat periodik — hanya update jika belum ok
                        if sensor_state["servo"]["units"][1]["status"] != "ok":
                            sensor_state["servo"]["units"][1]["status"] = "ok"
                            sensor_state["servo"]["units"][1]["value"]  = "Tutup"
                            all_ok = all(u["status"] == "ok" for u in sensor_state["servo"]["units"])
                            sensor_state["servo"]["status"] = "ok" if all_ok else "warn"
                            broadcast_sensors()
                        log_broadcast("SERVO Keluar: Berfungsi normal.", "ok")
                    continue

                # ── HCSR04 Masuk jarak ──
                if line.startswith("[HCSR04_MASUK]"):
                    # Cek sub-pesan non-angka terlebih dahulu
                    rest = line[len("[HCSR04_MASUK]"):].strip()
                    if "RUSAK" in rest:
                        sensor_state["hcsr04"]["units"][0]["status"] = "error"
                        sensor_state["hcsr04"]["units"][0]["value"]  = "Rusak"
                        sensor_state["hcsr04"]["status"] = "error"
                        broadcast_sensors()
                        log_broadcast("HCSR04 Masuk: Sensor RUSAK - Gagal membaca sensor.", "error")
                    elif "KEMBALI Terhubung" in rest:
                        sensor_state["hcsr04"]["units"][0]["status"] = "ok"
                        sensor_state["hcsr04"]["units"][0]["value"]  = "---"
                        all_ok = all(u["status"] == "ok" for u in sensor_state["hcsr04"]["units"])
                        sensor_state["hcsr04"]["status"] = "ok" if all_ok else "warn"
                        broadcast_sensors()
                        log_broadcast("HCSR04 Masuk: Sensor kembali terhubung.", "ok")
                    elif "Berfungsi normal" in rest:
                        if sensor_state["hcsr04"]["units"][0]["status"] != "ok":
                            sensor_state["hcsr04"]["units"][0]["status"] = "ok"
                            sensor_state["hcsr04"]["units"][0]["value"]  = "---"
                            all_ok = all(u["status"] == "ok" for u in sensor_state["hcsr04"]["units"])
                            sensor_state["hcsr04"]["status"] = "ok" if all_ok else "warn"
                            broadcast_sensors()
                        log_broadcast("HCSR04 Masuk: Berfungsi normal.", "ok")
                    else:
                        # Coba parse sebagai angka jarak
                        try:
                            dist = float(rest.split(" ")[0])
                            distance_masuk = dist
                            sensor_state["hcsr04"]["units"][0]["value"] = str(dist)
                            if sensor_state["hcsr04"]["units"][0]["status"] != "ok":
                                sensor_state["hcsr04"]["units"][0]["status"] = "ok"
                                sensor_state["hcsr04"]["status"] = "ok"
                                broadcast_sensors()
                            broadcast_hcsr04()
                            if not is_processing_masuk:
                                if 0 < dist <= 10:
                                    consecutive_masuk += 1
                                    if consecutive_masuk >= 2:
                                        consecutive_masuk = 0
                                        threading.Thread(target=proses_masuk_auto, daemon=True).start()
                                else:
                                    consecutive_masuk = 0
                        except Exception:
                            pass
                    continue

                # ── HCSR04 Keluar jarak ──
                elif line.startswith("[HCSR04_KELUAR]"):
                    rest = line[len("[HCSR04_KELUAR]"):].strip()
                    if "RUSAK" in rest:
                        sensor_state["hcsr04"]["units"][1]["status"] = "error"
                        sensor_state["hcsr04"]["units"][1]["value"]  = "Rusak"
                        sensor_state["hcsr04"]["status"] = "error"
                        broadcast_sensors()
                        log_broadcast("HCSR04 Keluar: Sensor RUSAK - Gagal membaca sensor.", "error")
                    elif "KEMBALI Terhubung" in rest:
                        sensor_state["hcsr04"]["units"][1]["status"] = "ok"
                        sensor_state["hcsr04"]["units"][1]["value"]  = "---"
                        all_ok = all(u["status"] == "ok" for u in sensor_state["hcsr04"]["units"])
                        sensor_state["hcsr04"]["status"] = "ok" if all_ok else "warn"
                        broadcast_sensors()
                        log_broadcast("HCSR04 Keluar: Sensor kembali terhubung.", "ok")
                    elif "Berfungsi normal" in rest:
                        if sensor_state["hcsr04"]["units"][1]["status"] != "ok":
                            sensor_state["hcsr04"]["units"][1]["status"] = "ok"
                            sensor_state["hcsr04"]["units"][1]["value"]  = "---"
                            all_ok = all(u["status"] == "ok" for u in sensor_state["hcsr04"]["units"])
                            sensor_state["hcsr04"]["status"] = "ok" if all_ok else "warn"
                            broadcast_sensors()
                        log_broadcast("HCSR04 Keluar: Berfungsi normal.", "ok")
                    else:
                        try:
                            dist = float(rest.split(" ")[0])
                            distance_keluar = dist
                            sensor_state["hcsr04"]["units"][1]["value"] = str(dist)
                            if sensor_state["hcsr04"]["units"][1]["status"] != "ok":
                                sensor_state["hcsr04"]["units"][1]["status"] = "ok"
                                sensor_state["hcsr04"]["status"] = "ok"
                                broadcast_sensors()
                            broadcast_hcsr04()
                            if not is_processing_keluar:
                                if 0 < dist <= 10:
                                    consecutive_keluar += 1
                                    if consecutive_keluar >= 2:
                                        consecutive_keluar = 0
                                        threading.Thread(target=proses_keluar_auto, daemon=True).start()
                                else:
                                    consecutive_keluar = 0
                        except Exception:
                            pass
                    continue

                # ── Slot VL53L1X ──
                if line.startswith("SLOT:"):
                    parts = line.split(":")
                    if len(parts) == 3:
                        slot_code, status = parts[1].upper(), parts[2]
                        slot_map = {"A1": 0, "A2": 1, "B1": 2}
                        idx = slot_map.get(slot_code)
                        if idx is not None and idx < len(sensor_state["tca"]["units"]):
                            sensor_state["tca"]["units"][idx]["value"] = "Terisi" if status == "DITEMPATI" else "Kosong"
                        broadcast_sensors()
                        log_broadcast(f"VL53L1X: Slot {slot_code} -> {status}", "info")

                        def update_db(sc, st):
                            try:
                                updated = update_parking_slot(sc, st)
                                if updated:
                                    log_broadcast(f"[OK] DB Update: Slot {sc} {st}", "ok")
                                    sync_parkir_penuh_status()
                                else:
                                    log_broadcast(f"[SKIP] Slot {sc} sedang PERBAIKAN, update sensor diabaikan", "warn")
                            except Exception as e:
                                log_broadcast(f"[ERROR] DB Error: {e}", "error")
                        threading.Thread(target=update_db, args=(slot_code, status), daemon=True).start()

                # â"€ Heartbeat â"€
                elif line.startswith("[HEARTBEAT]"):
                    # ESP32 masih aktif - tidak perlu update sensor, cukup abaikan
                    continue

                # â"€ Konfirmasi Masuk Selesai â"€
                elif line.startswith("MASUK:SELESAI|"):
                    plate = line.split("|")[1]
                    log_broadcast(f"HCSR04: Mobil {plate} telah masuk! Menyimpan data...", "ok")

                    def finalize_masuk(p=plate):
                        try:
                            if should_skip_duplicate_gate_event("MASUK", p):
                                log_broadcast(f"[WARN] Event masuk duplikat diabaikan untuk {p}.", "warn")
                                return
                            photo_crop_name = None
                            photo_proc_name = None
                            if p in pending_photos_masuk:
                                photos = pending_photos_masuk[p]
                                ts = int(time.time())
                                safe = p.replace(" ", "")
                                if photos["crop"]:
                                    photo_crop_name = f"masuk_{ts}_{safe}_crop.jpg"
                                    with open(os.path.join(FOTO_DIR, photo_crop_name), "wb") as f:
                                        f.write(base64.b64decode(photos["crop"]))
                                if photos["proc"]:
                                    photo_proc_name = f"masuk_{ts}_{safe}_proc.jpg"
                                    with open(os.path.join(FOTO_DIR, photo_proc_name), "wb") as f:
                                        f.write(base64.b64decode(photos["proc"]))
                                del pending_photos_masuk[p]
                            vehicle = find_vehicle(p)
                            if vehicle:
                                is_manual_masuk = consume_manual_action("MASUK", p)
                                latest = get_latest_session(vehicle["vehicle_id"])
                                session = latest if latest and latest["status"] == "aktif" else None
                                if session is None:
                                    session = create_session(vehicle["vehicle_id"], vehicle["user_id"], photo_crop_name, photo_proc_name)
                                elif photo_crop_name or photo_proc_name:
                                    update_session_photos(session["session_id"], photo_crop_name, photo_proc_name, is_masuk=True)

                                event_type = "MANUAL_BUKA" if is_manual_masuk else "MASUK"
                                insert_gate_log(GATE_ID_MASUK, session["session_id"], p, event_type)
                                if is_manual_masuk:
                                    log_broadcast(f"[OK] DB: Darurat masuk {p} berhasil dicatat!", "ok")
                                else:
                                    log_broadcast(f"[OK] DB: Data parkir {p} berhasil disimpan!", "ok")
                                broadcast_from_thread({"type": "stats_refresh"})
                        except Exception as e:
                            log_broadcast(f"[ERROR] DB: {e}", "error")
                    threading.Thread(target=finalize_masuk, daemon=True).start()

                # â"€ Konfirmasi Keluar Selesai â"€
                elif line.startswith("KELUAR:SELESAI|"):
                    plate = line.split("|")[1]
                    log_broadcast(f"HCSR04: Mobil {plate} telah keluar! Menyimpan log...", "ok")

                    def finalize_keluar(p=plate):
                        try:
                            if should_skip_duplicate_gate_event("KELUAR", p):
                                log_broadcast(f"[WARN] Event keluar duplikat diabaikan untuk {p}.", "warn")
                                return
                            vehicle = find_vehicle(p)
                            if vehicle:
                                latest = get_latest_session(vehicle["vehicle_id"])
                                is_manual_keluar = consume_manual_action("KELUAR", p)
                                if latest and (latest["status"] == "selesai" or is_manual_keluar):
                                    photo_crop_name = None
                                    photo_proc_name = None
                                    if p in pending_photos_keluar:
                                        photos = pending_photos_keluar[p]
                                        ts = int(time.time())
                                        safe = p.replace(" ", "")
                                        if photos["crop"]:
                                            photo_crop_name = f"keluar_{ts}_{safe}_crop.jpg"
                                            with open(os.path.join(FOTO_DIR, photo_crop_name), "wb") as f:
                                                f.write(base64.b64decode(photos["crop"]))
                                        if photos["proc"]:
                                            photo_proc_name = f"keluar_{ts}_{safe}_proc.jpg"
                                            with open(os.path.join(FOTO_DIR, photo_proc_name), "wb") as f:
                                                f.write(base64.b64decode(photos["proc"]))
                                        del pending_photos_keluar[p]

                                    if photo_crop_name or photo_proc_name:
                                        update_session_photos(latest["session_id"], photo_crop_name, photo_proc_name, is_masuk=False)

                                    if is_manual_keluar and latest["status"] == "aktif":
                                        _total_minutes, duration_hours, total_price = calculate_bill(latest["entry_time"])
                                        update_session_exit(
                                            latest["session_id"],
                                            status="selesai",
                                            duration_hours=duration_hours,
                                            total_price=total_price,
                                        )
                                        insert_gate_log(GATE_ID_KELUAR, latest["session_id"], p, "MANUAL_BUKA")
                                        log_broadcast(f"[OK] DB: Darurat keluar {p} berhasil dicatat!", "ok")
                                    else:
                                        update_session_exit(latest["session_id"])
                                        insert_gate_log(GATE_ID_KELUAR, latest["session_id"], p, "KELUAR")
                                        log_broadcast(f"[OK] DB: Log keluar {p} disimpan beserta fotonya!", "ok")
                                    broadcast_from_thread({"type": "stats_refresh"})
                        except Exception as e:
                            log_broadcast(f"[ERROR] DB: {e}", "error")
                    threading.Thread(target=finalize_keluar, daemon=True).start()

                else:
                    # Pesan umum ESP32 - deteksi level otomatis lalu update sensor
                    lvl = esp32_log_level(line)
                    log_broadcast(f"ESP32: {line}", lvl)
                    update_sensor_from_esp(line)

            except Exception:
                pass
        time.sleep(0.01)

# â"€â"€ MJPEG Camera Stream â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
def generate_frames(gate: str):
    """HANYA baca dari buffer frame terakhir (diisi oleh camera_capture_loop) — tidak
    pernah memanggil cv2 secara langsung di sini. Ini penting: endpoint ini dijalankan
    lewat thread pool FastAPI, jadi kalau device kameranya wedge, generator ini tidak
    boleh ikut nge-block (baca buffer selalu instan, tidak pernah menunggu hardware)."""
    while running:
        frame_bytes = get_latest_frame(gate)
        if frame_bytes is not None:
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n" +
                frame_bytes +
                b"\r\n"
            )
        time.sleep(0.033)  # ~30 fps

@app.get("/stream/masuk")
def stream_masuk():
    return StreamingResponse(
        generate_frames("MASUK"),
        media_type="multipart/x-mixed-replace; boundary=frame"
    )

@app.get("/stream/keluar")
def stream_keluar():
    return StreamingResponse(
        generate_frames("KELUAR"),
        media_type="multipart/x-mixed-replace; boundary=frame"
    )

# â"€â"€ Health Check â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
@app.post("/manual/open")
def manual_open(payload: dict = Body(...)):
    gate = payload.get("gate")
    plate = payload.get("plate")
    trigger_manual_gate(gate, plate)
    return {
        "ok": True,
        "gate": (gate or "").strip().upper(),
        "plate": format_plate((plate or "").strip().upper()),
    }

@app.post("/camera/restart")
def camera_restart(payload: dict = Body(...)):
    gate = (payload.get("gate") or "").strip().upper()
    try:
        ok, message = restart_camera(gate)
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    except Exception as e:
        log_broadcast(f"[ERROR] Gagal merefresh kamera {gate.lower()}: {e}", "error")
        return {"ok": False, "message": str(e)}

    log_broadcast(f"[{'OK' if ok else 'WARN'}] {message}", "ok" if ok else "warn")
    return {"ok": ok, "gate": gate, "message": message}

@app.post("/system/reset")
def system_reset(payload: dict = Body(None)):
    keyword = ((payload or {}).get('keyword') or '').strip().upper()
    if keyword != 'RESET':
        return {
            'ok': False,
            'message': 'Keyword reset tidak valid. Ketik RESET untuk melanjutkan.',
        }

    schedule_full_system_reset()
    return {
        'ok': True,
        'message': 'Reset ESP32 dan Laptop sedang diproses.',
    }

@app.get("/status")
def status():
    # Pakai kesegaran buffer frame (bukan cap.isOpened() langsung) supaya endpoint ini
    # konsisten tidak pernah menyentuh cv2 dari thread pool FastAPI.
    return {
        "ok": True,
        "serial": ser.is_open if ser else False,
        "cam_masuk": is_camera_fresh("MASUK"),
        "cam_keluar": is_camera_fresh("KELUAR"),
    }

# â"€â"€ WebSocket Endpoint â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await manager.connect(ws)
    # Kirim state awal saat client connect
    await ws.send_text(json.dumps({"type": "sensors", "data": sensor_state}))
    await ws.send_text(json.dumps({
        "type": "hcsr04",
        "masuk": distance_masuk,
        "keluar": distance_keluar
    }))
    try:
        while True:
            await ws.receive_text()  # keep alive
    except WebSocketDisconnect:
        await manager.disconnect(ws)

# â"€â"€ Startup â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
@app.on_event("startup")
async def startup():
    global _loop, ser, cap_masuk, cap_keluar

    _loop = asyncio.get_running_loop()

    # Log daftar semua device kamera yang terdeteksi Windows, supaya index di config.py
    # gampang dicocokkan/dicek manual kalau ada masalah salah kamera.
    detected_devices = list_camera_devices()
    if detected_devices:
        print("[INFO] Device kamera terdeteksi:")
        for idx, name in detected_devices:
            print(f"         index {idx}: {name}")

    # Init Kamera — tiap kamera HANYA dibuka di index yang dikonfigurasikan untuknya,
    # dan nama device-nya divalidasi supaya TIDAK PERNAH membuka webcam bawaan laptop
    # atau kamera virtual walau index-nya kebetulan cocok di config.py.
    # (Tidak fallback ke index lain juga: fallback ke index bebas bisa kebuka device
    # yang salah / kamera yang sama dua kali / device virtual — makanya sempat muncul
    # stream duplikat & noise.)
    cap_masuk = open_camera(CAMERA_INDEX_MASUK, "MASUK")
    if not cap_masuk:
        print(f"[WARN] Kamera Masuk (index {CAMERA_INDEX_MASUK}) tidak ditemukan/diblokir.")
        set_camera_sensor_status("MASUK", False)

    cap_keluar = open_camera(CAMERA_INDEX_KELUAR, "KELUAR")
    if not cap_keluar:
        print(f"[WARN] Kamera Keluar (index {CAMERA_INDEX_KELUAR}) tidak ditemukan/diblokir.")
        set_camera_sensor_status("KELUAR", False)

    # Thread khusus pembaca frame tiap kamera (satu-satunya pemanggil cv2.VideoCapture.read())
    threading.Thread(target=camera_capture_loop, args=("MASUK",), daemon=True).start()
    threading.Thread(target=camera_capture_loop, args=("KELUAR",), daemon=True).start()

    # Thread pemantau kesehatan kamera (auto-reconnect saat USB dicolok ulang)
    threading.Thread(target=camera_health_loop, daemon=True).start()

    # Init Serial
    try:
        ser = serial.Serial(SERIAL_PORT, BAUD_RATE, timeout=SERIAL_TIMEOUT)
        print(f"[OK] Serial terhubung di {SERIAL_PORT}")
        log_broadcast(f"Sistem terhubung ke {SERIAL_PORT}. Menunggu deteksi kendaraan...", "ok")

        def initial_parkir_penuh_sync():
            time.sleep(3)  # beri waktu ESP32 selesai boot & lcd_init sebelum kirim status awal
            sync_parkir_penuh_status()
        threading.Thread(target=initial_parkir_penuh_sync, daemon=True).start()
    except serial.SerialException as e:
        print(f"[ERROR] Gagal buka serial: {e}")
        log_broadcast(f"[ERROR] Gagal buka serial {SERIAL_PORT}: {e}", "error")

    # Start UART listener thread
    threading.Thread(target=uart_listener, daemon=True).start()

@app.on_event("shutdown")
async def shutdown():
    global running
    running = False
    if ser and ser.is_open:
        ser.close()
    if cap_masuk and cap_masuk.isOpened():
        cap_masuk.release()
    if cap_keluar and cap_keluar.isOpened():
        cap_keluar.release()

# â"€â"€ Entry Point â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€â"€
if __name__ == "__main__":
    uvicorn.run("gate_server:app", host=SERVER_HOST, port=SERVER_PORT, reload=False)


