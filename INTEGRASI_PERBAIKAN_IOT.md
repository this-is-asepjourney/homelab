# Panduan Integrasi `perbaikan-iot` × Aaron Core v3.5 × PostgreSQL 16

Dokumen ini menjadi acuan teknis untuk mengintegrasikan proyek **`perbaikan-iot`** (manajemen tiket, histori perbaikan, dan maintenance perangkat IoT) agar berkolaborasi penuh dengan **Aaron Core v3.5** dan **PostgreSQL 16** di server homelab (Dell OptiPlex 7050, Intel Core i3-7100, RAM 3.2 GiB).

---

## 1. Arsitektur Kolaborasi

```mermaid
flowchart LR
    DEV["Perangkat IoT (ESP32 Eternal / PT Industrial)"] -->|MQTT| MQ["Mosquitto (mosquitto:1883)"]
    MQ -->|"Subscribe aaron/#, /SysCtrl, /Eternal/#"| AC["Aaron Core v3.5 (aaron-core:8090)"]
    AC -->|"Rule Engine Webhook (Auto-Tiket)"| APP["perbaikan-iot (Apps Layer)"]
    APP -->|"API + X-Aaron-Key (Read Device / Publish / Upload)"| AC
    APP -->|"SQL Pool max=5"| PG[("PostgreSQL 16 (DB: perbaikan_iot)")]
    AC -->|"SQL Pool + Streaming Backup"| PG_CORE[("PostgreSQL 16 (aaron_core / eternal_iot)")]
    AC -->|"fput_object / S3 Upload"| S3["MinIO / Silo S3 (minio:9000)"]
    APP -->|"Foto/Bukti Perbaikan via Aaron"| S3
```

### Pembagian Peran (Separation of Concerns)

| Komponen | Tanggung Jawab Utama | Catatan |
| :--- | :--- | :--- |
| **`perbaikan-iot`** | Tiket perbaikan, log tindakan teknisi, jadwal maintenance preventif, SLA & UI teknisi | Tidak perlu menyimpan log MQTT mentah per detik |
| **Aaron Core v3.5** | Event Hub MQTT (`aaron_mqtt_logs`), dedup & retensi, Rule Engine (`aaron_rules`), Auto-Discovery Flow, Backup streaming ke MinIO, API Gateway & RBAC | Satu sumber kebenaran untuk status perangkat, telemetri, dan automasi |
| **PostgreSQL 16** | Penyimpanan relasional terisolasi per domain: DB **`perbaikan_iot`** (transaksional), `aaron_core` (control-plane), `eternal_iot` (absensi & telemetri Eternal) | `max_connections=60` dibagi seluruh layanan di server |

---

## 2. Parameter Koneksi & Environment Variables (`.env`)

Gunakan alamat **Docker Internal** bila `perbaikan-iot` berjalan di jaringan Docker `homelab`, atau alamat **LAN / Tailscale** bila berjalan langsung di host atau komputer dev.

| Layanan | Dalam Docker (`homelab`) | Dari Host / LAN | Dari Tailscale |
| :--- | :--- | :--- | :--- |
| **PostgreSQL 16** | `postgres:5432` | `192.168.25.105:5432` | `100.78.113.53:5432` |
| **Aaron Core v3.5** | `http://aaron-core:8090` | `http://192.168.25.105:8090` | `http://100.78.113.53:8090` |
| **Mosquitto MQTT** | `mosquitto:1883` | `192.168.25.105:1883` | `100.78.113.53:1883` |
| **MinIO / Silo S3** | `http://minio:9000` | `http://192.168.25.105:9000` | `http://100.78.113.53:9000` |

### Contoh `.env` untuk `perbaikan-iot`

