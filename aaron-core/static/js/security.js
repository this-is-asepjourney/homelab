// Aaron Core v3.5 — Aaron Guardian Security Panel
async function loadSecurityTab() {
  try {
    const res = await apiFetch('/api/security/status');
    const d = await res.json();
    renderSecurity(d);
  } catch (e) {
    showToast('Gagal memuat status keamanan Guardian.');
  }
}
window.loadSecurityTab = loadSecurityTab;

function renderSecurity(d) {
  const banner = document.getElementById('secBanner');
  if (banner) {
    const score = Number(d.score || 0);
    const col = score >= 85 ? '#10b981' : (score >= 65 ? '#f59e0b' : '#f43f5e');
    const lockActive = !!d.lockdown_active;
    banner.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;">
        <div style="display:flex;align-items:center;gap:14px;">
          <div style="width:58px;height:58px;border-radius:14px;display:grid;place-items:center;font-weight:900;font-size:20px;border:2px solid ${col};color:${col};background:rgba(2,6,23,0.6);">
            ${esc(score)}
          </div>
          <div>
            <div style="font-size:15px;font-weight:800;display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              Aaron Guardian — Grade ${esc(d.grade || '-')}
              <span class="pill ${lockActive ? 'pill-bad' : 'pill-ok'}">${lockActive ? 'LOCKDOWN AKTIF' : 'NORMAL / MENJAGA'}</span>
              <span class="pill ${(d.banned_count || 0) > 0 ? 'pill-warn' : 'pill-blue'}">${d.banned_count || 0} IP Diblokir</span>
            </div>
            <div style="font-size:12px;color:var(--muted);margin-top:2px;">
              ${lockActive ? `Diaktifkan oleh ${esc(d.lockdown_by || '-')} (${fmtTime(d.lockdown_at)}) • Akses publik cloudflared dihentikan.` : 'Auto-ban scanner & brute-force aktif • Docker anomaly watchdog aktif.'}
            </div>
          </div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button class="btn btn-sm" onclick="loadSecurityTab()">Refresh</button>
          <button class="btn btn-sm btn-primary" onclick="sendSecurityDigest()">Kirim Digest</button>
          <button class="btn btn-sm btn-amber" onclick="revokeAllSessions()">Cabut Semua Sesi</button>
          ${lockActive
            ? `<button class="btn btn-sm btn-emerald" onclick="releaseLockdown()">Buka Lockdown</button>`
            : `<button class="btn btn-sm btn-rose" onclick="activateLockdown()">Panic Lockdown</button>`}
        </div>
      </div>`;
  }

  const fBody = document.getElementById('secFindingsTbody');
  if (fBody) {
    const findings = d.findings || [];
    fBody.innerHTML = findings.length
      ? findings.map(f => {
          const sevCls = f.severity === 'critical' ? 'pill-bad' : (f.severity === 'warn' ? 'pill-warn' : 'pill-blue');
          return `<tr>
            <td><span class="pill ${sevCls}">${esc(String(f.severity || 'info').toUpperCase())}</span></td>
            <td><b>${esc(f.title)}</b></td>
            <td style="font-size:12px;color:var(--muted);">${esc(f.recommendation)}</td>
          </tr>`;
        }).join('')
      : '<tr><td colspan="3" style="color:#10b981;">Tidak ada temuan keamanan kritis.</td></tr>';
  }

  const bBody = document.getElementById('secBansTbody');
  if (bBody) {
    const bans = d.banned_ips || [];
    bBody.innerHTML = bans.length
      ? bans.map(b => `<tr>
          <td><code>${esc(b.ip)}</code></td>
          <td>${esc(b.reason)}</td>
          <td style="font-size:11.5px;color:var(--muted);">${fmtTime(new Date((b.expires_at || 0) * 1000).toISOString())}</td>
          <td><button class="btn btn-sm btn-emerald" onclick="unbanIp('${esc(b.ip)}')">Unban</button></td>
        </tr>`).join('')
      : '<tr><td colspan="4" style="color:var(--muted);">Tidak ada IP yang sedang diblokir.</td></tr>';
  }

  const evBody = document.getElementById('secEventsTbody');
  if (evBody) {
    const evs = d.security_events || [];
    evBody.innerHTML = evs.length
      ? evs.map(e => {
          const lvl = String(e.level || 'info').toLowerCase();
          const cls = lvl === 'error' ? 'pill-bad' : (lvl === 'warn' ? 'pill-warn' : 'pill-ok');
          return `<tr>
            <td style="font-size:11px;white-space:nowrap;">${fmtTime(e.created_at)}</td>
            <td><span class="pill ${cls}">${esc(e.event_type)}</span></td>
            <td><code>${esc(e.actor || '-')}</code></td>
            <td style="font-size:12px;">${esc(e.message)}</td>
          </tr>`;
        }).join('')
      : '<tr><td colspan="4" style="color:var(--muted);">Belum ada event keamanan.</td></tr>';
  }
}

async function banIpManual(ev) {
  ev.preventDefault();
  const ip = document.getElementById('secBanIp').value.trim();
  const duration_sec = Number(document.getElementById('secBanDur').value || 3600);
  const reason = document.getElementById('secBanReason').value.trim() || 'manual_ban';
  const res = await apiFetch('/api/security/ban', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ip, duration_sec, reason }),
  });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal memblokir IP.'); return; }
  showToast(`IP ${ip} diblokir.`);
  ev.target.reset();
  loadSecurityTab();
}

async function unbanIp(ip) {
  const res = await apiFetch('/api/security/ban/' + encodeURIComponent(ip), { method: 'DELETE' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal membuka blokir IP.'); return; }
  showToast(`Blokir IP ${ip} dicabut.`);
  loadSecurityTab();
}

async function activateLockdown() {
  if (!confirm('PANIC LOCKDOWN: hentikan akses publik cloudflared dan cabut SEMUA sesi login aktif?')) return;
  const res = await apiFetch('/api/security/lockdown', { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal mengaktifkan lockdown.'); return; }
  showToast('LOCKDOWN AKTIF! Mengalihkan ke halaman login...');
  setTimeout(() => window.location.replace('/login'), 1200);
}

async function releaseLockdown() {
  if (!confirm('Buka kembali lockdown dan nyalakan container cloudflared?')) return;
  const res = await apiFetch('/api/security/lockdown/release', { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal membuka lockdown.'); return; }
  showToast('Lockdown dibuka kembali.');
  loadSecurityTab();
}

async function revokeAllSessions() {
  if (!confirm('Cabut semua sesi login aktif di semua perangkat (termasuk Anda)?')) return;
  const res = await apiFetch('/api/security/revoke-all-sessions', { method: 'POST' });
  if (!res.ok) { showToast('Gagal mencabut sesi.'); return; }
  showToast('Semua sesi dicabut. Login ulang diperlukan.');
  setTimeout(() => window.location.replace('/login'), 1000);
}

async function sendSecurityDigest() {
  const res = await apiFetch('/api/security/digest', { method: 'POST' });
  const d = await res.json().catch(() => ({}));
  if (!res.ok) { showToast(d.detail || 'Gagal mengirim digest.'); return; }
  showToast(`Digest terkirim: Discord=${d.channels?.discord || '-'}, Telegram=${d.channels?.telegram || '-'}`);
}
