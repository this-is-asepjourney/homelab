// Aaron Core v3.0 — Prometheus/RAPL Telemetry Hub + PLN Cost + Aaron Brain v3.0 Rules

function meterBar(label, pct, subText) {
  const p = Math.max(0, Math.min(100, Number(pct || 0)));
  const cls = p >= 85 ? 'bad' : p >= 70 ? 'warn' : 'ok';
  return `<div class="meter-row">
    <div class="meter-head"><span><strong>${esc(label)}</strong> <span style="color:var(--muted);">${esc(subText || '')}</span></span><strong>${p.toFixed(1)}%</strong></div>
    <div class="meter-bar"><div class="meter-fill ${cls}" style="width:${p}%"></div></div>
  </div>`;
}

async function loadTelemetry(force = false) {
  const [telRes, cfgRes] = await Promise.all([
    apiFetch('/api/telemetry' + (force ? '?force=true' : '')).then(r => r.json()),
    apiFetch('/api/telemetry/config').then(r => r.json()),
  ]);
  state.telemetry = telRes;
  updateTelemetryKpi(telRes.host, telRes.power);

  const badge = document.getElementById('telStatusBadge');
  if (badge) {
    badge.textContent = telRes.status === 'online' ? 'Prometheus: ONLINE' : 'Prometheus: OFFLINE';
    badge.className = 'pill ' + (telRes.status === 'online' ? 'pill-ok' : 'pill-warn');
  }

  const hostBox = document.getElementById('telHostMeters');
  if (hostBox) {
    const h = telRes.host || {};
    if (telRes.status !== 'online') {
      hostBox.innerHTML = `<div style="color:var(--muted);">Prometheus tidak dapat dijangkau (${esc(telRes.error || telRes.prometheus_url)}). Pastikan container <code>prometheus</code>, <code>node-exporter</code>, <code>cadvisor</code>, dan <code>rapl-exporter</code> aktif.</div>`;
    } else {
      hostBox.innerHTML = `
        ${meterBar('CPU Host', h.cpu_pct, `Load: ${h.load_1m} / ${h.load_5m} / ${h.load_15m}`)}
        ${meterBar('RAM Host', h.memory_pct, `${h.memory_used_mb} MB / ${h.memory_total_mb} MB`)}
        ${meterBar('Disk Root (/)', h.disk_pct, `${h.disk_used_gb} GB / ${h.disk_total_gb} GB`)}
        <div style="display:flex;gap:12px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin-top:10px;padding-top:8px;border-top:1px solid var(--border);">
          <span>Uptime: <strong style="color:var(--text);">${fmtUptime(h.uptime_sec)}</strong></span>
          <span>Net RX: <strong style="color:#6ee7b7;">${h.net_rx_kbps} KB/s</strong></span>
          <span>Net TX: <strong style="color:#7dd3fc;">${h.net_tx_kbps} KB/s</strong></span>
        </div>`;
    }
  }

  const pwrBox = document.getElementById('telPowerCard');
  if (pwrBox) {
    const p = telRes.power || {};
    pwrBox.innerHTML = `
      <div class="mini-grid" style="grid-template-columns:repeat(2,minmax(0,1fr));margin-bottom:10px;">
        <div class="mini-card">
          <div class="kpi-label">Estimasi Daya Total</div>
          <div style="font-size:20px;font-weight:800;color:#fcd34d;">${p.estimated_total_watts ?? 0} W</div>
          <div style="font-size:11px;color:var(--muted);">CPU RAPL: ${p.cpu_package_watts ?? 0}W + Base: ${p.base_system_watts ?? 0}W</div>
        </div>
        <div class="mini-card">
          <div class="kpi-label">Estimasi Biaya PLN</div>
          <div style="font-size:18px;font-weight:800;color:#6ee7b7;">${fmtIdr(p.cost_per_month_idr)}/bln</div>
          <div style="font-size:11px;color:var(--muted);">${fmtIdr(p.cost_per_day_idr)}/hari • ${p.kwh_per_month ?? 0} kWh/bln</div>
        </div>
      </div>
      <div style="font-size:11.5px;color:var(--muted);">
        Domain RAPL: ${(p.domains || []).map(d => `<span class="pill pill-amber" style="margin:2px;">${esc(d.domain)}: ${d.watts}W</span>`).join('') || '<span>Sensor RAPL belum terdeteksi</span>'}
      </div>`;
  }

  // Populate PLN config inputs
  if (document.getElementById('plnTariff')) {
    document.getElementById('plnTariff').value = cfgRes.pln_tariff_idr ?? 1444.7;
    document.getElementById('plnBaseWatts').value = cfgRes.power_base_watts ?? 12.0;
    document.getElementById('plnLabel').value = cfgRes.pln_tariff_label || 'R-1/TR 1300VA+';
  }

  // Top cAdvisor containers
  const cTbody = document.getElementById('telContainersTbody');
  if (cTbody) {
    const list = telRes.containers || [];
    cTbody.innerHTML = list.map(c => {
      const lim = c.limit_mb != null ? `${c.limit_mb} MB` : 'Unlimited';
      const pctCls = c.memory_pct >= 85 ? 'pill-bad' : c.memory_pct >= 70 ? 'pill-warn' : 'pill-ok';
      return `<tr>
        <td><strong>${esc(c.name)}</strong></td>
        <td><code>${c.memory_mb} MB</code></td>
        <td><code>${lim}</code></td>
        <td>${c.memory_pct != null ? `<span class="pill ${pctCls}">${c.memory_pct}%</span>` : '-'}</td>
        <td>${c.cpu_pct}%</td>
      </tr>`;
    }).join('') || '<tr><td colspan="5" style="color:var(--muted);">Belum ada metrik cAdvisor.</td></tr>';
  }
}