```env
# --- Database PostgreSQL 16 (Database Khusus perbaikan_iot) ---
PG_HOST=postgres
PG_PORT=5432
PG_USER=fadb
PG_PASSWORD=<SESUAIKAN_DENGAN_ENV_HOMELAB>
PG_DB=perbaikan_iot
PG_POOL_MIN=1
PG_POOL_MAX=5
DATABASE_URL=postgresql://fadb:<PASSWORD>@postgres:5432/perbaikan_iot

# --- Integrasi Aaron Core v3.5 ---
AARON_CORE_URL=http://aaron-core:8090
# Scoped API Key khusus workspace perbaikan-iot (role: developer)
AARON_API_KEY=<SCOPED_KEY_DARI_POST_API_KEYS>

# --- MQTT (Opsional jika tidak lewat HTTP bridge Aaron Core) ---
MQTT_BROKER_HOST=mosquitto
MQTT_BROKER_PORT=1883
MQTT_USERNAME=useriot
MQTT_PASSWORD=<SESUAIKAN_DENGAN_ENV_HOMELAB>
MQTT_PREFIX=aaron/perbaikan-iot

# --- Webhook Security (Verifikasi payload dari Aaron Brain) ---
WEBHOOK_SECRET=<GANTI_SECRET_ACAK>
APP_PORT=3106
TZ=Asia/Jakarta
```

> **Header Autentikasi Aaron Core**: Seluruh request terautentikasi ke Aaron Core wajib mengirim header **`X-Aaron-Key: <API_KEY>`** (diverifikasi oleh `aaron-core/app/auth.py`). Jangan menggunakan `AARON_API_KEY` master (`owner`) di kode aplikasi; gunakan **Scoped API Key** khusus project `perbaikan-iot` dengan role `developer`.

---

## 3. Setup Database PostgreSQL (`perbaikan_iot`)

### 3.1 Buat Database

**Opsi A — Melalui Aaron Core API (role `owner`)** *(atau lewat UI: `Data → Databases & SQL → Buat DB`)*:

```bash
curl -X POST http://192.168.25.105:8090/api/databases/create \
  -H "X-Aaron-Key: <OWNER_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"engine":"postgresql","database_name":"perbaikan_iot"}'
```

**Opsi B — Melalui `psql` di server**:

```bash
docker exec -it postgres psql -U fadb -d postgres \
  -c "CREATE DATABASE perbaikan_iot OWNER fadb;" \
  -c "GRANT ALL PRIVILEGES ON DATABASE perbaikan_iot TO fadb;"
```

### 3.2 Skema SQL Idempoten (`perbaikan_iot`)

Jalankan di database **`perbaikan_iot`** (melalui DbGate / Adminer / `psql -d perbaikan_iot`):

