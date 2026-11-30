/* ────────────────────────────────────────────────────────────────────────────
 * LANDING MEMORY (DeepStream page, Trinetra team; 29 Nov 2026): the PatchCore memory of the normal scene per camera —
 *   1 · Pictures: collect them by themselves for days, or take one now (the running pipeline takes them)
 *   2 · Check them: every picture, marked In the memory / Not in it yet; remove the ones that are not normal
 *   3 · Update memory now: builds day + night from the pictures there are; the landing worker uses it at once.
 * Normal frames stay on the Jetson (never packed or sent to the laptop). Uses deepstream.js's S, $, msg, escapeHtml.
 * ──────────────────────────────────────────────────────────────────────────── */
const LM = { cam: null, show: '', mode: '', items: [], total: 0, sel: new Set(), data: null };
const fmtBuilt = (iso) => { if (!iso) return ''; const d = new Date(iso); return `${d.getDate()} ${d.toLocaleString('en-GB', { month: 'short' })} ${hhmm(iso)}`; };
const fmtHours = (h) => h >= 48 ? `${Math.round(h / 24)} days` : h >= 1 ? `${Math.round(h)} h` : `${Math.round(h * 60)} min`;
const frTs = (ts) => `${Number(ts.slice(6, 8))} ${new Date(2000, Number(ts.slice(4, 6)) - 1, 1).toLocaleString('en-GB', { month: 'short' })} ${ts.slice(9, 11)}:${ts.slice(11, 13)}`;
const USE = { memory: ['In the memory', 'on_desk'], check: ['In the memory (threshold check)', 'dept'], new: ['Not in it yet', 'warn'],
              spare: ['Spare (not needed)', ''], null: ['Not in it yet', 'warn'] };

/* ─── the camera's card ─── */
async function loadLanding(full) {
  let d;
  try { d = await apiGet('/api/ds/landing'); } catch (_) { return; }
  S.land = d.cameras; LM.data = d;
  const sel = $('lm-cam'), names = d.cameras.map(c => c.camera);
  if (!names.length) {
    $('lm-main').hidden = $('lm-gallery-card').hidden = true; sel.hidden = true;
    $('lm-empty').hidden = false;
    $('lm-empty').innerHTML = '<div class="ds-note warn">No camera has an area for the landing memory yet. On the <a href="#zones">Perimeter zones</a> tab, draw the outside / inside region with <b>“Also watch the ground for objects”</b> ticked (or a Landing zone under More): the ground where something thrown or left would lie.</div>';
    return;
  }
  $('lm-empty').hidden = true; $('lm-main').hidden = $('lm-gallery-card').hidden = false; sel.hidden = names.length < 2;
  if (!names.includes(LM.cam)) { LM.cam = names[0]; full = true; }
  if (sel.dataset.names !== names.join(',')) {
    sel.innerHTML = names.map(n => `<option value="${escapeHtml(n)}">${escapeHtml(n)}</option>`).join(''); sel.dataset.names = names.join(',');
  }
  sel.value = LM.cam;
  renderCam(d);
  if (full) lmLoad(true);
}

