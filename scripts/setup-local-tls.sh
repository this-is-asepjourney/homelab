#!/usr/bin/env bash
# Generate a local Homelab Root CA + wildcard TLS certificate (*.homelab, *.tailscale.homelab)
# and enable Nginx HTTPS (:443) termination for core services without breaking HTTP (:80).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CERT_DIR="${ROOT_DIR}/router/certs"
CONF_OUT="${ROOT_DIR}/router/conf.d/01-tls-core-services.conf"

LAN_IP="${SERVER_LAN_IP:-192.168.25.105}"
TS_IP="${SERVER_TS_IP:-100.78.113.53}"

mkdir -p "${CERT_DIR}"

if [ ! -f "${CERT_DIR}/homelab-ca.key" ] || [ ! -f "${CERT_DIR}/homelab-ca.crt" ]; then
  echo "[TLS] Generating local Homelab Root CA..."
  openssl req -x509 -new -nodes -newkey rsa:2048 -sha256 -days 3650 \
    -subj "/C=ID/O=Homelab/CN=Homelab Local Root CA" \
    -keyout "${CERT_DIR}/homelab-ca.key" \
    -out "${CERT_DIR}/homelab-ca.crt"
fi

EXT_FILE="$(mktemp)"
cat > "${EXT_FILE}" <<EOF
authorityKeyIdentifier=keyid,issuer
basicConstraints=CA:FALSE
keyUsage=digitalSignature,nonRepudiation,keyEncipherment,dataEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:homelab,DNS:*.homelab,DNS:*.tailscale.homelab,IP:${LAN_IP},IP:${TS_IP}
EOF

echo "[TLS] Generating wildcard certificate for *.homelab, *.tailscale.homelab, ${LAN_IP}, ${TS_IP}..."
openssl req -new -nodes -newkey rsa:2048 \
  -subj "/C=ID/O=Homelab/CN=*.homelab" \
  -keyout "${CERT_DIR}/homelab.key" \
  -out "${CERT_DIR}/homelab.csr"

openssl x509 -req -in "${CERT_DIR}/homelab.csr" \
  -CA "${CERT_DIR}/homelab-ca.crt" -CAkey "${CERT_DIR}/homelab-ca.key" -CAcreateserial \
  -out "${CERT_DIR}/homelab.crt" -days 825 -sha256 -extfile "${EXT_FILE}"

rm -f "${EXT_FILE}" "${CERT_DIR}/homelab.csr"
chmod 600 "${CERT_DIR}/homelab-ca.key" "${CERT_DIR}/homelab.key"
chmod 644 "${CERT_DIR}/homelab-ca.crt" "${CERT_DIR}/homelab.crt"

cat > "${CONF_OUT}" <<'NGINX'
# Auto-generated HTTPS (:443) TLS termination for Homelab Core Services
# Import router/certs/homelab-ca.crt into your client OS/browser to trust locally.

server {
    listen 443 ssl default_server;
    http2 on;
    server_name homelab api.homelab api.tailscale.homelab _;
    ssl_certificate     /etc/nginx/certs/homelab.crt;
    ssl_certificate_key /etc/nginx/certs/homelab.key;
    ssl_protocols       TLSv1.2 TLSv1.3;
    client_max_body_size 100M;
    location / {
        set $upstream_pap_api http://pap-api:8000;
        proxy_pass $upstream_pap_api;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
    }
}

server {
    listen 443 ssl;
    http2 on;
    server_name nodered.homelab nodered.tailscale.homelab;
    ssl_certificate     /etc/nginx/certs/homelab.crt;
    ssl_certificate_key /etc/nginx/certs/homelab.key;
    ssl_protocols       TLSv1.2 TLSv1.3;
    client_max_body_size 50M;
    location / {
        set $upstream_nodered http://nodered:1880;
        proxy_pass $upstream_nodered;
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }
}

server {
    listen 443 ssl;
    http2 on;
    server_name nextcloud.homelab nextcloud.tailscale.homelab;
    ssl_certificate     /etc/nginx/certs/homelab.crt;
    ssl_certificate_key /etc/nginx/certs/homelab.key;
    ssl_protocols       TLSv1.2 TLSv1.3;
    client_max_body_size 2G;
    location / {
        set $upstream_nextcloud http://nextcloud:80;
        proxy_pass $upstream_nextcloud;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
    }
}

server {
    listen 443 ssl;
    http2 on;
    server_name minio.homelab minio.tailscale.homelab;
    ssl_certificate     /etc/nginx/certs/homelab.crt;
    ssl_certificate_key /etc/nginx/certs/homelab.key;
    ssl_protocols       TLSv1.2 TLSv1.3;
    client_max_body_size 1G;
    proxy_buffering off;
    proxy_request_buffering off;
    location / {
        set $upstream_minio_console http://minio:9001;
        proxy_pass $upstream_minio_console;
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        chunked_transfer_encoding off;
    }
}
NGINX

echo "[TLS] Done! Certs saved in ${CERT_DIR} and Nginx HTTPS vhosts written to ${CONF_OUT}."
echo "[TLS] homelab-router will auto-reload within 5 seconds (or run: docker compose up -d homelab-router)."
