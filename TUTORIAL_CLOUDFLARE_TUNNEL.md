# Tutorial Setup Cloudflare Tunnel & Updater Terbaru (`cloudflared`)

Panduan lengkap untuk mengekspos layanan homelab (`~/homelab`, server `fa`) ke publik secara aman menggunakan **Cloudflare Tunnel (`cloudflared`)** metode terbaru (**Remotely Managed Tunnel** via `TUNNEL_TOKEN`), sekaligus tutorial implementasi **updater otomatis terbaru**.

> **Catatan arsitektur:** Repo ini sudah menambahkan service `cloudflared` ke [docker-compose.yml](docker-compose.yml) menggunakan `profiles: ["tunnel"]` agar stack lokal ([up_homelab.sh](up_homelab.sh)) tetap berjalan normal sebelum token Cloudflare diisi.

---

## 1. Prasyarat

1. **Akun Cloudflare** (paket Free sudah cukup).
2. **Domain aktif** yang DNS/Nameserver-nya sudah diarahkan ke Cloudflare (misal: `domainkamu.com`).
3. Repo `homelab` terbaru sudah di-pull ke server Ubuntu `fa` (`~/homelab`).

---

## 2. Alur Arsitektur

```text
Internet (HTTPS)
   │
   ▼
Cloudflare Edge (TLS + WAF + Cloudflare Access/OTP)
   │  (outbound encrypted tunnel — tanpa buka port router/port forwarding!)
   ▼
Container: cloudflared (network: homelab)
   ├── http://nextcloud:80        -> Nextcloud
   ├── http://nodered:1880        -> Node-RED (disarankan pakai Cloudflare Access)
   ├── http://uptime-kuma:3001    -> Uptime Kuma
   ├── http://minio:9001          -> MinIO Console (disarankan pakai Cloudflare Access)
   ├── http://minio:9000          -> MinIO / Silo S3 API
   ├── http://prometheus:9090     -> Prometheus (WAJIB Cloudflare Access)
   ├── http://cadvisor:8080       -> cAdvisor (WAJIB Cloudflare Access)
   └── http://host.docker.internal:<port> -> Project Host & Stack Lain:
       • 3100 financial-app   • 3101 stock-umkm
       • 3103 archflow        • 3104 iot-device-registry
       • 3010 tio-dashboard   • 8010 tio-backend
       • 8095 dozzle          • 8000 coolify
       (atau via http://homelab-router:80 dengan HTTP Host Header)
```

> **Keunggulan:** Tidak perlu membuka port `80`/`443` di router rumah, tidak perlu IP publik statis, dan aman untuk koneksi CGNAT.

---

## 3. Membuat Tunnel di Cloudflare One / Zero Trust Dashboard

1. Login ke **Cloudflare One / Zero Trust Dashboard**: <https://one.dash.cloudflare.com/>
2. Di sidebar kiri, buka **Networks** → **Tunnels** (di beberapa tampilan dashboard terbaru: **Networking** → **Tunnels**).
3. Klik **Create a tunnel**.
4. Pilih tipe connector **Cloudflared** → klik **Next**.
5. Beri nama tunnel (misal: `homelab-fa`) → klik **Save tunnel**.
6. Pada bagian **Choose your environment**, pilih **Docker**.
7. Kamu akan melihat perintah seperti:
   ```bash
   docker run cloudflare/cloudflared:latest tunnel --no-autoupdate run --token eyJhIjoi...
   ```
   **Salin hanya nilai token** setelah `--token` (string panjang dimulai dari `eyJh...`). **Jangan commit token ke Git!**

---

## 4. Konfigurasi di Server Homelab (`~/homelab`)

### 4.1 Tambahkan Token ke `.env`

File `.env` sudah ada di `.gitignore`, sehingga aman untuk menyimpan secret. Tambahkan variabel berikut di `~/homelab/.env`:

