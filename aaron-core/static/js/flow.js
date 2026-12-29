// Aaron Core v3.0 — Real-Time SSE, Topology Garis Semut & Overview

function connectSSE() {
  if (state.sse) state.sse.close();
  const dot = document.getElementById('dotSse');
  const es = new EventSource('/api/stream');
  state.sse = es;
  es.addEventListener('connected', () => {
    if (dot) { dot.className = 'status-dot ok'; dot.title = 'SSE: LIVE'; }
  });
  es.addEventListener('mqtt', () => {
    pulseMqttEdges();
    if (window.loadMqttLogs) window.loadMqttLogs();
  });
  es.addEventListener('topology', (ev) => {
    if (state.topoMode === 'compact') return;
    try {
      state.topology = JSON.parse(ev.data);
      updateTopoBadge();
      renderTopology();
    } catch {}
  });
  es.addEventListener('telemetry', (ev) => {
    try {
      const d = JSON.parse(ev.data);
      updateTelemetryKpi(d.host, d.power);
      if (document.getElementById('tab-monitor')?.classList.contains('active') && window.loadTelemetry) {
        window.loadTelemetry(false);
      }
    } catch {}
  });
  es.addEventListener('efficiency', (ev) => {
    try {
      const d = JSON.parse(ev.data);
      const ks = document.getElementById('kpiEffScore');
      const ksub = document.getElementById('kpiEffSub');
      if (ks && d.score != null) ks.textContent = `${d.score}/100`;
      if (ksub && d.grade) ksub.textContent = `${d.grade} • ${d.findings_count ?? 0} temuan • Mode ${String(d.effective_mode || 'auto').toUpperCase()}`;
    } catch {}
  });
  es.addEventListener('rule_triggered', (ev) => {
    try { const d = JSON.parse(ev.data); showToast('Rule Aktif: ' + d.name); loadOverviewAndTopology(); } catch {}
  });
  es.addEventListener('alert', (ev) => {
    try { const d = JSON.parse(ev.data); showToast(`Alert: ${d.title}`); loadOverviewAndTopology(); } catch {}
  });
  es.onerror = () => {
    if (dot) { dot.className = 'status-dot warn'; dot.title = 'SSE: RECONNECT'; }
  };
}

function updateTelemetryKpi(host, power) {
  const kpiEl = document.getElementById('kpiPower');
  const subEl = document.getElementById('kpiPowerSub');
  if (!kpiEl || !subEl) return;
  if (power && power.estimated_total_watts != null) {
    kpiEl.textContent = `${power.estimated_total_watts} W`;
    subEl.textContent = `${fmtIdr(power.cost_per_month_idr)}/bln • CPU ${host?.cpu_pct ?? '-'}% • RAM ${host?.memory_pct ?? '-'}%`;
  }
}

function pulseMqttEdges() {
  ['path-e8', 'path-e9', 'path-e10', 'path-e11', 'path-e13'].forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.add('pulse-hit');
    setTimeout(() => el.classList.remove('pulse-hit'), 700);
  });
}

function updateTopoBadge() {
  const badge = document.getElementById('topoModeBadge');
  if (!badge || !state.topology) return;
  const st = state.topology.stats || {};
  if (state.topology.mode === 'live') {
    const un = st.docker_unhealthy || 0;
    badge.textContent = `Live Docker: ${st.docker_running ?? 0}/${st.docker_total ?? 0}${un ? ` (${un} alert)` : ''}`;
    badge.className = 'pill ' + (un > 0 ? 'pill-warn' : 'pill-ok');
  } else {
    badge.textContent = 'Mode Ringkas';
    badge.className = 'pill pill-blue';
  }
}

async function changeTopoMode(mode) {
  state.topoMode = mode;
  const res = await apiFetch('/api/topology?mode=' + encodeURIComponent(mode));
  if (res.ok) {
    state.topology = await res.json();
    updateTopoBadge();
    renderTopology();
  }
}

async function discoverTopology() {
  showToast('Memindai container & dependensi Docker...');
  const res = await apiFetch('/api/topology/discover?mode=' + encodeURIComponent(state.topoMode), { method: 'POST' });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    showToast(err.detail || 'Gagal scan topologi.');
    return;
  }
  state.topology = await res.json();
  updateTopoBadge();
  renderTopology();
  const st = state.topology.stats || {};
  showToast(state.topology.mode === 'live'
    ? `Scan selesai: ${st.docker_running}/${st.docker_total} container aktif, ${state.topology.edges.length} flow terdeteksi.`
    : 'Docker socket tidak tersedia, menampilkan Mode Ringkas.');
}