```sql
-- 1. Tiket Perbaikan Perangkat IoT
CREATE TABLE IF NOT EXISTS iot_repair_tickets (
    id BIGSERIAL PRIMARY KEY,
    ticket_code VARCHAR(32) NOT NULL UNIQUE,       -- mis. RPR-20261231-001
    device_serial VARCHAR(64) NOT NULL,            -- mis. ETL-ESP32-001 (merujuk MCID)
    source_group VARCHAR(32) NOT NULL DEFAULT 'eternal', -- eternal, pt, sysctrl, manual
    source_rule VARCHAR(120) DEFAULT '',           -- nama aaron_rules pemicu jika auto-tiket
    severity VARCHAR(16) NOT NULL DEFAULT 'medium',-- low, medium, high, critical
    status VARCHAR(24) NOT NULL DEFAULT 'open',    -- open, in_progress, waiting_part, resolved, closed
    title VARCHAR(180) NOT NULL,
    description TEXT DEFAULT '',
    diagnosis TEXT DEFAULT '',
    resolution TEXT DEFAULT '',
    assigned_to VARCHAR(80) DEFAULT '',
    reported_by VARCHAR(80) DEFAULT 'aaron-brain',
    evidence_urls JSONB DEFAULT '[]'::jsonb,       -- link / object key MinIO via Aaron
    metadata JSONB DEFAULT '{}'::jsonb,            -- snapshot suhu/rssi/disconnect_reason saat kejadian
    opened_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    resolved_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 2. Kronologi / Log Tindakan Teknisi & Perubahan Status
CREATE TABLE IF NOT EXISTS iot_repair_logs (
    id BIGSERIAL PRIMARY KEY,
    ticket_id BIGINT NOT NULL REFERENCES iot_repair_tickets(id) ON DELETE CASCADE,
    actor VARCHAR(80) NOT NULL DEFAULT 'system',
    action_type VARCHAR(32) NOT NULL DEFAULT 'note', -- created, status_change, note, part_replaced, photo_added
    old_status VARCHAR(24) DEFAULT '',
    new_status VARCHAR(24) DEFAULT '',
    message TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 3. Jadwal Maintenance Preventif Perangkat
CREATE TABLE IF NOT EXISTS iot_device_maintenance (
    id SERIAL PRIMARY KEY,
    device_serial VARCHAR(64) NOT NULL,
    task_name VARCHAR(140) NOT NULL,
    interval_days INT NOT NULL DEFAULT 30,
    last_done_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
    next_due_at TIMESTAMP WITH TIME ZONE NOT NULL,
    assigned_to VARCHAR(80) DEFAULT '',
    status VARCHAR(24) NOT NULL DEFAULT 'scheduled', -- scheduled, due, overdue, paused
    notes TEXT DEFAULT '',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- Indexes untuk query cepat dan deduplikasi auto-tiket
CREATE INDEX IF NOT EXISTS idx_repair_tickets_device_status
    ON iot_repair_tickets (device_serial, status);
CREATE INDEX IF NOT EXISTS idx_repair_tickets_opened_at
    ON iot_repair_tickets (opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_repair_logs_ticket_time
    ON iot_repair_logs (ticket_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_maintenance_due
    ON iot_device_maintenance (status, next_due_at);

GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO fadb;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO fadb;
```

> **Catatan Lintas-Database PostgreSQL**: PostgreSQL **tidak** mendukung query langsung lintas database seperti `eternal_iot.iot_devices` atau `aaron_core.aaron_mqtt_logs`. Untuk mengambil info perangkat, status online/offline, atau log MQTT terbaru, **`perbaikan-iot` wajib memanggil API Aaron Core** (`GET /api/eternal/summary`, `GET /api/iot/pt/summary`, `GET /api/mqtt/logs`), bukan melakukan coupling langsung ke tabel internal database lain.

### 3.3 Backup & Restore via Aaron Core

Aaron Core v3.5 menggunakan **streaming backup per 64 KB chunk** langsung ke disk dan `fput_object` ke bucket MinIO `backups` (aman dalam batas RAM `256m`):

```bash
# Backup manual PostgreSQL perbaikan_iot
curl -X POST http://192.168.25.105:8090/api/databases/backup \
  -H "X-Aaron-Key: <DEVELOPER_OR_OWNER_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"engine":"postgresql","database_name":"perbaikan_iot"}'
```

---

## 4. Registrasi & Kolaborasi dengan Aaron Core v3.5

### 4.1 Buat Workspace Project & Scoped API Key

```bash
# 1. Daftarkan workspace perbaikan-iot (role: owner)
curl -X POST http://192.168.25.105:8090/api/projects \
  -H "X-Aaron-Key: <OWNER_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "slug": "perbaikan-iot",
    "name": "Perbaikan IoT",
    "description": "Manajemen tiket perbaikan, histori teknisi & maintenance preventif perangkat IoT",
    "status": "active",
    "local_domain": "perbaikan-iot.homelab",
    "public_domain": "repair.homelabfa.online",
    "db_name": "perbaikan_iot",
    "minio_bucket": "images",
    "mqtt_prefix": "aaron/perbaikan-iot/#",
    "service_slugs": ["perbaikan-iot", "postgres", "mosquitto", "minio"]
  }'

# 2. Terbitkan Scoped API Key khusus project ini (simpan nilai key yang dikembalikan!)
curl -X POST http://192.168.25.105:8090/api/api-keys \
  -H "X-Aaron-Key: <OWNER_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "perbaikan-iot-backend",
    "project_slug": "perbaikan-iot",
    "role": "developer"
  }'
```

### 4.2 Daftarkan Service Registry & Routing

