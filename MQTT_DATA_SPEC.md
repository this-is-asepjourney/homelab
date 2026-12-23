# Spesifikasi Data MQTT — Project Eternal (ESP32)

Dokumen ini merinci seluruh konfigurasi broker, daftar topik, kebijakan `retained`, trigger pengiriman, serta skema payload JSON yang **dikirim (publish)** dan **diterima (subscribe)** oleh perangkat **Eternal IoT (ESP32)** sesuai implementasi di `include/config.h` dan `src/main.cpp` (firmware `VER: 3.4.0`).

---

## 1. Konfigurasi Broker & Pengaturan Umum

| Parameter | Nilai Default | Keterangan |
| :--- | :--- | :--- |
| Broker Utama | `192.168.25.105:1883` | Homelab Mosquitto (`activeMqttBroker` dapat diubah via Web Config) |
| Secondary Broker | *(nonaktif)* | `MQTT_BROKER_2 = ""` |
| Client ID | `esp32-eternal-1` | (`esp32-eternal-2` bila broker fallback diaktifkan) |
| Username | `useriot` | Autentikasi broker (`MQTT_PASSWORD` diset di `include/config.h`) |
| KeepAlive | `10` detik | Agar broker cepat memicu LWT saat perangkat putus mendadak |
| Socket Timeout | `5` detik | Timeout koneksi socket MQTT |
| Buffer Size | `1280` byte | Ukuran buffer paket `PubSubClient` |
| Format Waktu | WIB (`UTC+7`) | Contoh: `Rabu, 23 Desember 2026 23:26:00 WIB` (fallback sebelum NTP sync: `Boot: HH:MM:SS`) |

### Field Identitas Kanonik

Seluruh topik memakai nama field identitas yang konsisten tanpa alias duplikat:

| Field | Tipe | Nilai / Sumber | Keterangan |
| :--- | :--- | :--- | :--- |
| `MCID` | string | `"ETL-ESP32-001"` | `DEVICE_SERIAL` — ID unik perangkat |
| `MAC` | string | `WiFi.macAddress()` | Alamat MAC WiFi ESP32 |
| `device` | string | `"Eternal"` | `DEVICE_NAME` — Nama perangkat |
| `time` | string | `getTimeISO()` | Timestamp WIB *(tidak disertakan pada payload LWT statis)* |

---

## 2. Ringkasan Topik MQTT

| Topik | Arah | Fungsi | Trigger / Interval | Retained | QoS |
| :--- | :--- | :--- | :--- | :---: | :---: |
| `/SysCtrl` | Publish | Status koneksi ON/OFF, LWT & info jaringan | Connect, disconnect, LWT, heartbeat tiap **30 detik** | `true` | `0` (LWT: `1`) |
| `/Eternal/Power_time` | Publish | Uptime & kesehatan hardware ESP32 | Boot/reconnect + tiap **10 detik** | `true` | `0` |
| `/Eternal/suhu` | Publish | Data sensor DHT11 & kenyamanan termal | Boot (jika valid) + tiap **5 detik** saat baca DHT11 berhasil | `true` | `0` |
| `/Eternal/attendance/status` | Publish | State sesi kerja aktif & stopwatch live | Boot/reconnect, langsung saat Check-In/Out, dan tiap **10 detik** hanya saat `WORKING` | `true` | `0` |
| `/Eternal/attendance` | Publish | Event transaksi absensi kerja | Hanya saat event Check-In, Check-Out, remote, atau sync antrean offline | `false` | `0` |
| `/Eternal/rfid` | Publish | Event kartu RFID/NFC non-absensi | Hanya saat `denied`, `registered`, atau `cloned` | `false` | `0` |
| `/Eternal/attendance/cmd` | Subscribe | Perintah remote masuk ke ESP32 | On-demand dari server/dashboard | — | `0` |

