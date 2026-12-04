/* ────────────────────────────────────────────────────────────────────────────
 * VEHICLES PAGE (4 Dec 2026) — vehicles that came in / went out (pipeline: zones.VehicleCounter).
 * Watched by guards, not engineers: big numbers, photos, everyday words, few controls. The gate breakdown and the
 * gate filter appear only when there is more than one gate (counting line).
 *   /api/vehicles/summary  → totals, per gate, per hour (one day) or per day (a range)
 *   /api/vehicles/events   → the vehicles, newest first, one page at a time
 *   /api/vehicles/export   → CSV (needs "Downloads")
 * ──────────────────────────────────────────────────────────────────────────── */
const $ = (id) => document.getElementById(id);
const VS = { range: null, gate: '', dir: '', gates: [], rows: [], busy: false };
const vhPager = pager('log-pager', () => loadList(), 10);

const today = () => isoDay(new Date());
const oneDay = () => VS.range && VS.range.from === VS.range.to;
const hasToday = () => VS.range && VS.range.to >= today() && VS.range.from <= today();
const hm = (d) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;
const gateKey = (g) => `${g.camera}\u0001${g.line}`;
const gateOf = (key) => VS.gates.find(g => gateKey(g) === key);
const multiGate = () => VS.gates.length > 1;
const spanText = (from, to) => from === to ? (to === today() ? 'today' : fmtDay(parseDay(to))) : fmtRange(parseDay(from), parseDay(to));

function q(extra = {}) {
  const g = gateOf(VS.gate), p = { from_day: VS.range.from, to_day: VS.range.to, ...extra };
  if (g) { p.camera = g.camera; p.line = g.line; }
  return new URLSearchParams(p).toString();
}

async function loadSummary() {
  const s = await apiGet(`/api/vehicles/summary?${q()}`);
  // gates: every drawn line + any removed line that still has vehicles in this time (summary of all gates, not filtered)
  const all = VS.gate ? (await apiGet(`/api/vehicles/summary?${new URLSearchParams({ from_day: VS.range.from, to_day: VS.range.to })}`)).lines : s.lines;
  VS.gates = all.filter(l => l.drawn || l.in || l.out);
  if (VS.gate && !gateOf(VS.gate)) VS.gate = '';
  const span = spanText(s.from, s.to);
  $('k-in').textContent = s.total.in;
  $('k-out').textContent = s.total.out;
  $('k-in-note').textContent = span;
  $('k-out-note').textContent = span;
  if (s.last) {
    const d = new Date(s.last);
    $('k-last').textContent = hm(d);
    $('k-last-note').textContent = d.toDateString() === new Date().toDateString() ? 'today' : fmtDay(d);
  } else { $('k-last').textContent = '—'; $('k-last-note').textContent = `none ${span === 'today' ? 'today' : 'in this time'}`; }

  // one small card per gate, only with 2+ gates; tapping a card shows only that gate
  const box = $('vh-gates');
  box.hidden = !multiGate();
  if (multiGate()) {
    box.innerHTML = VS.gates.map(g => `<button type="button" class="vh-gate${VS.gate === gateKey(g) ? ' on' : ''}" data-gate="${escapeHtml(gateKey(g))}">
        <span class="vh-gate-name">${escapeHtml(g.line)}</span>
        <span class="vh-gate-nums"><span class="in">${icon('arrow-down')}${g.in} in</span><span class="out">${icon('arrow-up')}${g.out} out</span></span>
      </button>`).join('');
  }
  const sel = $('f-gate');
  sel.hidden = !multiGate();
  const opts = `<option value="">All gates</option>` + VS.gates.map(g => `<option value="${escapeHtml(gateKey(g))}">${escapeHtml(g.line)}</option>`).join('');
  if (sel.__h !== opts) { sel.innerHTML = opts; sel.__h = opts; }
  sel.value = VS.gate;

  const hourly = s.bucket === 'hour';
  $('chart-title').textContent = hourly ? 'Vehicles per hour' : 'Vehicles per day';
  $('chart-sub').textContent = (gateOf(VS.gate) ? `${gateOf(VS.gate).line} · ` : '') + span;
  VS.buckets = s.buckets; VS.hourly = hourly;
  $('vh-chart').innerHTML = barsSVG(s.buckets, hourly);
}

