// Aaron Core v3.0 — Projects Workspaces, Team Users/RBAC & Scoped API Keys

let selectedProjectSlug = null;

async function loadProjectsTab() {
  await Promise.all([loadProjectsList(), loadTeamUsers(), loadApiKeys()]);
}

async function loadProjectsList() {
  const res = await apiFetch('/api/projects');
  if (!res.ok) return;
  const d = await res.json();
  state.projects = d.projects || [];
  const tbody = document.getElementById('projectsTbody');
  if (!tbody) return;
  tbody.innerHTML = state.projects.map(p => `
    <tr>
      <td>
        <strong>${esc(p.name)}</strong> <code>${esc(p.slug)}</code>
        <div style="font-size:11px;color:var(--muted);">${esc(p.description || '-')}</div>
      </td>
      <td>${statusPill(p.status)}</td>
      <td style="font-size:12px;">
        ${p.public_domain ? `<a href="https://${esc(p.public_domain)}" target="_blank">${esc(p.public_domain)}</a><br>` : ''}
        ${p.db_name ? `DB: <code>${esc(p.db_name)}</code> ` : ''}
        ${p.minio_bucket ? `S3: <code>${esc(p.minio_bucket)}</code> ` : ''}
        ${p.mqtt_prefix ? `MQTT: <code>${esc(p.mqtt_prefix)}</code>` : ''}
      </td>
      <td>${(p.service_slugs || []).map(s => `<span class="pill pill-blue" style="margin:1px;">${esc(s)}</span>`).join('') || '-'}</td>
      <td style="white-space:nowrap;">
        <button class="btn btn-sm" onclick="viewProjectDetail('${esc(p.slug)}')">Detail</button>
        <button class="btn btn-primary btn-sm" onclick="editProjectForm('${esc(p.slug)}')">Edit</button>
        ${p.slug !== 'homelab-core' ? `<button class="btn btn-rose btn-sm" onclick="deleteProject('${esc(p.slug)}')">Hapus</button>` : ''}
      </td>
    </tr>`).join('') || '<tr><td colspan="5" style="color:var(--muted);">Belum ada project.</td></tr>';
}

async function viewProjectDetail(slug) {
  selectedProjectSlug = slug;
  const res = await apiFetch(`/api/projects/${encodeURIComponent(slug)}`);
  if (!res.ok) return;
  const p = await res.json();
  const actRes = await apiFetch(`/api/projects/${encodeURIComponent(slug)}/activity?limit=15`).then(r => r.json()).catch(() => ({ events: [] }));

  document.getElementById('projDetailTitle').textContent = `${p.name} (${p.slug})`;
  document.getElementById('projDetailBody').innerHTML = `
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
      ${statusPill(p.status)}
      <span class="pill pill-purple">Owner: ${esc(p.owner_username || 'admin')}</span>
      ${p.repo_url ? `<a class="btn btn-sm" href="${esc(p.repo_url)}" target="_blank">Repo ↗</a>` : ''}
      ${p.docs_url ? `<a class="btn btn-sm" href="${esc(p.docs_url)}" target="_blank">Docs ↗</a>` : ''}
    </div>
    <div style="margin-bottom:10px;font-size:12px;color:var(--muted);">${esc(p.description || '-')}</div>
    <div style="margin-bottom:10px;">
      <div style="font-weight:700;font-size:12px;margin-bottom:4px;">Runbook / Catatan Operasional</div>
      <div class="payload-box" style="max-width:none;max-height:130px;color:#e2e8f0;">${esc(p.runbook_md || '(Belum ada runbook. Klik Edit untuk menambahkan.)')}</div>
    </div>
    <div style="margin-bottom:10px;">
      <div style="font-weight:700;font-size:12px;margin-bottom:4px;">Member Project (${(p.members || []).length})</div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:6px;">
        ${(p.members || []).map(m => `<span class="pill pill-blue">${esc(m.username)} (${esc(m.role)}) <a href="javascript:void(0)" onclick="removeProjectMember('${esc(p.slug)}','${esc(m.username)}')" style="color:#fda4af;margin-left:4px;">×</a></span>`).join('') || '<span style="color:var(--muted)">Belum ada member.</span>'}
      </div>
      <form onsubmit="addProjectMember(event,'${esc(p.slug)}')" style="display:flex;gap:6px;flex-wrap:wrap;">
        <input id="pmUser" placeholder="username" required style="width:140px;" />
        <select id="pmRole"><option value="developer">developer</option><option value="viewer">viewer</option><option value="owner">owner</option></select>
        <button class="btn btn-emerald btn-sm" type="submit">+ Member</button>
      </form>
    </div>
    <div>
      <div style="font-weight:700;font-size:12px;margin-bottom:4px;">Aktivitas Terbaru Project</div>
      <div style="max-height:140px;overflow:auto;font-size:11.5px;">
        ${(actRes.events || []).map(e => `<div style="padding:3px 0;border-bottom:1px solid var(--border);"><code>${esc(e.actor || 'system')}</code> ${esc(e.message)} <span style="float:right;color:var(--dim);">${fmtTime(e.created_at)}</span></div>`).join('') || '<span style="color:var(--muted);">Belum ada aktivitas.</span>'}
      </div>
    </div>`;
}