```bash
# Registrasi ke aaron_services
curl -X POST http://192.168.25.105:8090/api/services \
  -H "X-Aaron-Key: <OWNER_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "slug": "perbaikan-iot",
    "name": "Perbaikan IoT",
    "category": "web-app",
    "description": "Sistem tiket perbaikan & maintenance perangkat IoT",
    "internal_url": "http://perbaikan-iot:3106",
    "local_domain": "perbaikan-iot.homelab",
    "public_domain": "repair.homelabfa.online",
    "port": 3106,
    "protocol": "http",
    "health_endpoint": "http://perbaikan-iot:3106/api/health",
    "container_name": "perbaikan-iot",
    "managed_by": "docker-compose"
  }'

# Sinkronkan Nginx vhost lokal (*.homelab) & reload
curl -X POST http://192.168.25.105:8090/api/routing/sync/perbaikan-iot \
  -H "X-Aaron-Key: <OWNER_API_KEY>"

# (Opsional) Tambah rute Cloudflare Tunnel
curl -X POST http://192.168.25.105:8090/api/dns/routes \
  -H "X-Aaron-Key: <OWNER_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"subdomain":"repair","service":"http://host.docker.internal:3106","note":"Perbaikan IoT"}'
```

### 4.3 Auto-Discovery di Aaron Blueprint Flow

Aaron Core membaca label Docker **`aaron.layer`** dan **`aaron.connects_to`** (didukung di `aaron-core/app/docker_manager.py`) untuk menempatkan dan menghubungkan modul secara otomatis di canvas **Flow**.

Contoh `docker-compose.yml` untuk repo `perbaikan-iot`:

```yaml
services:
  perbaikan-iot:
    build: .
    container_name: perbaikan-iot
    init: true
    restart: unless-stopped
    mem_limit: 192m
    mem_reservation: 64m
    ports:
      - "3106:3106"
    env_file:
      - .env
    labels:
      aaron.layer: "apps"
      aaron.connects_to: "postgres:sql,aaron-core:http,mosquitto:mqtt,minio:s3"
    healthcheck:
      test: ["CMD-SHELL", "curl -fsS http://127.0.0.1:3106/api/health || exit 1"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 25s
    networks:
      - homelab

networks:
  homelab:
    external: true
```

Jika `perbaikan-iot` dijalankan **di luar Docker** (langsung di host), tambahkan relasi secara manual ke Flow:

```bash
curl -X POST http://192.168.25.105:8090/api/topology/links \
  -H "X-Aaron-Key: <DEVELOPER_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"from_node":"aaron-core","to_node":"perbaikan-iot","label":"Webhook Tiket","protocol":"http"}'
```

### 4.4 Standar Topik MQTT & HTTP Bridge

Aaron Core **sudah otomatis men-subscribe `aaron/#`**. Dengan memakai prefix **`aaron/perbaikan-iot/<device_serial>/<event>`**, fungsi `classify_mqtt_message()` di Aaron Core otomatis mengklasifikasikan:
- `source_group` → `"aaron"`
- `device_id` → dari field `MCID` atau `device_serial`
- `event_type` → dari field `event` atau `status`

#### Contoh Payload Standar

Topik: `aaron/perbaikan-iot/ETL-ESP32-001/ticket_created`

```json
{
  "MCID": "ETL-ESP32-001",
  "device_serial": "ETL-ESP32-001",
  "event": "ticket_created",
  "ticket_code": "RPR-20261231-001",
  "status": "open",
  "severity": "high",
  "technician": "budi_s",
  "summary": "Sensor DHT11 overheat (>35C)",
  "time": "2026-12-31T10:15:00+07:00"
}
```

#### Publish / Ingest lewat HTTP (tanpa library MQTT di client)

- Publish ke broker Mosquitto via Aaron: `POST /api/mqtt/publish`
  ```json
  {
    "topic": "aaron/perbaikan-iot/ETL-ESP32-001/ticket_resolved",
    "payload": "{\"MCID\":\"ETL-ESP32-001\",\"event\":\"ticket_resolved\",\"ticket_code\":\"RPR-20261231-001\",\"status\":\"resolved\"}",
    "qos": 0,
    "retain": false
  }
  ```
