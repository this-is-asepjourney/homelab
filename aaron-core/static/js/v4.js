// Aaron Core v4.0 — Incident Center, Predictive Health SVG Charts, Deploy Hub, ChatOps & IoT Device Twins
window.Aaron = window.Aaron || {};

window.__v4State = {
  hours: 24,
  activeDeployJobId: null,
  deployPollTimer: null,
};

function _v4FmtMttr(sec) {
  const s = Math.max(0, Number(sec || 0));
  if (!s) return '-';
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}j ${Math.floor((s % 3600) / 60)}m`;
}

function _v4FmtAge(sec) {
  if (sec == null) return 'Belum pernah';
  const s = Math.max(0, Number(sec));
  if (s < 60) return `${s}d lalu`;
  if (s < 3600) return `${Math.floor(s / 60)}m lalu`;
  if (s < 86400) return `${Math.floor(s / 3600)}j lalu`;
  return `${Math.floor(s / 86400)}h lalu`;
}

function _v4UpdateIncidentPill(stats) {
  const el = document.getElementById('pillIncidents');
  const kpi = document.getElementById('kpiIncidents');
  const kpiSub = document.getElementById('kpiIncidentsSub');
  const active = Number((stats && stats.active_total) ?? 0);
  const crit = Number((stats && stats.critical_open) ?? 0);
  if (el) {
    el.textContent = `${active} INC`;
    el.className = 'pill incident-pill ' + (crit > 0 ? 'pill-bad' : active > 0 ? 'pill-warn' : 'pill-ok');
    el.title = `${active} Incident aktif (${crit} critical) — klik untuk membuka Incident Center`;
  }
  if (kpi) kpi.textContent = active;
  if (kpiSub) {
    kpiSub.textContent = stats
      ? `${stats.critical_open || 0} critical • MTTR ${_v4FmtMttr(stats.avg_mttr_sec)}`
      : 'Incident Center v4.0';
  }
}

async function loadV4Tab(subtab = null) {
  const activeSub = subtab || document.querySelector('#tab-v4 .subtab-btn.active')?.dataset?.subtab || 'incidents';
  if (activeSub === 'incidents') {
    await Promise.all([loadV4Incidents(), loadV4TelemetryHistory(window.__v4State.hours)]);
  } else if (activeSub === 'deploy') {
    await Promise.all([loadV4Deploy(), loadNginxSsoSnippet()]);
  } else if (activeSub === 'chatops') {
    await loadV4ChatOps();
  } else if (activeSub === 'twins') {
    await loadV4Twins();
  }
}

async function loadV4OverviewPill() {
  try {
    const res = await apiFetch('/api/v4/overview');
    if (!res.ok) return;
    const d = await res.json();
    _v4UpdateIncidentPill(d.incidents || {});
  } catch {}
}

// ------------------------------------------------------------------
// 1. Incident Center (Open -> Ack -> Resolved + MTTR)
// ------------------------------------------------------------------
async function loadV4Incidents() {
  const statusFilter = document.getElementById('incFilterStatus')?.value || 'all';
  const sevFilter = document.getElementById('incFilterSev')?.value || 'all';
  const params = new URLSearchParams({ limit: '100' });
  if (statusFilter !== 'all') params.set('status', statusFilter);
  if (sevFilter !== 'all') params.set('severity', sevFilter);

  try {
    const res = await apiFetch('/api/v4/incidents?' + params.toString());
    if (!res.ok) return;
    const data = await res.json();
    const s = data.stats || {};
    _v4UpdateIncidentPill(s);

    const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
    setTxt('v4IncOpen', s.open ?? 0);
    setTxt('v4IncAck', s.acknowledged ?? 0);
    setTxt('v4IncCrit', s.critical_open ?? 0);
    setTxt('v4IncMttr', _v4FmtMttr(s.avg_mttr_sec));

    const tb = document.getElementById('v4IncidentsTbody');
    if (!tb) return;
    const items = data.items || [];
    if (!items.length) {
      tb.innerHTML = '<tr><td colspan="7" style="color:var(--muted);">Belum ada incident pada filter ini.</td></tr>';
      return;
    }
    tb.innerHTML = items.map(inc => {
      const sevCls = inc.severity === 'critical' ? 'pill-bad' : inc.severity === 'warn' ? 'pill-warn' : 'pill-blue';
      const stCls = inc.status === 'resolved' ? 'pill-ok' : inc.status === 'acknowledged' ? 'pill-purple' : 'pill-warn';
      const actions = inc.status === 'resolved'
        ? `<span style="color:var(--muted);font-size:11px;">MTTR ${_v4FmtMttr(inc.mttr_sec)}</span>`
        : `${inc.status === 'open' ? `<button class="btn btn-sm btn-purple" onclick="ackIncident(${inc.id})">Ack</button> ` : ''}` +
          `<button class="btn btn-sm btn-emerald" onclick="resolveIncident(${inc.id})">Resolve</button>`;
      return `<tr>
        <td><code>#${inc.id}</code></td>
        <td><span class="pill ${sevCls}">${esc(String(inc.severity || '').toUpperCase())}</span></td>
        <td><span class="pill ${stCls}">${esc(String(inc.status || '').toUpperCase())}</span></td>
        <td><div style="font-weight:700;">${esc(inc.title)}</div><div style="font-size:11px;color:var(--muted);">${esc(inc.message || '')}</div></td>
        <td><code>${esc(inc.source)}</code>${inc.target ? `<div style="font-size:10.5px;color:var(--muted);">${esc(inc.target)}</div>` : ''}</td>
        <td><span class="pill">${inc.occurrence_count || 1}x</span></td>
        <td style="white-space:nowrap;">${actions}</td>
      </tr>`;
    }).join('');
  } catch (err) {
    console.warn('loadV4Incidents error:', err);
  }
}

async function ackIncident(id) {
  const res = await apiFetch(`/api/v4/incidents/${id}/ack`, { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal ack incident'); return; }
  showToast(`Incident #${id} di-ack.`);
  await loadV4Incidents();
}