```env
CLOUDFLARE_TUNNEL_TOKEN=eyJhIjoi...ganti_dengan_token_asli_kamu...
NEXTCLOUD_PUBLIC_DOMAIN=cloud.domainkamu.com
```

### 4.2 Jalankan Service `cloudflared`

Masuk ke folder homelab di server, lalu jalankan hanya service `cloudflared` (memakai profile `tunnel`):

```bash
cd ~/homelab
docker compose --profile tunnel up -d cloudflared
```

### 4.3 Verifikasi Koneksi Tunnel

```bash
docker logs -f --tail 30 cloudflared
```

Pastikan muncul baris **`Registered tunnel connection`** (biasanya 4 koneksi ke edge Cloudflare). Di dashboard Cloudflare → **Networks** → **Tunnels**, status tunnel akan berubah menjadi **HEALTHY**.

> **Catatan:** Karena `cloudflared` memakai `profiles: ["tunnel"]`, perintah `docker compose up -d` biasa atau `./up_homelab.sh` tidak akan menyalakannya kecuali kamu menambahkan `--profile tunnel`. Container tetap otomatis menyala saat server reboot karena memakai `restart: unless-stopped`.

---

## 5. Mapping Public Hostnames di Cloudflare Dashboard

Buka tunnel `homelab-fa` → tab **Public Hostnames** → **Add a public hostname**.

| Layanan | Public Hostname (contoh) | Service Type | URL Origin | Rekomendasi Keamanan |
|---|---|---|---|---|
| **Nextcloud** | `cloud.domainkamu.com` | `HTTP` | `nextcloud:80` | Publik (aktifkan 2FA di Nextcloud) |
| **Uptime Kuma** | `status.domainkamu.com` | `HTTP` | `uptime-kuma:3001` | Publik (status page) atau Cloudflare Access untuk admin |
| **Node-RED** | `nodered.domainkamu.com` | `HTTP` | `nodered:1880` | **Cloudflare Access (OTP Email)** |
| **MinIO Console** | `minio.domainkamu.com` | `HTTP` | `minio:9001` | **Cloudflare Access (OTP Email)** |
| **MinIO / Silo S3 API** | `s3.domainkamu.com` | `HTTP` | `minio:9000` | Publik hanya untuk bucket `download` |
| **Prometheus** | `prom.domainkamu.com` | `HTTP` | `prometheus:9090` | **WAJIB Cloudflare Access** (atau jangan diekspos) |
| **cAdvisor** | `cadvisor.domainkamu.com` | `HTTP` | `cadvisor:8080` | **WAJIB Cloudflare Access** (atau jangan diekspos) |
| **financial-app** | `finance.domainkamu.com` | `HTTP` | `host.docker.internal:3100` | Publik / sesuai kebutuhan |
| **stock-umkm** | `stock.domainkamu.com` | `HTTP` | `host.docker.internal:3101` | Publik / sesuai kebutuhan |
| **archflow** | `archflow.domainkamu.com` | `HTTP` | `host.docker.internal:3103` | Publik / sesuai kebutuhan |
| **iot-device-registry** | `iot.domainkamu.com` | `HTTP` | `host.docker.internal:3104` | Publik / Cloudflare Access |
| **TIO Dashboard** | `tio.domainkamu.com` | `HTTP` | `host.docker.internal:3010` | **Cloudflare Access (OTP Email)** |
| **TIO Backend API** | `tio-api.domainkamu.com` | `HTTP` | `host.docker.internal:8010` | Sesuai kebutuhan (API auth) |
| **Dozzle (Logs)** | `logs.domainkamu.com` | `HTTP` | `host.docker.internal:8095` | **WAJIB Cloudflare Access** |
| **Coolify** | `coolify.domainkamu.com` | `HTTP` | `host.docker.internal:8000` | **WAJIB Cloudflare Access** (jangan buka bebas!) |

