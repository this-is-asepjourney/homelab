# Homelab Unified Storage (Managed by Aaron Core)

Seluruh storage lokal dan Object Storage (MinIO / Silo S3) kini dirapikan dan dikelola melalui **Aaron Core** (`http://aaron.homelab` / `:8090`).

## Struktur Direktori
- `config/`: Pengaturan terpusat (`notification_settings.json`, `prometheus_settings.json`) yang dibaca dan dikelola Aaron Core.
- `backups/`: Snapshot backup lokal & arsip migrasi (disinkronkan ke MinIO bucket `backups`).
- `uploads/`: Staging area upload/export melalui Aaron Storage Gateway.
- `manifest.json`: Katalog bucket S3 dan pemetaan path lokal yang digunakan Aaron Core.