async function resolveIncident(id) {
  const note = window.prompt(`Catatan resolusi untuk Incident #${id} (opsional):`, 'Selesai ditangani') ?? '';
  const res = await apiFetch(`/api/v4/incidents/${id}/resolve`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ note }),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal resolve incident'); return; }
  showToast(`Incident #${id} diselesaikan!`);
  await loadV4Incidents();
}

async function createTestIncident() {
  const res = await apiFetch('/api/v4/incidents', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      fingerprint: 'manual:ui-smoke-check',
      source: 'ui-console',
      severity: 'warn',
      title: 'Uji Coba Incident Center v4.0',
      message: 'Dibuat dari panel Command v4 untuk menguji alur Ack & Resolve.',
      target: 'aaron-core',
    }),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal membuat incident'); return; }
  showToast(`Incident #${d.incident?.id || ''} tercatat.`);
  await loadV4Incidents();
}

// ------------------------------------------------------------------
// 2. Predictive Health & SVG Historical Trend Chart
// ------------------------------------------------------------------
async function loadV4TelemetryHistory(hours = 24) {
  window.__v4State.hours = hours;
  try {
    const res = await apiFetch(`/api/v4/telemetry/history?hours=${hours}&limit=168`);
    if (!res.ok) return;
    const data = await res.json();
    const pts = data.points || [];
    const pred = data.predictions || {};
    _renderV4ForecastCards(pred);
    _renderV4HistoryChart(pts);
  } catch (err) {
    console.warn('loadV4TelemetryHistory error:', err);
  }
}