function nfQuality(c, mode) {
  const n = c.frames[mode], h = (c.span_h || {})[mode] || 0, name = mode === 'day' ? 'Day' : 'Night';
  let tag = 'bad', text = n ? `${20 - n} more needed` : 'none yet';
  if (n >= 20) { tag = 'warn'; text = 'enough to start'; }
  if (n >= 20 && h < 20) { tag = 'warn'; text = `only ${fmtHours(h)} of light: collect longer`; }
  else if (n >= 100) { tag = 'on_desk'; text = 'good'; }
  return `<div class="nf-line"><span class="lm-big">${n.toLocaleString()}</span><span><b>${name}</b> picture${n === 1 ? '' : 's'}${n > 1 ? ` <span class="muted">over ${fmtHours(h)}</span>` : ''}</span>
    <span class="tag ${tag}" data-q="${mode}">${escapeHtml(text)}</span></div>`;
}
function collectCell(col) {
  if (!col) return '';
  if (col.state === 'scheduled') return `<div class="ds-note">Collection starts ${escapeHtml(fmtBuilt(col.start))}</div>`;
  const total = (new Date(col.end) - new Date(col.start)) / 1000, left = Math.max(0, (new Date(col.end) - Date.now()) / 1000);
  const p = total ? Math.round(100 * (total - left) / total) : 0;
  return `<div class="ds-note"><div class="nf-line"><span class="tag on_desk" data-collecting><span class="rec-live"></span>Collecting</span>
      <span class="muted">until ${escapeHtml(fmtBuilt(col.end))} · one every ${col.every_s / 60} min</span></div>
    <div class="bar" style="margin:6px 0"><span class="good" style="width:${p}%"></span></div>
    ${col.kept} taken${col.skipped ? ` · ${col.skipped} turn(s) skipped (something in a landing zone)` : ''}${S.status && !S.status.running ? ' · <span style="color:var(--red)">the pipeline is not running: nothing is taken</span>' : ''}
    · <a href="#" data-stopcol="${escapeHtml(col.id)}">Stop collecting</a><br><span class="muted">When it ends, the memory is updated by itself.</span></div>`;
}
function takeCell(t) {
  if (!t) return '';
  const age = (Date.now() - new Date(t.asked)) / 1000;
  if (t.state === 'waiting') return '<div class="ds-note" data-take-state="waiting">Taking a picture… (when nobody is in a landing zone)</div>';
  if (age > 600) return '';
  if (t.state === 'taken') return `<div class="ds-note" data-take-state="taken" style="color:var(--green)">✓ Picture taken (${escapeHtml(t.mode || '')}) — it joins the memory when you press Update memory now</div>`;
  return '<div class="ds-note" data-take-state="not" style="color:var(--red)">✗ No picture: a person or object stayed in a landing zone for 90 s, or the camera is offline — try again in a few minutes</div>';
}
function modeCard(c, mode) {
  const m = c.modes[mode], name = mode === 'day' ? 'Day memory' : 'Night memory';
  if (!m) return `<div class="lm-mode"><div class="lm-mode-head"><b>${name}</b><span class="tag">Not built</span></div>
      <div class="who-sub">${c.frames[mode] >= 20 ? 'enough pictures — press Update memory now' : `needs at least 20 ${mode} pictures (${c.frames[mode]} so far)`}</div></div>`;
  const state = m.fits ? ['Ready', 'on_desk'] : m.covered && m.covered.length ? ['Partly ready', 'warn'] : ['Zones changed', 'bad'];
  return `<div class="lm-mode"><div class="lm-mode-head"><b>${name}</b><span class="tag ${state[1]}">${state[0]}</span></div>
    <div class="who-sub">${m.images} pictures · updated ${escapeHtml(fmtBuilt(m.built))}${m.objects_found_pct != null ? ` · test objects found ${m.objects_found_pct}%` : ''}</div>
    ${m.missing && m.missing.length ? `<div class="who-sub" style="color:var(--amber-ink)">not in it yet: <b>${escapeHtml(m.missing.join(', '))}</b> (a zone added or moved)</div>` : ''}
    ${m.false_alarms_learnt ? `<div class="who-sub">${m.false_alarms_learnt} false alarm(s) learnt</div>` : ''}</div>`;
}
function changesOf(c) {
  const out = [];
  for (const mode of ['day', 'night']) {
    const m = c.modes[mode];
    if (!m) continue;
    const bits = [m.new ? `${m.new} new` : '', m.removed ? `${m.removed} removed` : ''].filter(Boolean);
    if (bits.length) out.push(`${mode}: ${bits.join(', ')}`);
    if (m.missing && m.missing.length) out.push(`${mode}: zone ${m.missing.join(', ')} not learnt yet`);
  }
  return out;
}
function renderCam(d) {
  const c = d.cameras.find(x => x.camera === LM.cam);
  if (!c) return;
  const job = d.job && d.job.action && d.job.action.includes(c.camera) ? d.job : (d.job && d.job.status === 'running' ? d.job : null);
  const busy = d.job && d.job.status === 'running';
  $('lm-zones').textContent = `watched areas: ${c.zones.map(z => `${z.name}${z.side ? ` (${z.side})` : ''}`).join(', ')}`;
  $('lm-counts').innerHTML = nfQuality(c, 'day') + nfQuality(c, 'night');
  $('lm-collect').innerHTML = collectCell(c.collecting);
  $('lm-take-state').innerHTML = takeCell(c.take);
  $('lm-collect-btn').hidden = !!c.collecting;
  $('lm-take').disabled = !!(c.take && c.take.state === 'waiting');
  $('lm-modes').innerHTML = modeCard(c, 'day') + modeCard(c, 'night');
  $('lm-now').innerHTML = c.now ? landCell(c.now) : '';
  const enough = c.frames.day >= 20 || c.frames.night >= 20, built = !!(c.modes.day || c.modes.night), ch = changesOf(c);
  const pend = (d.pending || {})[c.camera];
  const note = $('lm-changes');
  note.className = `ds-note${(ch.length || (!built && enough)) ? ' warn' : ''}`;
  note.innerHTML = busy ? '<b>Updating…</b> the cameras keep running; the new memory is used as soon as it is ready.'
    : pend ? `Updates by itself in ${pend.in_s} s — ${escapeHtml(pend.reason)}`
    : !enough ? 'Collect pictures first: at least 20 of day or of night (3 days of pictures is best).'
    : !built ? 'Not built yet: press <b>Update memory now</b>.'
    : ch.length ? `<b>Changes not in the memory yet</b> — ${escapeHtml(ch.join(' · '))}. Press <b>Update memory now</b>.`
    : '✓ The memory is up to date with the pictures.';
  const up = $('lm-update');
  up.disabled = busy || !enough;
  up.classList.toggle('primary', !busy && enough && (!built || ch.length > 0));
  up.textContent = busy ? 'Updating…' : '⟳ Update memory now';
  const pre = $('lm-job');
  pre.hidden = !job;
  if (job) {
    const atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
    pre.textContent = [`${job.action} · ${job.status}${job.error ? ' — ' + job.error : ''}`, ...job.lines].join('\n');
    if (atEnd) pre.scrollTop = pre.scrollHeight;
    if (LM.wasBusy && !busy) lmLoad(true);                     // finished: the badges change
  }
  LM.wasBusy = busy;
}