function editProjectForm(slug) {
  const p = (state.projects || []).find(x => x.slug === slug);
  if (!p) return;
  document.getElementById('pSlug').value = p.slug;
  document.getElementById('pName').value = p.name || '';
  document.getElementById('pStatus').value = p.status || 'active';
  document.getElementById('pDesc').value = p.description || '';
  document.getElementById('pLocal').value = p.local_domain || '';
  document.getElementById('pPublic').value = p.public_domain || '';
  document.getElementById('pDb').value = p.db_name || '';
  document.getElementById('pBucket').value = p.minio_bucket || '';
  document.getElementById('pMqtt').value = p.mqtt_prefix || '';
  document.getElementById('pRepo').value = p.repo_url || '';
  document.getElementById('pServices').value = (p.service_slugs || []).join(', ');
  document.getElementById('pRunbook').value = p.runbook_md || '';
  document.getElementById('projectForm').scrollIntoView({ behavior: 'smooth', block: 'center' });
}

async function saveProject(ev) {
  ev.preventDefault();
  const payload = {
    slug: document.getElementById('pSlug').value.trim(),
    name: document.getElementById('pName').value.trim(),
    status: document.getElementById('pStatus').value,
    description: document.getElementById('pDesc').value.trim(),
    local_domain: document.getElementById('pLocal').value.trim(),
    public_domain: document.getElementById('pPublic').value.trim(),
    db_name: document.getElementById('pDb').value.trim(),
    minio_bucket: document.getElementById('pBucket').value.trim(),
    mqtt_prefix: document.getElementById('pMqtt').value.trim(),
    repo_url: document.getElementById('pRepo').value.trim(),
    service_slugs: document.getElementById('pServices').value.split(',').map(s => s.trim()).filter(Boolean),
    runbook_md: document.getElementById('pRunbook').value,
  };
  const res = await apiFetch('/api/projects', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal menyimpan project.'); return; }
  showToast(`Project '${d.project?.slug || payload.slug}' disimpan!`);
  ev.target.reset();
  await loadProjectsList();
  viewProjectDetail(payload.slug);
}

async function deleteProject(slug) {
  if (!confirm(`Hapus project "${slug}" beserta API key & member-nya?`)) return;
  const res = await apiFetch(`/api/projects/${encodeURIComponent(slug)}`, { method: 'DELETE' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal menghapus project.'); return; }
  showToast(`Project ${slug} dihapus.`);
  loadProjectsList();
}

async function addProjectMember(ev, slug) {
  ev.preventDefault();
  const res = await apiFetch(`/api/projects/${encodeURIComponent(slug)}/members`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username: document.getElementById('pmUser').value.trim(), role: document.getElementById('pmRole').value }),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal tambah member.'); return; }
  showToast('Member project diperbarui.');
  viewProjectDetail(slug);
}

async function removeProjectMember(slug, username) {
  if (!confirm(`Hapus ${username} dari project ${slug}?`)) return;
  const res = await apiFetch(`/api/projects/${encodeURIComponent(slug)}/members/${encodeURIComponent(username)}`, { method: 'DELETE' });
  if (!res.ok) { const d = await res.json().catch(() => ({})); showToast(d.detail || 'Gagal.'); return; }
  viewProjectDetail(slug);
}

// --- Team Users & RBAC ---
async function loadTeamUsers() {
  const res = await apiFetch('/api/users');
  if (!res.ok) return;
  const d = await res.json();
  const tbody = document.getElementById('usersTbody');
  if (!tbody) return;
  tbody.innerHTML = (d.users || []).map(u => `
    <tr>
      <td><strong>${esc(u.username)}</strong><div style="font-size:11px;color:var(--muted);">${esc(u.display_name || '')} ${u.email ? `• ${esc(u.email)}` : ''}</div></td>
      <td><span class="pill ${u.role === 'owner' ? 'pill-purple' : u.role === 'developer' ? 'pill-blue' : ''}">${esc(u.role)}</span></td>
      <td>${u.is_active ? '<span class="pill pill-ok">AKTIF</span>' : '<span class="pill pill-bad">NONAKTIF</span>'}</td>
      <td>
        <button class="btn btn-sm" onclick="toggleUserActive('${esc(u.username)}', ${u.is_active ? 'false' : 'true'})">${u.is_active ? 'Nonaktifkan' : 'Aktifkan'}</button>
      </td>
    </tr>`).join('') || '<tr><td colspan="4">Belum ada user.</td></tr>';
}

async function createTeamUser(ev) {
  ev.preventDefault();
  const payload = {
    username: document.getElementById('uName').value.trim(),
    display_name: document.getElementById('uDisplay').value.trim(),
    email: document.getElementById('uEmail').value.trim(),
    password: document.getElementById('uPass').value,
    role: document.getElementById('uRole').value,
  };
  const res = await apiFetch('/api/users', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal membuat user.'); return; }
  ev.target.reset();
  showToast(`User '${payload.username}' (${payload.role}) dibuat!`);
  loadTeamUsers();
}

async function toggleUserActive(username, nextActive) {
  const res = await apiFetch(`/api/users/${encodeURIComponent(username)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ is_active: nextActive }),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal update user.'); return; }
  showToast(`User ${username} -> ${nextActive ? 'aktif' : 'nonaktif'}`);
  loadTeamUsers();
}

// --- Scoped API Keys ---
async function loadApiKeys() {
  const res = await apiFetch('/api/api-keys');
  const tbody = document.getElementById('apiKeysTbody');
  if (!tbody) return;
  if (!res.ok) {
    tbody.innerHTML = '<tr><td colspan="6" style="color:var(--muted);">Kelola API Key hanya tersedia untuk role Owner.</td></tr>';
    return;
  }
  const d = await res.json();
  tbody.innerHTML = (d.api_keys || []).map(k => `
    <tr>
      <td><strong>${esc(k.name)}</strong></td>
      <td><code>${esc(k.key_prefix)}...</code></td>
      <td><code>${esc(k.project_slug || 'global')}</code></td>
      <td><span class="pill pill-blue">${esc(k.role)}</span></td>
      <td>${k.is_active ? '<span class="pill pill-ok">AKTIF</span>' : '<span class="pill pill-bad">REVOKED</span>'}</td>
      <td>${k.is_active ? `<button class="btn btn-rose btn-sm" onclick="revokeApiKey(${k.id})">Cabut</button>` : '-'}</td>
    </tr>`).join('') || '<tr><td colspan="6" style="color:var(--muted);">Belum ada API key.</td></tr>';
}

async function createScopedApiKey(ev) {
  ev.preventDefault();
  const payload = {
    name: document.getElementById('kName').value.trim(),
    project_slug: document.getElementById('kProject').value.trim() || null,
    role: document.getElementById('kRole').value,
  };
  const res = await apiFetch('/api/api-keys', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal membuat API key.'); return; }
  ev.target.reset();
  const box = document.getElementById('newApiKeyReveal');
  if (box) {
    box.style.display = 'block';
    box.innerHTML = `<strong>API Key Baru (simpan sekarang, hanya tampil 1x):</strong> <code>${esc(d.api_key)}</code>`;
  }
  showToast('API Key baru berhasil dibuat!');
  loadApiKeys();
}

async function revokeApiKey(id) {
  if (!confirm(`Cabut API Key #${id}?`)) return;
  const res = await apiFetch(`/api/api-keys/${id}`, { method: 'DELETE' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal mencabut key.'); return; }
  showToast(`API Key #${id} dicabut.`);
  loadApiKeys();
}