- Catat event langsung ke Aaron Hub (tanpa roundtrip broker): `POST /api/mqtt/ingest`
  ```json
  {
    "topic": "aaron/perbaikan-iot/ETL-ESP32-001/note",
    "payload": {"MCID": "ETL-ESP32-001", "event": "part_replaced", "note": "Ganti modul DHT11"},
    "qos": 0,
    "retained": false
  }
  ```

### 4.5 Automasi Aaron Brain (`aaron_rules`) → Auto-Tiket Webhook

Aaron Core dapat otomatis membuka tiket di `perbaikan-iot` saat aturan IoT terpicu (lengkap dengan `cooldown_sec` dan `quiet_hours`).

```bash
# Rule 1: Buka tiket saat perangkat Eternal OFFLINE (/SysCtrl -> STS == OFF)
curl -X POST http://192.168.25.105:8090/api/rules \
  -H "X-Aaron-Key: <SCOPED_DEVELOPER_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Auto-Tiket Eternal Offline",
    "trigger_type": "mqtt",
    "source_group": "eternal",
    "topic_contains": "/SysCtrl",
    "field_name": "STS",
    "operator": "==",
    "threshold": "OFF",
    "action_notify": true,
    "action_webhook_url": "http://perbaikan-iot:3106/api/webhooks/aaron",
    "cooldown_sec": 900,
    "quiet_hours": "23:00-06:00",
    "is_enabled": true
  }'

# Rule 2: Buka tiket saat suhu DHT11 > 35°C (/Eternal/suhu)
curl -X POST http://192.168.25.105:8090/api/rules \
  -H "X-Aaron-Key: <SCOPED_DEVELOPER_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Auto-Tiket Eternal Overheat (>35C)",
    "trigger_type": "mqtt",
    "source_group": "eternal",
    "topic_contains": "/Eternal/suhu",
    "field_name": "suhu",
    "operator": ">",
    "threshold": "35",
    "action_notify": true,
    "action_webhook_url": "http://perbaikan-iot:3106/api/webhooks/aaron",
    "cooldown_sec": 1800,
    "is_enabled": true
  }'
```

### 4.6 Endpoint Aaron Core yang Siap Dipakai `perbaikan-iot`

| Method & Endpoint | Fungsi di `perbaikan-iot` |
| :--- | :--- |
| `GET /api/eternal/summary` | Daftar perangkat Eternal, status online/offline, suhu, heap, RSSI & sesi aktif |
| `GET /api/iot/pt/summary` | Ringkasan 5 mesin PT Industrial & status konektivitasnya |
| `GET /api/mqtt/logs?group=eternal&device=ETL-ESP32-001&limit=50` | Riwayat log MQTT per perangkat untuk konteks diagnosa di halaman detail tiket |
| `GET /api/mqtt/live?group=aaron&limit=30` | Feed event MQTT live (in-memory buffer, super ringan) |
| `GET /api/stream` | SSE real-time stream (status topology, telemetry, event) |
| `GET /api/relay/server-pulse` | Ringkasan kesehatan server (cached Redis) untuk widget status tanpa polling Prometheus |
| `POST /api/storage/upload` | Upload foto/bukti perbaikan (`multipart/form-data`: `bucket`, `file`) ke MinIO |
| `POST /api/databases/backup` | Picu backup streaming `.sql.gz` `perbaikan_iot` ke MinIO |

---

## 5. Contoh Implementasi Singkat

### 5.1 Python (FastAPI + `psycopg2` Pool `maxconn=5`)