/* ─── 2 · the pictures (gallery) ─── */
async function lmLoad(reset) {
  if (!LM.cam) return;
  if (reset) { LM.items = []; LM.sel.clear(); $('lm-grid').innerHTML = '<div class="empty">loading…</div>'; }
  const ticket = LM.ticket = (LM.ticket || 0) + 1;            // a newer load (filter clicked meanwhile) wins
  let d;
  try { d = await apiGet(`/api/ds/landing/frames?camera=${encodeURIComponent(LM.cam)}&mode=${LM.mode}&show=${LM.show}&offset=${LM.items.length}&limit=60`); }
  catch (e) { if (ticket === LM.ticket) $('lm-grid').innerHTML = `<div class="empty">${escapeHtml(e.message)}</div>`; return; }
  if (ticket !== LM.ticket) return;
  LM.items.push(...d.frames); LM.total = d.total;
  const k = d.counts || {};
  document.querySelector('#lm-show [data-show=""]').textContent = `All (${k.all ?? 0})`;
  document.querySelector('#lm-show [data-show="memory"]').textContent = `In the memory (${k.memory ?? 0})`;
  document.querySelector('#lm-show [data-show="new"]').textContent = `Not in it yet (${k.new ?? 0})`;
  $('lm-count').textContent = `${d.day.toLocaleString()} day · ${d.night.toLocaleString()} night`;
  const url = (f, full) => `/api/ds/landing/frame?camera=${encodeURIComponent(LM.cam)}&id=${encodeURIComponent(f.id)}${full ? '&full=1' : ''}`;
  $('lm-grid').innerHTML = LM.items.length ? LM.items.map(f => {
    const u = USE[f.use] || USE.null;
    return `<div class="fr-item${LM.sel.has(f.id) ? ' sel' : ''}" data-id="${escapeHtml(f.id)}">
      <a href="${url(f, true)}" target="_blank" rel="noopener" title="See it whole"><img loading="lazy" src="${url(f)}" alt=""></a>
      <label class="fr-cap"><input type="checkbox"${LM.sel.has(f.id) ? ' checked' : ''}> ${escapeHtml(frTs(f.ts))}<span class="spacer"></span>
        <span class="tag ${f.mode === 'night' ? 'dept' : 'warn'}">${f.mode}</span></label>
      <div class="lm-use"><span class="tag ${u[1]}" data-use="${f.use || 'none'}">${u[0]}</span> <span class="muted">${escapeHtml(f.source)}</span></div></div>`;
  }).join('') : `<div class="empty">${LM.show === 'new' ? 'Nothing waiting: every picture is in the memory.' : LM.show === 'memory' ? 'No memory yet.' : 'No pictures yet — collect them or take one now.'}</div>`;
  $('lm-more').hidden = LM.items.length >= LM.total;
  lmSel();
}
function lmSel() {
  const n = LM.sel.size;
  $('lm-remove').disabled = !n; $('lm-none').hidden = !n;
  $('lm-remove').textContent = n ? `Remove selected (${n})` : 'Remove selected';
}
async function lmRemove() {
  const n = LM.sel.size;
  if (!n || !confirm(`Remove ${n} picture(s) of ${LM.cam}? They are deleted from the Jetson. Then press Update memory now so the memory forgets them.`)) return;
  try {
    const r = await apiPost('/api/ds/landing/frames/remove', { camera: LM.cam, ids: [...LM.sel] });
    toast(`${r.removed} picture(s) removed${r.update_needed ? ' — press Update memory now' : ''}`);
  } catch (e) { toast(e.message); return; }
  await lmLoad(true); loadLanding();
}

