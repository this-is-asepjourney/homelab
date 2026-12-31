// Aaron Core v3.5 — Server Efficiency Score, Flow Optimizer, Self-Footprint & Autopilot

async function loadEfficiencyTab(force = false) {
  const res = await apiFetch('/api/efficiency/report' + (force ? '?force=true' : ''));
  if (!res.ok) return;
  const r = await res.json();
  renderEfficiencyReport(r);
}

function renderEfficiencyReport(r) {
  if (!r) return;
  const fp = r.footprint || {};
  const df = r.docker_df || {};
  const dh = r.docker_health || {};
  const dbe = r.db_efficiency || {};
  const mf = r.mqtt_flow || {};
  const nr = r.nodered_audit || {};
  const cfg = r.config || {};

  // Update Topbar & KPI
  const kpiScore = document.getElementById('kpiEffScore');
  const kpiSub = document.getElementById('kpiEffSub');
  if (kpiScore) kpiScore.textContent = `${r.score}/100`;
  if (kpiSub) kpiSub.textContent = `${r.grade} • ${r.findings_count} temuan • Mode ${String(fp.effective_mode || 'auto').toUpperCase()}`;

  const lblMode = document.getElementById('lblMode');
  const menuMode = document.getElementById('menuModePill');
  const em = String(fp.effective_mode || 'eco').toUpperCase();
  if (lblMode) lblMode.textContent = em;
  if (menuMode) {
    menuMode.textContent = em;
    menuMode.className = 'pill ' + (em === 'ECO' ? 'pill-ok' : em === 'TURBO' ? 'pill-warn' : 'pill-blue');
  }

  // Score Banner
  const scoreColor = r.score >= 88 ? '#10b981' : r.score >= 72 ? '#38bdf8' : r.score >= 50 ? '#f59e0b' : '#f43f5e';
  const banner = document.getElementById('effScoreBanner');
  if (banner) {
    banner.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;">
        <div style="display:flex;align-items:center;gap:14px;">
          <div style="width:68px;height:68px;border-radius:50%;display:grid;place-items:center;font-size:22px;font-weight:900;color:${scoreColor};border:3px solid ${scoreColor};background:rgba(15,23,42,0.85);">
            ${r.score}
          </div>
          <div>
            <div style="font-size:15px;font-weight:800;color:#f8fafc;">Skor Efisiensi Server: <span style="color:${scoreColor};">${esc(r.grade)}</span></div>
            <div style="font-size:12px;color:var(--muted);">
              Aaron Self-Footprint: <strong>${fp.rss_mb || '-'} MB</strong> / ${fp.mem_limit_mb} MB
              • Mode Aktif: <code>${esc(fp.effective_mode)}</code> (${esc(fp.reason)})
              • Interval: Health ${fp.intervals?.health_sec || 60}s / Tel ${fp.intervals?.telemetry_sec || 30}s
            </div>
            <div style="font-size:11.5px;color:var(--dim);margin-top:2px;">
              Shared Relay Endpoint untuk Node-RED &amp; Apps: <code>GET /api/relay/server-pulse</code> (cache 5s)
              ${r.last_autopilot_at ? ` • Autopilot terakhir: ${fmtTime(r.last_autopilot_at)}` : ''}
            </div>
          </div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button class="btn btn-emerald btn-sm" onclick="runEfficiencyAction('smart_optimize_all')">Smart Optimize All</button>
          <button class="btn btn-purple btn-sm" onclick="runAutopilotNow()">Jalankan Autopilot</button>
          <button class="btn btn-primary btn-sm" onclick="loadEfficiencyTab(true)">Scan Ulang</button>
        </div>
      </div>`;
  }

  // Findings Table
  const fBody = document.getElementById('effFindingsTbody');
  if (fBody) {
    const list = r.findings || [];
    fBody.innerHTML = list.length ? list.map(f => {
      const sevCls = f.severity === 'critical' ? 'pill-bad' : f.severity === 'warn' ? 'pill-warn' : 'pill-blue';
      return `<tr>
        <td><span class="pill ${sevCls}">${esc(f.severity.toUpperCase())}</span><div style="font-size:11px;color:var(--muted);margin-top:3px;">${esc(f.category)}</div></td>
        <td><strong>${esc(f.title)}</strong><div style="font-size:11.5px;color:var(--muted);">${esc(f.detail)}</div></td>
        <td style="font-size:12px;color:var(--text);">${esc(f.recommendation)}</td>
        <td>${f.action_key ? `<button class="btn btn-emerald btn-sm" onclick="runEfficiencyAction('${esc(f.action_key)}')">Optimalkan</button>` : '<span class="pill">Manual</span>'}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="4" style="color:#6ee7b7;font-weight:600;">Semua flow & resource server dalam kondisi optimal! Tidak ada pemborosan terdeteksi.</td></tr>';
  }

  // Summary Cards: Docker Waste, MQTT Flow, DB & Node-RED
  const auditGrid = document.getElementById('effAuditCards');
  if (auditGrid) {
    auditGrid.innerHTML = `
      <div class="mini-card">
        <div class="kpi-label">Docker Reclaimable Waste</div>
        <div style="font-size:17px;font-weight:800;color:#fcd34d;margin:4px 0;">${df.available ? fmtBytes(df.total_reclaimable_bytes) : 'Docker Offline'}</div>
        <div style="font-size:11.5px;color:var(--muted);">
          ${df.available
            ? `Images: ${df.images_unused} (${fmtBytes(df.images_reclaimable_bytes)}) • Exited: ${df.containers_exited} • BuildCache: ${fmtBytes(df.build_cache_reclaimable_bytes)}`
            : esc(df.error || 'Mount docker.sock untuk audit disk Docker.')}
        </div>
        <div style="margin-top:8px;display:flex;gap:5px;flex-wrap:wrap;">
          <button class="btn btn-sm" onclick="runEfficiencyAction('docker_prune_images')">Prune Images</button>
          <button class="btn btn-sm" onclick="runEfficiencyAction('docker_prune_containers')">Prune Exited</button>
          <button class="btn btn-sm" onclick="runEfficiencyAction('docker_prune_build_cache')">Prune Cache</button>
        </div>
      </div>

      <div class="mini-card">
        <div class="kpi-label">MQTT Batch &amp; Noise Control</div>
        <div style="font-size:17px;font-weight:800;color:#6ee7b7;margin:4px 0;">${mf.dedup_suppressed || 0} duplikat dihemat</div>
        <div style="font-size:11.5px;color:var(--muted);">
          Batch Writer: <strong>${mf.batch_mode ? 'ON' : 'DIRECT'}</strong> (${mf.batches_flushed || 0} batch) • Buffer: ${mf.buffer_pending || 0}
          • Dedup Window: <strong>${mf.dedup_window_sec || 0}s</strong> • Noisy Topics: ${(mf.noisy_topics || []).length}
        </div>
        <div style="margin-top:8px;display:flex;gap:5px;flex-wrap:wrap;">
          <button class="btn btn-sm" onclick="runEfficiencyAction('enable_mqtt_dedup', {seconds:10})">Dedup 10s</button>
          <button class="btn btn-sm" onclick="runEfficiencyAction('mqtt_compact_logs', {days:14})">Compact &gt;14h</button>
        </div>
      </div>

      <div class="mini-card">
        <div class="kpi-label">Database &amp; Cache Efisiensi</div>
        <div style="font-size:17px;font-weight:800;color:#a78bfa;margin:4px 0;">${dbe.pg_dead_tuples || 0} dead tuples</div>
        <div style="font-size:11.5px;color:var(--muted);">
          DB: <code>${esc(dbe.backend)}</code> (pool=${dbe.pool_active ? 'on' : 'off'}) • Koneksi PG: ${dbe.pg_connections || 0}/${dbe.pg_max_connections || 60}
          • MQTT Logs: ${(dbe.mqtt_logs_count || 0).toLocaleString('id-ID')} • Events: ${(dbe.events_count || 0).toLocaleString('id-ID')}
        </div>
        <div style="margin-top:8px;display:flex;gap:5px;flex-wrap:wrap;">
          <button class="btn btn-sm" onclick="runEfficiencyAction('db_vacuum_analyze')">VACUUM ANALYZE</button>
          <button class="btn btn-sm" onclick="runEfficiencyAction('redis_clear_cache')">Clear Cache</button>
        </div>
      </div>

      <div class="mini-card">
        <div class="kpi-label">Server Relief &amp; Flow Health</div>
        <div style="font-size:17px;font-weight:800;color:#7dd3fc;margin:4px 0;">${dh.unhealthy_count || 0} unhealthy / ${dh.crash_loop_count || 0} loop</div>
        <div style="font-size:11.5px;color:var(--muted);">
          Node-RED Fast Loops: ${nr.available ? (nr.fast_inject_loops || []).length : 'N/A'}
          • Optional Relief: <code>${esc((cfg.optional_containers || []).join(', '))}</code>
        </div>
        <div style="margin-top:8px;display:flex;gap:5px;flex-wrap:wrap;">
          <button class="btn btn-amber btn-sm" onclick="runEfficiencyAction('heal_unhealthy_containers')">Auto-Heal</button>
          <button class="btn btn-rose btn-sm" onclick="runEfficiencyAction('suspend_optional_services')">Relief: Pause Opsional</button>
          <button class="btn btn-emerald btn-sm" onclick="runEfficiencyAction('resume_optional_services')">Resume Opsional</button>
          <button class="btn btn-amber btn-sm" onclick="runEfficiencyAction('deploy_guard_on')">Deploy Guard ON</button>
          <button class="btn btn-emerald btn-sm" onclick="runEfficiencyAction('deploy_guard_off')">Deploy Guard OFF</button>
        </div>
      </div>`;
  }

  // Populate Autopilot Config Form
  if (document.getElementById('effMode')) {
    document.getElementById('effMode').value = cfg.mode || 'auto';
    document.getElementById('effAutopilot').checked = Boolean(cfg.autopilot_enabled);
    document.getElementById('effAutoHeal').checked = Boolean(cfg.auto_heal_unhealthy);
    document.getElementById('effDedupSec').value = cfg.mqtt_dedup_window_sec ?? 0;
    document.getElementById('effEcoRam').value = cfg.eco_ram_threshold_pct ?? 82;
    document.getElementById('effEcoCpu').value = cfg.eco_cpu_threshold_pct ?? 75;
    document.getElementById('effPruneMb').value = cfg.auto_prune_images_mb ?? 300;
    document.getElementById('effOptContainers').value = (cfg.optional_containers || []).join(', ');
  }
}