```python
import os
from datetime import datetime, timezone
import httpx
from fastapi import FastAPI, Header, HTTPException
from psycopg2.pool import ThreadedConnectionPool

app = FastAPI()
pg_pool = ThreadedConnectionPool(
    minconn=1,
    maxconn=int(os.getenv("PG_POOL_MAX", "5")),
    dsn=os.environ["DATABASE_URL"],
)

AARON_URL = os.getenv("AARON_CORE_URL", "http://aaron-core:8090")
AARON_KEY = os.getenv("AARON_API_KEY", "")


@app.get("/api/health")
def health():
    return {"ok": True, "service": "perbaikan-iot"}


@app.post("/api/webhooks/aaron")
async def receive_aaron_alert(payload: dict, x_webhook_secret: str | None = Header(default=None)):
    # Opsional: aktifkan verifikasi secret bila diset di webhook header
    device = str(payload.get("device_id") or payload.get("MCID") or "UNKNOWN")[:64]
    rule_name = str(payload.get("rule_name") or payload.get("title") or "Aaron Alert")[:120]
    message = str(payload.get("message") or "")

    conn = pg_pool.getconn()
    try:
        with conn.cursor() as cur:
            # Deduplikasi: jangan buat tiket ganda jika masih ada tiket terbuka untuk rule & device yang sama
            cur.execute(
                """
                SELECT ticket_code FROM iot_repair_tickets
                WHERE device_serial = %s AND source_rule = %s AND status IN ('open', 'in_progress')
                LIMIT 1
                """,
                (device, rule_name),
            )
            existing = cur.fetchone()
            if existing:
                return {"ok": True, "deduplicated": True, "ticket_code": existing[0]}

            ticket_code = f"RPR-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
            cur.execute(
                """
                INSERT INTO iot_repair_tickets
                    (ticket_code, device_serial, source_group, source_rule, severity, title, description)
                VALUES (%s, %s, %s, %s, 'high', %s, %s)
                RETURNING id
                """,
                (ticket_code, device, str(payload.get("source_group") or "eternal"), rule_name, rule_name, message),
            )
            ticket_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO iot_repair_logs (ticket_id, actor, action_type, new_status, message) VALUES (%s, 'aaron-brain', 'created', 'open', %s)",
                (ticket_id, f"Auto-tiket dari Aaron Rule: {rule_name}"),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise HTTPException(status_code=500, detail="Gagal menyimpan tiket")
    finally:
        pg_pool.putconn(conn)

    # Laporkan balik ke Aaron MQTT Hub agar tercatat di timeline & Flow
    if AARON_KEY:
        async with httpx.AsyncClient(timeout=4.0) as client:
            await client.post(
                f"{AARON_URL}/api/mqtt/publish",
                headers={"X-Aaron-Key": AARON_KEY},
                json={
                    "topic": f"aaron/perbaikan-iot/{device}/ticket_created",
                    "payload": {
                        "MCID": device,
                        "event": "ticket_created",
                        "ticket_code": ticket_code,
                        "status": "open",
                        "title": rule_name,
                    },
                },
            )
    return {"ok": True, "ticket_code": ticket_code}
```

### 5.2 Node.js (`pg` Pool `max: 5` + `fetch`)