/* ─── 1 · collecting and taking pictures ─── */
function openCollect() {
  const f = $('nf-form').elements, cams = (S.land || []).map(c => c.camera);
  $('nf-cams').innerHTML = cams.map(c => `<label><input type="checkbox" name="cam" value="${escapeHtml(c)}"${c === LM.cam ? ' checked' : ''}> ${escapeHtml(c)}</label>`).join('');
  $('nf-every').innerHTML = [60, 120, 180, 300, 600].map(n => `<option value="${n}"${n === 180 ? ' selected' : ''}>${n / 60} min${n === 180 ? ' (recommended)' : ''}</option>`).join('');
  f.minutes.value = '4320'; $('nf-msg').textContent = ''; $('nf-msg').className = 'form-result';
  nfSum(); $('nf-modal').hidden = false;
}
function nfSum() {
  const f = $('nf-form').elements, n = Math.round(Number(f.minutes.value) / (Number(f.every_s.value) / 60));
  $('nf-sum').innerHTML = `About <b>${n.toLocaleString()} pictures</b> per camera (roughly half day, half night), ~${Math.max(1, Math.round(n * 0.45 / 1024))} GB on the Jetson. ` +
    'Keep the pipeline running and the camera where it is. When it ends the memory is updated by itself; you can stop it early.';
}
async function startCollect(e) {
  e.preventDefault();
  const f = $('nf-form').elements, cams = [...$('nf-cams').querySelectorAll('input:checked')].map(x => x.value);
  if (!cams.length) { msg('nf-msg', 'Choose at least one camera', false); return; }
  try {
    await apiPost('/api/captures', { kind: 'normal', cameras: cams, minutes: Number(f.minutes.value), every_s: Number(f.every_s.value), name: 'Landing memory' });
    $('nf-modal').hidden = true; toast(`Collecting pictures of ${cams.join(', ')}`);
  } catch (err) { msg('nf-msg', err.message, false); return; }
  loadLanding();
}
async function stopCollect(id) {
  if (!confirm('Stop collecting pictures now? The memory is then updated from the pictures taken so far.')) return;
  try { await apiPost(`/api/captures/${encodeURIComponent(id)}/stop`, {}); toast('Collection stopped'); } catch (e) { toast(e.message); }
  loadLanding();
}
async function takeNow() {
  const cam = LM.cam;
  try { await apiPost('/api/ds/landing/take', { camera: cam }); toast(`Taking a picture of ${cam}…`); } catch (e) { toast(e.message); return; }
  loadLanding();
  const t0 = Date.now(), poll = setInterval(async () => {
    let t; try { t = await apiGet(`/api/ds/landing/take?camera=${encodeURIComponent(cam)}`); } catch (_) { return; }
    if (t.state !== 'waiting' || Date.now() - t0 > 120000) {
      clearInterval(poll); loadLanding(); lmLoad(true);
      toast(t.state === 'taken' ? `Picture of ${cam} taken (${t.mode}) — press Update memory now to use it` : `No picture of ${cam}: a person or object stayed in a landing zone, or the camera is offline`);
    }
  }, 2000);
}