> **Perhatian container `cloudflared` lama:** Jika sebelumnya sempat menjalankan `docker run --name cloudflared ... --token TOKEN_RAHASIA`, hapus dulu dengan `docker rm -f cloudflared` sebelum menjalankan `docker compose --profile tunnel up -d cloudflared` agar terhubung ke network `homelab` dan menggunakan token asli dari `.env`.

> **Alternatif routing project host via `homelab-router`:**
> Jika ingin semua request project tetap melewati Nginx (`homelab-router:80`, misalnya untuk mempertahankan `client_max_body_size` atau aturan Nginx), isi **URL** = `homelab-router:80`, lalu buka **Additional application settings → HTTP Settings → HTTP Host Header** dan isi domain `.homelab` lokalnya (misal: `stock-umkm.homelab`).

> **JANGAN expose langsung ke publik:** `mysql` (`:3306`), `postgres` (`:5432`), `redis` (`:6379`), dan `mosquitto` (`:1883`) — layanan tersebut tetap cukup lewat LAN/Tailscale.

---

## 6. Konfigurasi Tambahan Khusus Nextcloud (Jika Diekspos)

Variabel `NEXTCLOUD_TRUSTED_DOMAINS` hanya dibaca saat volume Nextcloud **pertama kali dibuat**. Untuk Nextcloud yang **sudah berjalan**, jalankan perintah `occ` berikut di server (ganti `cloud.domainkamu.com` sesuai domain kamu):

```bash
# 1. Tambahkan domain publik ke trusted_domains
docker exec -u www-data nextcloud php occ config:system:set trusted_domains 10 --value="cloud.domainkamu.com"

# 2. Paksa URL menggunakan HTTPS (penting di belakang Cloudflare Tunnel)
docker exec -u www-data nextcloud php occ config:system:set overwriteprotocol --value="https"
docker exec -u www-data nextcloud php occ config:system:set overwritehost --value="cloud.domainkamu.com"

# 3. Trust reverse proxy header dari jaringan Docker internal & Cloudflare
docker exec -u www-data nextcloud php occ config:system:set trusted_proxies 0 --value="172.16.0.0/12"
docker exec -u www-data nextcloud php occ config:system:set trusted_proxies 1 --value="192.168.0.0/16"
docker exec -u www-data nextcloud php occ config:system:set forwarded_for_headers 0 --value="HTTP_X_FORWARDED_FOR"
docker exec -u www-data nextcloud php occ config:system:set forwarded_for_headers 1 --value="HTTP_CF_CONNECTING_IP"
```

> **Catatan upload file Nextcloud:** Paket **Cloudflare Free** membatasi ukuran request HTTP maksimal **100 MB** per chunk/request. Jika upload file besar di web Nextcloud gagal (`413 Payload Too Large`), aktifkan chunking Nextcloud di client atau atur `max_chunk_size` di `config.php` menjadi misal `50 MB`:
> ```bash
> docker exec -u www-data nextcloud php occ config:app:set files max_chunk_size --value 52428800
> ```

---

## 7. Tutorial Implementasi Updater Terbaru untuk `cloudflared`

### Kenapa `--no-autoupdate` Dipakai di Docker?

Menurut dokumentasi resmi Cloudflare, **`cloudflared` di dalam Docker tidak boleh melakukan self-update** karena filesystem container bersifat immutable. Flag `tunnel --no-autoupdate run` sudah diaktifkan di [docker-compose.yml](docker-compose.yml), sehingga update dilakukan di level **container image** (`cloudflare/cloudflared:latest`).

Berikut **3 opsi updater terbaru** yang bisa dipilih:

---

### Opsi A — Script [update-cloudflared.sh](scripts/update-cloudflared.sh) + `systemd` Timer *(Direkomendasikan)*

