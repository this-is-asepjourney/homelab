# PT MQTT Collector (`pt-mqtt-collector`)

Service penghubung terisolasi dari **MQTT Broker PT (`10.109.25.97:1883`)** ke **MQTT Broker Homelab (`100.78.113.53:1883` via Tailscale)** menggunakan Python, Paho MQTT (QoS 1), SQLite persistent FIFO buffer, dan Docker.

## 1. Struktur Folder
- `app/`: `main.py`, `source_client.py`, `destination_client.py`, `message_router.py`, `buffer.py`, `config.py`
- `config/topics.yaml`: daftar topic subscribe, prefix `company/pt`, filter loop, dan daftar 5 mesin target (`SSE-03A`, `LHZ-033`, `AN-3015DP`, `LHZ-034S`, `WB013`)
- `data/collector.db`: antrean SQLite persisten saat koneksi rumah/Tailscale putus
- `Dockerfile`, `docker-compose.yml`, `.env.example`

## 2. Deployment di Server PT (`/opt/homelab/pt-mqtt-collector/`)
1. Pastikan audit konektivitas Tailscale + port `1883` source PT (`10.109.25.97`) dan destination rumah (`100.78.113.53`) sudah berhasil.
2. Salin folder `pt-mqtt-collector` ke `/opt/homelab/pt-mqtt-collector/` pada mesin PT yang terpasang Tailscale.
3. Buat `.env`:
   ```bash
   cd /opt/homelab/pt-mqtt-collector
   cp .env.example .env
   nano .env
   ```
   Pastikan `DEST_MQTT_HOST=100.78.113.53` (IP Tailscale homelab rumah) dan isi `DEST_MQTT_PASSWORD` (serta credential source bila broker PT membutuhkan login).
4. Jalankan container:
   ```bash
   docker compose up -d --build
   docker logs -f pt-mqtt-collector
   ```
5. Cek health & metrics lokal collector:
   ```bash
   curl -s http://127.0.0.1:9108/healthz
   ```

## 3. Mapping Topic
- `/SysCtrl` → `company/pt/SysCtrl`
- `/Event/Cnt` → `company/pt/Event/Cnt`
- `/Event/Handling` → `company/pt/Event/Handling`
- `/Event/Mchn_time` → `company/pt/Event/Mchn_time`
- `/Heatpress` → `company/pt/Heatpress`
- `<Mesin>/...` → `company/pt/<Mesin>/...`
- Health & status mesin otomatis: `company/pt/_collector/status` & `company/pt/_collector/machine/<machine_id>`
