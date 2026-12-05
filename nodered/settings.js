/**
 * Homelab Node-RED Configuration
 * Serves the Node-RED Flow Editor at `/` (`http://nodered.homelab` / `:1880`)
 * and the lightweight built-in Observability Dashboards at `/dashboard/*`.
 */
const fs = require('fs');
const path = require('path');

module.exports = {
    uiPort: process.env.PORT || 1880,

    // Persist flows directly inside the mounted directory (avoids single-file bind-mount EBUSY on rename)
    flowFile: '/data/homelab-nodered/flows.json',
    flowFilePretty: true,

    credentialSecret: process.env.NODERED_CREDENTIAL_SECRET || 'homelab-nodered-secret-2026',

    // Visual Flow Editor at root `/`, HTTP endpoints & `/dashboard` also at root `/`
    httpAdminRoot: '/',
    httpNodeRoot: '/',

    // Expose safe Node built-ins to Function nodes (no external npm install required)
    functionGlobalContext: {
        fetch: globalThis.fetch,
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
