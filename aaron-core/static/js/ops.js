// Aaron Core v3.0 — Web Apps, Databases (+Restore), Storage (+Download/Delete), Docker (+SSE Stream), DNS

// --- Web Apps & Auto-Routing ---
function renderServicesTable() {
  const cat = document.getElementById('filterCategory')?.value || 'all';
  const rows = (state.services || []).filter(s => cat === 'all' || s.category === cat);
  const tbody = document.getElementById('servicesTbody');
  if (!tbody) return;
  tbody.innerHTML = rows.map(s => `
    <tr>
      <td><strong>${esc(s.name)}</strong><div style="font-size:11px;color:var(--muted)">${esc(s.description)}</div></td>
      <td><span class="pill pill-purple">${esc(s.category)}</span></td>
      <td>${statusPill(s.status, s.latency_ms)}</td>
      <td>${s.local_domain ? `<a href="http://${esc(s.local_domain)}" target="_blank">${esc(s.local_domain)}</a>` : '-'}</td>
      <td>${s.public_domain ? `<a href="https://${esc(s.public_domain)}" target="_blank">${esc(s.public_domain)}</a>` : '-'}</td>
      <td><code>${esc(s.internal_url || '-')}</code></td>
      <td style="white-space:nowrap;">
        ${s.category === 'web-app' ? `<button class="btn btn-emerald btn-sm" onclick="syncRoute('${esc(s.slug)}')">Sync Route</button> ` : ''}
        ${s.slug !== 'aaron-core' ? `<button class="btn btn-rose btn-sm" onclick="deleteService('${esc(s.slug)}')">Hapus</button>` : '<span class="pill pill-blue">CORE</span>'}
      </td>
    </tr>`).join('');
}

async function probeServices() {
  showToast('Memindai kesehatan semua layanan...');
  await apiFetch('/api/services/probe', { method: 'POST' });
  await loadOverviewAndTopology();
  showToast('Health check selesai!');
}