function _renderV4ForecastCards(pred) {
  const box = document.getElementById('v4ForecastCards');
  if (!box) return;
  const df = pred.disk_forecast || {};
  const rt = pred.ram_trend || {};
  const pf = pred.power_forecast || {};
  const clsFor = (st) => st === 'warning' ? 'pill-bad' : st === 'watch' ? 'pill-warn' : 'pill-ok';

  box.innerHTML = `
    <div class="card">
      <div class="card-header" style="margin-bottom:6px;"><span class="kpi-label">Disk Forecast</span><span class="pill ${clsFor(df.status)}">${esc((df.status || 'ok').toUpperCase())}</span></div>
      <div style="font-size:20px;font-weight:800;">${df.days_to_full != null ? `${df.days_to_full} hari` : 'Stabil'}</div>
      <div class="kpi-sub">Saat ini ${df.current_pct ?? 0}% • Slope ${df.slope_pct_per_day ?? 0}%/hari</div>
    </div>
    <div class="card">
      <div class="card-header" style="margin-bottom:6px;"><span class="kpi-label">RAM Leak Trend</span><span class="pill ${clsFor(rt.status)}">${rt.leak_suspected ? 'SUSPECT' : esc((rt.status || 'ok').toUpperCase())}</span></div>
      <div style="font-size:20px;font-weight:800;">${rt.current_pct ?? 0}%</div>
      <div class="kpi-sub">Slope ${rt.slope_pct_per_hour ?? 0}%/jam ${rt.leak_suspected ? '• Waspada leak!' : ''}</div>
    </div>
    <div class="card">
      <div class="card-header" style="margin-bottom:6px;"><span class="kpi-label">Proyeksi PLN / Bulan</span><span class="pill ${clsFor(pf.status)}">${pf.spike_detected ? 'SPIKE' : 'NORMAL'}</span></div>
      <div style="font-size:20px;font-weight:800;">${fmtIdr(pf.projected_monthly_idr || 0)}</div>
      <div class="kpi-sub">Rata-rata ${pf.avg_watts ?? 0} W • ${pf.projected_monthly_kwh ?? 0} kWh/bln</div>
    </div>
    <div class="card">
      <div class="card-header" style="margin-bottom:6px;"><span class="kpi-label">Health Outlook</span><span class="pill ${clsFor(pred.health_outlook)}">${esc((pred.health_outlook || 'healthy').toUpperCase())}</span></div>
      <div style="font-size:20px;font-weight:800;">${pred.sample_count ?? 0} sampel</div>
      <div class="kpi-sub">EWMA + Linear Slope (Zero-ML Overhead)</div>
    </div>
  `;
}