> **Pembersihan Retained Topic Lama**: Setiap kali `connectMQTT()` berhasil terhubung, ESP32 otomatis mengirim payload kosong (`""`, `retained: true`) ke topik berikut agar data lama/duplikat tidak menempel di broker atau ter-replay:
> - `Eternal/SysCtrl`
> - `/Eternal/lock`
> - `/Eternal/telemetry`
> - `/Eternal/attendance`

---

## 3. Detail Payload per Topik

### 3.1 `/SysCtrl` — Status Koneksi Device & Jaringan

- **Arah**: Publish
- **Retained**: `true`
- **Trigger**: Saat MQTT connect (`MQTT_CONNECTED`), graceful disconnect (`WEB_CONFIG_AP`, `WIFI_RECONFIG`, `MQTT_RECONFIG`, dll.), LWT otomatis broker (`LWT_CONNECTION_LOST`), serta heartbeat periodik tiap **30 detik** (`SYSCTRL_INTERVAL_MS`).
- **Ukuran buffer**: `512` byte (LWT: `384` byte).

#### Varian Online / Heartbeat

```json
{
  "MCID": "ETL-ESP32-001",
  "MAC": "88:57:21:8E:59:54",
  "device": "Eternal",
  "model": "Eternal-ESP32",
  "VER": "3.4.0",
  "STS": "ON",
  "online": 1,
  "MCIP": "192.168.25.104",
  "ssid": "Kukang Atas",
  "rssi": -58,
  "signal_quality": "Sangat Kuat",
  "disconnect_reason": "NONE",
  "disconnect_count": 0,
  "mqtt_tx": 124,
  "mqtt_rx": 3,
  "db_synced": 1,
  "db_events": 18,
  "time": "Rabu, 23 Desember 2026 23:26:00 WIB"
}
```

#### Varian Offline / LWT (Last Will & Testament)

Dikirim otomatis oleh broker (QoS `1`, `retained: true`) saat ESP32 putus mendadak atau mati. Field `time` tidak disertakan karena payload LWT disusun statis saat proses connect.

```json
{
  "MCID": "ETL-ESP32-001",
  "MAC": "88:57:21:8E:59:54",
  "device": "Eternal",
  "model": "Eternal-ESP32",
  "VER": "3.4.0",
  "STS": "OFF",
  "online": 0,
  "MCIP": "192.168.25.104",
  "ssid": "Kukang Atas",
  "rssi": -100,
  "signal_quality": "Offline",
  "disconnect_reason": "LWT_CONNECTION_LOST"
}
```

#### Deskripsi Field

| Field | Tipe | Keterangan / Nilai |
| :--- | :--- | :--- |
| `MCID` | string | ID seri perangkat (`ETL-ESP32-001`) |
| `MAC` | string | Alamat MAC WiFi ESP32 |
| `device` | string | Nama perangkat (`Eternal`) |
| `model` | string | Model perangkat (`Eternal-ESP32`) |
| `VER` | string | Versi firmware (`3.4.0`) |
| `STS` | string | `"ON"` saat online, `"OFF"` saat offline/LWT |
| `online` | int | `1` saat online, `0` saat offline/LWT |
| `MCIP` | string | IP lokal STA (atau IP SoftAP saat mode AP Config) |
| `ssid` | string | Nama WiFi yang terhubung (atau SSID AP saat mode AP Config) |
| `rssi` | int | Kuat sinyal WiFi dalam dBm (`-100` saat offline) |
| `signal_quality` | string | `"Sangat Kuat"` (`≥ -60`), `"Baik"` (`≥ -70`), `"Sedang"` (`≥ -80`), `"Lemah"` (`< -80`), atau `"Offline"` |
| `disconnect_reason` | string | `"NONE"` saat online; alasan putus saat offline (mis. `"LWT_CONNECTION_LOST"`, `"WEB_CONFIG_AP"`, `"WIFI_RECONFIG"`, `"MQTT_RECONFIG"`) |
| `disconnect_count` | uint32 | *(Online/heartbeat)* Total kejadian terputus sejak boot |
| `mqtt_tx` | uint32 | *(Online/heartbeat)* Total paket MQTT terkirim sejak boot |
| `mqtt_rx` | uint32 | *(Online/heartbeat)* Total paket MQTT diterima sejak boot |
| `db_synced` | int | *(Online/heartbeat)* Status koneksi/autentikasi ke PAP Core / PostgreSQL (`1` = OK, `0` = belum) |
| `db_events` | uint32 | *(Online/heartbeat)* Total event yang berhasil disinkronkan ke API/DB |
| `time` | string | *(Online/heartbeat)* Timestamp WIB |