async function reloadNginxRouter() {
  showToast('Menjalankan nginx -t && nginx -s reload di homelab_router...');
  const res = await apiFetch('/api/routing/reload-nginx', { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  showToast(d.ok ? 'Nginx homelab_router berhasil di-reload!' : `Nginx reload: ${d.error || d.output || 'gagal'}`);
}

async function saveService(ev) {
  ev.preventDefault();
  const payload = {
    slug: document.getElementById('svcSlug').value,
    name: document.getElementById('svcName').value,
    category: document.getElementById('svcCategory').value,
    internal_url: document.getElementById('svcInternal').value,
    local_domain: document.getElementById('svcLocal').value,
    public_domain: document.getElementById('svcPublic').value,
    port: document.getElementById('svcPort').value ? Number(document.getElementById('svcPort').value) : null,
    managed_by: document.getElementById('svcManaged').value,
    description: document.getElementById('svcDesc').value,
    auto_route: document.getElementById('svcAutoRoute').checked,
  };
  const res = await apiFetch('/api/services', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal menyimpan layanan'); return; }
  ev.target.reset();
  const ngReload = d.routing?.nginx_reload?.ok ? ' + Nginx reloaded!' : '';
  showToast('Aplikasi tersimpan & routing disinkronkan!' + ngReload);
  await loadOverviewAndTopology();
}

async function syncRoute(slug) {
  showToast(`Menyinkronkan ${slug} (Nginx + CoreDNS + Cloudflare)...`);
  const res = await apiFetch('/api/routing/sync/' + encodeURIComponent(slug), { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || `Gagal sync route ${slug}`); return; }
  const rel = d.nginx_reload?.ok ? ' | Nginx reloaded' : '';
  showToast(`Routing ${slug}: Nginx=${d.nginx}, DNS=${d.dns}, CF=${d.cloudflare_live || '-'}${rel}`);
  loadOverviewAndTopology();
}

async function deleteService(slug) {
  if (!confirm(`Hapus layanan "${slug}"? (Membutuhkan role owner)`)) return;
  const res = await apiFetch('/api/services/' + encodeURIComponent(slug) + '?remove_routes=true', { method: 'DELETE' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal menghapus layanan.'); return; }
  showToast('Layanan & route dihapus.');
  await loadOverviewAndTopology();
}

// --- Databases, SQL Runner & Verified Restore ---
async function loadDatabases() {
  const data = await apiFetch('/api/databases').then(r => r.json());
  state.databases = data;
  const pg = data.postgresql || {}, my = data.mysql || {}, rd = data.redis || {}, sq = data.sqlite_legacy || {};
  const onlineCount = [pg, my, rd, sq].filter(x => x.status === 'online').length;
  document.getElementById('kpiDbs').textContent = `${onlineCount} / 4 Online`;

  document.getElementById('dbEnginesGrid').innerHTML = `
    <div class="card">
      <div class="card-header">
        <div class="card-title">PostgreSQL 16 (${esc(pg.host || 'postgres:5432')})</div>
        <div style="display:flex; gap:6px; align-items:center;">${statusPill(pg.status)} <button class="btn btn-emerald btn-sm" onclick="triggerDbBackup('postgresql')">Backup .sql.gz</button></div>
      </div>
      <div class="table-wrap"><table>
        <thead><tr><th>Database</th><th>Ukuran</th><th>Koneksi</th><th>Aksi</th></tr></thead>
        <tbody>${(pg.databases || []).map(d => `<tr><td><code>${esc(d.name)}</code></td><td>${fmtBytes(d.size_bytes)}</td><td>${d.connections}</td><td><button class="btn btn-sm" onclick="inspectTables('postgresql','${esc(d.name)}')">Tabel</button></td></tr>`).join('') || '<tr><td colspan="4" style="color:var(--muted)">Offline</td></tr>'}</tbody>
      </table></div>
    </div>
    <div class="card">
      <div class="card-header">
        <div class="card-title">MySQL 8.4 (${esc(my.host || 'mysql:3306')})</div>
        <div style="display:flex; gap:6px; align-items:center;">${statusPill(my.status)} <button class="btn btn-emerald btn-sm" onclick="triggerDbBackup('mysql')">Backup .sql.gz</button></div>
      </div>
      <div class="table-wrap"><table>
        <thead><tr><th>Database</th><th>Tabel</th><th>Ukuran</th><th>Aksi</th></tr></thead>
        <tbody>${(my.databases || []).map(d => `<tr><td><code>${esc(d.name)}</code></td><td>${d.table_count ?? 0}</td><td>${fmtBytes(d.size_bytes)}</td><td><button class="btn btn-sm" onclick="inspectTables('mysql','${esc(d.name)}')">Tabel</button></td></tr>`).join('') || '<tr><td colspan="4" style="color:var(--muted)">Offline</td></tr>'}</tbody>
      </table></div>
    </div>
    <div class="card">
      <div class="card-header"><div class="card-title">Redis 7 (${esc(rd.host || 'redis:6379')})</div>${statusPill(rd.status)}</div>
      <div style="font-size:12.5px;color:var(--muted);">${rd.status === 'online' ? `${esc(rd.version)} • Mem: <strong>${esc(rd.used_memory_human)}</strong> • Clients: <strong>${rd.connected_clients}</strong> • Keys: <strong>${rd.db0_keys}</strong>` : esc(rd.error || 'Offline')}</div>
    </div>
    <div class="card">
      <div class="card-header"><div class="card-title">Legacy SQLite (<code>psm.db</code>)</div>${statusPill(sq.status)}</div>
      <div style="font-size:12.5px;color:var(--muted);margin-bottom:8px;">${sq.status === 'online' ? `Ukuran: <strong>${fmtBytes(sq.size_bytes)}</strong> • Tabel: <strong>${sq.table_count}</strong>` : 'Tidak ditemukan'}</div>
      ${sq.status === 'online' ? `<div style="display:flex; gap:6px;"><button class="btn btn-sm" onclick="inspectTables('sqlite','psm.db')">Lihat Tabel</button><button class="btn btn-purple btn-sm" onclick="migratePsm()">Migrasi ke Aaron Core</button></div>` : ''}
    </div>`;
}

async function inspectTables(engine, dbName) {
  document.getElementById('dbInspectLabel').textContent = `${engine} / ${dbName}`;
  document.getElementById('sqlEngine').value = engine;
  document.getElementById('sqlDbName').value = dbName;
  const data = await apiFetch(`/api/databases/${engine}/${encodeURIComponent(dbName)}/tables`).then(r => r.json());
  document.getElementById('dbTablesTbody').innerHTML = (data.tables || []).map(t => `<tr><td><code>${esc(t.table_name)}</code></td><td>${t.rows != null ? t.rows + ' rows' : fmtBytes(t.size_bytes)}</td></tr>`).join('') || '<tr><td colspan="2">Kosong</td></tr>';
}

async function runSqlQuery() {
  const payload = {
    engine: document.getElementById('sqlEngine').value,
    database_name: document.getElementById('sqlDbName').value.trim(),
    sql: document.getElementById('sqlInput').value,
  };
  const res = await apiFetch('/api/databases/query', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  const data = await res.json();
  const wrap = document.getElementById('sqlResultWrap');
  if (!res.ok) { wrap.innerHTML = `<div class="pill pill-bad">${esc(data.detail || 'Query error')}</div>`; return; }
  const cols = data.columns || [];
  wrap.innerHTML = `<table><thead><tr>${cols.map(c => `<th>${esc(c)}</th>`).join('')}</tr></thead><tbody>${(data.rows || []).map(r => `<tr>${cols.map(c => `<td>${esc(r[c])}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
}

async function createDatabase(ev) {
  ev.preventDefault();
  const res = await apiFetch('/api/databases/create', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ engine: document.getElementById('newDbEngine').value, database_name: document.getElementById('newDbName').value }),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast('Error: ' + (d.detail || 'Gagal')); return; }
  ev.target.reset(); showToast('Database berhasil dibuat!'); await loadDatabases();
}

async function triggerDbBackup(engine) {
  showToast(`Membuat backup ${engine} (.sql.gz)...`);
  const res = await apiFetch('/api/databases/backup', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ engine }) });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Backup gagal'); return; }
  showToast(`Backup ${d.database} (${d.method}, ${fmtBytes(d.size_bytes)}, prune S3:${d.pruned_s3 || 0}) selesai!`);
  await loadStorage();
}

async function migratePsm() {
  const res = await apiFetch('/api/databases/migrate-psm', { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal migrasi'); return; }
  showToast(`Migrasi psm.db: ${d.imported_projects} project baru diimpor.`);
  await loadOverviewAndTopology();
}

function openRestoreModal(engine, targetDb, bucket, objectKey) {
  document.getElementById('rstEngine').value = engine;
  document.getElementById('rstDb').value = targetDb;
  document.getElementById('rstSource').value = bucket === 'backups' ? 's3' : 'local';
  document.getElementById('rstKey').value = objectKey;
  document.getElementById('rstPreview').textContent = 'Klik "Dry-Run Verifikasi" terlebih dahulu untuk memeriksa isi dump.';
  document.getElementById('restoreModal').classList.add('open');
}

async function runDbRestore(dryRun) {
  const payload = {
    engine: document.getElementById('rstEngine').value,
    database_name: document.getElementById('rstDb').value.trim(),
    source: document.getElementById('rstSource').value,
    object_key: document.getElementById('rstKey').value.trim(),
    dry_run: dryRun,
  };
  if (!dryRun && !confirm(`PERINGATAN: Restore SQL akan menimpa data pada ${payload.engine}/${payload.database_name}. Lanjutkan?`)) return;
  const res = await apiFetch('/api/databases/restore', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) {
    document.getElementById('rstPreview').textContent = 'ERROR: ' + (d.detail || 'Restore gagal');
    showToast(d.detail || 'Restore gagal');
    return;
  }
  if (dryRun) {
    document.getElementById('rstPreview').textContent = `VERIFIED OK • SQL Size: ${fmtBytes(d.sql_bytes)}\n\n--- Preview ---\n${d.preview || ''}`;
    showToast('Dry-run valid! File backup siap di-restore.');
  } else {
    document.getElementById('rstPreview').textContent = `RESTORE SELESAI • ${d.engine}/${d.database} (${fmtBytes(d.sql_bytes)})`;
    showToast('Database berhasil di-restore!');
    loadDatabases();
  }
}

// --- Storage (MinIO S3 + Download + Delete + Backups) ---
let currentBucket = null;

async function loadStorage() {
  const [st, bk] = await Promise.all([
    apiFetch('/api/storage').then(r => r.json()),
    apiFetch('/api/storage/backups').then(r => r.json()),
  ]);
  state.storage = st;
  const s3 = st.s3 || {}, loc = st.local || {};
  document.getElementById('kpiStorageSub').textContent = s3.status === 'online'
    ? `${(s3.buckets || []).length} S3 bucket (${fmtBytes(s3.total_size_bytes)})`
    : `Lokal: ${loc.file_count || 0} file`;
  document.getElementById('s3BucketsTbody').innerHTML = (s3.buckets || []).map(b =>
    `<tr><td><code>${esc(b.name)}</code></td><td>${b.object_count}</td><td>${fmtBytes(b.size_bytes)}</td><td><button class="btn btn-sm" onclick="browseBucket('${esc(b.name)}')">Buka</button></td></tr>`
  ).join('') || `<tr><td colspan="4" style="color:var(--muted)">MinIO S3 (${esc(s3.status || 'offline')})</td></tr>`;

  currentBucket = null;
  document.getElementById('bucketViewTitle').textContent = 'Local Files';
  document.getElementById('storageFilesTbody').innerHTML = (loc.files || []).map(f =>
    `<tr><td><code>${esc(f.path)}</code></td><td>${fmtBytes(f.size_bytes)}</td><td>${fmtTime(f.modified_at)}</td><td>-</td></tr>`
  ).join('') || '<tr><td colspan="4">Kosong</td></tr>';

  document.getElementById('backupsTbody').innerHTML = (bk.backups || []).map(b => {
    const canRestore = (b.backup_type === 'postgresql' || b.backup_type === 'mysql') && String(b.object_key || '').endsWith('.sql.gz');
    return `<tr>
      <td>${fmtTime(b.created_at)}</td>
      <td><span class="pill pill-blue">${esc(b.backup_type)}</span></td>
      <td>${esc(b.target_name)}</td>
      <td><code>${esc(b.bucket_name)}</code></td>
      <td><code>${esc(b.object_key)}</code></td>
      <td>${fmtBytes(b.size_bytes)}</td>
      <td>${esc(b.notes)}</td>
      <td>${canRestore ? `<button class="btn btn-amber btn-sm" onclick="openRestoreModal('${esc(b.backup_type)}','${esc(b.target_name)}','${esc(b.bucket_name)}','${esc(b.object_key)}')">Restore</button>` : '-'}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="8" style="color:var(--muted)">Belum ada backup.</td></tr>';
}

async function browseBucket(bucket) {
  currentBucket = bucket;
  document.getElementById('bucketViewTitle').textContent = 'S3 Bucket: ' + bucket;
  const d = await apiFetch('/api/storage/buckets/' + encodeURIComponent(bucket)).then(r => r.json());
  document.getElementById('storageFilesTbody').innerHTML = (d.objects || []).map(o => `
    <tr>
      <td><code>${esc(o.key)}</code></td>
      <td>${fmtBytes(o.size_bytes)}</td>
      <td>${fmtTime(o.last_modified)}</td>
      <td style="white-space:nowrap;">
        <a class="btn btn-sm" href="/api/storage/buckets/${encodeURIComponent(bucket)}/download?key=${encodeURIComponent(o.key)}">Unduh</a>
        <button class="btn btn-rose btn-sm" onclick="deleteBucketObject('${esc(bucket)}','${esc(o.key)}')">Hapus</button>
      </td>
    </tr>`).join('') || '<tr><td colspan="4">Kosong</td></tr>';
}

async function deleteBucketObject(bucket, key) {
  if (!confirm(`Hapus objek "${bucket}/${key}" dari MinIO?`)) return;
  const res = await apiFetch(`/api/storage/buckets/${encodeURIComponent(bucket)}/objects?key=${encodeURIComponent(key)}`, { method: 'DELETE' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal menghapus objek.'); return; }
  showToast(`Objek ${key} dihapus.`);
  browseBucket(bucket);
}

async function uploadFile(ev) {
  ev.preventDefault();
  const fd = new FormData();
  fd.append('bucket', document.getElementById('uploadBucket').value);
  fd.append('file', document.getElementById('uploadFileInput').files[0]);
  const res = await apiFetch('/api/storage/upload', { method: 'POST', body: fd });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast('Upload gagal: ' + (d.detail || '')); return; }
  showToast(`File ${d.key} diupload ke ${d.bucket}!`);
  await loadStorage();
}

async function triggerBackup() {
  const res = await apiFetch('/api/storage/backup', { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Backup config gagal.'); return; }
  showToast(`Snapshot config selesai (${fmtBytes(d.size_bytes)})!`);
  await loadStorage();
}

// --- Docker Container Control & Live SSE Log Stream ---
async function loadDocker() {
  const d = await apiFetch('/api/docker/containers').then(r => r.json());
  document.getElementById('dockerStatusMsg').textContent = d.status === 'online'
    ? `Total: ${d.total} container (${d.running} running)`
    : `Docker Engine tidak tersedia: ${d.error || ''}`;
  document.getElementById('dockerTbody').innerHTML = (d.containers || []).map(c => `<tr>
    <td><strong>${esc(c.name)}</strong><div style="font-size:11px;color:var(--muted)">${esc(c.image)}</div></td>
    <td>${statusPill(c.state)}</td><td>${esc(c.status)}</td><td><code>${esc(c.ports || '-')}</code></td>
    <td style="white-space:nowrap;">
      <button class="btn btn-sm" onclick="viewDockerLogs('${esc(c.name)}')">Logs</button>
      <button class="btn btn-purple btn-sm" onclick="streamDockerLogs('${esc(c.name)}')">Live</button>
      <button class="btn btn-amber btn-sm" onclick="dockerAct('${esc(c.name)}','restart')">Restart</button>
      ${c.state === 'running' ? `<button class="btn btn-rose btn-sm" onclick="dockerAct('${esc(c.name)}','stop')">Stop</button>` : `<button class="btn btn-emerald btn-sm" onclick="dockerAct('${esc(c.name)}','start')">Start</button>`}
    </td></tr>`).join('') || '<tr><td colspan="5" style="color:var(--muted)">Mount /var/run/docker.sock untuk mengaktifkan kontrol Docker.</td></tr>';
}

async function dockerAct(cid, action) {
  const res = await apiFetch(`/api/docker/containers/${encodeURIComponent(cid)}/${action}`, { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || `Gagal ${action} ${cid}`); return; }
  showToast(`Container ${cid} -> ${action}`);
  await loadDocker();
}

function stopDockerLogStream() {
  if (state.dockerLogSse) {
    state.dockerLogSse.close();
    state.dockerLogSse = null;
  }
  const btn = document.getElementById('btnStopLogStream');
  if (btn) btn.style.display = 'none';
}

async function viewDockerLogs(cid) {
  stopDockerLogStream();
  document.getElementById('dockerLogName').textContent = cid;
  const res = await apiFetch(`/api/docker/containers/${encodeURIComponent(cid)}/logs?tail=120`);
  const d = await res.json().catch(() => ({}));
  document.getElementById('dockerLogsBox').textContent = res.ok ? ((d.lines || []).join('\n') || '(Kosong)') : (d.detail || 'Error');
}

function streamDockerLogs(cid) {
  stopDockerLogStream();
  const box = document.getElementById('dockerLogsBox');
  document.getElementById('dockerLogName').textContent = `${cid} (LIVE SSE)`;
  const btn = document.getElementById('btnStopLogStream');
  if (btn) btn.style.display = 'inline-flex';
  box.textContent = `Menyambung ke live stream ${cid}...\n`;
  const lines = [];
  const es = new EventSource(`/api/docker/containers/${encodeURIComponent(cid)}/logs/stream?tail=60`);
  state.dockerLogSse = es;
  es.addEventListener('connected', () => { box.textContent = ''; });
  es.addEventListener('log', (ev) => {
    try {
      const d = JSON.parse(ev.data);
      lines.push(d.line);
      if (lines.length > 350) lines.shift();
      box.textContent = lines.join('\n');
      box.scrollTop = box.scrollHeight;
    } catch {}
  });
  es.addEventListener('error', (ev) => {
    if (ev.data) {
      try { box.textContent += '\n[ERROR] ' + JSON.parse(ev.data).detail; } catch {}
    }
    stopDockerLogStream();
  });
}

// --- DNS & Cloudflare Tunnel Manager ---
let dnsCache = { public_routes: [], local_hosts: [], domain: 'homelabfa.online', cloudflare_api_configured: false };

async function loadDnsRoutes() {
  try {
    dnsCache = await apiFetch('/api/dns/routes').then(r => r.json());
    document.getElementById('dnsDomainLabel').textContent = dnsCache.domain || 'homelabfa.online';
    const badge = document.getElementById('dnsCfBadge');
    badge.textContent = dnsCache.cloudflare_api_configured ? 'CF API: Siap' : 'CF API: Token Belum Diset';
    badge.className = 'pill ' + (dnsCache.cloudflare_api_configured ? 'pill-ok' : 'pill-warn');
    renderDnsRoutes();
  } catch {
    showToast('Gagal memuat daftar DNS.');
  }
}

function renderDnsRoutes() {
  const q = (document.getElementById('dnsSearch')?.value || '').trim().toLowerCase();
  const pub = (dnsCache.public_routes || []).filter(r =>
    !q || r.hostname.toLowerCase().includes(q) || r.service.toLowerCase().includes(q) || (r.note || '').toLowerCase().includes(q)
  );
  const body = document.getElementById('dnsPublicBody');
  body.innerHTML = pub.length ? pub.map(r => `
    <tr>
      <td><a href="${esc(r.url)}" target="_blank" rel="noopener" style="font-weight:600;">${esc(r.hostname)} &#8599;</a></td>
      <td><code>${esc(r.service)}</code></td>
      <td><span class="pill ${r.otp_recommended ? 'pill-warn' : 'pill-ok'}">${r.otp_recommended ? 'OTP Disarankan' : 'Publik'}</span></td>
      <td style="color:var(--muted);font-size:12px;">${esc(r.note || '-')}</td>
      <td style="white-space:nowrap;">
        <button class="btn btn-primary btn-sm" onclick="editDnsRoute('${esc(r.hostname)}')">Edit</button>
        <button class="btn btn-rose btn-sm" onclick="deleteDnsRoute('${esc(r.hostname)}')">Hapus</button>
      </td>
    </tr>`).join('') : '<tr><td colspan="5" style="color:var(--muted);">Belum ada rute DNS yang cocok.</td></tr>';

  const loc = (dnsCache.local_hosts || []).filter(h => !q || h.hostname.toLowerCase().includes(q) || h.ip.toLowerCase().includes(q));
  document.getElementById('dnsLocalCount').textContent = `${loc.length} host`;
  document.getElementById('dnsLocalBody').innerHTML = loc.length
    ? loc.map(h => `<tr><td><a href="${esc(h.url)}" target="_blank" style="color:#a78bfa;">${esc(h.hostname)}</a></td><td><code>${esc(h.ip)}</code></td></tr>`).join('')
    : '<tr><td colspan="2" style="color:var(--muted);">Tidak ada host lokal.</td></tr>';
}

function editDnsRoute(host) {
  const item = (dnsCache.public_routes || []).find(r => r.hostname === host);
  if (!item) return;
  const domain = (dnsCache.domain || 'homelabfa.online').toLowerCase();
  const sub = host === domain ? '@' : (host.endsWith('.' + domain) ? host.slice(0, -(domain.length + 1)) : host);
  document.getElementById('dnsOldHostname').value = host;
  document.getElementById('dnsSubdomain').value = sub;
  document.getElementById('dnsService').value = item.service || '';
  document.getElementById('dnsLocalDomain').value = '';
  document.getElementById('dnsNote').value = item.note || '';
  document.getElementById('dnsFormTitle').textContent = `Edit DNS: ${host}`;
  document.getElementById('btnDnsSubmit').textContent = 'Update DNS Route';
  document.getElementById('btnDnsCancelEdit').style.display = 'inline-block';
  document.getElementById('dnsForm').scrollIntoView({ behavior: 'smooth', block: 'center' });
}

function cancelEditDns() {
  document.getElementById('dnsOldHostname').value = '';
  document.getElementById('dnsForm').reset();
  document.getElementById('dnsSyncLocal').checked = true;
  document.getElementById('dnsFormTitle').textContent = 'Tambah / Update DNS Project Baru';
  document.getElementById('btnDnsSubmit').textContent = 'Simpan DNS Route';
  document.getElementById('btnDnsCancelEdit').style.display = 'none';
}

async function saveDnsRoute(ev) {
  ev.preventDefault();
  const oldHost = document.getElementById('dnsOldHostname').value.trim();
  const payload = {
    subdomain: document.getElementById('dnsSubdomain').value.trim(),
    service: document.getElementById('dnsService').value.trim(),
    local_domain: document.getElementById('dnsLocalDomain').value.trim(),
    note: document.getElementById('dnsNote').value.trim(),
    sync_local: document.getElementById('dnsSyncLocal').checked,
    sync_cloudflare: document.getElementById('dnsSyncCf').checked,
  };
  const url = oldHost ? `/api/dns/routes/${encodeURIComponent(oldHost)}` : '/api/dns/routes';
  const method = oldHost ? 'PUT' : 'POST';
  const res = await apiFetch(url, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(data.detail || 'Gagal menyimpan DNS route.'); return; }
  showToast(`DNS ${data.action}: ${data.hostname}${data.nginx_reload?.ok ? ' + Nginx reloaded' : ''}`);
  cancelEditDns();
  loadDnsRoutes();
}

async function deleteDnsRoute(host) {
  if (!confirm(`Hapus DNS route ${host} dari routes.json?`)) return;
  const res = await apiFetch(`/api/dns/routes/${encodeURIComponent(host)}`, { method: 'DELETE' });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(data.detail || 'Gagal menghapus route.'); return; }
  showToast(`Dihapus: ${host}`);
  loadDnsRoutes();
}

async function cleanupAndSyncCf() {
  if (!confirm('Hapus DNS record lama (.homelabfa.com / .homelab.com) di Cloudflare lalu sync ulang sesuai routes.json?')) return;
  showToast('Merapikan DNS lama & sync ke Cloudflare...');
  const res = await apiFetch('/api/dns/sync?clean=true', { method: 'POST' });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(data.detail || 'Rapikan DNS gagal.'); return; }
  showToast(`Selesai! Dihapus:${data.cleaned_stale || 0}, Total:${data.total_hostnames} (new:${data.created}, upd:${data.updated})`);
  loadDnsRoutes();
}

async function syncCloudflareDns() {
  showToast('Menyinkronkan ke Cloudflare API...');
  const res = await apiFetch('/api/dns/sync', { method: 'POST' });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(data.detail || 'Sync Cloudflare gagal.'); return; }
  showToast(`Sync OK: ${data.total_hostnames} host (new:${data.created}, upd:${data.updated})`);
  loadDnsRoutes();
}