/* grouped bars: Came in (green) next to Went out (amber) per hour / day; labels thinned so they never overlap */
function barsSVG(buckets, hourly) {
  if (!buckets.length || !buckets.some(b => b.in || b.out)) return '<div class="vh-nodata">No vehicles in this time</div>';
  // drawn at the box's real width (never scaled down), so the numbers stay readable on a phone
  const W = Math.max(300, Math.round($('vh-chart').clientWidth || 640)), H = 220, x0 = 34, y0 = 186, top = 18, n = buckets.length, step = (W - x0 - 6) / n;
  const bw = Math.max(1.5, Math.min(14, step * 0.38));
  const max = Math.max(1, ...buckets.map(b => Math.max(b.in, b.out)));
  const nice = max <= 5 ? max : Math.ceil(max / 5) * 5;
  const y = (v) => y0 - (v / nice) * (y0 - top);
  const every = Math.ceil(n / Math.max(4, Math.min(hourly ? 12 : 10, Math.floor(W / 52))));
  let g = `<line x1="${x0}" y1="${y0}" x2="${W - 4}" y2="${y0}" stroke="var(--border)"/>`;
  [...new Set([Math.round(nice / 2), nice])].filter(v => v > 0).forEach(v => {
    g += `<line x1="${x0}" y1="${y(v)}" x2="${W - 4}" y2="${y(v)}" stroke="var(--border)" stroke-dasharray="3 4"/>
    <text x="${x0 - 6}" y="${y(v) + 4}" text-anchor="end" font-size="13" fill="var(--text-dim)">${v}</text>`; });
  buckets.forEach((b, i) => {
    const cx = x0 + step * i + step / 2;
    const lab = hourly ? b.label : b.label.slice(8) + '/' + b.label.slice(5, 7);
    const tip = `${hourly ? `${b.label}:00 – ${b.label}:59` : fmtDay(parseDay(b.label))} · came in ${b.in} · went out ${b.out}`;
    g += `<g><title>${tip}</title>`;
    if (b.in) g += `<rect x="${cx - bw - 0.5}" y="${y(b.in)}" width="${bw}" height="${y0 - y(b.in)}" rx="2" fill="var(--green)"/>`;
    if (b.out) g += `<rect x="${cx + 0.5}" y="${y(b.out)}" width="${bw}" height="${y0 - y(b.out)}" rx="2" fill="var(--amber)"/>`;
    g += `<rect x="${cx - step / 2}" y="${top}" width="${step}" height="${y0 - top}" fill="transparent"/></g>`;
    if (i % every === 0) g += `<text x="${cx}" y="${y0 + 16}" text-anchor="middle" font-size="13" fill="var(--text-dim)">${lab}</text>`;
  });
  return `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}">${g}</svg>`;
}

const dirTag = (d) => d === 'in'
  ? `<span class="vh-dir in">${icon('arrow-down')}Came in</span>` : `<span class="vh-dir out">${icon('arrow-up')}Went out</span>`;