async function runEfficiencyAction(action, params = {}) {
  const needsConfirm = ['suspend_optional_services', 'deploy_guard_on', 'smart_optimize_all', 'docker_prune_build_cache'].includes(action);
  if (needsConfirm && !confirm(`Jalankan aksi optimasi "${action}"? (Aman: tidak menghapus volume data)`)) return;
  showToast(`Menjalankan optimasi: ${action}...`);
  const res = await apiFetch(`/api/efficiency/optimize/${encodeURIComponent(action)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(params),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || `Aksi ${action} gagal.`); return; }
  showToast(`Optimasi '${action}' selesai!`);
  loadEfficiencyTab(true);
  loadOverviewAndTopology();
}

async function runAutopilotNow() {
  showToast('Menjalankan siklus Efficiency Autopilot...');
  const res = await apiFetch('/api/efficiency/autopilot/run', { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Autopilot gagal.'); return; }
  showToast(`Autopilot selesai! Skor: ${d.score}/100 • Aksi: ${(d.actions || []).join(', ') || 'semua optimal'}`);
  loadEfficiencyTab(true);
}

async function saveEfficiencyConfig(ev) {
  ev.preventDefault();
  const payload = {
    mode: document.getElementById('effMode').value,
    autopilot_enabled: document.getElementById('effAutopilot').checked,
    auto_heal_unhealthy: document.getElementById('effAutoHeal').checked,
    mqtt_dedup_window_sec: Number(document.getElementById('effDedupSec').value || 0),
    eco_ram_threshold_pct: Number(document.getElementById('effEcoRam').value || 82),
    eco_cpu_threshold_pct: Number(document.getElementById('effEcoCpu').value || 75),
    auto_prune_images_mb: Number(document.getElementById('effPruneMb').value || 300),
    optional_containers: document.getElementById('effOptContainers').value.split(',').map(s => s.trim()).filter(Boolean),
  };
  const res = await apiFetch('/api/efficiency/config', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal menyimpan konfigurasi efisiensi.'); return; }
  showToast(`Pengaturan Efisiensi & Autopilot (mode=${payload.mode}) disimpan!`);
  loadEfficiencyTab(true);
}
