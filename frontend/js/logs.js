/* ────────────────────────────────────────────────────────────────────────────
 * LOGS & CHARTS PAGE — calls real API via api.js
 * ──────────────────────────────────────────────────────────────────────────── */

/* (6 Dec 2026, the user) the Detection Log and its filter bar were replaced by the alert log (alertlog.js); the
   charts stay and describe the whole history (/api/detections/summary, all time) plus the last 30 days (/api/stats). */
const filters = { allTime: true };
let cachedSummary = null;
let cachedStats = null;

async function refreshAll() {
  try {
    const [summary, stats] = await Promise.all([getDetectionsSummary(filters), getStats()]);
    cachedSummary = summary;
    cachedStats = stats;
    renderCharts();
  } catch (e) {
    console.error('refresh failed:', e);
  }
}

function renderCharts() {
  if (!cachedStats) return;

  // 1. Detections over time
  document.getElementById('chart-timeline').innerHTML = lineChartSVG(cachedStats.daily_30d || []);
  document.getElementById('chart-timeline-sub').textContent =
    `last 30 days · ${(cachedStats.daily_30d || []).reduce((a, b) => a + b, 0)} total`;

  const sum = cachedSummary || { total: 0, by_badge: [], by_camera: [], badge_zones: {} };

  // 2. Detections by class — whole filter set, bars coloured by zone
  const badgeData = (sum.by_badge || []).slice(0, 7);
  const zoneOfBadge = sum.badge_zones || {};
  const ZONE_COLOR = {
    breach: 'var(--red)', outside: 'var(--amber)',
    inside: 'var(--green)', unknown: 'var(--cyan)',
  };
  document.getElementById('chart-by-badge').innerHTML =
    hbarChartSVG(badgeData, d => ZONE_COLOR[zoneOfBadge[d] || 'unknown']);
  document.getElementById('chart-by-badge-sub').textContent =
    `${sum.total} events · coloured by zone`;

  // 3. Detections by camera — whole filter set
  const camData = (sum.by_camera || []).slice(0, 8);
  document.getElementById('chart-by-camera').innerHTML = vbarChartSVG(camData, 'var(--violet)');
  document.getElementById('chart-by-camera-sub').textContent = `${sum.total} events`;

  // 4. Alerts — breach vs early warning, stacked per day
  const breach = cachedStats.breach_30d || [];
  const warn = cachedStats.warning_30d || [];
  document.getElementById('chart-loitering').innerHTML = alertStackSVG(breach, warn);
  const bTotal = breach.reduce((a, b) => a + b, 0);
  const wTotal = warn.reduce((a, b) => a + b, 0);
  document.getElementById('chart-loitering-sub').textContent =
    `last 30 days · ${bTotal} breach · ${wTotal} early warning`;
}

function lineChartSVG(data) {
  if (data.length === 0) return `<div style="text-align:center;color:var(--text-dim);padding:30px;font-size:14px;">no data</div>`;
  const max = Math.max(...data, 1);
  const pts = data.map((v, i) => {
    const x = 50 + i * 15;
    const y = 160 - (v / max) * 130;
    return `${x},${y}`;
  });
  const line = pts.join(' ');
  const lastX = 50 + (data.length - 1) * 15;
  const area = `50,160 ${line} ${lastX},160`;
  return `<svg viewBox="0 0 500 180" width="100%" style="display: block;">
    <line x1="50" y1="160" x2="${lastX + 5}" y2="160" stroke="var(--border)"/>
    <line x1="50" y1="95"  x2="${lastX + 5}" y2="95"  stroke="var(--border)" stroke-dasharray="2 4" opacity="0.5"/>
    <line x1="50" y1="30"  x2="${lastX + 5}" y2="30"  stroke="var(--border)" stroke-dasharray="2 4" opacity="0.5"/>
    <polygon points="${area}" fill="var(--cyan)" opacity="0.15"/>
    <polyline points="${line}" fill="none" stroke="var(--cyan)" stroke-width="2"/>
    <text x="40" y="34" text-anchor="end" font-size="11" fill="var(--text-dim)">${max}</text>
    <text x="40" y="99" text-anchor="end" font-size="11" fill="var(--text-dim)">${Math.floor(max / 2)}</text>
    <text x="40" y="164" text-anchor="end" font-size="11" fill="var(--text-dim)">0</text>
    <text x="50" y="178" font-size="11" fill="var(--text-dim)">30d ago</text>
    <text x="${lastX}" y="178" text-anchor="end" font-size="11" fill="var(--text-dim)">today</text>
  </svg>`;
}