async function loadList() {
  const extra = { offset: (vhPager.page - 1) * vhPager.size, limit: vhPager.size };
  if (VS.dir) extra.direction = VS.dir;
  const r = await apiGet(`/api/vehicles/events?${q(extra)}`);
  VS.rows = r.rows;
  vhPager.total(r.total);
  const many = !oneDay();
  const html = r.rows.length ? r.rows.map(x => {
    const d = new Date(x.ts);
    return `<div class="vh-row ${x.direction === 'in' ? 'in' : 'out'}">
      ${x.image ? `<button type="button" class="vh-photo" data-snap="${x.id}" title="See the photo big"><img src="/images/${encodeURIComponent(x.image)}" alt="Vehicle photo" loading="lazy"></button>`
                : '<div class="vh-photo none">no photo</div>'}
      <div class="vh-row-text">
        ${dirTag(x.direction)}
        <div class="vh-time">${isNaN(d) ? escapeHtml(x.ts) : hm(d)}${many && !isNaN(d) ? `<span class="vh-day">${fmtDay(d)}</span>` : ''}</div>
        ${multiGate() ? `<div class="vh-where">${escapeHtml(x.line)}</div>` : ''}
      </div></div>`;
  }).join('')
    : `<div class="vh-empty">No vehicles${VS.dir === 'in' ? ' came in' : VS.dir === 'out' ? ' went out' : ''} ${spanText(VS.range.from, VS.range.to) === 'today' ? 'today yet' : 'in this time'}.</div>`;
  const box = $('vh-list');
  if (box.__h !== html) { box.innerHTML = html; box.__h = html; }   // refreshed every 10 s: no flicker when nothing changed
}

function openSnap(id) {
  const x = VS.rows.find(r => String(r.id) === String(id)); if (!x || !x.image) return;
  const d = new Date(x.ts);
  $('snap-title').textContent = x.direction === 'in' ? 'Came in' : 'Went out';
  $('snap-sub').textContent = (isNaN(d) ? x.ts : `${fmtDay(d)} · ${hm(d)}:${pad(d.getSeconds())}`) + (multiGate() ? ` · ${x.line}` : '');
  $('snap-img').src = `/images/${encodeURIComponent(x.image)}`;
  $('snap-modal').hidden = false;
}

async function refresh(resetPage = false) {
  if (VS.busy || !VS.range) return;
  VS.busy = true;
  try {
    if (resetPage) vhPager.reset();
    await loadSummary();
    await loadList();
  } catch (e) { toast(e.message || 'Could not load the vehicles'); }
  finally { VS.busy = false; }
}

function setGate(key) { VS.gate = VS.gate === key ? '' : key; refresh(true); }

onReady(() => {
  if (can('export')) $('export-btn').hidden = false;
  if (ME.role === 'support') $('vh-help').hidden = false;     // the Trinetra team only
  $('f-dir').addEventListener('click', (e) => {
    const b = e.target.closest('[data-dir]'); if (!b) return;
    $('f-dir').querySelectorAll('button').forEach(x => x.classList.toggle('active', x === b));
    VS.dir = b.dataset.dir; refresh(true);
  });
  $('f-gate').addEventListener('change', (e) => { VS.gate = e.target.value; refresh(true); });
  $('vh-gates').addEventListener('click', (e) => { const b = e.target.closest('[data-gate]'); if (b) setGate(b.dataset.gate); });
  $('export-btn').addEventListener('click', () => {
    location.href = `/api/vehicles/export?${q(VS.dir ? { direction: VS.dir } : {})}`;
  });
  $('vh-list').addEventListener('click', (e) => { const s = e.target.closest('[data-snap]'); if (s) openSnap(s.dataset.snap); });
  $('snap-close').addEventListener('click', () => { $('snap-modal').hidden = true; });
  $('snap-modal').addEventListener('click', (e) => { if (e.target.id === 'snap-modal') $('snap-modal').hidden = true; });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') $('snap-modal').hidden = true; });
  let rz = 0;   // the chart follows the window width (phone turned, window resized)
  window.addEventListener('resize', () => { clearTimeout(rz); rz = setTimeout(() => { if (VS.buckets) $('vh-chart').innerHTML = barsSVG(VS.buckets, VS.hourly); }, 150); });
  initRangeControl((st) => { VS.range = { ...st }; refresh(true); });
  setInterval(() => { if (hasToday() && !document.hidden) refresh(); }, 10000);   // live while today is shown
});
