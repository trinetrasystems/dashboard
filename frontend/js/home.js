/* ────────────────────────────────────────────────────────────────────────────
 * LIVE — the home page for the client: (1) the open MAIN alerts with their picture and Acknowledge, or "All quiet";
 * (2) today's main alerts, one count each; (3) the cameras' latest pictures. One call (/api/home) every 5 s and the
 * pictures every 10 s — only while the page is shown (28 Nov 2026: simple and light for many cameras).
 * ──────────────────────────────────────────────────────────────────────────── */
const $ = (id) => document.getElementById(id);
const H = { d: null, picTick: 0, kind: '' };          // kind: the Today's-alerts filter ('' = all)
const hlPager = pager('hl-pager', () => load(false), 10);   // Today's alerts: 10 a page (5 on a phone), from the server
const OPEN_LOG = 'logs.html?range=month&status=open';   // the alert log (Logs & Charts), open alerts of the last 30 days
const KINDS = [
  { key: 'throw', title: 'Throws over the wall', icon: 'alert-triangle' },
  // (6 Dec 2026, the user) 'unattended' (Unattended objects) is not shown on the Live page for now — the detection,
  // its rule and its alerts (alert log, red strip) are unchanged; put this line back to show it again:
  // { key: 'unattended', title: 'Unattended objects', icon: 'package' },
  { key: 'parked', title: 'Unattended vehicles', icon: 'car' },
  { key: 'loiter', title: 'Loitering near the wall', icon: 'user' },
  // (6 Dec 2026, the user: not accurate yet) 'climb' (Climbing over the wall) is not shown on the Live page for now and its
  // rule is switched off; put this line back to show it again:
  // { key: 'climb', title: 'Climbing over the wall', icon: 'shield' },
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
      <div class="hn-sub">No open main alert.${d.minor_open ? ` ${d.minor_open} minor alert${d.minor_open > 1 ? 's' : ''} open${can('logs') ? ` — see the <a href="${OPEN_LOG}">alert log</a>` : ''}.` : ''}</div></div></div>`;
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
    ${d.open > d.alerts.length && can('logs') ? `<div class="hn-more"><a href="${OPEN_LOG}">See all ${d.open} open alerts →</a></div>` : ''}`;
}

function renderToday(d) {
  // (6 Dec 2026, the user) a count shows that kind's alerts in the list below (click again: all)
  $('home-today').innerHTML = KINDS.map(k => `<button type="button" class="card ht-item${d.today[k.key] ? ' hot' : ''}${H.kind === k.key ? ' sel' : ''}"
      data-kind="${k.key}" aria-pressed="${H.kind === k.key}" title="Show these alerts below">
      <div class="ht-n">${d.today[k.key] || 0}</div><div class="ht-t">${k.title}</div><div class="ht-s">today${H.kind === k.key ? ' · shown below' : ''}</div></button>`).join('');
}

function status(a) {
  return a.false_alarm ? '<span class="tag">False alarm</span>' : a.acked ? '<span class="tag on_desk">Acknowledged</span>'
    : '<span class="tag bad">Open</span>';
}

function renderList(d) {                             // today's main alerts, newest first: all mixed or one kind
  const total = KINDS.reduce((s, k) => s + (d.today[k.key] || 0), 0), ack = can('manage_alerts');
  $('hl-filters').innerHTML = [{ key: '', title: 'All alerts', n: total }, ...KINDS.map(k => ({ ...k, n: d.today[k.key] || 0 }))]
    .map(k => `<button type="button" class="hl-chip${H.kind === k.key ? ' on' : ''}" data-kind="${k.key}" role="tab" aria-selected="${H.kind === k.key}">
      ${escapeHtml(k.title)} <b>${k.n}</b></button>`).join('');
  const kt = (KINDS.find(k => k.key === H.kind) || {}).title;
  $('hl-hint').textContent = `${kt || 'All kinds'} · newest first`;
  const L = d.list || [];
  $('hl-rows').innerHTML = L.length ? L.map(a => `<div class="hl-row${a.acked || a.false_alarm ? '' : ' open'}"${a.has_image ? ` data-pic="${escapeHtml(a.image)}" data-title="${escapeHtml(a.rule_name)}" data-sub="${escapeHtml(`${a.message || ''} · ${a.camera}`)}"` : ''}>
      ${a.has_image ? `<div class="hl-pic"><img src="/images/${encodeURIComponent(a.image)}" alt="" loading="lazy"></div>` : '<div class="hl-pic none">no picture</div>'}
      <div class="hl-text"><div class="hl-title">${escapeHtml(a.rule_name)}</div>
        <div class="hl-msg">${escapeHtml(a.message || '')}</div>
        <div class="hl-meta">${escapeHtml(a.camera)} · ${when(a.triggered_at)}</div></div>
      <div class="hl-side">${status(a)}${ack && !a.acked && !a.false_alarm ? `<button class="btn primary" data-ack="${a.id}">✓ Acknowledge</button>` : ''}</div>
    </div>`).join('') : `<div class="empty">No ${kt ? escapeHtml(kt.toLowerCase()) : 'alerts'} today.</div>`;
  hlPager.total(d.list_total || 0);
}

