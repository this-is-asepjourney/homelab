// Aaron Core v3.0 — Unified IoT Hub (Eternal IoT ESP32 + PT Industrial + MQTT History)

function switchIotSubtab(name) {
  document.querySelectorAll('#tab-iot .subtab-btn').forEach(b => b.classList.toggle('active', b.dataset.subtab === name));
  document.querySelectorAll('#tab-iot .subtab-pane').forEach(p => p.classList.toggle('active', p.id === 'iot-pane-' + name));
  if (name === 'eternal') loadEternalSummary();
  if (name === 'pt') loadPtSummary();
  if (name === 'mqtt') loadMqttLogs();
}

async function loadIotTab() {
  await Promise.all([loadEternalSummary(), loadPtSummary(), loadMqttLogs()]);
}

// --- Eternal IoT (Single-Writer PostgreSQL) ---
async function loadEternalSummary() {
  const qs = new URLSearchParams();
  const from = document.getElementById('etFromDate')?.value;
  const to = document.getElementById('etToDate')?.value;
  const search = document.getElementById('etSearch')?.value?.trim();
  if (from) qs.set('from_date', from);
  if (to) qs.set('to_date', to);
  if (search) qs.set('search', search);

  const res = await apiFetch('/api/eternal/summary?' + qs.toString());
  if (!res.ok) return;
  const d = await res.json();
  const dev = d.device || {};
  const lock = d.lock || {};
  const tot = d.totals || {};

  const devBox = document.getElementById('eternalDeviceCard');
  if (devBox) {
    devBox.innerHTML = `
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px;">
        ${statusPill(dev.status || 'offline')}
        <span class="pill pill-blue">${esc(dev.device_serial || 'ETL-ESP32-001')}</span>
        <span class="pill pill-purple">FW v${esc(dev.firmware_version || '3.4.0')}</span>
        ${statusPill(lock.work_status || 'STANDBY')}
      </div>
      <div class="mini-grid" style="grid-template-columns:repeat(auto-fill,minmax(160px,1fr));">
        <div class="mini-card"><div class="kpi-label">Suhu / Kelembaban</div><div style="font-size:16px;font-weight:800;">${dev.temperature_c ?? '-'}°C / ${dev.humidity_pct ?? '-'}%</div><div style="font-size:11px;color:var(--muted);">Chip: ${dev.chip_temp ?? '-'}°C</div></div>
        <div class="mini-card"><div class="kpi-label">WiFi / IP</div><div style="font-size:14px;font-weight:700;">${esc(dev.ip_address || '-')}</div><div style="font-size:11px;color:var(--muted);">${esc(dev.ssid || '-')} (${dev.rssi ?? '-'} dBm)</div></div>
        <div class="mini-card"><div class="kpi-label">Operator Aktif</div><div style="font-size:14px;font-weight:700;">${esc(lock.unlocked_by_name || 'Standby')}</div><div style="font-size:11px;color:var(--muted);">UID: ${esc(lock.unlocked_by_uid || '-')}</div></div>
        <div class="mini-card"><div class="kpi-label">Total Jam Kerja</div><div style="font-size:16px;font-weight:800;">${esc(tot.total_work_hms || '00:00:00')}</div><div style="font-size:11px;color:var(--muted);">${tot.completed_sessions ?? 0} selesai • ${tot.working_sessions ?? 0} aktif</div></div>
      </div>`;
  }

  const sessBody = document.getElementById('eternalSessionsTbody');
  if (sessBody) {
    sessBody.innerHTML = (d.sessions || []).map(s => `
      <tr>
        <td><strong>${esc(s.nama)}</strong><div style="font-size:11px;color:var(--muted);"><code>${esc(s.uid)}</code> • ${esc(s.role)}</div></td>
        <td>${statusPill(s.status)}</td>
        <td style="font-size:12px;">${esc(s.check_in_wib || fmtTime(s.check_in_at))}</td>
        <td style="font-size:12px;">${esc(s.check_out_wib || (s.check_out_at ? fmtTime(s.check_out_at) : '-'))}</td>
        <td><code>${esc(s.duration_hms || '00:00:00')}</code>${s.overtime_sec > 0 ? `<div style="font-size:11px;color:#fcd34d;">OT: ${esc(s.overtime_hms)}</div>` : ''}</td>
        <td style="white-space:nowrap;">
          ${s.status === 'WORKING' ? `<button class="btn btn-amber btn-sm" onclick="forceCheckoutEternal(${s.id})">Force Out</button> ` : ''}
          <button class="btn btn-rose btn-sm" onclick="deleteEternalSession(${s.id})">Hapus</button>
        </td>
      </tr>`).join('') || '<tr><td colspan="6" style="color:var(--muted);">Belum ada sesi absensi Eternal IoT.</td></tr>';
  }

  const usersBody = document.getElementById('eternalUsersTbody');
  if (usersBody) {
    usersBody.innerHTML = (d.users || []).map(u => `
      <tr>
        <td><code>${esc(u.uid)}</code></td>
        <td><strong>${esc(u.nama)}</strong> <span style="color:var(--muted);font-size:11px;">(${esc(u.username || '-')})</span></td>
        <td><span class="pill pill-blue">${esc(u.role)}</span></td>
        <td>${u.total_sessions || 0} sesi</td>
        <td><button class="btn btn-rose btn-sm" onclick="deleteEternalUser('${esc(u.uid)}')">Hapus</button></td>
      </tr>`).join('') || '<tr><td colspan="5" style="color:var(--muted);">Belum ada kartu RFID terdaftar.</td></tr>';
  }
}