Keunggulan:
- **Paling aman:** Tidak perlu memasang `/var/run/docker.sock` ke container pihak ketiga.
- **Zero unnecessary downtime:** Membandingkan image ID terlebih dulu dan me-recreate `cloudflared` **hanya jika ada image baru**.
- **Hemat RAM:** Cocok untuk OptiPlex 7050 Micro karena tidak ada daemon updater tambahan yang standby di RAM.

#### Langkah 1: Beri izin eksekusi & uji coba manual

```bash
cd ~/homelab
chmod +x scripts/update-cloudflared.sh

# Cek saja apakah ada versi baru (tidak restart container)
./scripts/update-cloudflared.sh --check

# Jalankan update nyata
./scripts/update-cloudflared.sh
```

#### Langkah 2: Otomatiskan dengan `systemd` Timer (setiap minggu, Minggu 04:00 WIB)

Buat file service `/etc/systemd/system/cloudflared-updater.service`:

```bash
sudo tee /etc/systemd/system/cloudflared-updater.service >/dev/null <<EOF
[Unit]
Description=Update cloudflared Docker container if a newer image is available
After=docker.service network-online.target
Requires=docker.service

[Service]
Type=oneshot
WorkingDirectory=/home/$USER/homelab
ExecStart=/home/$USER/homelab/scripts/update-cloudflared.sh
EOF
```

Buat file timer `/etc/systemd/system/cloudflared-updater.timer`:

```bash
sudo tee /etc/systemd/system/cloudflared-updater.timer >/dev/null <<'EOF'
[Unit]
Description=Weekly check and update for cloudflared container

[Timer]
OnCalendar=Sun *-*-* 04:00:00
RandomizedDelaySec=15m
Persistent=true

[Install]
WantedBy=timers.target
EOF
```

*(Pastikan path `/home/$USER/homelab` sesuai lokasi repo homelab di server `fa`, misalnya `/home/fa/homelab`.)*

Aktifkan timer:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now cloudflared-updater.timer

# Cek jadwal timer berikutnya
systemctl list-timers cloudflared-updater.timer