function hbarChartSVG(data, color) {
  if (data.length === 0) return `<div style="text-align:center;color:var(--text-dim);padding:30px;font-size:14px;">no data</div>`;
  const max = Math.max(...data.map(d => d[1]), 1);
  const colorFor = typeof color === 'function' ? color : () => color;
  let out = '';
  data.forEach(([name, v], i) => {
    const y = 20 + i * 28;
    const w = (v / max) * 270;                          // (room after the longest bar for its number)
    out += `<text x="0" y="${y + 10}" font-size="12" fill="var(--text-muted)">${escapeHtml(name)}</text>`;
    out += `<rect x="150" y="${y}" width="${w}" height="18" rx="3" fill="${colorFor(name)}" opacity="0.85"/>`;
    out += `<text x="${150 + w + 6}" y="${y + 13}" font-size="12" font-weight="600" fill="var(--text)">${v}</text>`;
  });
  return `<svg viewBox="0 0 500 ${30 + data.length * 28}" width="100%" style="display: block;">${out}</svg>`;
}

function vbarChartSVG(data, color) {
  if (data.length === 0) return `<div style="text-align:center;color:var(--text-dim);padding:30px;font-size:14px;">no data</div>`;
  const max = Math.max(...data.map(d => d[1]), 1);
  const x0 = 50, step = Math.min(100, 440 / data.length);   // every camera fits in the picture, however many
  const barW = step * 0.6, maxCh = Math.max(3, Math.floor(step / 8.5));   // (8.5: the phone's bigger letters)
  let out = `<line x1="${x0}" y1="160" x2="${x0 + data.length * step}" y2="160" stroke="var(--border)"/>`;
  data.forEach(([name, v], i) => {
    const h = (v / max) * 130;
    const x = x0 + i * step;
    if (name.length > maxCh) name = name.slice(0, maxCh - 1) + '…';
    const y = 160 - h;
    out += `<rect x="${x}" y="${y}" width="${barW}" height="${h}" rx="3" fill="${color}" opacity="0.85"/>`;
    out += `<text x="${x + barW / 2}" y="${y - 6}" text-anchor="middle" font-size="12" font-weight="600" fill="var(--text)">${v}</text>`;
    out += `<text x="${x + barW / 2}" y="178" text-anchor="middle" font-size="11" fill="var(--text-dim)">${escapeHtml(name)}</text>`;
  });
  return `<svg viewBox="0 0 500 200" width="100%" style="display: block;">${out}</svg>`;
}

function alertStackSVG(breach, warn) {
  const n = Math.max(breach.length, warn.length);
  if (n === 0) return `<div style="text-align:center;color:var(--text-dim);padding:30px;font-size:14px;">no data</div>`;
  const totals = [];
  for (let i = 0; i < n; i++) totals.push((breach[i] || 0) + (warn[i] || 0));
  const max = Math.max(...totals, 1);

  let bars = '';
  for (let i = 0; i < n; i++) {
    const x = 50 + i * 15;
    const wH = ((warn[i] || 0) / max) * 130;
    const bH = ((breach[i] || 0) / max) * 130;
    // early warnings sit at the base, breaches stack on top
    if (wH > 0) bars += `<rect x="${x}" y="${160 - wH}" width="11" height="${wH}" rx="2" fill="var(--amber)" opacity="0.9"/>`;
    if (bH > 0) bars += `<rect x="${x}" y="${160 - wH - bH}" width="11" height="${bH}" rx="2" fill="var(--red)" opacity="0.95"/>`;
  }

  return `<svg viewBox="0 0 500 200" width="100%" style="display: block;">
    <line x1="50" y1="160" x2="485" y2="160" stroke="var(--border)"/>
    ${bars}
    <text x="40" y="34" text-anchor="end" font-size="11" fill="var(--text-dim)">${max}</text>
    <text x="40" y="164" text-anchor="end" font-size="11" fill="var(--text-dim)">0</text>
    <rect x="50" y="182" width="9" height="9" rx="2" fill="var(--red)"/>
    <text x="64" y="190" font-size="11" fill="var(--text-muted)">breach</text>
    <rect x="120" y="182" width="9" height="9" rx="2" fill="var(--amber)"/>
    <text x="134" y="190" font-size="11" fill="var(--text-muted)">early warning</text>
    <text x="485" y="190" text-anchor="end" font-size="11" fill="var(--text-dim)">today</text>
  </svg>`;
}

document.addEventListener('DOMContentLoaded', async () => {
  bootstrap('logs');
  await refreshAll();
  setInterval(() => { if (!document.hidden) refreshAll(); }, 60000);   // the charts: once a minute
});
