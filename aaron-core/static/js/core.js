// Aaron Core v3.0 — Shared State, Auth/RBAC, Formatters & Command Palette (Ctrl+K)
window.Aaron = window.Aaron || {};

const state = {
  topology: null,
  services: [],
  projects: [],
  databases: null,
  storage: null,
  telemetry: null,
  antsPaused: false,
  protoFilter: 'all',
  selectedNodeId: null,
  topoMode: 'auto',
  authenticated: false,
  authEnabled: true,
  user: null,
  role: 'viewer',
  sse: null,
  dockerLogSse: null,
};
window.state = state;

function showToast(msg) {
  const el = document.getElementById('toast');
  if (!el) return;
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => { el.style.display = 'none'; }, 3800);
}

function fmtBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  if (n < 1073741824) return (n / 1048576).toFixed(1) + ' MB';
  return (n / 1073741824).toFixed(2) + ' GB';
}

function fmtIdr(val) {
  return 'Rp ' + Math.round(Number(val || 0)).toLocaleString('id-ID');
}

function fmtTime(iso) {
  if (!iso) return '-';
  try { return new Date(iso).toLocaleString('id-ID', { hour12: false }); } catch { return iso; }
}

function fmtUptime(sec) {
  const s = Math.max(0, Number(sec || 0));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  return d > 0 ? `${d}h ${h}j ${m}m` : `${h}j ${m}m`;
}

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, m => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[m]));
}

function statusPill(st, latency) {
  const s = (st || 'unknown').toLowerCase();
  const cls = (s === 'online' || s === 'running' || s === 'active' || s === 'working' || s === 'completed')
    ? 'pill-ok'
    : (s === 'degraded' || s === 'maintenance' || s === 'standby')
      ? 'pill-warn'
      : (s === 'offline' || s === 'exited' || s === 'error' || s === 'denied')
        ? 'pill-bad'
        : '';
  return `<span class="pill ${cls}">${esc(s.toUpperCase())}${latency != null ? ` (${latency}ms)` : ''}</span>`;
}

async function apiFetch(url, opts = {}) {
  const merged = Object.assign({ credentials: 'same-origin', cache: 'no-store' }, opts);
  const res = await fetch(url, merged);
  if (res.status === 401) {
    if (state.sse) { state.sse.close(); state.sse = null; }
    const nextPath = encodeURIComponent(window.location.pathname + window.location.search);
    window.location.replace('/login?next=' + nextPath);
    throw new Error('Unauthorized');
  }
  return res;
}

async function checkAuth() {
  const res = await fetch('/api/auth/status', { credentials: 'same-origin', cache: 'no-store' });
  const d = await res.json();
  state.authenticated = d.authenticated;
  state.authEnabled = d.auth_enabled;
  state.user = d.user;
  state.role = d.role || 'viewer';
  const btn = document.getElementById('btnAuth');
  const pwBtn = document.getElementById('btnChangePw');
  const rolePill = document.getElementById('pillRole');
  if (!d.auth_enabled || d.authenticated) {
    btn.textContent = d.authenticated ? `Logout (${d.user})` : 'Local Mode';
    btn.onclick = d.authenticated ? logout : openLoginModal;
    btn.className = 'btn btn-emerald';
    if (rolePill) {
      rolePill.style.display = 'inline-flex';
      rolePill.textContent = `ROLE: ${String(state.role).toUpperCase()}`;
      rolePill.className = 'pill ' + (state.role === 'owner' ? 'pill-purple' : state.role === 'developer' ? 'pill-blue' : '');
    }
    if (pwBtn) pwBtn.style.display = (d.authenticated && d.auth_type === 'session') ? 'inline-flex' : 'none';
    return true;
  } else {
    if (pwBtn) pwBtn.style.display = 'none';
    const nextPath = encodeURIComponent(window.location.pathname + window.location.search);
    window.location.replace('/login?next=' + nextPath);
    return false;
  }
}

function openLoginModal() {
  const nextPath = encodeURIComponent(window.location.pathname + window.location.search);
  window.location.replace('/login?next=' + nextPath);
}

async function logout() {
  if (state.sse) { state.sse.close(); state.sse = null; }
  if (state.dockerLogSse) { state.dockerLogSse.close(); state.dockerLogSse = null; }
  await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin', cache: 'no-store' });
  window.location.replace('/login');
}

function openChangePwModal() { document.getElementById('changePwModal').classList.add('open'); }
function closeChangePwModal() {
  document.getElementById('changePwModal').classList.remove('open');
  ['cpCurrent', 'cpNew', 'cpConfirm'].forEach(id => { const el = document.getElementById(id); if (el) el.value = ''; });
}

async function submitChangePw(ev) {
  ev.preventDefault();
  const current_password = document.getElementById('cpCurrent').value;
  const new_password = document.getElementById('cpNew').value;
  const confirm_password = document.getElementById('cpConfirm').value;
  if (new_password !== confirm_password) { showToast('Konfirmasi password baru tidak sama.'); return; }
  const res = await apiFetch('/api/auth/change-password', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ current_password, new_password }),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal mengubah password.'); return; }
  closeChangePwModal();
  showToast(d.message || 'Password berhasil diperbarui!');
}

