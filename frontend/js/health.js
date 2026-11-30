/* ────────────────────────────────────────────────────────────────────────────
 * JETSON HEALTH (Settings, Trinetra team; 29 Nov 2026 — as Workplace Analytics' SSD Health): temperatures, memory,
 * the disk and when it would be full at today's rate, and the SSD's own health log (read once a day on the host:
 * host/health/ssd_health.py). Refreshed every 30 s while the page is open.
 * ──────────────────────────────────────────────────────────────────────────── */
(function () {
  const $ = (id) => document.getElementById(id);
  const tile = (k, v, cls = '', title = '') => `<div${title ? ` title="${escapeHtml(title)}"` : ''}><span>${k}</span><b class="${cls}">${v}</b></div>`;
  const tempCls = (t) => (t == null ? '' : t >= 85 ? 'bad' : t >= 75 ? 'warn' : 'good');
  const fmtT = (t) => (t == null ? '—' : `${Math.round(t)} °C`);
  const tb = (gb) => (gb == null ? '—' : gb >= 1000 ? `${(gb / 1000).toFixed(2)} TB` : `${Math.round(gb)} GB`);
  const yrs = (y) => (y == null ? null : y >= 20 ? 'over 20 years' : `about ${y < 2 ? y.toFixed(1) : Math.round(y)} years`);

  function renderHealth(h) {
    const t = h.temps || {}, hot = Math.max(...Object.values(t).filter(x => typeof x === 'number'), -99);
    const usedPct = h.disk_total_gb ? Math.round(100 * h.disk_used_gb / h.disk_total_gb) : null;
    const memPct = h.mem_total_gb ? Math.round(100 * (1 - h.mem_available_gb / h.mem_total_gb)) : null;
    const fullCls = h.full_days == null ? 'good' : h.full_days < 7 ? 'bad' : h.full_days < 30 ? 'warn' : 'good';
    const full = h.full_days == null ? (h.full_text.startsWith('never') ? 'Never at this rate' : '—') : h.full_days < 1 ? 'Now / within a day' : `In about ${h.full_days} days`;
    $('hl-grid').innerHTML = [
      tile('CPU temperature', fmtT(t.cpu), tempCls(t.cpu)),
      tile('GPU temperature', fmtT(t.gpu), tempCls(t.gpu)),
      tile('Chip (hottest spot)', fmtT(t.tj ?? t.soc), tempCls(t.tj ?? t.soc), 'tj: the hottest point of the chip — the fan follows it; the Jetson slows itself down near 99 °C'),
      tile('Memory in use', memPct == null ? '—' : `${memPct}% of ${h.mem_total_gb} GB`, memPct >= 90 ? 'bad' : memPct >= 80 ? 'warn' : 'good'),
      tile('Disk used', usedPct == null ? '—' : `${tb(h.disk_used_gb)} of ${tb(h.disk_total_gb)} (${usedPct}%)`, usedPct >= 90 ? 'bad' : usedPct >= 75 ? 'warn' : 'good'),
      tile('Disk free', tb(h.disk_free_gb), h.disk_free_gb <= h.disk_min_free_gb ? 'bad' : ''),
      tile('Disk grows', h.growth_gb_day == null ? '—' : `${h.growth_gb_day.toFixed(1)} GB a day`),
      tile('Disk full', full, fullCls, h.full_text),
    ].join('');
    const bad = hot >= 85 || (memPct ?? 0) >= 90 || (h.full_days != null && h.full_days < 7);
    const warn = hot >= 75 || (memPct ?? 0) >= 80 || (h.full_days != null && h.full_days < 30) || (usedPct ?? 0) >= 75;
    $('hl-status').textContent = bad ? 'Needs attention' : warn ? 'Watch' : 'Good';
    $('hl-status').className = `tag ${bad ? 'mobile' : warn ? 'warn' : 'on_desk'}`;
    const st = h.storage || {};
    $('hl-note').textContent = `Disk full: ${h.full_text}${h.growth_basis ? ` (from ${h.growth_basis})` : ''}. `
      + `Camera images: ${st.images_gb ?? 0} GB over ${st.days ?? 0} day(s), kept ${st.keep_days || '∞'} days; `
      + `the disk guard keeps ${h.disk_min_free_gb} GB free by deleting the oldest day of images first. `
      + 'Temperatures: under 75 °C good, 75–85 °C warm (check the fan and the air around the box), over 85 °C hot.';
    $('hl-updated').textContent = `updated ${new Date().toLocaleTimeString('en-GB')}`;
    renderSsd(h.ssd || {});
  }

  function renderSsd(d) {
    if (!d.available) {
      $('ssd-status').textContent = 'no data'; $('ssd-status').className = 'tag';
      $('ssd-grid').innerHTML = tile('Status', d.error ? escapeHtml(d.error) : 'The daily SSD check has not run on this Jetson yet (it runs 5 min after a start, then daily at 03:30)');
      $('ssd-hint').textContent = ''; $('ssd-note').textContent = '';
      return;
    }
    const ST = { good: ['Good', 'on_desk'], watch: ['Watch', 'warn'], replace: ['Replace soon', 'mobile'] };
    $('ssd-status').textContent = ST[d.status][0]; $('ssd-status').className = `tag ${ST[d.status][1]}`;
    $('ssd-hint').textContent = `${d.model || 'SSD'}${d.capacity_gb ? ` · ${Math.round(d.capacity_gb)} GB` : ''}`;
    const life = yrs(d.life_years_wear) || yrs(d.life_years_tbw) || '—';
    $('ssd-grid').innerHTML = [
      tile('Wear used', d.percentage_used == null ? '—' : `${d.percentage_used}%`, d.percentage_used >= 80 ? 'bad' : 'good'),
      tile('Spare blocks', d.available_spare == null ? '—' : `${d.available_spare}%`, d.available_spare <= (d.available_spare_threshold || 5) + 10 ? 'bad' : 'good'),
      tile('Life left (estimate)', life, d.status === 'good' ? 'good' : 'warn'),
      tile('Written in total', tb(d.written_gb)),
      tile('Written per day', d.per_day_gb == null ? '—' : `${d.per_day_gb.toFixed(1)} GB`),
      tile('SSD temperature', d.temperature_c == null ? '—' : `${d.temperature_c} °C`, d.temperature_c >= 70 ? 'bad' : ''),
      tile('Errors', `${d.media_errors ?? 0} disk · ${d.usb_resets_since_boot ?? 0} USB`, (d.media_errors || d.usb_resets_since_boot) ? 'bad' : 'good'),
      tile('Unsafe power-offs', `${d.unsafe_shutdowns ?? 0}`, '', 'power cuts or switching off without a shutdown, over the drive\'s life'),
    ].join('');
    $('ssd-note').textContent = (d.why.length ? `Why: ${d.why.join(', ')}. ` : '')
      + `Life left from ${d.life_years_wear != null ? "the drive's own wear meter" : `${d.rated_tbw} TB written${d.rated_assumed ? ' (assumed: no published rating)' : ''} at ${d.per_day_gb == null ? '—' : d.per_day_gb.toFixed(1) + ' GB'} a day (${d.per_day_basis || '—'})`}. `
      + `Checked ${String(d.checked_at).replace('T', ' ').slice(0, 16)}${d.stale ? ' — more than 2 days ago: the daily check may have stopped' : ''} · on for ${d.power_on_hours ?? '?'} h.`;
  }

  async function load() {
    if (document.hidden) return;
    try {
      const r = await fetch('/api/admin/health', { credentials: 'same-origin' });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      renderHealth(await r.json());
    } catch (e) { $('hl-grid').innerHTML = tile('Status', 'Health not available: ' + escapeHtml(e.message)); }
  }
  window.loadHealth = load;                          // the Site page loads it only on its Jetson health tab
  if (!window.HEALTH_MANUAL) document.addEventListener('DOMContentLoaded', () => { load(); setInterval(() => { if (!document.hidden) load(); }, 30000); });
})();