---

### 3.2 `/Eternal/Power_time` — Uptime & Kesehatan Hardware ESP32

- **Arah**: Publish
- **Retained**: `true`
- **Trigger**: Saat boot/reconnect dan periodik tiap **10 detik** (`POWER_TIME_INTERVAL_MS`).
- **Ukuran buffer**: `576` byte.

```json
{
  "MCID": "ETL-ESP32-001",
  "MAC": "88:57:21:8E:59:54",
  "device": "Eternal",
  "uptime_sec": 3725,
  "powertime": "1h 02m 05s",
  "power_time_hms": "01:02:05",
  "device_health": "OPTIMAL",
  "device_health_code": 3,
  "chip_temp": 46.7,
  "cpu_mhz": 160,
  "ram_total_bytes": 327680,
  "ram_used_bytes": 141200,
  "ram_used_pct": 43.1,
  "ram_min_free_bytes": 165824,
  "free_heap": 186480,
  "mem_total_bytes": 1310720,
  "mem_used_bytes": 1112733,
  "mem_free_bytes": 197987,
  "mem_used_pct": 84.9,
  "flash_chip_bytes": 4194304,
  "time": "Rabu, 23 Desember 2026 23:26:00 WIB"
}
```

#### Deskripsi Field

| Field | Tipe | Keterangan / Nilai |
| :--- | :--- | :--- |
| `MCID`, `MAC`, `device` | string | Field identitas kanonik |
| `uptime_sec` | uint32 | Lama perangkat menyala sejak boot (detik) |
| `powertime` | string | Format ringkas uptime (mis. `1h 02m 05s`, `12m 30s`, `45s`) |
| `power_time_hms` | string | Format uptime `HH:MM:SS` |
| `device_health` | string | `"OPTIMAL"`, `"PERHATIAN"`, `"MQTT WAIT"`, `"OFFLINE"`, atau `"AP CONFIG"` |
| `device_health_code` | uint8 | `3` = OPTIMAL, `2` = PERHATIAN / AP CONFIG, `1` = MQTT WAIT, `0` = OFFLINE |
| `chip_temp` | float | Suhu internal chip ESP32 (°C, 1 desimal) |
| `cpu_mhz` | uint32 | Frekuensi CPU aktif dalam MHz (`160` MHz) |
| `ram_total_bytes` | uint32 | Total ukuran heap RAM (`ESP.getHeapSize()`) |
| `ram_used_bytes` | uint32 | Jumlah RAM heap terpakai (byte) |
| `ram_used_pct` | float | Persentase RAM heap terpakai (1 desimal) |
| `ram_min_free_bytes` | uint32 | Minimum free heap terendah sejak boot (`ESP.getMinFreeHeap()`) |
| `free_heap` | uint32 | Sisa heap RAM bebas saat ini (byte) |
| `mem_total_bytes` | uint32 | Total partisi program sketch + ruang bebas (byte) |
| `mem_used_bytes` | uint32 | Ukuran firmware/sketch terpakai (byte) |
| `mem_free_bytes` | uint32 | Sisa ruang sketch bebas (byte) |
| `mem_used_pct` | float | Persentase penggunaan partisi sketch (1 desimal) |
| `flash_chip_bytes` | uint32 | Kapasitas total chip Flash ESP32 (byte) |
| `time` | string | Timestamp WIB |