```js
import express from "express";
import pg from "pg";

const app = express();
app.use(express.json());

const pool = new pg.Pool({
  connectionString: process.env.DATABASE_URL,
  min: 1,
  max: Number(process.env.PG_POOL_MAX || 5),
  idleTimeoutMillis: 30000,
});

app.post("/api/webhooks/aaron", async (req, res) => {
  const device = String(req.body.device_id || req.body.MCID || "UNKNOWN").slice(0, 64);
  const ruleName = String(req.body.rule_name || req.body.title || "Aaron Alert").slice(0, 120);
  const ticketCode = `RPR-${Date.now()}`;

  const client = await pool.connect();
  try {
    const dup = await client.query(
      `SELECT ticket_code FROM iot_repair_tickets
       WHERE device_serial = $1 AND source_rule = $2 AND status IN ('open','in_progress') LIMIT 1`,
      [device, ruleName]
    );
    if (dup.rowCount > 0) return res.json({ ok: true, deduplicated: true, ticket_code: dup.rows[0].ticket_code });

    await client.query("BEGIN");
    const ins = await client.query(
      `INSERT INTO iot_repair_tickets (ticket_code, device_serial, source_rule, severity, title, description)
       VALUES ($1, $2, $3, 'high', $3, $4) RETURNING id`,
      [ticketCode, device, ruleName, String(req.body.message || "")]
    );
    await client.query(
      `INSERT INTO iot_repair_logs (ticket_id, actor, action_type, new_status, message)
       VALUES ($1, 'aaron-brain', 'created', 'open', $2)`,
      [ins.rows[0].id, `Auto-tiket dari Aaron Rule: ${ruleName}`]
    );
    await client.query("COMMIT");
  } catch (err) {
    await client.query("ROLLBACK");
    return res.status(500).json({ ok: false, error: err.message });
  } finally {
    client.release();
  }

  await fetch(`${process.env.AARON_CORE_URL}/api/mqtt/publish`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Aaron-Key": process.env.AARON_API_KEY },
    body: JSON.stringify({
      topic: `aaron/perbaikan-iot/${device}/ticket_created`,
      payload: { MCID: device, event: "ticket_created", ticket_code: ticketCode, status: "open" },
    }),
  }).catch(() => {});

  res.json({ ok: true, ticket_code: ticketCode });
});
```

---

## 6. Guardrail Efisiensi Server (i3-7100, RAM 3.2 GiB)

- **Batasi pool koneksi PostgreSQL** maksimal `maxconn=5` (shared `max_connections=60` untuk semua container).
- **Batasi memori container** `mem_limit: 192m` (Node.js tambahkan `NODE_OPTIONS=--max-old-space-size=144`).
- **Hindari menulis telemetry mentah berfrekuensi tinggi** ke `perbaikan_iot`. Simpan hanya tiket, log teknisi, dan snapshot saat kejadian — riwayat MQTT sudah ditangani `aaron_mqtt_logs` dengan dedup & retensi otomatis Aaron Core.
- **Gunakan `GET /api/relay/server-pulse`** untuk indikator kondisi server di UI (ringan & ter-cache Redis) daripada memanggil Prometheus langsung.
- **Upload bukti foto/PDF** ke MinIO lewat `POST /api/storage/upload` agar tidak membebani volume container atau PostgreSQL dengan BLOB besar.

---

## 7. Checklist Verifikasi End-to-End

1. **Cek database & tabel**:
   ```bash
   docker exec -it postgres psql -U fadb -d perbaikan_iot -c "\dt"
   ```
2. **Cek koneksi & auth ke Aaron Core menggunakan Scoped Key**:
   ```bash
   curl -fsS -H "X-Aaron-Key: <SCOPED_KEY>" http://192.168.25.105:8090/api/eternal/summary | head -c 300
   ```
3. **Uji publish event perbaikan ke MQTT Hub Aaron**:
   ```bash
   curl -X POST http://192.168.25.105:8090/api/mqtt/ingest \
     -H "X-Aaron-Key: <SCOPED_KEY>" \
     -H "Content-Type: application/json" \
     -d '{"topic":"aaron/perbaikan-iot/ETL-ESP32-001/test","payload":{"MCID":"ETL-ESP32-001","event":"integration_check","status":"ok"}}'
   ```
4. **Cek apakah event masuk ke `aaron_mqtt_logs`**:
   ```bash
   curl -fsS -H "X-Aaron-Key: <SCOPED_KEY>" "http://192.168.25.105:8090/api/mqtt/logs?group=aaron&limit=5"
   ```
5. **Cek node muncul & terhubung di Aaron Blueprint Flow**: buka dashboard Aaron → tab **Flow**, pastikan `perbaikan-iot` terhubung ke `postgres`, `aaron-core`, `mosquitto`, dan `minio`.
6. **Uji backup streaming database `perbaikan_iot`**:
   ```bash
   curl -X POST http://192.168.25.105:8090/api/databases/backup \
     -H "X-Aaron-Key: <SCOPED_KEY>" \
     -H "Content-Type: application/json" \
     -d '{"engine":"postgresql","database_name":"perbaikan_iot"}'
   ```