/* ─── 3 · update the memory ─── */
async function updateMemory() {
  const c = (S.land || []).find(x => x.camera === LM.cam);
  if (!c || !confirm(`Update the landing memory of ${LM.cam} now from its ${c.frames.day} day + ${c.frames.night} night pictures?\nA few minutes; the cameras keep running and the new memory is used at once.`)) return;
  try { await apiPost('/api/ds/landing/build', { camera: LM.cam }); toast(`Updating the memory of ${LM.cam}…`); } catch (e) { toast(e.message); }
  loadLanding();
}

document.addEventListener('DOMContentLoaded', () => {
  $('lm-cam').addEventListener('change', (e) => { LM.cam = e.target.value; loadLanding(true); });
  $('lm-collect-btn').addEventListener('click', openCollect);
  $('lm-take').addEventListener('click', takeNow);
  $('lm-update').addEventListener('click', updateMemory);
  $('lm-collect').addEventListener('click', (e) => { const a = e.target.closest('[data-stopcol]'); if (a) { e.preventDefault(); stopCollect(a.dataset.stopcol); } });
  $('nf-form').addEventListener('submit', startCollect);
  $('nf-form').addEventListener('change', nfSum);
  $('nf-modal').querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', () => { $('nf-modal').hidden = true; }));
  $('lm-show').addEventListener('click', (e) => { const b = e.target.closest('[data-show]'); if (!b) return;
    LM.show = b.dataset.show; document.querySelectorAll('#lm-show button').forEach(x => x.classList.toggle('active', x === b)); lmLoad(true); });
  $('lm-mode').addEventListener('click', (e) => { const b = e.target.closest('[data-mode]'); if (!b) return;
    LM.mode = b.dataset.mode; document.querySelectorAll('#lm-mode button').forEach(x => x.classList.toggle('active', x === b)); lmLoad(true); });
  $('lm-grid').addEventListener('change', (e) => {
    const it = e.target.closest('.fr-item'); if (!it) return;
    if (e.target.checked) LM.sel.add(it.dataset.id); else LM.sel.delete(it.dataset.id);
    it.classList.toggle('sel', e.target.checked); lmSel();
  });
  $('lm-all').addEventListener('click', () => { LM.items.forEach(f => LM.sel.add(f.id));
    document.querySelectorAll('#lm-grid .fr-item').forEach(x => { x.classList.add('sel'); x.querySelector('input').checked = true; }); lmSel(); });
  $('lm-none').addEventListener('click', () => { LM.sel.clear();
    document.querySelectorAll('#lm-grid .fr-item').forEach(x => { x.classList.remove('sel'); x.querySelector('input').checked = false; }); lmSel(); });
  $('lm-more').addEventListener('click', () => lmLoad(false));
  $('lm-remove').addEventListener('click', lmRemove);
});
