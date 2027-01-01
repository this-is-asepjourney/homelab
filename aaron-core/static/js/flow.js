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
      if (state.topology.diff && state.topology.diff.has_changes && state.topology.diff.summary) {
        showToast('Skema Flow Berubah: ' + state.topology.diff.summary);
      }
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
  es.addEventListener('incident', (ev) => {
    try {
      const d = JSON.parse(ev.data);
      if (d.incident && d.action === 'opened') showToast(`Incident [${String(d.incident.severity || '').toUpperCase()}]: ${d.incident.title}`);
      if (window.loadV4OverviewPill) window.loadV4OverviewPill();
      if (document.getElementById('tab-v4')?.classList.contains('active') && window.loadV4Incidents) window.loadV4Incidents();
    } catch {}
  });
  es.addEventListener('deploy_log', (ev) => {
    try {
      const d = JSON.parse(ev.data);
      const box = document.getElementById('v4DeployLogBox');
      if (box && d.job_id && window.__v4State?.activeDeployJobId === d.job_id) {
        box.textContent += (box.textContent ? '\n' : '') + (d.line || '');
        box.scrollTop = box.scrollHeight;
      }
    } catch {}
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

function renderTopologyDiffAndSources() {
  const topo = state.topology;
  if (!topo) return;
  const banner = document.getElementById('topoDiffBanner');
  const txt = document.getElementById('topoDiffText');
  const badges = document.getElementById('topoSourcesBadges');
  const sources = topo.discovery_sources || {};
  const diff = topo.diff || {};

  if (badges) {
    const entries = Object.entries(sources);
    badges.innerHTML = entries.map(([k, v]) => `<span class="pill pill-blue">${esc(k)}: ${v}</span>`).join('');
  }
  if (banner && txt) {
    if (diff.summary || Object.keys(sources).length) {
      banner.classList.add('show');
      txt.textContent = diff.summary
        ? `Perubahan terakhir: ${diff.summary}`
        : `Real-state aktif: ${(topo.nodes || []).length} modul & ${(topo.edges || []).length} jalur terhubung otomatis.`;
    } else {
      banner.classList.remove('show');
    }
  }

  const chBox = document.getElementById('topoChangesList');
  if (chBox) {
    const changes = topo.recent_changes || [];
    chBox.innerHTML = changes.length
      ? changes.slice(0, 6).map(c => `<div style="padding:3px 0;border-bottom:1px solid var(--border);"><span class="pill pill-purple" style="margin-right:5px;">DIFF</span>${esc(c.summary)} <span style="float:right;color:var(--dim);">${fmtTime(c.detected_at)}</span></div>`).join('')
      : '<div style="color:var(--dim);">Memantau perubahan modul, jaringan Docker, Nginx, Cloudflare &amp; Prometheus...</div>';
  }
}

function openCustomLinkModal() {
  const modal = document.getElementById('customLinkModal');
  if (!modal) return;
  const nodes = (state.topology && state.topology.nodes) ? state.topology.nodes : [];
  const opts = nodes.map(n => `<option value="${esc(n.id)}">${esc(n.label)} (${esc(n.id)})</option>`).join('');
  document.getElementById('clFrom').innerHTML = opts;
  document.getElementById('clTo').innerHTML = opts;
  renderCustomLinksList();
  modal.classList.add('open');
}

function closeCustomLinkModal() {
  const modal = document.getElementById('customLinkModal');
  if (modal) modal.classList.remove('open');
}

function renderCustomLinksList() {
  const box = document.getElementById('customLinksList');
  if (!box) return;
  const links = (state.topology && state.topology.custom_links) ? state.topology.custom_links : [];
  box.innerHTML = links.length ? links.map(l => `
    <div style="display:flex;align-items:center;justify-content:space-between;padding:5px 0;border-bottom:1px solid var(--border);">
      <span><code>${esc(l.from)}</code> → <code>${esc(l.to)}</code> <span class="pill pill-blue">${esc(l.label)}</span></span>
      <button class="btn btn-rose btn-sm" onclick="deleteCustomLink('${esc(l.id)}')">Hapus</button>
    </div>`).join('') : '<div style="color:var(--muted);">Belum ada koneksi manual. Semua jalur saat ini berasal dari auto-discovery.</div>';
}

async function saveCustomLink(ev) {
  ev.preventDefault();
  const payload = {
    from_node: document.getElementById('clFrom').value,
    to_node: document.getElementById('clTo').value,
    protocol: document.getElementById('clProto').value,
    label: document.getElementById('clLabel').value.trim(),
  };
  const res = await apiFetch('/api/topology/links', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal menyimpan koneksi.'); return; }
  if (d.topology) { state.topology = d.topology; renderTopology(); }
  renderCustomLinksList();
  document.getElementById('clLabel').value = '';
  showToast(`Koneksi ${payload.from_node} → ${payload.to_node} ditambahkan!`);
}

async function deleteCustomLink(linkId) {
  const res = await apiFetch('/api/topology/links/' + encodeURIComponent(linkId), { method: 'DELETE' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal menghapus koneksi.'); return; }
  showToast('Koneksi manual dihapus.');
  await loadOverviewAndTopology();
  renderCustomLinksList();
}

// Aaron Blueprint Visual Settings (Signature Style)
state.routeStyle = 'circuit'; // 'circuit' (orthogonal rounded PCB) | 'smooth' (cubic bezier)
state.labelMode = 'auto';     // 'auto' | 'all' | 'focus'
state.hoveredNodeId = null;
state.topoZoom = 1.0;

function changeRouteStyle(style) {
  state.routeStyle = style || 'circuit';
  renderTopology();
}

function changeLabelMode(mode) {
  state.labelMode = mode || 'auto';
  renderTopology();
}

function zoomTopology(delta) {
  if (delta === 0) state.topoZoom = 1.0;
  else state.topoZoom = Math.max(0.75, Math.min(1.75, +(state.topoZoom + delta).toFixed(2)));
  const svg = document.getElementById('topologySvg');
  if (svg) svg.style.width = `${Math.round(state.topoZoom * 100)}%`;
  const btn = document.getElementById('btnZoomPct');
  if (btn) btn.textContent = `${Math.round(state.topoZoom * 100)}%`;
}

function hoverNode(nodeId) {
  if (state.hoveredNodeId === nodeId) return;
  state.hoveredNodeId = nodeId;
  applyTopologySpotlight();
}

function applyTopologySpotlight() {
  const focusId = state.hoveredNodeId || state.selectedNodeId;
  const topo = state.topology;
  if (!topo) return;
  const connected = new Set();
  if (focusId) {
    connected.add(focusId);
    (topo.edges || []).forEach(e => {
      if (e.from === focusId) connected.add(e.to);
      if (e.to === focusId) connected.add(e.from);
    });
  }
  document.querySelectorAll('#topologySvg .node-group').forEach(el => {
    const nid = el.getAttribute('data-nid');
    el.classList.toggle('dimmed', Boolean(focusId && !connected.has(nid)));
  });
  document.querySelectorAll('#topologySvg .edge-group').forEach(el => {
    const fr = el.getAttribute('data-from');
    const to = el.getAttribute('data-to');
    const protoMatch = el.getAttribute('data-pm') === '1';
    const isHit = !focusId || fr === focusId || to === focusId;
    const path = el.querySelector('.ant-line');
    const glow = el.querySelector('.ant-line-glow');
    const lbl = el.querySelector('.edge-lbl-wrap');
    const showLine = protoMatch && isHit;
    if (path) {
      path.classList.toggle('dimmed', !showLine);
      path.classList.toggle('spotlight', Boolean(focusId && showLine));
    }
    if (glow) glow.style.opacity = showLine ? (focusId ? '0.24' : '0.12') : '0.01';
    if (lbl) {
      const alwaysLbl = state.labelMode === 'all' || (state.labelMode === 'auto' && (topo.edges || []).length <= 14);
      const showLbl = showLine && (alwaysLbl || Boolean(focusId) || state.protoFilter !== 'all');
      lbl.style.display = showLbl ? 'block' : 'none';
    }
  });
}

function nodeGlyphSvg(icon, x, y, color) {
  const paths = {
    brain: '<path d="M12 3a4 4 0 0 0-4 4v1a3 3 0 0 0 0 6v1a4 4 0 0 0 4 4m0-16a4 4 0 0 1 4 4v1a3 3 0 0 1 0 6v1a4 4 0 0 1-4 4M9 9h6M9 15h6"/>',
    db: '<ellipse cx="12" cy="6" rx="7" ry="2.8"/><path d="M5 6v6c0 1.5 3.1 2.8 7 2.8s7-1.3 7-2.8V6M5 12v6c0 1.5 3.1 2.8 7 2.8s7-1.3 7-2.8v-6"/>',
    cloud: '<path d="M6.5 19h11a4 4 0 0 0 .8-7.9A5.5 5.5 0 0 0 7.7 9.6 3.5 3.5 0 0 0 6.5 19z"/>',
    router: '<rect x="3" y="13" width="18" height="6" rx="2"/><path d="M7 16h.01M11 16h.01M12 13V6M8 8l4-4 4 4"/>',
    radio: '<circle cx="12" cy="12" r="2.2"/><path d="M8.5 8.5a5 5 0 0 0 0 7M15.5 8.5a5 5 0 0 1 0 7M5.5 5.5a9 9 0 0 0 0 13M18.5 5.5a9 9 0 0 1 0 13"/>',
    flow: '<circle cx="5" cy="12" r="2.5"/><circle cx="19" cy="6" r="2.5"/><circle cx="19" cy="18" r="2.5"/><path d="M7.5 11.2L16.5 7M7.5 12.8L16.5 17"/>',
    box: '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3zM12 12l8-4.5M12 12v9M12 12L4 7.5"/>',
    chart: '<path d="M4 19h16M7 15v-4M12 15V7M17 15v-6"/>',
    chip: '<rect x="7" y="7" width="10" height="10" rx="2"/><path d="M9 3v4M15 3v4M9 17v4M15 17v4M3 9h4M3 15h4M17 9h4M17 15h4"/>',
    factory: '<path d="M3 20h18V9l-5 3V9l-5 3V4H3v16z"/>',
    bolt: '<path d="M13 2L4 14h6l-1 8 9-12h-6l1-8z"/>',
    heart: '<path d="M12 20s-7-4.5-7-10a4 4 0 0 1 7-2.6A4 4 0 0 1 19 10c0 5.5-7 10-7 10z"/>',
    logs: '<path d="M5 7h14M5 12h10M5 17h12"/>',
    globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
    rocket: '<path d="M5 19l3-3m7-11c2.5 0 5 1 5 1s-1 2.5-1 5-4 6-7 7l-4-4c1-3 4.5-7 7-7z"/>',
    apps: '<rect x="4" y="4" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="4" width="6.5" height="6.5" rx="1.5"/><rect x="4" y="13.5" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.5"/>',
  };
  const d = paths[icon] || paths.apps;
  return `<g transform="translate(${x},${y}) scale(0.66)" fill="none" stroke="${color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${d}</g>`;
}

function buildEdgePath(a, b, edge, idx, canvasH) {
  const wA = a.featured ? 206 : 184;
  const wB = b.featured ? 206 : 184;
  const sOff = Number(edge.src_offset || 0);
  const dOff = Number(edge.dst_offset || 0);

  // Same-lane vertical connection (neat right-side C-loop)
  if (Math.abs(a.x - b.x) < 10) {
    const sx = a.x + wA / 2;
    const sy = a.y + sOff;
    const tx = b.x + wB / 2;
    const ty = b.y + dOff;
    const bendX = sx + 26 + ((idx % 3) * 8);
    const dPath = `M ${sx} ${sy} C ${bendX} ${sy}, ${bendX} ${ty}, ${tx} ${ty}`;
    return { dPath, mx: bendX + 8, my: (sy + ty) / 2, sx, sy, tx, ty };
  }

  // Backward / feedback edge (a.x > b.x): route cleanly via dedicated low/high bypass bus
  if (a.x > b.x) {
    const sx = a.x - wA / 2;
    const sy = a.y + sOff;
    const tx = b.x + wB / 2;
    const ty = b.y + dOff;
    const span = sx - tx;
    if (span < 190) {
      const mx = (sx + tx) / 2;
      const dPath = `M ${sx} ${sy} C ${mx} ${sy}, ${mx} ${ty}, ${tx} ${ty}`;
      return { dPath, mx, my: (sy + ty) / 2 - 8, sx, sy, tx, ty };
    }
    const busY = Math.min(canvasH - 22, Math.max(sy, ty) + 46 + ((idx % 3) * 14));
    const r = 10;
    const x1 = sx - 16;
    const x2 = tx + 16;
    const dPath = `M ${sx} ${sy} L ${x1} ${sy} Q ${x1 - r} ${sy} ${x1 - r} ${sy + r} L ${x1 - r} ${busY - r} Q ${x1 - r} ${busY} ${x1 - 2 * r} ${busY} L ${x2 + 2 * r} ${busY} Q ${x2 + r} ${busY} ${x2 + r} ${busY - r} L ${x2 + r} ${ty + r} Q ${x2 + r} ${ty} ${x2} ${ty} L ${tx} ${ty}`;
    return { dPath, mx: (x1 + x2) / 2, my: busY - 6, sx, sy, tx, ty };
  }

  // Standard Forward Edge (left -> right socket-to-socket)
  const sx = a.x + wA / 2;
  const sy = a.y + sOff;
  const tx = b.x - wB / 2;
  const ty = b.y + dOff;
  const dx = tx - sx;

  if (state.routeStyle === 'circuit') {
    // Signature Aaron Blueprint Circuit: rounded orthogonal channel with staggered midX to avoid overlap
    const laneJitter = ((idx % 5) - 2) * 7;
    const midX = Math.max(sx + 18, Math.min(tx - 18, sx + dx * 0.5 + laneJitter));
    const dy = ty - sy;
    if (Math.abs(dy) < 4) {
      return { dPath: `M ${sx} ${sy} L ${tx} ${ty}`, mx: midX, my: sy - 7, sx, sy, tx, ty };
    }
    const r = Math.min(11, Math.abs(dy) / 2, Math.abs(midX - sx) / 2, Math.abs(tx - midX) / 2);
    const dirY = dy > 0 ? 1 : -1;
    const dPath = `M ${sx} ${sy} L ${midX - r} ${sy} Q ${midX} ${sy} ${midX} ${sy + dirY * r} L ${midX} ${ty - dirY * r} Q ${midX} ${ty} ${midX + r} ${ty} L ${tx} ${ty}`;
    return { dPath, mx: midX, my: (sy + ty) / 2, sx, sy, tx, ty };
  }

  // Smooth Flow cubic Bezier
  const ctrl = Math.max(36, dx * 0.44);
  const dPath = `M ${sx} ${sy} C ${sx + ctrl} ${sy}, ${tx - ctrl} ${ty}, ${tx} ${ty}`;
  return { dPath, mx: (sx + tx) / 2, my: (sy + ty) / 2, sx, sy, tx, ty };
}

function renderTopology() {
  const topo = state.topology;
  if (!topo) return;
  renderTopologyDiffAndSources();
  const svg = document.getElementById('topologySvg');
  if (!svg) return;
  const cw = (topo.canvas && topo.canvas.width) ? topo.canvas.width : 1460;
  const ch = (topo.canvas && topo.canvas.height) ? topo.canvas.height : 700;
  svg.setAttribute('viewBox', `0 0 ${cw} ${ch}`);
  svg.style.width = `${Math.round(state.topoZoom * 100)}%`;

  const nodeMap = {};
  topo.nodes.forEach(n => { nodeMap[n.id] = n; });
  const layerAccent = {
    edge: '#22d3ee', ingress: '#38bdf8', orchestrator: '#a78bfa',
    data: '#f59e0b', 'core-db': '#f59e0b', storage: '#f59e0b', observability: '#f59e0b',
    iot: '#10b981', apps: '#10b981', 'web-app': '#10b981',
  };

  let html = `<defs>
    <pattern id="bpGrid" width="24" height="24" patternUnits="userSpaceOnUse">
      <circle cx="1.5" cy="1.5" r="1" fill="rgba(148, 163, 184, 0.14)" />
    </pattern>
    <linearGradient id="aaronCoreGrad" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#1d1b4b" />
      <stop offset="100%" stop-color="#0f2544" />
    </linearGradient>
    <marker id="arrow-cyan" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#38bdf8" /></marker>
    <marker id="arrow-green" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#10b981" /></marker>
    <marker id="arrow-purple" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#a78bfa" /></marker>
    <marker id="arrow-amber" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#f59e0b" /></marker>
    <marker id="arrow-rose" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#f43f5e" /></marker>
  </defs>
  <rect width="${cw}" height="${ch}" fill="url(#bpGrid)" />`;

  // 1. Render 5 Architectural Swimlanes
  const lanes = (topo.lanes && topo.lanes.length) ? topo.lanes : [
    { id: 'edge', num: '01', title: 'EDGE & IOT', accent: '#22d3ee', x: 105, width: 200, count: 0 },
    { id: 'ingress', num: '02', title: 'INGRESS & BROKER', accent: '#38bdf8', x: 365, width: 204, count: 0 },
    { id: 'orchestrator', num: '03', title: 'AARON BRAIN & FLOWS', accent: '#a78bfa', x: 670, width: 224, count: 0 },
    { id: 'data', num: '04', title: 'DATA & METRICS', accent: '#f59e0b', x: 965, width: 204, count: 0 },
    { id: 'apps', num: '05', title: 'APPS & SERVICES', accent: '#10b981', x: 1225, width: 200, count: 0 },
  ];
  lanes.forEach(ln => {
    const lx = ln.x - ln.width / 2;
    const ly = 16;
    const lh = ch - 32;
    html += `<g>
      <rect class="lane-box" x="${lx}" y="${ly}" width="${ln.width}" height="${lh}" />
      <rect x="${lx + 14}" y="${ly}" width="${ln.width - 28}" height="2.5" rx="1.5" fill="${ln.accent}" opacity="0.72" />
      <text class="lane-num" x="${lx + 14}" y="${ly + 22}" fill="${ln.accent}">${esc(ln.num)}</text>
      <text class="lane-title" x="${lx + 34}" y="${ly + 22}">${esc(ln.title)}</text>
      ${ln.count ? `<text class="lane-count" x="${lx + ln.width - 14}" y="${ly + 22}" text-anchor="end">${ln.count}</text>` : ''}
    </g>`;
  });

  // 2. Render Precision Routed Edges
  const focusId = state.hoveredNodeId || state.selectedNodeId;
  const alwaysLbl = state.labelMode === 'all' || (state.labelMode === 'auto' && (topo.edges || []).length <= 14);

  (topo.edges || []).forEach((edge, idx) => {
    const a = nodeMap[edge.from], b = nodeMap[edge.to];
    if (!a || !b) return;
    const protoMatch = state.protoFilter === 'all' ||
      (state.protoFilter === 'https' && (edge.protocol === 'https' || edge.protocol === 'http')) ||
      (state.protoFilter === 's3' && (edge.protocol === 's3' || edge.protocol === 'prom')) ||
      edge.protocol === state.protoFilter;
    const nodeFocus = !focusId || edge.from === focusId || edge.to === focusId;
    const dimmed = !(protoMatch && nodeFocus);
    const isBroken = edge.state === 'broken';
    const newCls = edge.is_new ? ' is-new' : '';
    const { dPath, mx, my } = buildEdgePath(a, b, edge, idx, ch);
    const marker = isBroken ? 'url(#arrow-rose)'
      : (edge.color === '#10b981' || edge.color === '#34d399' ? 'url(#arrow-green)'
        : edge.color === '#a78bfa' ? 'url(#arrow-purple)'
          : edge.color === '#f59e0b' ? 'url(#arrow-amber)'
            : edge.color === '#f43f5e' ? 'url(#arrow-rose)' : 'url(#arrow-cyan)');
    const showLbl = !dimmed && (alwaysLbl || Boolean(focusId) || state.protoFilter !== 'all');
    const lblW = Math.max(66, Math.min(138, (edge.label || '').length * 5.8 + 16));
    html += `<g class="edge-group" data-from="${esc(edge.from)}" data-to="${esc(edge.to)}" data-pm="${protoMatch ? '1' : '0'}">
      <path class="ant-line-glow" d="${dPath}" stroke="${edge.color}" style="opacity:${dimmed ? 0.01 : (isBroken ? 0.08 : 0.12)}" />
      <path id="path-${edge.id}" class="ant-line speed-${edge.speed || 'normal'}${isBroken ? ' broken' : ''}${newCls}${state.antsPaused ? ' paused' : ''}${dimmed ? ' dimmed' : ''}" d="${dPath}" stroke="${edge.color}" marker-end="${marker}" />
      ${!dimmed && !state.antsPaused && !isBroken ? `<circle r="2.8" fill="${edge.color}"><animateMotion dur="${edge.speed === 'fast' ? '2.4s' : edge.speed === 'slow' ? '5.2s' : '3.6s'}" repeatCount="indefinite" path="${dPath}" /></circle>` : ''}
      <g class="edge-lbl-wrap" style="display:${showLbl ? 'block' : 'none'};pointer-events:none;">
        <rect class="edge-label-bg" x="${mx - lblW / 2}" y="${my - 8.5}" width="${lblW}" height="16" />
        <text class="edge-label" x="${mx}" y="${my + 2.5}">${esc(edge.label)}</text>
      </g>
    </g>`;
  });

  // 3. Render Signature Aaron Blueprint Node Cards
  (topo.nodes || []).forEach(n => {
    const w = n.featured ? 206 : 184;
    const h = n.featured ? 74 : 62;
    const x = n.x - w / 2;
    const y = n.y - h / 2;
    const accent = n.featured ? '#a78bfa' : (layerAccent[n.layer] || '#38bdf8');
    const dotColor = n.status === 'online' ? '#10b981' : n.status === 'degraded' ? '#f59e0b' : n.status === 'offline' ? '#f43f5e' : '#64748b';
    const stateCls = n.status === 'offline' ? ' offline' : (n.status === 'degraded' ? ' degraded' : '');
    const newNodeCls = n.is_new ? ' is-new' : '';
    const selStroke = state.selectedNodeId === n.id ? 'stroke:#38bdf8;stroke-width:2.6;' : '';
    const degTxt = (n.in_count || n.out_count) ? `↓${n.in_count || 0} ↑${n.out_count || 0}` : '';
    const titleShort = n.label.length > 18 ? n.label.slice(0, 17) + '…' : n.label;
    const subShort = (n.sub || '').length > 24 ? n.sub.slice(0, 23) + '…' : (n.sub || '');

    html += `<g class="node-group" data-nid="${esc(n.id)}" onclick="selectNode('${esc(n.id)}')" onmouseenter="hoverNode('${esc(n.id)}')" onmouseleave="hoverNode(null)">
      <rect class="node-box ${n.featured ? 'featured' : ''}${stateCls}${newNodeCls}" x="${x}" y="${y}" width="${w}" height="${h}" style="${selStroke}" />
      <rect x="${x + 3}" y="${y + 8}" width="3.5" height="${h - 16}" rx="2" fill="${accent}" opacity="0.9" />
      <rect x="${x + 13}" y="${y + (n.featured ? 15 : 12)}" width="24" height="24" rx="7" fill="${accent}" fill-opacity="0.14" stroke="${accent}" stroke-opacity="0.35" stroke-width="0.9" />
      ${nodeGlyphSvg(n.icon, x + 17, y + (n.featured ? 19 : 16), accent)}
      <circle cx="${x + w - 13}" cy="${y + 14}" r="4.2" fill="${dotColor}" />
      <text class="node-title" x="${x + 44}" y="${y + (n.featured ? 26 : 23)}">${esc(titleShort)}</text>
      <text class="node-sub" x="${x + 44}" y="${y + (n.featured ? 43 : 39)}">${esc(subShort)}</text>
      ${degTxt ? `<text class="node-deg" x="${x + w - 10}" y="${y + h - 8}" text-anchor="end">${degTxt}</text>` : ''}
      ${n.featured ? `<rect x="${x + 44}" y="${y + h - 19}" width="64" height="13" rx="4" fill="rgba(167,139,250,0.22)" /><text x="${x + 76}" y="${y + h - 9.5}" text-anchor="middle" fill="#ddd6fe" font-size="8.2" font-weight="800" letter-spacing="0.06em">CORE BRAIN</text>` : ''}
      ${(n.in_count || 0) > 0 ? `<circle class="node-socket" cx="${x}" cy="${n.y}" r="3.2" />` : ''}
      ${(n.out_count || 0) > 0 ? `<circle class="node-socket" cx="${x + w}" cy="${n.y}" r="3.2" />` : ''}
      ${n.is_new ? `<rect x="${x + w - 38}" y="${y - 8}" width="32" height="15" rx="5" fill="#0ea5e9" /><text x="${x + w - 22}" y="${y + 3}" text-anchor="middle" fill="#fff" font-size="8.5" font-weight="800">NEW</text>` : ''}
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
      <div><strong>Masuk (${inc.length}):</strong><br>${inc.map(e => `• ${esc(e.from)} → <code>${esc(e.label)}</code>${e.source ? `<span class="src-tag">${esc(e.source)}</span>` : ''}`).join('<br>') || '-'}</div>
      <div><strong>Keluar (${out.length}):</strong><br>${out.map(e => `• <code>${esc(e.label)}</code> → ${esc(e.to)}${e.source ? `<span class="src-tag">${esc(e.source)}</span>` : ''}`).join('<br>') || '-'}</div>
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