let picTimer = 0;
function autoClosePic() {                                // (7 Dec 2026) kiosk monitor: a picture left open never hides the
  clearTimeout(picTimer);                                // Live page for long — closed by itself after 60 s
  picTimer = setTimeout(() => { const o = document.getElementById('modal-overlay'); if (o && o.classList.contains('open')) closeModal(); }, 60000);
}

function showPic(title, sub, filename) {              // an alert's picture, zoomable (wheel / pinch / + −)
  openModal({ title, sub, filename });
  zoomPicture(document.querySelector('#modal-body .modal-img'));
  autoClosePic();
}

function showCamPic(img) {                               // a camera's latest picture, big + zoomable, same popup
  const n = new Date();
  openModal({ title: img.dataset.full, sub: `Camera picture · ${fmtDay(n)} · ${pad(n.getHours())}:${pad(n.getMinutes())}:${pad(n.getSeconds())}`, hasImage: false });
  const big = document.createElement('img');
  big.className = 'modal-img'; big.alt = img.dataset.full; big.src = img.src;
  document.getElementById('modal-body').replaceChildren(big);
  zoomPicture(big);
  autoClosePic();
}

function pickKind(kind, scroll) {
  H.kind = H.kind === kind && scroll ? '' : kind;    // a count clicked again: back to all
  hlPager.reset();
  if (H.d) { renderToday(H.d); }
  load(false);
  if (scroll) $('home-list').scrollIntoView({ behavior: 'smooth', block: 'start' });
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
  const kind = H.kind, page = hlPager.page;
  const q = new URLSearchParams({ kind, n: hlPager.size, offset: (page - 1) * hlPager.size });
  try { d = await apiGet(`/api/home?${q}`); } catch (_) { return; }
  if (kind !== H.kind || page !== hlPager.page) return;   // the filter / page changed while this was on its way
  H.d = d; renderNow(d); renderToday(d); renderList(d); renderCams(d, pics);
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
    const p = e.target.closest('[data-pic]'); if (p) showPic(p.dataset.title, '', p.dataset.pic);
  });
  $('home-today').addEventListener('click', (e) => { const b = e.target.closest('[data-kind]'); if (b) pickKind(b.dataset.kind, true); });
  $('hl-filters').addEventListener('click', (e) => { const b = e.target.closest('[data-kind]'); if (b) pickKind(b.dataset.kind, false); });
  $('hl-rows').addEventListener('click', (e) => {
    const a = e.target.closest('[data-ack]'); if (a) return ackOne(a.dataset.ack);
    const r = e.target.closest('[data-pic]'); if (r) showPic(r.dataset.title, r.dataset.sub, r.dataset.pic);
  });
  $('home-cams').addEventListener('click', (e) => {
    const i = e.target.closest('[data-full]'); if (!i) return;
    showCamPic(i);                                      // (7 Dec 2026) in a popup on this page, never a new tab: the
                                                        // kiosk monitor has no tab bar / back button (stuck 7 Dec 02:36)
  });
  window.addEventListener('perimeter-alert', () => load(false));       // the alert strip saw a new alert
  load(true);
  setInterval(() => { if (document.hidden) return; H.picTick++; load(H.picTick % 2 === 0); }, 5000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(true); });
});