function _renderV4HistoryChart(points) {
  const svg = document.getElementById('v4HistorySvg');
  if (!svg) return;
  const W = 820, H = 200, padL = 36, padR = 16, padT = 16, padB = 26;
  const innerW = W - padL - padR, innerH = H - padT - padB;

  if (!points || points.length < 2) {
    svg.innerHTML = `<rect x="0" y="0" width="${W}" height="${H}" fill="transparent" />
      <text x="${W / 2}" y="${H / 2}" text-anchor="middle" fill="#64748b" font-size="12">Belum cukup data historis (minimal 2 titik). Data otomatis direkam tiap 5 menit atau klik "Catat Snapshot".</text>`;
    return;
  }

  const maxPower = Math.max(20, ...points.map(p => Number(p.power_watts || 0)));
  const buildPath = (getter, maxVal) => points.map((p, idx) => {
    const x = padL + (idx / Math.max(1, points.length - 1)) * innerW;
    const y = padT + innerH * (1 - Math.min(1, Math.max(0, Number(getter(p) || 0) / maxVal)));
    return `${idx === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(' ');

  const grid = [0, 25, 50, 75, 100].map(v => {
    const y = padT + innerH * (1 - v / 100);
    return `<line x1="${padL}" x2="${W - padR}" y1="${y}" y2="${y}" stroke="rgba(148,163,184,0.16)" stroke-dasharray="${v === 0 ? '' : '3 3'}" />
      <text x="${padL - 6}" y="${y + 3}" text-anchor="end" font-size="9.5" fill="#64748b">${v}%</text>`;
  }).join('');

  const pCpu = buildPath(p => p.cpu_pct, 100);
  const pRam = buildPath(p => p.ram_pct, 100);
  const pW = buildPath(p => p.power_watts, maxPower);

  const firstTs = String(points[0].recorded_at || '').slice(11, 16) || 'awal';
  const lastTs = String(points[points.length - 1].recorded_at || '').slice(11, 16) || 'kini';

  svg.innerHTML = `${grid}
    <path d="${pCpu}" fill="none" stroke="#38bdf8" stroke-width="2" />
    <path d="${pRam}" fill="none" stroke="#a78bfa" stroke-width="2" />
    <path d="${pW}" fill="none" stroke="#f59e0b" stroke-width="1.8" stroke-dasharray="5 3" />
    <text x="${padL}" y="${H - 7}" font-size="9.5" fill="#64748b">${esc(firstTs)}</text>
    <text x="${W - padR}" y="${H - 7}" text-anchor="end" font-size="9.5" fill="#64748b">${esc(lastTs)}</text>`;
}

async function recordManualSnapshot() {
  const host = (state.telemetry && state.telemetry.host) || {};
  const power = (state.telemetry && state.telemetry.power) || {};
  const res = await apiFetch('/api/v4/telemetry/snapshot', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      cpu_pct: Number(host.cpu_pct || 0),
      ram_pct: Number(host.memory_pct || 0),
      disk_pct: Number(host.disk_pct || 0),
      power_watts: Number(power.estimated_total_watts || 0),
      mqtt_rate: 0,
    }),
  });
  if (!res.ok) {
    const d = await res.json().catch(() => ({}));
    showToast(d.detail || 'Gagal mencatat snapshot');
    return;
  }
  showToast('Snapshot metrik tercatat!');
  await loadV4TelemetryHistory(window.__v4State.hours);
}

// ------------------------------------------------------------------
// 3. Deploy Hub & Forward-Auth SSO
// ------------------------------------------------------------------
async function loadV4Deploy() {
  try {
    const res = await apiFetch('/api/v4/deploy/status');
    if (!res.ok) return;
    const d = await res.json();
    const rd = d.readiness || {};
    const banner = document.getElementById('v4DeployReadiness');
    if (banner) {
      const v = String(rd.verdict || 'unknown').toUpperCase();
      const cls = v === 'READY' ? 'pill-ok' : v === 'CAUTION' ? 'pill-warn' : 'pill-bad';
      banner.innerHTML = `<span class="pill ${cls}">RAM ${esc(v)}</span> <span style="margin-left:8px;font-size:12px;">Script: <code>${esc(d.deploy_script_path || '')}</code> (${d.deploy_script_exists ? 'tersedia' : 'tidak ditemukan'})</span>`;
    }

    const sel = document.getElementById('v4DeployTarget');
    if (sel && Array.isArray(d.targets) && sel.options.length <= 1) {
      sel.innerHTML = d.targets.map(t => `<option value="${esc(t.id)}">${esc(t.label)}</option>`).join('');
    }

    const tb = document.getElementById('v4DeployHistoryTbody');
    if (tb) {
      const hist = d.history || [];
      tb.innerHTML = hist.length
        ? hist.map(h => `<tr>
            <td><code>${esc(h.job_id)}</code></td>
            <td><strong>${esc(h.target)}</strong></td>
            <td>${statusPill(h.status)}</td>
            <td>${esc(h.actor || '')}</td>
            <td style="font-size:11px;color:var(--muted);">${fmtTime(h.started_at)}</td>
            <td><button class="btn btn-sm" onclick="viewDeployLog('${esc(h.job_id)}')">Log</button></td>
          </tr>`).join('')
        : '<tr><td colspan="6" style="color:var(--muted);">Belum ada riwayat deploy.</td></tr>';
    }
  } catch (err) {
    console.warn('loadV4Deploy error:', err);
  }
}

async function runV4Deploy(dryRun = true) {
  const target = document.getElementById('v4DeployTarget')?.value || 'aaron-core';
  const service = document.getElementById('v4DeployService')?.value?.trim() || '';
  const res = await apiFetch('/api/v4/deploy/trigger', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ target, service, dry_run: dryRun }),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal menjalankan deploy'); return; }
  const job = d.job || {};
  window.__v4State.activeDeployJobId = job.job_id;
  showToast(`Deploy ${job.target} [${String(job.status || '').toUpperCase()}]`);
  await loadV4Deploy();
  if (job.job_id) await viewDeployLog(job.job_id);
}

async function viewDeployLog(jobId) {
  const res = await apiFetch(`/api/v4/deploy/logs/${encodeURIComponent(jobId)}`);
  if (!res.ok) return;
  const d = await res.json();
  const box = document.getElementById('v4DeployLogBox');
  if (box) box.textContent = (d.logs || []).join('\n') || '(tidak ada output log)';
}

async function loadNginxSsoSnippet() {
  const svc = document.getElementById('v4SsoService')?.value?.trim() || 'adminer';
  const role = document.getElementById('v4SsoRole')?.value || 'owner';
  try {
    const res = await apiFetch(`/api/auth/nginx-snippet?service=${encodeURIComponent(svc)}&min_role=${encodeURIComponent(role)}`);
    if (!res.ok) return;
    const d = await res.json();
    const el = document.getElementById('v4SsoSnippetBox');
    if (el) el.textContent = d.snippet || '';
  } catch {}
}

// ------------------------------------------------------------------
// 4. Two-Way Telegram ChatOps Console
// ------------------------------------------------------------------
async function loadV4ChatOps() {
  try {
    const res = await apiFetch('/api/v4/chatops/status');
    if (!res.ok) return;
    const d = await res.json();
    const st = document.getElementById('v4ChatOpsStatus');
    if (st) {
      st.innerHTML = `${d.enabled ? '<span class="pill pill-ok">POLLING ON</span>' : '<span class="pill pill-warn">POLLING OFF</span>'} ` +
        `<span class="pill ${d.token_configured ? 'pill-ok' : 'pill-bad'}">${d.token_configured ? 'Token Siap' : 'Token Kosong'}</span> ` +
        `<span style="font-size:11.5px;color:var(--muted);">Chat IDs: ${esc((d.allowed_chat_ids || []).join(', ') || '-')}</span>`;
    }
  } catch {}
}

async function sendChatOpsCmd(presetCmd = null) {
  const inp = document.getElementById('v4ChatOpsInput');
  const command = (presetCmd != null ? presetCmd : (inp?.value || '')).trim();
  if (!command) return;
  const out = document.getElementById('v4ChatOpsConsole');
  const res = await apiFetch('/api/v4/chatops/command', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ command }),
  });
  const d = await res.json().catch(() => ({}));
  if (out) {
    const text = res.ok ? (d.reply || JSON.stringify(d)) : (d.detail || 'Error');
    out.textContent += `\n> ${command}\n${text}\n`;
    out.scrollTop = out.scrollHeight;
  }
  if (presetCmd == null && inp) inp.value = '';
}

// ------------------------------------------------------------------
// 5. IoT Device Twins & Watchdog
// ------------------------------------------------------------------
async function loadV4Twins() {
  try {
    const res = await apiFetch('/api/v4/iot/twins');
    if (!res.ok) return;
    const d = await res.json();
    const s = d.summary || {};
    const sumEl = document.getElementById('v4TwinsSummary');
    if (sumEl) {
      sumEl.innerHTML = `<span class="pill pill-ok">Online: ${s.online || 0}</span> ` +
        `<span class="pill pill-warn">Stale: ${s.stale || 0}</span> ` +
        `<span class="pill pill-bad">Offline: ${s.offline || 0}</span> ` +
        `<span class="pill">Total: ${s.total || 0}</span>`;
    }
    const tb = document.getElementById('v4TwinsTbody');
    if (!tb) return;
    const devs = d.devices || [];
    tb.innerHTML = devs.length
      ? devs.map(t => {
          const cls = t.connectivity === 'online' ? 'pill-ok' : t.connectivity === 'stale' ? 'pill-warn' : 'pill-bad';
          return `<tr>
            <td><code>${esc(t.device_serial)}</code></td>
            <td>${esc(t.source_group || '')}</td>
            <td><span class="pill ${cls}">${esc(String(t.connectivity || '').toUpperCase())}</span></td>
            <td>${_v4FmtAge(t.age_sec)}</td>
            <td>${t.temperature_c != null ? `${t.temperature_c}°C` : '-'}</td>
            <td>${t.rssi != null ? `${t.rssi} dBm` : '-'}</td>
            <td>${esc(t.firmware || '-')}</td>
          </tr>`;
        }).join('')
      : '<tr><td colspan="7" style="color:var(--muted);">Belum ada perangkat IoT terdeteksi di log MQTT / Eternal.</td></tr>';
  } catch (err) {
    console.warn('loadV4Twins error:', err);
  }
}

async function runIoTWatchdog() {
  const res = await apiFetch('/api/v4/iot/twins/check-watchdog', { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Watchdog gagal'); return; }
  showToast(`Watchdog selesai: ${d.checked} dicek, ${d.offline_detected} offline.`);
  await Promise.all([loadV4Twins(), loadV4OverviewPill()]);
}

window.loadV4Tab = loadV4Tab;
window.loadV4OverviewPill = loadV4OverviewPill;
window.loadV4Incidents = loadV4Incidents;
window.ackIncident = ackIncident;
window.resolveIncident = resolveIncident;
window.createTestIncident = createTestIncident;
window.loadV4TelemetryHistory = loadV4TelemetryHistory;
window.recordManualSnapshot = recordManualSnapshot;
window.loadV4Deploy = loadV4Deploy;
window.runV4Deploy = runV4Deploy;
window.viewDeployLog = viewDeployLog;
window.loadNginxSsoSnippet = loadNginxSsoSnippet;
window.loadV4ChatOps = loadV4ChatOps;
window.sendChatOpsCmd = sendChatOpsCmd;
window.loadV4Twins = loadV4Twins;
window.runIoTWatchdog = runIoTWatchdog;
