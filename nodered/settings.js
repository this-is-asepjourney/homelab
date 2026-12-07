/**
 * Homelab Node-RED Configuration
 * Serves the Node-RED Flow Editor at `/` (`http://nodered.homelab` / `:1880`)
 * and the lightweight built-in Observability Dashboards at `/dashboard/*`.
 */
const fs = require('fs');
const http = require('http');
const https = require('https');
const path = require('path');

/**
 * Native Node.js HTTP/HTTPS JSON GET helper (safe inside Node-RED vm function sandbox).
 */
function httpGetJson(targetUrl, timeoutMs = 8000) {
    return new Promise((resolve, reject) => {
        let parsed;
        try {
            parsed = new URL(targetUrl);
        } catch (err) {
            return reject(new Error('Invalid URL: ' + targetUrl));
        }
        const transport = parsed.protocol === 'https:' ? https : http;
        const req = transport.request(
            parsed,
            { method: 'GET', headers: { Accept: 'application/json' } },
            (res) => {
                let raw = '';
                res.setEncoding('utf8');
                res.on('data', (chunk) => { raw += chunk; });
                res.on('end', () => {
                    if (res.statusCode < 200 || res.statusCode >= 300) {
                        return reject(new Error(`HTTP ${res.statusCode}: ${raw.slice(0, 160)}`));
                    }
                    try {
                        resolve(JSON.parse(raw));
                    } catch (e) {
                        reject(new Error(`Invalid JSON from ${parsed.host}${parsed.pathname}: ${e.message}`));
                    }
                });
            }
        );
        req.setTimeout(timeoutMs, () => {
            req.destroy(new Error(`Request timeout (${timeoutMs}ms) for ${parsed.host}${parsed.pathname}`));
        });
        req.on('error', reject);
        req.end();
    });
}

/**
 * Native Node.js HTTP/HTTPS plain text GET helper (for Prometheus /metrics scraping).
 */
function httpGetText(targetUrl, timeoutMs = 4000) {
    return new Promise((resolve, reject) => {
        let parsed;
        try {
            parsed = new URL(targetUrl);
        } catch (err) {
            return reject(new Error('Invalid URL: ' + targetUrl));
        }
        const transport = parsed.protocol === 'https:' ? https : http;
        const req = transport.request(
            parsed,
            { method: 'GET', headers: { Accept: 'text/plain,*/*' } },
            (res) => {
                let raw = '';
                res.setEncoding('utf8');
                res.on('data', (chunk) => { raw += chunk; });
                res.on('end', () => {
                    if (res.statusCode < 200 || res.statusCode >= 300) {
                        return reject(new Error(`HTTP ${res.statusCode}: ${raw.slice(0, 120)}`));
                    }
                    resolve(raw);
                });
            }
        );
        req.setTimeout(timeoutMs, () => {
            req.destroy(new Error(`Request timeout (${timeoutMs}ms) for ${parsed.host}${parsed.pathname}`));
        });
        req.on('error', reject);
        req.end();
    });
}

/**
 * Native Node.js HTTP/HTTPS JSON POST helper (safe inside Node-RED vm function sandbox).
 */
function httpPostJson(targetUrl, payloadObj, timeoutMs = 8000) {
    return new Promise((resolve, reject) => {
        let parsed;
        try {
            parsed = new URL(targetUrl);
        } catch (err) {
            return reject(new Error('Invalid URL: ' + targetUrl));
        }
        const bodyStr = JSON.stringify(payloadObj || {});
        const transport = parsed.protocol === 'https:' ? https : http;
        const req = transport.request(
            parsed,
            {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'Content-Length': Buffer.byteLength(bodyStr),
                    Accept: 'application/json'
                }
            },
            (res) => {
                let raw = '';
                res.setEncoding('utf8');
                res.on('data', (chunk) => { raw += chunk; });
                res.on('end', () => {
                    let parsedBody = {};
                    try { parsedBody = raw ? JSON.parse(raw) : {}; } catch (_) { parsedBody = { raw }; }
                    resolve({ status: res.statusCode || 200, data: parsedBody });
                });
            }
        );
        req.setTimeout(timeoutMs, () => {
            req.destroy(new Error(`Request timeout (${timeoutMs}ms) for ${parsed.host}${parsed.pathname}`));
        });
        req.on('error', reject);
        req.write(bodyStr);
        req.end();
    });
}

/**
 * Native Node.js HTTP/HTTPS JSON DELETE helper (safe inside Node-RED vm function sandbox).
 */
function httpDeleteJson(targetUrl, timeoutMs = 8000) {
    return new Promise((resolve, reject) => {
        let parsed;
        try {
            parsed = new URL(targetUrl);
        } catch (err) {
            return reject(new Error('Invalid URL: ' + targetUrl));
        }
        const transport = parsed.protocol === 'https:' ? https : http;
        const req = transport.request(
            parsed,
            { method: 'DELETE', headers: { Accept: 'application/json' } },
            (res) => {
                let raw = '';
                res.setEncoding('utf8');
                res.on('data', (chunk) => { raw += chunk; });
                res.on('end', () => {
                    let parsedBody = {};
                    try { parsedBody = raw ? JSON.parse(raw) : {}; } catch (_) { parsedBody = { raw }; }
                    resolve({ status: res.statusCode || 200, data: parsedBody });
                });
            }
        );
        req.setTimeout(timeoutMs, () => {
            req.destroy(new Error(`Request timeout (${timeoutMs}ms) for ${parsed.host}${parsed.pathname}`));
        });
        req.on('error', reject);
        req.end();
    });
}

module.exports = {
    uiHost: '0.0.0.0',
    uiPort: process.env.PORT || 1880,

    // Persist flows directly inside the mounted directory (avoids single-file bind-mount EBUSY on rename)
    flowFile: '/data/homelab-nodered/flows.json',
    flowFilePretty: true,

    credentialSecret: process.env.NODERED_CREDENTIAL_SECRET || 'homelab-nodered-secret-2026',

    // Visual Flow Editor at root `/`, HTTP endpoints & `/dashboard` also at root `/`
    httpAdminRoot: '/',
    httpNodeRoot: '/',

    // Allow cross-origin access across LAN, Tailscale IP (100.78.113.53), *.tailscale.homelab, and *.ts.net
    httpNodeCors: {
        origin: '*',
        methods: 'GET,PUT,POST,DELETE,OPTIONS'
    },

    // Expose native Node HTTP helpers & built-ins to Function nodes inside Node-RED's vm sandbox
    functionGlobalContext: {
        httpGetJson: httpGetJson,
        httpGetText: httpGetText,
        httpPostJson: httpPostJson,
        httpDeleteJson: httpDeleteJson,
        fetch: globalThis.fetch,
        AbortController: globalThis.AbortController,
        AbortSignal: globalThis.AbortSignal,
        fs: fs,
        path: path
    },

    functionExternalModules: false,

    logging: {
        console: {
            level: 'info',
            metrics: false,
            audit: false
        }
    },

    editorTheme: {
        projects: {
            enabled: false
        },
        page: {
            title: 'Homelab Node-RED & Dashboards'
        }
    }
};