---

### 3.3 `/Eternal/suhu` — Sensor Lingkungan DHT11 & Kenyamanan Termal

- **Arah**: Publish
- **Retained**: `true`
- **Trigger**: Saat boot (jika pembacaan awal valid) dan periodik tiap **5 detik** (`SENSOR_INTERVAL_MS`) ketika sensor DHT11 berhasil dibaca (`suhu` dan `humidity` bukan `NaN`).
- **Ukuran buffer**: `448` byte.

```json
{
  "MCID": "ETL-ESP32-001",
  "MAC": "88:57:21:8E:59:54",
  "device": "Eternal",
  "suhu": 27.4,
  "humidity": 62.0,
  "heat_index": 29.1,
  "discomfort_index": 24.7,
  "dew_point": 19.5,
  "air_quality": "Sejuk",
  "air_quality_code": 2,
  "humidity_status": "Ideal",
  "thermal_method": "Thom-DI/SNI-03-6572",
  "time": "Rabu, 23 Desember 2026 23:26:00 WIB"
}
```

#### Deskripsi Field

| Field | Tipe | Keterangan / Nilai |
| :--- | :--- | :--- |
| `MCID`, `MAC`, `device` | string | Field identitas kanonik |
| `suhu` | float | Suhu udara dari DHT11 (°C, 1 desimal) |
| `humidity` | float | Kelembaban relatif dari DHT11 (%, 1 desimal) |
| `heat_index` | float | Heat Index (°C, 1 desimal) — *dikirim jika finite/bukan `NaN`* |
| `discomfort_index` | float | Thom's Discomfort Index / DI (°C, 1 desimal) — *dikirim jika bukan `NaN`* |
| `dew_point` | float | Titik embun / Dew Point (°C, 1 desimal) — *dikirim jika bukan `NaN`* |
| `air_quality` | string | `"Dingin"` (`DI < 21.0`), `"Sejuk"` (`21.0 ≤ DI ≤ 25.8`), `"Panas"` (`DI > 25.8`), atau `"Menunggu Sensor"` |
| `air_quality_code` | uint8 | `0` = Menunggu Sensor, `1` = Dingin, `2` = Sejuk, `3` = Panas |
| `humidity_status` | string | `"Kering"` (`< 40%`), `"Ideal"` (`40% – 65%`), `"Lembab"` (`> 65%`), atau `"Menunggu"` |
| `thermal_method` | string | Metode perhitungan tetap: `"Thom-DI/SNI-03-6572"` |
| `time` | string | Timestamp WIB |

---

### 3.4 `/Eternal/attendance/status` — Status Sesi Kerja Aktif & Stopwatch Live

- **Arah**: Publish
- **Retained**: `true`
- **Trigger**:
  - Saat boot / reconnect MQTT
  - Langsung setelah **Check-In** (`WORKING`) maupun **Check-Out** (`STANDBY`)
  - Periodik tiap **10 detik** (`WORK_STATUS_INTERVAL_MS`) **hanya ketika `isWorking == true`** (tidak mengirim spam saat `STANDBY`).
- **Catatan desain**: Sengaja menggunakan field `active_uid` dan `active_user` (bukan `uid`/`nama`/`event`) agar consumer backend memperbarui status sesi aktif tanpa membuat baris log absensi palsu.
- **Ukuran buffer**: `768` byte.

