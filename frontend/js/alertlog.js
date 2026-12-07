/* ────────────────────────────────────────────────────────────────────────────
 * ALERT LOG (Logs & Charts page, 6 Dec 2026 — the user: the alert log replaces the Detection Log and leaves the
 * Alerts page): every alert, newest first, a page at a time from the server — day / week / month / custom, level,
 * status, camera, search; a click on a row opens its picture (zoom); Acknowledge, False alarm (admins), CSV download.
 * ──────────────────────────────────────────────────────────────────────────── */
(() => {
  const $ = (id) => document.getElementById(id);
  const S = { range: null, sev: '', status: '', camera: '', q: '', seq: 0, items: [] };
  const alPager = pager('al-pager', () => loadHistory());

  function fmtTs(iso) {
    const d = new Date(iso.endsWith('Z') ? iso : iso + 'Z');
    return `${fmtDay(d)} · ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }
  const sevTag = (s) => s === 'critical' ? '<span class="tag bad">Main</span>' : '<span class="tag">Minor</span>';

  function query() {
    const q = new URLSearchParams({ date_from: S.range.from, date_to: S.range.to });
    if (S.range.tf) q.set('time_from', S.range.tf);
    if (S.range.tt) q.set('time_to', S.range.tt);
    if (S.sev) q.set('severity', S.sev);
    if (S.status) q.set('status', S.status);
    if (S.camera) q.set('camera', S.camera);
    if (S.q) q.set('q', S.q);
    return q;
  }

  async function loadHistory() {
    if (!S.range) return;
    const seq = ++S.seq;
    const q = query(); q.set('page', alPager.page); q.set('size', alPager.size);
    let d;
    try { d = await apiGet(`/api/alerts?${q}`); } catch (e) { toast(`Could not load the alerts: ${e.message}`); return; }
    if (seq !== S.seq) return;
    $('al-count').textContent = d.total;
    alPager.total(d.total);
    const sel = $('cam-filter'), cur = sel.value;
    sel.innerHTML = '<option value="">All cameras</option>' + d.cameras.map(c => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join('');
    sel.value = d.cameras.includes(cur) ? cur : '';
    const ack = can('manage_alerts'), fa = can('admin');
    $('fa-count').textContent = d.false_alarms || 0;
    // a click anywhere on a row opens its picture (buttons in the row keep their own job)
    $('al-body').innerHTML = d.items.length ? d.items.map(a => `<tr class="${a.false_alarm ? 'row-fa' : a.acked || a.severity !== 'critical' ? '' : 'row-crit'}${a.has_image ? ' row-pic' : ''}"${a.has_image ? ` data-row="${a.id}" title="Click to see the picture"` : ''}>
        <td class="nowrap">${fmtTs(a.triggered_at)}</td>
        <td><div class="who-name">${escapeHtml(a.rule_name)}</div>${sevTag(a.severity)}</td>
        <td>${escapeHtml(a.message)}${a.badge && a.kind !== 'offline' ? `<div class="emp-cell-sub">${escapeHtml(a.badge)}</div>` : ''}</td>
        <td>${escapeHtml(a.camera)}${a.zone ? `<div class="emp-cell-sub">${escapeHtml(a.zone)}</div>` : ''}</td>
        <td>${a.has_image ? `<button class="snap-thumb" data-snap="${a.id}" title="Open the picture"><img src="/images/${encodeURIComponent(a.image)}" alt="" loading="lazy"></button>` : '<span class="muted">—</span>'}</td>
        <td class="nowrap">${statusCell(a, ack, fa)}</td>
      </tr>`).join('') : `<tr><td colspan="6" class="empty">No alerts ${S.q || S.sev || S.status || S.camera ? 'match' : 'in this period'}.</td></tr>`;
    S.items = d.items;
  }

  function statusCell(a, ack, fa) {
    if (a.false_alarm) {
      return `<span class="tag fa">False alarm</span><div class="emp-cell-sub">${escapeHtml(a.verdict_by || '')}</div>`
        + (a.verdict_note ? `<div class="emp-cell-sub fa-note">${escapeHtml(a.verdict_note)}</div>` : '')
        + (fa ? `<button class="link-btn" data-fa-undo="${a.id}">Undo</button>` : '');
    }
    const st = a.acked ? `<span class="tag on_desk">Acknowledged</span><div class="emp-cell-sub">${escapeHtml(a.acked_by || '')}</div>`
      : (ack ? `<button class="btn sm" data-ack="${a.id}"><span class="ic-inline">✓</span>Acknowledge</button>` : '<span class="tag warn">Open</span>');
    return st + (fa && a.can_false_alarm ? `<div><button class="btn sm ghost fa-btn" data-fa="${a.id}">False alarm</button></div>` : '');
  }
  /* what marking this alert as a false alarm teaches the detection (PERIMETER_THROW_DETECTION_SPEC §7.8) */
  const LEARN = {
    bank: 'The detection learns from this at once: this part of the picture is added to the normal scene, so the same thing is not alerted again.',
    negatives: 'This moving object is kept as a "not a throw" example. It is used the next time the Trinetra team trains the throw check.',
    none: 'Kept in the false-alarm count only — nothing is learned from it. If a region often gives false alarms, change the region or its times.',
  };
  function openFalseAlarm(id) {
    const a = S.items.find(x => x.id === Number(id)); if (!a) return;
    S.fa = a;
    $('fa-sub').textContent = `${a.rule_name} · ${a.camera}${a.zone ? ' · ' + a.zone : ''} · ${fmtTs(a.triggered_at)}`;
    $('fa-learn').textContent = LEARN[a.learn] || LEARN.none;
    $('fa-form').reset();
    $('fa-modal').hidden = false;
    $('fa-form').note.focus();
  }
  async function saveFalseAlarm(e) {
    e.preventDefault();
    const a = S.fa; if (!a) return;
    $('fa-save').disabled = true;
    try {
      await apiPost(`/api/alerts/${a.id}/false-alarm`, { note: $('fa-form').note.value.trim() });
      $('fa-modal').hidden = true; toast('Marked as a false alarm'); loadHistory(); refreshAlertStrip();
    } catch (err) { toast(err.message); }
    finally { $('fa-save').disabled = false; }
  }
  async function undoFalseAlarm(id) {
    if (!confirm('Take back "false alarm" on this alert? Anything the detection learned from it is taken back too.')) return;
    try { await apiDelete(`/api/alerts/${id}/false-alarm`); toast('No longer a false alarm'); loadHistory(); }
    catch (e) { toast(e.message); }
  }
  async function ack(id) {
    try { await apiPost(`/api/alerts/${id}/ack`, {}); toast('Acknowledged'); loadHistory(); refreshAlertStrip(); }
    catch (e) { toast(e.message); }
  }
  async function ackAll() {
    if (!confirm('Acknowledge every open alert?')) return;
    try { const r = await apiPost('/api/alerts/ack-all', {}); toast(`${r.acknowledged} alert(s) acknowledged`); loadHistory(); refreshAlertStrip(); }
    catch (e) { toast(e.message); }
  }
  function openSnap(id) {
    const a = S.items.find(x => x.id === Number(id)); if (!a) return;
    $('snap-title').textContent = a.rule_name;
    $('snap-sub').textContent = `${a.message} · ${a.camera}${a.zone ? ' · ' + a.zone : ''} · ${fmtTs(a.triggered_at)}`;
    $('snap-img').src = `/images/${encodeURIComponent(a.image)}`;
    const d = new Date(a.triggered_at.endsWith('Z') ? a.triggered_at : a.triggered_at + 'Z');   // Download (7 Dec 2026)
    const safe = (t) => String(t || '').replace(/[^A-Za-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40);
    $('snap-dl').href = $('snap-img').src;
    $('snap-dl').download = `alert-${safe(a.camera) || 'camera'}-${isNaN(d) ? a.id : `${isoDay(d)}_${pad(d.getHours())}-${pad(d.getMinutes())}-${pad(d.getSeconds())}`}.jpg`;
    $('snap-modal').hidden = false;
    zoomPicture($('snap-img'));                          // zoom in / out: wheel, pinch, + − buttons
  }
  function download() {
    if (!S.range) return;
    const a = document.createElement('a');
    a.href = `/api/alerts/export?${query()}`; a.download = '';
    document.body.appendChild(a); a.click(); a.remove();
  }

  // (not onReady: logs.js's bootstrap() draws the shell once — twice would add the theme button's click twice)
  document.addEventListener('DOMContentLoaded', () => accessReady.then(ok => { if (ok) init(); }));
  function init() {
    document.querySelectorAll('#alert-log [data-need]').forEach(e => { if (!can(e.dataset.need)) e.hidden = true; });
    initSearch({ placeholder: 'Search alert, message, camera, region…', onFilter: (q) => { S.q = q; alPager.reset(); loadHistory(); } });
    const segFilter = (id, key, attr) => document.querySelectorAll(`#${id} button`).forEach(b => b.addEventListener('click', () => {
      S[key] = b.dataset[attr]; document.querySelectorAll(`#${id} button`).forEach(x => x.classList.toggle('active', x === b));
      alPager.reset(); loadHistory(); }));
    segFilter('sev-filter', 'sev', 'sev'); segFilter('status-filter', 'status', 'status');
    $('cam-filter').addEventListener('change', (e) => { S.camera = e.target.value; alPager.reset(); loadHistory(); });
    $('ack-all').addEventListener('click', ackAll);
    $('al-export').addEventListener('click', download);
    $('al-body').addEventListener('click', (e) => {
      const a = e.target.closest('[data-ack]'); if (a) return ack(a.dataset.ack);
      const f = e.target.closest('[data-fa]'); if (f) return openFalseAlarm(f.dataset.fa);
      const u = e.target.closest('[data-fa-undo]'); if (u) return undoFalseAlarm(u.dataset.faUndo);
      const s = e.target.closest('[data-snap]'); if (s) return openSnap(s.dataset.snap);
      if (e.target.closest('button, a, input, select, textarea, label')) return;
      const r = e.target.closest('tr[data-row]'); if (r) openSnap(r.dataset.row);
    });
    $('snap-close').addEventListener('click', () => { $('snap-modal').hidden = true; });
    $('fa-form').addEventListener('submit', saveFalseAlarm);
    ['fa-close', 'fa-cancel'].forEach(x => $(x).addEventListener('click', () => { $('fa-modal').hidden = true; }));
    $('fa-modal').addEventListener('click', (e) => { if (e.target.id === 'fa-modal') $('fa-modal').hidden = true; });
    $('snap-modal').addEventListener('click', (e) => { if (e.target.id === 'snap-modal') $('snap-modal').hidden = true; });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') $('snap-modal').hidden = true; });
    const st = new URLSearchParams(location.search).get('status');   // the Live page's "See all open alerts"
    if (['open', 'acked', 'false_alarm'].includes(st)) {
      S.status = st;
      document.querySelectorAll('#status-filter button').forEach(x => x.classList.toggle('active', x.dataset.status === st));
    }
    window.addEventListener('perimeter-alert', () => loadHistory());   // a new alert reloads the list
    setInterval(() => { if (!document.hidden) loadHistory(); }, 15000);
    initRangeControl((r) => { S.range = r; alPager.reset(); loadHistory(); }, { time: true });
  }
})();
