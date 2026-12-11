# 🤖 ParkEasy AI — ANPR & Gate Server

Mesin **ANPR (Automatic Number Plate Recognition)** dan server pengontrol gerbang parkir otomatis berbasis **Python, FastAPI, YOLO26s, PaddleOCR**, dan **Supabase**, terhubung langsung ke ESP32 via UART Serial.

---

## 🔗 Ekosistem ParkEasy

| Repositori | Peran | Teknologi |
| :--- | :--- | :--- |
| 🤖 **ParkEasy_AI** *(repo ini)* | AI ANPR & Gate Server | Python, FastAPI, YOLO26s, PaddleOCR |
| 🔧 [ParkEasy_Alat](https://github.com/Fahminurs/ParkEasy_Alat) | Firmware Hardware Gerbang & Slot | ESP32, Arduino C++, HC-SR04, VL53L1X |
| 🌐 [ParkEasy_Web](https://github.com/Fahminurs/ParkEasy_Web) | Dashboard Monitoring & Admin | React, Vite, Tailwind, Go |
| 📱 [ParkEasy_Aplikasi](https://github.com/Fahminurs/ParkEasy_Aplikasi) | Aplikasi Mobile Pengguna | Flutter, Supabase |

---

## ✨ Fitur Utama

- **Deteksi & OCR Plat Indonesia:** YOLO26s + koreksi perspektif (`crop_spesial.py`) + PaddleOCR + koreksi karakter otomatis.
- **Kontrol Gerbang Otomatis:** Terima trigger sensor dari ESP32 → cek kapasitas parkir → scan plat → validasi Supabase → kirim perintah buka/tutup palang via UART.
- **Streaming & Realtime:** MJPEG stream 2 kamera (`/stream/masuk`, `/stream/keluar`) & WebSocket (`/ws`) ke dashboard web.
- **Kontrol Manual & Recovery:** Buka palang darurat (`/manual/open`), restart kamera (`/camera/restart`), dan reset sistem (`/system/reset`).

---

## 📂 Struktur File

```text
├── gate_server.py       # Server utama FastAPI, WebSocket, UART & logika gerbang
├── anpr_service.py      # Pipeline deteksi plat & ekstraksi teks OCR
├── crop_spesial.py      # Perspektif transform, preprocessing & koreksi plat ID
├── supabase_client.py   # Koneksi database & storage Supabase
├── config.py            # Konfigurasi port COM, kamera, Supabase & server
├── models/best.pt       # Model YOLO26s (V4 Augmentasi) deteksi plat nomor Indonesia
└── run_gate_server.bat  # Launcher cepat (Windows)
```

---

## 🚀 Cara Menjalankan

1. Buat virtual environment & install dependensi:
   ```bash
   python -m venv venv_yolo_ocr
   venv_yolo_ocr\Scripts\activate
   pip install fastapi uvicorn opencv-python numpy ultralytics paddlepaddle paddleocr pyserial requests python-multipart
   ```
2. Sesuaikan port COM ESP32, index kamera, dan kredensial di `config.py` *(model `models/best.pt` sudah siap pakai langsung)*.
3. Jalankan server:
   ```bash
   python gate_server.py
   ```
   Server berjalan di `http://0.0.0.0:8765`.

---

## 🌐 Endpoint Utama

| Method | Endpoint | Fungsi |
| :--- | :--- | :--- |
| `GET` | `/status` | Status koneksi ESP32, kamera, sensor & slot |
| `GET` | `/stream/masuk` · `/stream/keluar` | Live MJPEG stream kamera gerbang |
| `WS` | `/ws` | Log realtime & status sistem ke Web Dashboard |
| `POST` | `/manual/open` | Buka palang manual (darurat) |
| `POST` | `/camera/restart` · `/system/reset` | Restart kamera / reset ESP32 & server |

---

*Dikembangkan oleh [Fahmi Nursafaat](https://github.com/Fahminurs) sebagai bagian dari proyek **ParkEasy**.*