function switchTab(tabName) {
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === tabName));
  document.querySelectorAll('.tab-view').forEach(v => v.classList.toggle('active', v.id === 'tab-' + tabName));
  if (tabName === 'efficiency' && window.loadEfficiencyTab) window.loadEfficiencyTab();
  if (tabName === 'docker' && window.loadDocker) window.loadDocker();
  if (tabName === 'dns' && window.loadDnsRoutes) window.loadDnsRoutes();
  if (tabName === 'brain' && window.loadBrainTab) window.loadBrainTab();
  if (tabName === 'telemetry' && window.loadTelemetry) window.loadTelemetry();
  if (tabName === 'projects' && window.loadProjectsTab) window.loadProjectsTab();
  if (tabName === 'iot' && window.loadIotTab) window.loadIotTab();
}

// Command Palette (Ctrl+K)
function openCmdPalette() {
  const modal = document.getElementById('cmdPaletteModal');
  if (!modal) return;
  modal.classList.add('open');
  const inp = document.getElementById('cmdInput');
  if (inp) { inp.value = ''; inp.focus(); renderCmdResults(); }
}

function closeCmdPalette() {
  const modal = document.getElementById('cmdPaletteModal');
  if (modal) modal.classList.remove('open');
}

function renderCmdResults() {
  const q = (document.getElementById('cmdInput')?.value || '').trim().toLowerCase();
  const items = [
    { label: 'Tab: Efficiency & Autopilot (v3.5)', badge: 'TAB', fn: () => switchTab('efficiency') },
    { label: 'Tab: Skema Flow (Topologi)', badge: 'TAB', fn: () => switchTab('flow') },
    { label: 'Tab: Telemetry & Listrik PLN', badge: 'TAB', fn: () => switchTab('telemetry') },
    { label: 'Tab: Projects, Tim & API Keys', badge: 'TAB', fn: () => switchTab('projects') },
    { label: 'Tab: IoT Hub (Eternal, PT & MQTT)', badge: 'TAB', fn: () => switchTab('iot') },
    { label: 'Tab: Web Apps & Auto-Routing', badge: 'TAB', fn: () => switchTab('apps') },
    { label: 'Tab: Databases, SQL & Restore', badge: 'TAB', fn: () => switchTab('databases') },
    { label: 'Tab: Storage & Backup MinIO', badge: 'TAB', fn: () => switchTab('storage') },
    { label: 'Tab: Docker & Live Logs', badge: 'TAB', fn: () => switchTab('docker') },
    { label: 'Tab: DNS & Cloudflare Tunnel', badge: 'TAB', fn: () => switchTab('dns') },
    { label: 'Tab: Aaron Brain v3 & Alerting', badge: 'TAB', fn: () => switchTab('brain') },
    { label: 'Aksi: Smart Optimize All (Safe Bundle)', badge: 'OPTIMIZE', fn: () => { switchTab('efficiency'); window.runEfficiencyAction?.('smart_optimize_all'); } },
    { label: 'Aksi: Aktifkan ECO Mode Aaron', badge: 'ECO', fn: () => window.runEfficiencyAction?.('set_eco_mode') },
    { label: 'Aksi: Scan Server & Topologi Docker', badge: 'ACTION', fn: () => { switchTab('flow'); window.discoverTopology?.(); } },
    { label: 'Aksi: Probe Health Semua Layanan', badge: 'ACTION', fn: () => window.probeServices?.() },
    { label: 'Aksi: Reload Nginx Router', badge: 'ACTION', fn: () => window.reloadNginxRouter?.() },
    { label: 'Aksi: Backup PostgreSQL (.sql.gz)', badge: 'ACTION', fn: () => window.triggerDbBackup?.('postgresql') },
  ];
  (state.services || []).forEach(s => {
    items.push({
      label: `Service: ${s.name} (${s.public_domain || s.local_domain || s.slug})`,
      badge: s.status?.toUpperCase() || 'SVC',
      fn: () => {
        if (s.public_domain) window.open('https://' + s.public_domain, '_blank');
        else if (s.local_domain) window.open('http://' + s.local_domain, '_blank');
        else switchTab('apps');
      },
    });
  });
  (state.projects || []).forEach(p => {
    items.push({
      label: `Project: ${p.name} (${p.slug})`,
      badge: 'PROJ',
      fn: () => { switchTab('projects'); window.viewProjectDetail?.(p.slug); },
    });
  });

  const filtered = items.filter(it => !q || it.label.toLowerCase().includes(q) || it.badge.toLowerCase().includes(q)).slice(0, 14);
  window.__cmdActions = filtered;
  const box = document.getElementById('cmdResults');
  if (!box) return;
  box.innerHTML = filtered.map((it, idx) => `
    <div class="cmd-item" onclick="runCmdAction(${idx})">
      <span>${esc(it.label)}</span>
      <span class="pill pill-blue">${esc(it.badge)}</span>
    </div>`).join('') || '<div style="padding:10px;color:var(--muted);">Tidak ada perintah yang cocok.</div>';
}

function runCmdAction(idx) {
  const act = (window.__cmdActions || [])[idx];
  closeCmdPalette();
  if (act && act.fn) act.fn();
}

document.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    openCmdPalette();
  } else if (e.key === 'Escape') {
    closeCmdPalette();
    closeChangePwModal();
    const rm = document.getElementById('restoreModal');
    if (rm) rm.classList.remove('open');
  }
});
