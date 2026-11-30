/* ────────────────────────────────────────────────────────────────────────────
 * SITE — the team tools switched on for the client (Settings → Client access, 29 Nov 2026): Perimeter zones (the same
 * editor as DeepStream), Landing memory (landing.js), Live view, Jetson health (health.js). A tab shows only when its
 * switch is on and the person may use it (admins; users with its permission) — the server checks every request too.
 * ──────────────────────────────────────────────────────────────────────────── */
const $ = (id) => document.getElementById(id);
const S = { tab: null, status: null, cams: [], land: null };
const hhmm = (iso) => { if (!iso) return ''; const d = new Date(iso); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };
function msg(id, text, ok) { const el = $(id); el.className = `form-result ${ok ? 'good' : 'bad'}`; el.textContent = text; }
function landCell(l) {                                // what the landing worker does now (as deepstream.js)
  if (!l) return '';
  const st = l.status || '', n = (l.landed || 0) + (l.unattended || 0);
  return `<span class="tag ${n ? 'bad' : 'on_desk'}">${st === 'watching' ? 'Watching' : escapeHtml(st.split(' (')[0].split(':')[0])}${n ? ` · ${n} alert${n === 1 ? '' : 's'}` : ''}</span>`;
}
const TABS = [['zones', 'Perimeter zones'], ['landing', 'Landing memory'], ['liveview', 'Live view'], ['health', 'Jetson health']];
let ZE = null;

function showTab(t) {
  S.tab = t;
  document.querySelectorAll('#ds-tabs button').forEach(b => b.classList.toggle('active', b.dataset.tab === t));
  TABS.forEach(([k]) => { $(`tab-${k}`).hidden = k !== t; });
  history.replaceState(null, '', `#${t}`);
  document.querySelectorAll('.nav-item').forEach(a => a.classList.toggle('active', a.getAttribute('href') === `site.html#${t}`));
  if (t === 'zones' && ZE) ZE.open(ZE.camera);
  if (t === 'landing') loadLanding(true);
  if (t === 'liveview') renderLive();
  if (t === 'health') window.loadHealth();
}

function renderLive() {
  const cams = S.cams.filter(c => c.enabled);
  $('live-grid').innerHTML = cams.length ? cams.map(c => `<div class="live-cell">
      ${S.running ? `<img data-live="${escapeHtml(c.name)}" alt="${escapeHtml(c.name)}">` : '<div class="live-off">the cameras are not running now</div>'}
      <div class="live-cap"><b>${escapeHtml(c.name)}</b><span class="muted">${c.online ? 'online' : 'offline'}</span></div></div>`).join('')
    : '<div class="card-hint">No camera yet.</div>';
  refreshLive();
}
function refreshLive() {
  if (S.tab !== 'liveview' || document.hidden) return;
  document.querySelectorAll('[data-live]').forEach(img => {
    const n = new Image();
    n.onload = () => { img.src = n.src; };
    n.onerror = () => { img.removeAttribute('src'); };
    n.src = `/api/ds/live/${encodeURIComponent(img.dataset.live)}?t=${Date.now()}`;
  });
}
async function loadCams() {
  try { const d = await apiGet('/api/site/cameras'); S.cams = d.cameras; S.running = d.running; S.status = { running: d.running }; } catch (_) { }
}

onReady(async () => {
  const tabs = TABS.filter(([k]) => can(`@${k}`));
  if (!tabs.length) { location.replace(ME.first_page || 'index.html'); return; }
  $('ds-tabs').innerHTML = tabs.map(([k, l]) => `<button data-tab="${k}">${l}</button>`).join('');
  $('ds-tabs').addEventListener('click', (e) => { const b = e.target.closest('[data-tab]'); if (b) showTab(b.dataset.tab); });
  if (tabs.some(([k]) => k !== 'health')) await loadCams();
  if (can('@zones')) {
    ZE = ZoneEditor($('zone-editor'), { team: true,
      zoneUrl: (cam) => `/api/ds/zones/${encodeURIComponent(cam)}`,
      frameUrl: (cam, refresh) => `/api/ds/frame/${encodeURIComponent(cam)}?refresh=${refresh ? 1 : 0}` });
    ZE.setCameras(S.cams.map(c => c.name), S.cams[0]?.name);
  }
  const want = location.hash.slice(1);
  showTab(tabs.some(([k]) => k === want) ? want : tabs[0][0]);
  window.addEventListener('hashchange', () => { const h = location.hash.slice(1); if (tabs.some(([k]) => k === h) && h !== S.tab) showTab(h); });
  setInterval(() => { if (S.tab === 'landing' && !document.hidden) loadLanding(); }, 5000);
  setInterval(refreshLive, 2000);
  setInterval(async () => { if (S.tab === 'liveview' && !document.hidden) { await loadCams(); } }, 15000);
  setInterval(() => { if (S.tab === 'health' && !document.hidden) window.loadHealth(); }, 30000);
});