# Tes eksekusi langsung & lihat log
sudo systemctl start cloudflared-updater.service
sudo journalctl -u cloudflared-updater.service -n 30 --no-pager
```

*(Alternatif sederhana jika tidak ingin memakai `systemd` timer, gunakan `crontab -e`:)*
```cron
0 4 * * 0 cd $HOME/homelab && ./scripts/update-cloudflared.sh >> /tmp/cloudflared-updater.log 2>&1
```

---

### Opsi B — Alternatif Container Auto-Updater Terbaru: `nicholas-fedor/watchtower`

> **Penting:** Repository lama **`containrrr/watchtower` resmi di-archive (read-only) pada 17 Desember 2025** dan bermasalah pada Docker Engine API terbaru (29+). **Jangan gunakan `containrrr/watchtower` lagi.**

Sebagai pengganti drop-in terbaru yang masih aktif dikembangkan, gunakan fork **`ghcr.io/nicholas-fedor/watchtower:latest`** (juga tersedia di Docker Hub sebagai `nickfedor/watchtower:latest`).

Jika ingin menggunakannya **hanya untuk `cloudflared`** (bukan database/Nextcloud agar tidak break mendadak):

1. Tambahkan label opt-in pada service `cloudflared` di `docker-compose.yml`:
   ```yaml
   labels:
     - "com.centurylinklabs.watchtower.enable=true"
   ```
2. Tambahkan service `watchtower` terpisah (mis. di profile `updater` atau file `docker-compose.updater.yml`):
   ```yaml
   services:
     watchtower:
       image: ghcr.io/nicholas-fedor/watchtower:latest
       container_name: watchtower
       restart: unless-stopped
       mem_limit: 48m
       volumes:
         - /var/run/docker.sock:/var/run/docker.sock
       environment:
         TZ: Asia/Jakarta
         WATCHTOWER_LABEL_ENABLE: "true"
         WATCHTOWER_CLEANUP: "true"
         WATCHTOWER_SCHEDULE: "0 0 4 * * 0"   # Setiap Minggu pukul 04:00
   ```
3. Jalankan:
   ```bash
   docker compose -f docker-compose.updater.yml up -d
   ```

> **Catatan keamanan:** Watchtower memerlukan mount `/var/run/docker.sock` (akses penuh ke daemon Docker). Untuk keamanan maksimal pada server yang terekspos publik, **Opsi A (`scripts/update-cloudflared.sh` + `systemd` timer)** tetap lebih disarankan.

---

### Opsi C — Notifikasi Update Saja dengan `Diun` (Tanpa Auto-Restart)

Jika kamu ingin diberi tahu lewat **Telegram / Discord** setiap kali ada versi `cloudflared` terbaru lalu mengupdate manual saat siap, gunakan **Diun** (`crazymax/diun:latest`) alih-alih auto-update. Setelah menerima notifikasi, cukup jalankan:

```bash
cd ~/homelab
docker compose --profile tunnel pull cloudflared
docker compose --profile tunnel up -d --no-deps cloudflared
```

---

## 8. Checklist Keamanan Sebelum Publik

1. **Aktifkan Cloudflare Access (Zero Trust → Access → Applications)** untuk seluruh panel admin/monitoring (`nodered`, `minio`, `prometheus`, `cadvisor`). Gunakan kebijakan *One-Time PIN (Email)* agar hanya email kamu yang bisa membuka halaman tersebut.
2. **SSL/TLS Mode di Cloudflare Dashboard → SSL/TLS:** pilih **Full** atau **Full (strict)** (jangan *Flexible* agar tidak terjadi redirect loop).
3. **Pastikan semua kredensial default sudah diganti** di `.env` (terutama Nextcloud, MinIO, MySQL, PostgreSQL, dan MQTT).
4. **Jangan ekspos database & broker** (`mysql`, `postgres`, `redis`, `mosquitto`) sebagai Public Hostname.
5. **Cek versi `cloudflared` aktif kapan saja:**
   ```bash
   docker exec cloudflared cloudflared --version
   ```

---

## 9. Troubleshooting Cepat

| Gejala | Penyebab Umum | Solusi |
|---|---|---|
| `502 Bad Gateway` di domain publik | URL Origin di Cloudflare salah atau container target mati | Gunakan **nama service Docker** (`nextcloud:80`, bukan `localhost:8080`) dan pastikan container berstatus `Up` (`docker compose ps`) |
| `Error: Provided Tunnel token is not valid` | Token terpotong / mengandung spasi / belum diisi di `.env` | Salin ulang string token setelah `--token` ke `CLOUDFLARE_TUNNEL_TOKEN=` di `.env`, lalu `docker compose --profile tunnel up -d --force-recreate cloudflared` |
| Nextcloud `Access through untrusted domain` | Domain publik belum terdaftar di `config.php` | Jalankan perintah `occ config:system:set trusted_domains ...` pada Bagian 6 |
| Nextcloud redirect loop (`ERR_TOO_MANY_REDIRECTS`) | `overwriteprotocol` belum `https` atau mode SSL/TLS Cloudflare `Flexible` | Set `overwriteprotocol=https` dan ubah SSL/TLS Cloudflare ke **Full** |
| Upload Nextcloud >100 MB gagal | Limit request paket Cloudflare Free | Set `max_chunk_size` Nextcloud menjadi 50 MB (`52428800`) pada Bagian 6 |
| Node-RED / Uptime Kuma tidak real-time | Koneksi WebSocket terganggu | Pastikan Origin URL langsung ke `nodered:1880` / `uptime-kuma:3001` (atau `homelab-router:80` yang sudah mendukung `Upgrade` WebSocket) |
| Update gagal di `update-cloudflared.sh` | Tidak ada koneksi internet atau token kosong di `.env` | Jalankan `./scripts/update-cloudflared.sh --check` dan cek output error serta `docker logs cloudflared` |