```json
{
  "MCID": "ETL-ESP32-001",
  "MAC": "88:57:21:8E:59:54",
  "device": "Eternal",
  "work_active": 1,
  "work_status": "WORKING",
  "active_uid": "A3F72B91",
  "active_user": "Budi Santoso",
  "active_username": "budi_s",
  "active_role": "Operator",
  "check_in_time": "Rabu, 23 Desember 2026 22:00:00 WIB",
  "work_elapsed_sec": 5160,
  "work_elapsed_str": "01:26:00",
  "shift_target_sec": 28800,
  "work_progress_pct": 17,
  "overtime_sec": 0,
  "overtime_hms": "00:00:00",
  "offline_work_sec": 0,
  "offline_queue_count": 0,
  "session_recovered": 0,
  "last_work_duration_sec": 28920,
  "last_work_duration_str": "08:02:00",
  "total_work_sec": 34080,
  "total_work_sessions": 1,
  "time": "Rabu, 23 Desember 2026 23:26:00 WIB"
}
```

#### Deskripsi Field

| Field | Tipe | Keterangan / Nilai |
| :--- | :--- | :--- |
| `MCID`, `MAC`, `device` | string | Field identitas kanonik |
| `work_active` | int | `1` jika sedang bekerja, `0` jika standby |
| `work_status` | string | `"WORKING"` atau `"STANDBY"` |
| `active_uid` | string | UID pekerja yang sedang aktif (`"-"` saat standby) |
| `active_user` | string | Nama pekerja aktif (`"Standby"` saat standby) |
| `active_username` | string | Username pekerja aktif (`"-"` saat standby) |
| `active_role` | string | Role pekerja aktif (`"-"` saat standby) |
| `check_in_time` | string | Waktu Check-In sesi aktif (atau sesi terakhir saat standby) |
| `work_elapsed_sec` | uint32 | Durasi berjalan sesi aktif (detik, `0` saat standby) |
| `work_elapsed_str` | string | Format `HH:MM:SS` durasi berjalan |
| `shift_target_sec` | uint32 | Target durasi shift (default `28800` detik = 8 jam) |
| `work_progress_pct` | uint8 | Progres shift `0` – `100` (%) |
| `overtime_sec` | uint32 | Durasi lembur melebihi target shift (detik) |
| `overtime_hms` | string | Format `HH:MM:SS` durasi lembur |
| `offline_work_sec` | uint32 | Total detik bekerja saat WiFi/MQTT terputus pada sesi aktif |
| `offline_queue_count` | uint8 | Jumlah sesi kerja di NVS yang belum tersinkronisasi ke server |
| `session_recovered` | int | `1` jika sesi aktif dipulihkan dari NVS setelah reboot, `0` jika tidak |
| `last_work_duration_sec` | uint32 | Durasi sesi kerja terakhir yang sudah selesai (detik) |
| `last_work_duration_str` | string | Format `HH:MM:SS` sesi kerja terakhir |
| `total_work_sec` | uint32 | Akumulasi total detik kerja seluruh sesi + sesi berjalan |
| `total_work_sessions` | uint32 | Total jumlah sesi kerja yang telah selesai |
| `time` | string | Timestamp WIB |

---

### 3.5 `/Eternal/attendance` — Event Transaksi Absensi Kerja

- **Arah**: Publish
- **Retained**: `false` *(mencegah replay transaksi absensi lama saat consumer reconnect)*
- **Trigger**: Hanya saat transaksi absensi benar-benar terjadi (Check-In / Check-Out via NFC, perintah remote MQTT, atau sinkronisasi antrean offline dari NVS).
- **Ukuran buffer**: `1024` byte.

```json
{
  "MCID": "ETL-ESP32-001",
  "MAC": "88:57:21:8E:59:54",
  "device": "Eternal",
  "event": "WORK_CHECK_OUT",
  "session_id": 12,
  "uid": "A3F72B91",
  "nama": "Budi Santoso",
  "username": "budi_s",
  "role": "Operator",
  "work_status": "COMPLETED",
  "work_active": 0,
  "check_in_time": "Rabu, 23 Desember 2026 15:20:00 WIB",
  "check_out_time": "Rabu, 23 Desember 2026 23:26:00 WIB",
  "work_duration_sec": 29160,
  "work_duration_hms": "08:06:00",
  "work_duration_detail": "8 Jam 6 Menit 0 Detik",
  "suhu_in": 28.0,
  "humidity_in": 60.0,
  "suhu_out": 27.4,
  "humidity_out": 62.0,
  "user_total_work_sec": 115200,
  "user_total_work_hms": "32:00:00",
  "user_total_sessions": 4,
  "offline_duration_sec": 0,
  "overtime_sec": 360,
  "overtime_hms": "00:06:00",
  "shift_target_sec": 28800,
  "recovered_session": 0,
  "synced_from_offline": 0,
  "total_work_sec": 256400,
  "total_work_sessions": 12,
  "tap_count": 25,
  "granted_count": 24,
  "whitelist_count": 5,
  "time": "Rabu, 23 Desember 2026 23:26:00 WIB"
}
```

