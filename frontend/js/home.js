/* ────────────────────────────────────────────────────────────────────────────
 * LIVE — the home page for the client: (1) the open MAIN alerts with their picture and Acknowledge, or "All quiet";
 * (2) today's main alerts, one count each; (3) the cameras' latest pictures. One call (/api/home) every 5 s and the
 * pictures every 10 s — only while the page is shown (28 Nov 2026: simple and light for many cameras).
 * ──────────────────────────────────────────────────────────────────────────── */
const $ = (id) => document.getElementById(id);
const H = { d: null, picTick: 0 };
const KINDS = [
  { key: 'throw', title: 'Throws over the wall', icon: 'alert-triangle' },
  { key: 'unattended', title: 'Unattended objects', icon: 'package' },
  { key: 'parked', title: 'Unattended vehicles', icon: 'car' },
  { key: 'loiter', title: 'Loitering near the wall', icon: 'user' },
  { key: 'climb', title: 'Climbing over the wall', icon: 'shield' },
];

function when(iso) {
  const d = new Date(iso.endsWith('Z') ? iso : iso + 'Z'), s = Math.max(0, (Date.now() - d) / 1000);
  const hm = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  return s < 60 ? `${hm} · just now` : s < 3600 ? `${hm} · ${Math.round(s / 60)} min ago` : hm;
}

function renderNow(d) {
  const el = $('home-now'), ack = can('manage_alerts');
  if (!d.open) {
    el.className = 'card home-now quiet';
    el.innerHTML = `<div class="hn-quiet"><span class="hn-dot"></span><div><div class="hn-big">All quiet</div>
      <div class="hn-sub">No open main alert.${d.minor_open ? ` ${d.minor_open} minor alert${d.minor_open > 1 ? 's' : ''} on the <a href="alerts.html">Alerts</a> page.` : ''}</div></div></div>`;
    return;
  }
  el.className = 'card home-now alarm';
  el.innerHTML = `<div class="hn-head"><div class="hn-big">${d.open} alert${d.open > 1 ? 's' : ''} need${d.open > 1 ? '' : 's'} attention</div>
      ${ack && d.open > 1 ? '<button class="btn" id="hn-ack-all">✓ Acknowledge all</button>' : ''}</div>
    <div class="hn-list">${d.alerts.map(a => `<div class="hn-item">
      ${a.has_image ? `<button class="hn-pic" data-pic="${escapeHtml(a.image)}" data-title="${escapeHtml(a.rule_name)}" title="See the picture"><img src="/images/${encodeURIComponent(a.image)}" alt="" loading="lazy"></button>` : '<div class="hn-pic none">no picture</div>'}
      <div class="hn-text"><div class="hn-title">${escapeHtml(a.rule_name)}</div>
        <div class="hn-msg">${escapeHtml(a.message || '')}</div>
        <div class="hn-meta">${escapeHtml(a.camera)} · ${when(a.triggered_at)}</div></div>
      ${ack ? `<button class="btn primary" data-ack="${a.id}">✓ Acknowledge</button>` : ''}
    </div>`).join('')}</div>
    ${d.open > d.alerts.length ? `<div class="hn-more"><a href="alerts.html">See all ${d.open} open alerts →</a></div>` : ''}`;
}

function renderToday(d) {
  $('home-today').innerHTML = KINDS.map(k => `<a class="card ht-item${d.today[k.key] ? ' hot' : ''}" href="alerts.html">
      <div class="ht-n">${d.today[k.key] || 0}</div><div class="ht-t">${k.title}</div><div class="ht-s">today</div></a>`).join('');
}

function renderCams(d, pics) {
  const el = $('home-cams');
  $('cams-hint').textContent = !d.cameras.length ? '' : d.running ? `${d.cameras.filter(c => c.online).length} of ${d.cameras.length} online · pictures renew every 10 s`
    : 'the detection is not running — call the Trinetra team';
  if (!d.cameras.length) { el.innerHTML = '<div class="empty">No cameras yet — the Trinetra team adds them.</div>'; return; }
  const t = Date.now();
  const have = [...el.querySelectorAll('[data-cam]')].map(x => x.dataset.cam).join('|');
  if (have !== d.cameras.map(c => c.name).join('|') || pics) {
    el.innerHTML = d.cameras.map(c => `<div class="hc-item" data-cam="${escapeHtml(c.name)}">
        <div class="hc-pic">${c.picture ? `<img src="/api/cameras/${encodeURIComponent(c.name)}/picture?t=${t}" alt="" data-full="${escapeHtml(c.name)}">` : '<div class="hc-none">no picture</div>'}</div>
        <div class="hc-cap"><b>${escapeHtml(c.name)}</b><span class="tag ${c.online ? 'on_desk' : 'bad'}">${c.online ? 'Online' : 'Offline'}</span></div></div>`).join('');
  } else {                                              // only the online state changed: no picture reload
    d.cameras.forEach(c => { const t2 = el.querySelector(`[data-cam="${CSS.escape(c.name)}"] .tag`);
      if (t2) { t2.className = `tag ${c.online ? 'on_desk' : 'bad'}`; t2.textContent = c.online ? 'Online' : 'Offline'; } });
  }
}

async function load(pics) {
  let d;
  try { d = await apiGet('/api/home'); } catch (_) { return; }
  H.d = d; renderNow(d); renderToday(d); renderCams(d, pics);
}

async function ackOne(id) {
  try { await apiPost(`/api/alerts/${id}/ack`, {}); toast('Acknowledged'); } catch (e) { toast(e.message); }
  load(false);
}
async function ackAll() {
  if (!confirm('Acknowledge all open alerts?')) return;
  try { await apiPost('/api/alerts/ack-all', {}); toast('All acknowledged'); } catch (e) { toast(e.message); }
  load(false);
}

onReady(() => {
  ensureModal(); startClock();
  $('home-now').addEventListener('click', (e) => {
    const a = e.target.closest('[data-ack]'); if (a) return ackOne(a.dataset.ack);
    if (e.target.closest('#hn-ack-all')) return ackAll();
    const p = e.target.closest('[data-pic]'); if (p) openModal({ title: p.dataset.title, sub: '', filename: p.dataset.pic });
  });
  $('home-cams').addEventListener('click', (e) => {
    const i = e.target.closest('[data-full]'); if (!i) return;
    window.open(i.src, '_blank', 'noopener');
  });
  window.addEventListener('perimeter-alert', () => load(false));       // the alert strip saw a new alert
  load(true);
  setInterval(() => { if (document.hidden) return; H.picTick++; load(H.picTick % 2 === 0); }, 5000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(true); });
});