async function saveEternalUser(ev) {
  ev.preventDefault();
  const payload = {
    uid: document.getElementById('etUid').value.trim().toUpperCase(),
    nama: document.getElementById('etNama').value.trim(),
    username: document.getElementById('etUsername').value.trim(),
    role: document.getElementById('etRole').value.trim() || 'Operator',
  };
  const res = await apiFetch('/api/eternal/users', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal simpan kartu RFID.'); return; }
  ev.target.reset();
  showToast(`Kartu RFID ${payload.uid} (${payload.nama}) disimpan!`);
  loadEternalSummary();
}

async function deleteEternalUser(uid) {
  if (!confirm(`Hapus kartu RFID ${uid}?`)) return;
  const res = await apiFetch(`/api/eternal/users/${encodeURIComponent(uid)}`, { method: 'DELETE' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal hapus kartu.'); return; }
  showToast(`Kartu ${uid} dihapus.`);
  loadEternalSummary();
}

async function forceCheckoutEternal(sessionId) {
  if (!confirm(`Paksa Check-Out sesi #${sessionId}?`)) return;
  const res = await apiFetch(`/api/eternal/sessions/${sessionId}/checkout`, { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal force check-out.'); return; }
  showToast(`Sesi #${sessionId} selesai (Force Check-Out).`);
  loadEternalSummary();
}

async function deleteEternalSession(sessionId) {
  if (!confirm(`Hapus permanen sesi #${sessionId}?`)) return;
  const res = await apiFetch(`/api/eternal/sessions/${sessionId}`, { method: 'DELETE' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal hapus sesi.'); return; }
  showToast(`Sesi #${sessionId} dihapus.`);
  loadEternalSummary();
}

function exportEternalCsv() {
  const qs = new URLSearchParams();
  const from = document.getElementById('etFromDate')?.value;
  const to = document.getElementById('etToDate')?.value;
  if (from) qs.set('from_date', from);
  if (to) qs.set('to_date', to);
  window.open('/api/eternal/sessions/export.csv?' + qs.toString(), '_blank');
}

// --- PT Industrial Collector Monitor ---
async function loadPtSummary() {
  const res = await apiFetch('/api/iot/pt/summary');
  if (!res.ok) return;
  const d = await res.json();
  const cBadge = document.getElementById('ptCollectorBadge');
  if (cBadge) {
    cBadge.innerHTML = `Collector: ${statusPill(d.collector?.status || 'unknown')} • Mesin Online: <strong>${d.online_machines}/${d.total_machines}</strong> • Sesi: ${d.messages_session} pesan`;
  }
  const grid = document.getElementById('ptMachinesGrid');
  if (grid) {
    grid.innerHTML = (d.machines || []).map(m => `
      <div class="mini-card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
          <strong>${esc(m.machine_id)}</strong>
          ${statusPill(m.status)}
        </div>
        <div style="font-size:11.5px;color:var(--muted);">Event: <code>${esc(m.last_event || '-')}</code></div>
        <div style="font-size:11px;color:var(--dim);margin-top:4px;">Topic: ${esc(m.last_topic || '-')}</div>
        <div style="font-size:11px;color:var(--dim);">Update: ${fmtTime(m.last_seen_at)}</div>
      </div>`).join('');
  }
  const logsTbody = document.getElementById('ptLogsTbody');
  if (logsTbody) {
    logsTbody.innerHTML = (d.recent_logs || []).map(l => `
      <tr>
        <td style="white-space:nowrap;">${fmtTime(l.received_at)}</td>
        <td><code>${esc(l.device_id)}</code></td>
        <td>${esc(l.event_type)}</td>
        <td><code>${esc(l.topic)}</code></td>
        <td><div class="payload-box">${esc(l.payload_json ? JSON.stringify(l.payload_json) : l.payload_raw)}</div></td>
      </tr>`).join('') || '<tr><td colspan="5" style="color:var(--muted);">Belum ada log PT Industrial.</td></tr>';
  }
}

// --- MQTT Live & Persistent History ---
let mqttDebounce;
function debounceMqtt() { clearTimeout(mqttDebounce); mqttDebounce = setTimeout(loadMqttLogs, 300); }

async function loadMqttLogs() {
  const grpEl = document.getElementById('mqttGroupFilter');
  if (!grpEl) return;
  const qs = new URLSearchParams({ group: grpEl.value, limit: '100' });
  const t = document.getElementById('mqttTopicSearch')?.value.trim();
  const dv = document.getElementById('mqttDeviceSearch')?.value.trim();
  if (t) qs.set('topic', t);
  if (dv) qs.set('device', dv);
  const data = await apiFetch('/api/mqtt/logs?' + qs.toString()).then(r => r.json());
  document.getElementById('mqttLogsTbody').innerHTML = (data.logs || []).map(l => `<tr>
    <td style="white-space:nowrap;">${fmtTime(l.received_at)}</td>
    <td><span class="pill ${l.source_group === 'eternal' ? 'pill-ok' : l.source_group === 'pt' ? 'pill-warn' : 'pill-purple'}">${esc(l.source_group)}</span></td>
    <td><code>${esc(l.device_id)}</code></td><td>${esc(l.event_type)}</td><td><code>${esc(l.topic)}</code></td>
    <td><div class="payload-box">${esc(l.payload_json ? JSON.stringify(l.payload_json) : l.payload_raw)}</div></td></tr>`).join('') || '<tr><td colspan="6" style="color:var(--muted)">Belum ada log MQTT.</td></tr>';
}

async function publishMqtt(ev) {
  ev.preventDefault();
  let payload = document.getElementById('pubPayload').value;
  try { payload = JSON.parse(payload); } catch {}
  const res = await apiFetch('/api/mqtt/publish', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ topic: document.getElementById('pubTopic').value, payload }),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal publish MQTT'); return; }
  showToast(d.published ? `Terkirim ke ${d.topic}!` : 'Tercatat di Aaron History');
  await Promise.all([loadMqttLogs(), loadOverviewAndTopology()]);
}

async function pruneMqttLogs() {
  if (!confirm('Hapus log MQTT lebih lama dari 30 hari?')) return;
  const res = await apiFetch('/api/mqtt/prune?days=30', { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal pruning.'); return; }
  showToast(`Pruning selesai: ${d.deleted_rows} log lama dihapus.`);
  await loadMqttLogs();
}