#### Deskripsi Field

| Field | Tipe | Keterangan / Nilai |
| :--- | :--- | :--- |
| `MCID`, `MAC`, `device` | string | Field identitas kanonik |
| `event` | string | `"WORK_CHECK_IN"`, `"WORK_CHECK_OUT"`, `"MQTT_REMOTE_CHECKIN"`, `"MQTT_REMOTE_CHECKOUT"`, atau alasan finish lainnya |
| `session_id` | uint32 | ID urut sesi kerja |
| `uid` | string | UID kartu NFC pekerja (atau `"REMOTE"` untuk check-in remote) |
| `nama` | string | Nama lengkap pekerja |
| `username` | string | Username pekerja |
| `role` | string | Role/jabatan pekerja (mis. `"Admin"`, `"Operator"`) |
| `work_status` | string | `"WORKING"` (saat Check-In) atau `"COMPLETED"` (saat Check-Out) |
| `work_active` | int | `1` saat `WORKING`, `0` saat `COMPLETED` |
| `check_in_time` | string | Timestamp WIB saat Check-In |
| `check_out_time` | string | `"SEDANG BEKERJA"` (saat Check-In) atau timestamp WIB saat Check-Out |
| `work_duration_sec` | uint32 | Durasi sesi kerja dalam detik (`0` saat Check-In) |
| `work_duration_hms` | string | Format `HH:MM:SS` durasi sesi |
| `work_duration_detail` | string | Format teks lengkap (mis. `"8 Jam 6 Menit 0 Detik"`) |
| `suhu_in` / `humidity_in` | float | Suhu (°C) & kelembaban (%) saat Check-In *(dikirim jika finite)* |
| `suhu_out` / `humidity_out` | float | Suhu (°C) & kelembaban (%) saat Check-Out *(dikirim jika finite)* |
| `user_total_work_sec` | uint32 | Akumulasi total detik kerja milik pekerja ini |
| `user_total_work_hms` | string | Format `HH:MM:SS` akumulasi kerja pekerja ini |
| `user_total_sessions` | uint32 | Total sesi kerja selesai milik pekerja ini |
| `offline_duration_sec` | uint32 | Detik bekerja dalam kondisi offline selama sesi ini |
| `overtime_sec` | uint32 | Detik lembur melebihi `shift_target_sec` |
| `overtime_hms` | string | Format `HH:MM:SS` lembur |
| `shift_target_sec` | uint32 | Target durasi shift dalam detik |
| `recovered_session` | int | `1` jika sesi dipulihkan dari NVS setelah reboot, `0` jika tidak |
| `synced_from_offline` | int | `1` jika event dikirim ulang dari antrean offline NVS, `0` jika realtime |
| `total_work_sec` | uint32 | Total akumulasi detik kerja seluruh pekerja di perangkat |
| `total_work_sessions` | uint32 | Total sesi kerja selesai seluruh pekerja di perangkat |
| `tap_count` | uint32 | Total seluruh tap kartu NFC sejak boot |
| `granted_count` | uint32 | Total tap kartu yang diterima sejak boot |
| `whitelist_count` | uint8 | Jumlah kartu terdaftar di whitelist lokal perangkat |
| `time` | string | Timestamp WIB |