async function savePlnConfig(ev) {
  ev.preventDefault();
  const payload = {
    pln_tariff_idr: Number(document.getElementById('plnTariff').value),
    power_base_watts: Number(document.getElementById('plnBaseWatts').value),
    pln_tariff_label: document.getElementById('plnLabel').value.trim(),
  };
  const res = await apiFetch('/api/telemetry/config', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal simpan konfigurasi PLN.'); return; }
  showToast('Tarif PLN & konfigurasi daya disimpan!');
  loadTelemetry(true);
}

// --- Aaron Brain v3.0 Rules & Notifications ---
async function loadBrainTab() {
  await Promise.all([loadRules(), loadNotifConfig()]);
}

async function loadRules() {
  const d = await apiFetch('/api/rules').then(r => r.json());
  document.getElementById('rulesTbody').innerHTML = (d.rules || []).map(r => {
    const tType = (r.trigger_type || 'mqtt').toUpperCase();
    const tCls = tType === 'METRIC' ? 'pill-amber' : 'pill-purple';
    return `<tr>
      <td>
        <span class="pill ${tCls}">${esc(tType)}</span> <strong>${esc(r.name)}</strong>
        <div style="font-size:11px;color:var(--muted);">group=${esc(r.source_group)} ${r.topic_contains ? `• topic~${esc(r.topic_contains)}` : ''} ${r.quiet_hours ? `• quiet=${esc(r.quiet_hours)}` : ''}</div>
      </td>
      <td><code>${esc(r.field_name)} ${esc(r.operator)} ${esc(r.threshold)}</code></td>
      <td style="font-size:11.5px;">
        ${r.action_notify ? '<span class="pill pill-blue">Alert</span> ' : ''}
        ${r.action_mqtt_topic ? `<span class="pill pill-ok">MQTT: ${esc(r.action_mqtt_topic)}</span> ` : ''}
        ${r.action_restart_container ? `<span class="pill pill-amber">Self-Heal: ${esc(r.action_restart_container)}</span> ` : ''}
        ${r.action_webhook_url ? `<span class="pill pill-purple">Webhook</span>` : ''}
      </td>
      <td>${r.trigger_count || 0}x</td>
      <td>${r.is_enabled ? '<span class="pill pill-ok">ON</span>' : '<span class="pill">OFF</span>'}</td>
      <td style="white-space:nowrap;">
        <button class="btn btn-sm" onclick="toggleRule(${r.id})">Toggle</button>
        <button class="btn btn-rose btn-sm" onclick="deleteRule(${r.id})">Hapus</button>
      </td>
    </tr>`;
  }).join('') || '<tr><td colspan="6">Belum ada rule.</td></tr>';
}

async function createRule(ev) {
  ev.preventDefault();
  const payload = {
    name: document.getElementById('rName').value,
    trigger_type: document.getElementById('rTriggerType').value,
    source_group: document.getElementById('rGroup').value,
    topic_contains: document.getElementById('rTopic').value,
    field_name: document.getElementById('rField').value,
    operator: document.getElementById('rOp').value,
    threshold: document.getElementById('rVal').value,
    action_mqtt_topic: document.getElementById('rActTopic').value,
    action_mqtt_payload: document.getElementById('rActPay').value,
    action_webhook_url: document.getElementById('rWebhook').value,
    action_restart_container: document.getElementById('rSelfHeal').value,
    quiet_hours: document.getElementById('rQuiet').value,
    cooldown_sec: Number(document.getElementById('rCd').value || 300),
    action_notify: true,
  };
  const res = await apiFetch('/api/rules', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal membuat rule.'); return; }
  ev.target.reset();
  showToast('Rule v3.0 ditambahkan ke Aaron Brain!');
  await loadRules();
  await loadOverviewAndTopology();
}

async function toggleRule(id) {
  const res = await apiFetch(`/api/rules/${id}/toggle`, { method: 'POST' });
  if (!res.ok) { const d = await res.json().catch(() => ({})); showToast(d.detail || 'Gagal toggle.'); return; }
  await loadRules();
}

async function deleteRule(id) {
  if (!confirm('Hapus rule ini?')) return;
  const res = await apiFetch(`/api/rules/${id}`, { method: 'DELETE' });
  if (!res.ok) { const d = await res.json().catch(() => ({})); showToast(d.detail || 'Gagal hapus rule.'); return; }
  await loadRules();
}

async function loadNotifConfig() {
  const res = await apiFetch('/api/notifications/config');
  if (!res.ok) return;
  const c = await res.json();
  document.getElementById('nfEnabled').checked = Boolean(c.enabled);
  document.getElementById('nfDiscord').value = c.discord_webhook_url || '';
  document.getElementById('nfTgToken').value = c.telegram_bot_token || '';
  document.getElementById('nfTgChat').value = c.telegram_chat_id || '';
  if (document.getElementById('nfCpu')) document.getElementById('nfCpu').value = c.cpu_threshold ?? 85;
  if (document.getElementById('nfMem')) document.getElementById('nfMem').value = c.memory_threshold ?? 90;
  if (document.getElementById('nfDisk')) document.getElementById('nfDisk').value = c.disk_threshold ?? 90;
}

async function saveNotifConfig(ev) {
  ev.preventDefault();
  const payload = {
    enabled: document.getElementById('nfEnabled').checked,
    discord_webhook_url: document.getElementById('nfDiscord').value.trim(),
    telegram_bot_token: document.getElementById('nfTgToken').value.trim(),
    telegram_chat_id: document.getElementById('nfTgChat').value.trim(),
    cpu_threshold: Number(document.getElementById('nfCpu').value || 85),
    memory_threshold: Number(document.getElementById('nfMem').value || 90),
    disk_threshold: Number(document.getElementById('nfDisk').value || 90),
  };
  const res = await apiFetch('/api/notifications/config', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal simpan pengaturan notifikasi.'); return; }
  showToast('Pengaturan notifikasi & threshold server disimpan!');
}

async function testNotification() {
  const res = await apiFetch('/api/notifications/test', { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal kirim test alert.'); return; }
  showToast(`Test Alert: Discord=${d.channels?.discord}, Telegram=${d.channels?.telegram}`);
}
