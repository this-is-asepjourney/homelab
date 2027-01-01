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
  const pwBtn = document.getElementById('btnChangePw');
  const avatar = document.getElementById('accountAvatar');
  const lbl = document.getElementById('accountUserLabel');
  const mName = document.getElementById('menuUserName');
  const mMeta = document.getElementById('menuUserMeta');
  if (!d.auth_enabled || d.authenticated) {
    const uname = d.authenticated ? d.user : 'local';
    if (avatar) avatar.textContent = String(uname || 'A').slice(0, 1).toUpperCase();
    if (lbl) lbl.textContent = uname;
    if (mName) mName.textContent = uname;
    if (mMeta) mMeta.textContent = `Role: ${String(state.role).toUpperCase()}`;
    if (pwBtn) pwBtn.style.display = (d.authenticated && d.auth_type === 'session') ? 'flex' : 'none';
    return true;
  } else {
    if (pwBtn) pwBtn.style.display = 'none';
    const nextPath = encodeURIComponent(window.location.pathname + window.location.search);
    window.location.replace('/login?next=' + nextPath);
    return false;
  }
}

function toggleAccountMenu(ev) {
  if (ev) ev.stopPropagation();
  const menu = document.getElementById('accountMenu');
  if (menu) menu.classList.toggle('open');
}

function closeAccountMenu() {
  const menu = document.getElementById('accountMenu');
  if (menu) menu.classList.remove('open');
}

document.addEventListener('click', (e) => {
  const wrap = document.querySelector('.account-wrap');
  if (wrap && !wrap.contains(e.target)) closeAccountMenu();
});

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

function toggleSidebar(forceMobile = false) {
  const sb = document.getElementById('aaronSidebar');
  const bd = document.getElementById('sidebarBackdrop');
  if (!sb) return;
  if (forceMobile || window.innerWidth <= 1024) {
    const open = sb.classList.toggle('mobile-open');
    if (bd) bd.classList.toggle('open', open);
    return;
  }
  const hidden = sb.classList.toggle('collapsed');
  try { window.localStorage.setItem('aaron_sidebar_hidden', hidden ? '1' : '0'); } catch {}
}

function closeMobileSidebar() {
  const sb = document.getElementById('aaronSidebar');
  const bd = document.getElementById('sidebarBackdrop');
  if (sb) sb.classList.remove('mobile-open');
  if (bd) bd.classList.remove('open');
}

function initSidebarState() {
  try {
    if (window.innerWidth > 1024 && window.localStorage.getItem('aaron_sidebar_hidden') === '1') {
      const sb = document.getElementById('aaronSidebar');
      if (sb) sb.classList.add('collapsed');
    }
  } catch {}
}

function switchSubtab(tabName, subtab) {
  const sec = document.getElementById('tab-' + tabName);
  if (!sec) return;
  sec.querySelectorAll('.subtab-btn').forEach(b => b.classList.toggle('active', b.dataset.subtab === subtab));
  sec.querySelectorAll('.subtab-pane').forEach(p => p.classList.toggle('active', p.id === `${tabName}-pane-${subtab}`));
  if (tabName === 'monitor' && subtab === 'efficiency' && window.loadEfficiencyTab) window.loadEfficiencyTab();
  if (tabName === 'monitor' && subtab === 'telemetry' && window.loadTelemetry) window.loadTelemetry();
  if (tabName === 'monitor' && subtab === 'security' && window.loadSecurityTab) window.loadSecurityTab();
  if (tabName === 'apps' && subtab === 'dns' && window.loadDnsRoutes) window.loadDnsRoutes();
  if (tabName === 'data' && subtab === 'databases' && window.loadDatabases) window.loadDatabases();
  if (tabName === 'data' && subtab === 'storage' && window.loadStorage) window.loadStorage();
  if (tabName === 'iot' && window.switchIotSubtab) window.switchIotSubtab(subtab);
  if (tabName === 'v4' && window.loadV4Tab) window.loadV4Tab(subtab);
}