---

### 3.6 `/Eternal/rfid` — Event Kartu RFID/NFC Non-Absensi

- **Arah**: Publish
- **Retained**: `false`
- **Trigger**: Hanya untuk event kartu **non-absensi** (Check-In dan Check-Out tidak lagi mengirim ke topik ini):
  - Kartu ditolak / belum terdaftar (`status: "denied"`, `action: "NFC_DENIED"`)
  - Pendaftaran kartu baru (`status: "registered"`, `action: "REGISTER_USER"` / `"DEVICE_REG_MODE"` / `"DEVICE_AUTO_REG"` / `"DEVICE_BTN_QUICK_REG"`)
  - Kloning kartu selesai (`status: "cloned"`, `action: "NFC_CLONED"`)
- **Ukuran buffer**: `448` byte.

```json
{
  "MCID": "ETL-ESP32-001",
  "MAC": "88:57:21:8E:59:54",
  "device": "Eternal",
  "uid": "DEADBEEF",
  "status": "denied",
  "action": "NFC_DENIED",
  "nama": "Belum Terdaftar",
  "username": "-",
  "role": "Guest",
  "tap_count": 26,
  "granted_count": 24,
  "denied_count": 2,
  "whitelist_count": 5,
  "time": "Rabu, 23 Desember 2026 23:26:00 WIB"
}
```

#### Deskripsi Field

| Field | Tipe | Keterangan / Nilai |
| :--- | :--- | :--- |
| `MCID`, `MAC`, `device` | string | Field identitas kanonik |
| `uid` | string | UID kartu RFID/NFC (HEX kapital tanpa spasi) |
| `status` | string | `"denied"`, `"registered"`, atau `"cloned"` |
| `action` | string | `"NFC_DENIED"`, `"REGISTER_USER"`, `"DEVICE_REG_MODE"`, `"DEVICE_AUTO_REG"`, `"DEVICE_BTN_QUICK_REG"`, atau `"NFC_CLONED"` |
| `nama` | string | Nama pemilik kartu (atau `"Belum Terdaftar"` bila ditolak) |
| `username` | string | Username pemilik kartu dari whitelist (`"-"` jika belum ada) |
| `role` | string | Role pemilik kartu (`"Guest"` jika belum terdaftar) |
| `tap_count` | uint32 | Total seluruh tap kartu NFC sejak boot |
| `granted_count` | uint32 | Total tap kartu yang diterima sejak boot |
| `denied_count` | uint32 | Total tap kartu yang ditolak sejak boot |
| `whitelist_count` | uint8 | Jumlah kartu terdaftar di whitelist lokal |
| `time` | string | Timestamp WIB |

---

### 3.7 `/Eternal/attendance/cmd` — Perintah Remote Masuk

- **Arah**: Subscribe (diterima oleh ESP32 di `mqttCallback()`)
- **Format**: JSON object dengan key wajib `cmd`.

#### Contoh Payload

```json
{
  "cmd": "on",
  "uid": "REMOTE",
  "nama": "Remote Worker"
}
```

#### Daftar Perintah yang Didukung

| Nilai `cmd` | Field Opsional | Aksi pada ESP32 |
| :--- | :--- | :--- |
| `"on"`, `"checkin"`, `"start"` | `uid` (default `"REMOTE"`), `nama` (default `"Remote Worker"`) | Memulai sesi kerja (`MQTT_REMOTE_CHECKIN`) |
| `"off"`, `"checkout"`, `"finish"` | — | Menyelesaikan sesi kerja aktif (`MQTT_REMOTE_CHECKOUT`) |
| `"toggle"` | — | Check-In jika standby, Check-Out jika sedang bekerja |
| `"webconfig_on"` | — | Putus MQTT secara bersih & aktifkan AP Web Config (`Eternal-Setup`) |
| `"webconfig_off"` | — | Matikan AP Web Config dan kembali ke mode STA |