async function restartFromTopology(containerId) {
  if (!confirm(`Restart container "${containerId}"?`)) return;
  const res = await apiFetch(`/api/docker/containers/${encodeURIComponent(containerId)}/restart`, { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal restart container.'); return; }
  showToast(`Container "${containerId}" sedang di-restart...`);
  setTimeout(discoverTopology, 2500);
}

function renderTopology() {
  const topo = state.topology;
  if (!topo) return;
  const svg = document.getElementById('topologySvg');
  if (!svg) return;
  const cw = (topo.canvas && topo.canvas.width) ? topo.canvas.width : 1340;
  const ch = (topo.canvas && topo.canvas.height) ? topo.canvas.height : 700;
  svg.setAttribute('viewBox', `0 0 ${cw} ${ch}`);
  const nodeMap = {};
  topo.nodes.forEach(n => { nodeMap[n.id] = n; });
  const layerHeaders = [
    { x: 105, label: '1. EDGE & IOT' },
    { x: 365, label: '2. INGRESS & MQTT' },
    { x: 670, label: '3. AARON CORE & FLOWS' },
    { x: 965, label: '4. DATABASE & STORAGE' },
    { x: 1225, label: '5. APPS & OBSERVABILITY' },
  ];
  let html = `<defs>
    <marker id="arrow-cyan" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#38bdf8" /></marker>
    <marker id="arrow-green" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#10b981" /></marker>
    <marker id="arrow-purple" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#a78bfa" /></marker>
    <marker id="arrow-amber" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#f59e0b" /></marker>
    <marker id="arrow-rose" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#f43f5e" /></marker>
  </defs>`;
  layerHeaders.forEach(lh => { html += `<text class="layer-label" x="${lh.x}" y="24" text-anchor="middle">${lh.label}</text>`; });
  topo.edges.forEach(edge => {
    const a = nodeMap[edge.from], b = nodeMap[edge.to];
    if (!a || !b) return;
    const protoMatch = state.protoFilter === 'all' ||
      (state.protoFilter === 'https' && (edge.protocol === 'https' || edge.protocol === 'http')) ||
      (state.protoFilter === 's3' && (edge.protocol === 's3' || edge.protocol === 'prom')) ||
      edge.protocol === state.protoFilter;
    const nodeFocus = !state.selectedNodeId || edge.from === state.selectedNodeId || edge.to === state.selectedNodeId;
    const dimmed = !(protoMatch && nodeFocus);
    const isBroken = edge.state === 'broken';
    const dx = (b.x - a.x) * 0.45;
    const dPath = `M ${a.x} ${a.y} C ${a.x + dx} ${a.y}, ${b.x - dx} ${b.y}, ${b.x} ${b.y}`;
    const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
    const marker = isBroken ? 'url(#arrow-rose)'
      : (edge.color === '#10b981' || edge.color === '#34d399' ? 'url(#arrow-green)'
        : edge.color === '#a78bfa' ? 'url(#arrow-purple)'
          : edge.color === '#f59e0b' ? 'url(#arrow-amber)'
            : edge.color === '#f43f5e' ? 'url(#arrow-rose)' : 'url(#arrow-cyan)');
    html += `<g>
      <path class="ant-line-glow" d="${dPath}" stroke="${edge.color}" style="opacity:${dimmed ? 0.02 : (isBroken ? 0.08 : 0.14)}" />
      <path id="path-${edge.id}" class="ant-line speed-${edge.speed || 'normal'}${isBroken ? ' broken' : ''}${state.antsPaused ? ' paused' : ''}${dimmed ? ' dimmed' : ''}" d="${dPath}" stroke="${edge.color}" marker-end="${marker}" />
      ${!dimmed && !state.antsPaused && !isBroken ? `<circle r="3.2" fill="${edge.color}"><animateMotion dur="${edge.speed === 'fast' ? '2.2s' : edge.speed === 'slow' ? '5s' : '3.4s'}" repeatCount="indefinite" path="${dPath}" /></circle>` : ''}
      ${!dimmed ? `<rect class="edge-label-bg" x="${mx - 50}" y="${my - 9}" width="100" height="16" /><text class="edge-label" x="${mx}" y="${my + 2.5}">${esc(edge.label)}</text>` : ''}
    </g>`;
  });
  topo.nodes.forEach(n => {
    const w = n.featured ? 196 : 168, h = n.featured ? 68 : 56, x = n.x - w / 2, y = n.y - h / 2;
    const dotColor = n.status === 'online' ? '#10b981' : n.status === 'degraded' ? '#f59e0b' : n.status === 'offline' ? '#f43f5e' : '#64748b';
    const stateCls = n.status === 'offline' ? ' offline' : (n.status === 'degraded' ? ' degraded' : '');
    const selStroke = state.selectedNodeId === n.id ? 'stroke:#38bdf8;stroke-width:2.8;' : '';
    html += `<g class="node-group" onclick="selectNode('${esc(n.id)}')">
      <rect class="node-box ${n.featured ? 'featured' : ''}${stateCls}" x="${x}" y="${y}" width="${w}" height="${h}" style="${selStroke}" />
      <circle cx="${x + 15}" cy="${y + 18}" r="5" fill="${dotColor}" />
      <text class="node-title" x="${x + 27}" y="${y + 22}">${esc(n.label.length > 20 ? n.label.slice(0, 19) + '…' : n.label)}</text>
      <text class="node-sub" x="${x + 14}" y="${y + (n.featured ? 46 : 40)}">${esc(n.sub)}</text>
    </g>`;
  });
  svg.innerHTML = html;
}

function selectNode(nodeId) {
  state.selectedNodeId = state.selectedNodeId === nodeId ? null : nodeId;
  renderTopology();
  const badge = document.getElementById('selectedNodeBadge');
  const box = document.getElementById('selectedNodeInfo');
  if (!state.selectedNodeId || !state.topology) { badge.textContent = 'Klik node di skema'; return; }
  const node = state.topology.nodes.find(n => n.id === nodeId);
  const svc = state.services.find(s => s.slug === nodeId);
  const inc = state.topology.edges.filter(e => e.to === nodeId);
  const out = state.topology.edges.filter(e => e.from === nodeId);
  badge.textContent = node ? node.label : nodeId;
  const pubDom = (node && node.public_domain) || (svc && svc.public_domain) || '';
  const locDom = (node && node.local_domain) || (svc && svc.local_domain) || '';
  const dk = (node && node.docker) ? node.docker : null;
  const dockerHtml = dk
    ? `<div style="margin-top:8px; padding:8px; border-radius:8px; background:rgba(15,23,42,0.65); border:1px solid var(--border); font-size:12px;">
        <div><strong>Container:</strong> <code>${esc(dk.id)}</code> • <strong>Image:</strong> <code>${esc(dk.image)}</code></div>
        <div><strong>State:</strong> ${esc(dk.state)}${dk.health ? ` (${esc(dk.health)})` : ''}${dk.project ? ` • <strong>Project:</strong> ${esc(dk.project)}` : ''}</div>
        ${dk.ports ? `<div><strong>Ports:</strong> <code>${esc(dk.ports)}</code></div>` : ''}
        ${dk.networks && dk.networks.length ? `<div><strong>Networks:</strong> ${esc(dk.networks.join(', '))}</div>` : ''}
      </div>`
    : '';
  const restartBtn = (dk && node.id !== 'aaron-core')
    ? `<button class="btn btn-amber btn-sm" onclick="restartFromTopology('${esc(dk.id)}')">Restart Container</button>`
    : '';
  const appsHtml = (node && Array.isArray(node.apps) && node.apps.length)
    ? `<div style="margin-top:8px; padding-top:8px; border-top:1px solid var(--border);">
        <strong>Aplikasi Terdaftar (${node.apps.length}):</strong>
        <div style="display:grid; grid-template-columns:repeat(auto-fill,minmax(210px,1fr)); gap:6px; margin-top:6px;">
          ${node.apps.map(a => `<div style="display:flex; align-items:center; justify-content:space-between; gap:6px; padding:5px 8px; border-radius:6px; background:rgba(15,23,42,0.65); border:1px solid var(--border); font-size:12px;">
            <span>${statusPill(a.status)} <b>${esc(a.name)}</b></span>
            ${a.public_domain ? `<a href="https://${esc(a.public_domain)}" target="_blank" style="color:#38bdf8; font-size:11px;">↗</a>` : ''}
          </div>`).join('')}
        </div>
      </div>`
    : '';
  box.innerHTML = `
    <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:8px;">
      ${statusPill(node?.status, svc?.latency_ms)}
      ${locDom ? `<a class="btn btn-sm" href="http://${esc(locDom)}" target="_blank">${esc(locDom)}</a>` : ''}
      ${pubDom ? `<a class="btn btn-primary btn-sm" href="https://${esc(pubDom)}" target="_blank">${esc(pubDom)}</a>` : ''}
      ${restartBtn}
    </div>
    <div style="margin-bottom:6px; color:var(--text);">${esc(svc?.description || node?.sub || '')}</div>
    <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; font-size:12px;">
      <div><strong>Masuk (${inc.length}):</strong><br>${inc.map(e => `• ${esc(e.from)} → <code>${esc(e.label)}</code>`).join('<br>') || '-'}</div>
      <div><strong>Keluar (${out.length}):</strong><br>${out.map(e => `• <code>${esc(e.label)}</code> → ${esc(e.to)}`).join('<br>') || '-'}</div>
    </div>${dockerHtml}${appsHtml}`;
}

function toggleAnts() {
  state.antsPaused = !state.antsPaused;
  document.getElementById('btnToggleAnts').textContent = state.antsPaused ? 'Jalankan Garis Semut' : 'Jeda Garis Semut';
  renderTopology();
}

async function loadOverviewAndTopology() {
  const [ovRes, topoRes, svcRes] = await Promise.all([
    apiFetch('/api/overview').then(r => r.json()),
    apiFetch('/api/topology?mode=' + encodeURIComponent(state.topoMode)).then(r => r.json()),
    apiFetch('/api/services').then(r => r.json()),
  ]);
  state.topology = topoRes;
  state.services = svcRes.services || [];
  updateTopoBadge();

  const mqttSt = ovRes.summary.mqtt_status || {};
  const dotM = document.getElementById('dotMqtt');
  const lblM = document.getElementById('lblMqtt');
  if (dotM) dotM.className = 'status-dot ' + (mqttSt.connected ? 'ok' : 'warn');
  if (lblM) lblM.textContent = mqttSt.connected ? `${mqttSt.messages_per_min}/m` : 'MQTT';

  const mMeta = document.getElementById('menuUserMeta');
  if (mMeta && ovRes.redis_status) {
    mMeta.textContent = `Role: ${String(state.role || 'viewer').toUpperCase()} • Cache: ${ovRes.redis_status.connected ? 'Redis' : 'Mem'}`;
  }

  const lblMode = document.getElementById('lblMode');
  const menuMode = document.getElementById('menuModePill');
  if (ovRes.footprint) {
    const em = String(ovRes.footprint.effective_mode || 'auto').toUpperCase();
    if (lblMode) lblMode.textContent = em;
    if (menuMode) {
      menuMode.textContent = em;
      menuMode.className = 'pill ' + (em === 'ECO' ? 'pill-ok' : em === 'TURBO' ? 'pill-warn' : 'pill-blue');
    }
  }
  const ks = document.getElementById('kpiEffScore');
  const ksub = document.getElementById('kpiEffSub');
  if (ks && ovRes.summary.efficiency_score != null) {
    ks.textContent = `${ovRes.summary.efficiency_score}/100`;
    if (ksub) ksub.textContent = `${ovRes.summary.efficiency_grade || 'READY'} • Aaron ${ovRes.footprint?.rss_mb || '-'} MB`;
  } else if (ksub && ovRes.footprint) {
    ksub.textContent = `Aaron ${ovRes.footprint.rss_mb || '-'} MB • Mode ${String(ovRes.footprint.effective_mode || 'auto').toUpperCase()}`;
  }

  document.getElementById('kpiServices').textContent = `${ovRes.summary.online_services} / ${ovRes.summary.total_services}`;
  document.getElementById('kpiServicesSub').textContent = `DB: ${ovRes.control_plane_db} • ${ovRes.summary.projects_count ?? 0} Project`;
  document.getElementById('kpiApps').textContent = `${ovRes.summary.web_apps_count} Web Apps • PG Pool & Redis`;
  document.getElementById('kpiMqttTotal').textContent = (ovRes.summary.mqtt_db_stats?.total_logs ?? 0).toLocaleString('id-ID');
  document.getElementById('kpiMqttRate').textContent = `${mqttSt.messages_per_min || 0} msg/menit`;
  document.getElementById('kpiRules').textContent = `${ovRes.summary.rules_count ?? 0} Rule`;
  updateTelemetryKpi(ovRes.summary.host, ovRes.summary.power);

  document.getElementById('recentEventsList').innerHTML = (ovRes.recent_events || []).map(e =>
    `<div style="padding:5px 0; border-bottom:1px solid var(--border);">
      <span class="pill ${e.level === 'action' ? 'pill-purple' : e.level === 'error' ? 'pill-bad' : e.level === 'warn' ? 'pill-warn' : 'pill-blue'}">${esc(e.source)}</span>
      <span style="margin-left:6px;">${esc(e.message)}</span>
      <span style="float:right; color:var(--dim); font-size:11px;">${fmtTime(e.created_at)}</span>
    </div>`
  ).join('') || '<div style="color:var(--muted)">Belum ada event.</div>';

  renderTopology();
  if (window.renderServicesTable) window.renderServicesTable();
}