function switchTab(tabName, subtab = null) {
  // Backward-compatible aliases for merged pages & v4 Command Center
  if (tabName === 'efficiency') { tabName = 'monitor'; subtab = subtab || 'efficiency'; }
  if (tabName === 'telemetry') { tabName = 'monitor'; subtab = subtab || 'telemetry'; }
  if (tabName === 'security') { tabName = 'monitor'; subtab = subtab || 'security'; }
  if (tabName === 'dns') { tabName = 'apps'; subtab = subtab || 'dns'; }
  if (tabName === 'databases') { tabName = 'data'; subtab = subtab || 'databases'; }
  if (tabName === 'storage') { tabName = 'data'; subtab = subtab || 'storage'; }
  if (tabName === 'incidents') { tabName = 'v4'; subtab = subtab || 'incidents'; }
  if (tabName === 'deploy') { tabName = 'v4'; subtab = subtab || 'deploy'; }
  if (tabName === 'chatops') { tabName = 'v4'; subtab = subtab || 'chatops'; }
  if (tabName === 'twins') { tabName = 'v4'; subtab = subtab || 'twins'; }

  document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === tabName));
  document.querySelectorAll('.tab-view').forEach(v => v.classList.toggle('active', v.id === 'tab-' + tabName));
  const topTitle = document.getElementById('topbarPageTitle');
  const activeBtn = document.querySelector(`.tab-btn[data-tab="${tabName}"] span`);
  if (topTitle && activeBtn) topTitle.textContent = activeBtn.textContent;
  closeMobileSidebar();

  if (subtab) {
    switchSubtab(tabName, subtab);
    return;
  }
  if (tabName === 'v4' && window.loadV4Tab) window.loadV4Tab();
  if (tabName === 'monitor') {
    if (window.loadEfficiencyTab) window.loadEfficiencyTab();
    if (window.loadTelemetry) window.loadTelemetry();
  }
  if (tabName === 'apps' && window.loadDnsRoutes) window.loadDnsRoutes();
  if (tabName === 'docker' && window.loadDocker) window.loadDocker();
  if (tabName === 'data') {
    if (window.loadDatabases) window.loadDatabases();
    if (window.loadStorage) window.loadStorage();
  }
  if (tabName === 'iot' && window.loadIotTab) window.loadIotTab();
  if (tabName === 'brain' && window.loadBrainTab) window.loadBrainTab();
  if (tabName === 'projects' && window.loadProjectsTab) window.loadProjectsTab();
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
    { label: 'Command v4: Incidents & Predictive Health', badge: 'v4.0', fn: () => switchTab('v4', 'incidents') },
    { label: 'Command v4: Deploy Hub & Forward-Auth SSO', badge: 'v4.0', fn: () => switchTab('v4', 'deploy') },
    { label: 'Command v4: Telegram ChatOps Console', badge: 'v4.0', fn: () => switchTab('v4', 'chatops') },
    { label: 'Command v4: IoT Device Twins & Watchdog', badge: 'v4.0', fn: () => switchTab('v4', 'twins') },
    { label: 'Flow: Skema Topologi & Live Events', badge: 'NAV', fn: () => switchTab('flow') },
    { label: 'Monitor: Efisiensi Server & Autopilot', badge: 'NAV', fn: () => switchTab('monitor', 'efficiency') },
    { label: 'Monitor: Telemetry Host & Daya PLN', badge: 'NAV', fn: () => switchTab('monitor', 'telemetry') },
    { label: 'Apps & DNS: Layanan & Web Apps', badge: 'NAV', fn: () => switchTab('apps', 'services') },
    { label: 'Apps & DNS: DNS & Cloudflare Tunnel', badge: 'NAV', fn: () => switchTab('apps', 'dns') },
    { label: 'Docker: Containers & Live SSE Logs', badge: 'NAV', fn: () => switchTab('docker') },
    { label: 'Data: Databases & SQL Explorer', badge: 'NAV', fn: () => switchTab('data', 'databases') },
    { label: 'Data: MinIO Storage, Backup & Restore', badge: 'NAV', fn: () => switchTab('data', 'storage') },
    { label: 'IoT: Eternal IoT, PT Industrial & MQTT', badge: 'NAV', fn: () => switchTab('iot', 'eternal') },
    { label: 'Brain: Automation Rules & Alerting', badge: 'NAV', fn: () => switchTab('brain') },
    { label: 'Workspace: Projects, Tim & API Keys', badge: 'NAV', fn: () => switchTab('projects') },
    { label: 'Aksi: Smart Optimize All (Safe Bundle)', badge: 'OPTIMIZE', fn: () => { switchTab('monitor', 'efficiency'); window.runEfficiencyAction?.('smart_optimize_all'); } },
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
