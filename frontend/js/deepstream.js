/* ────────────────────────────────────────────────────────────────────────────
 * DEEPSTREAM — the perimeter pipeline (Trinetra team): Pipeline (start / stop / engine / settings / log),
 * Cameras (RTSP or a test video, connection test), Perimeter zones (drawn on the camera's picture) and Live view.
 * Zones are fractions of the frame; the outside-side rule below is the same as backend/pipeline/zones.py.
 * ──────────────────────────────────────────────────────────────────────────── */
const $ = (id) => document.getElementById(id);
const S = { tab: 'pipeline', cfg: null, status: null, logKind: 'pipeline', editing: null, zcam: null };

/* ─── helpers ─── */
const maskUri = (u) => String(u || '').replace(/\/\/([^:@/]+):([^@/]+)@/, '//$1:•••••@');
const hhmm = (iso) => { if (!iso) return ''; const d = new Date(iso); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };
function msg(id, text, ok) { const el = $(id); el.className = `form-result ${ok ? 'good' : 'bad'}`; el.textContent = text; }

/* ════════ tabs ════════ */
function showTab(t) {
  S.tab = t;
  document.querySelectorAll('#ds-tabs button').forEach(b => b.classList.toggle('active', b.dataset.tab === t));
  ['pipeline', 'cameras', 'zones', 'live'].forEach(x => { $(`tab-${x}`).hidden = x !== t; });
  history.replaceState(null, '', `#${t}${t === 'zones' && S.zcam ? '=' + S.zcam : ''}`);
  if (t === 'zones') openZones(S.zcam);
  if (t === 'live') renderLive();
  if (t === 'pipeline') loadLog();
}

/* ════════ pipeline ════════ */
/* throw detection of one camera (pipeline state): throws this run, motion time per frame, frames dropped when behind */
function throwCell(t) {
  if (!t) return '<span class="muted">—</span>';
  if (!t.watching) return '<span class="tag warn">No band / line</span>';
  const sub = [`${t.ms_median ?? '?'} ms/frame`, t.dropped ? `<span style="color:var(--red)">${t.dropped} dropped</span>` : ''].filter(Boolean).join(' · ');
  return `<span class="tag ${t.throws ? 'bad' : 'on_desk'}">${t.throws} throw${t.throws === 1 ? '' : 's'}</span><div class="who-sub">${sub}</div>`;
}

/* landing detection of one camera (the landing worker's state): what it does now, new objects, alerts */
const SIDE = { inside: 'inside', outside: 'outside' };
function landCell(l) {
  if (!l) return '<span class="muted">—</span>';
  const st = l.status || '';
  if (st !== 'watching' && !st.startsWith('paused') && !st.startsWith('scene')) return `<span class="tag warn" title="${escapeHtml(st)}">${escapeHtml(st.split(' (')[0].split(':')[0])}</span>`;
  const sub = [l.mode ? (l.mode === 'night' ? 'night memory' : 'day memory') : '', l.ms_median != null ? `${l.ms_median} ms/check` : '',
               l.learnt ? `${l.learnt} false alarm(s) learnt` : ''].filter(Boolean).join(' · ');
  const n = (l.landed || 0) + (l.unattended || 0);
  return `<span class="tag ${n ? 'bad' : 'on_desk'}">${st === 'watching' ? 'Watching' : escapeHtml(st.split(' (')[0].split(':')[0])}${n ? ` · ${n} alert${n === 1 ? '' : 's'}` : ''}</span><div class="who-sub">${escapeHtml(sub)}</div>`;
}
const DIR_TEXT = { both: 'in + out', in: 'in only', out: 'out only' };

async function loadLanding() {
  let d;
  try { d = await apiGet('/api/ds/landing'); } catch (_) { return; }
  const busy = d.job && d.job.status === 'running';
  const memo = (m, mode) => !m ? '<span class="muted">not built</span>'
    : `<span class="tag ${m.fits ? 'on_desk' : m.covered && m.covered.length ? 'warn' : 'bad'}">${m.fits ? 'Ready' : m.covered && m.covered.length ? 'Partly ready' : 'Zones changed'}</span>
       ${m.missing && m.missing.length ? `<div class="who-sub">watching ${escapeHtml(m.covered.join(', ') || 'none')} · <b>${escapeHtml(m.missing.join(', '))}</b> not in it yet</div>` : ''}
       <div class="who-sub">${m.images} frames · built ${escapeHtml(fmtBuilt(m.built))}${m.objects_found_pct != null ? ` · test objects found ${m.objects_found_pct}%` : ''}${m.false_alarms_learnt ? ` · ${m.false_alarms_learnt} false alarm(s) learnt` : ''}</div>
       ${m.new ? `<div class="who-sub">${m.new} newer frame(s) not in it yet</div>` : ''}`;
  S.land = d.cameras;
  $('land-body').innerHTML = d.cameras.length ? d.cameras.map(c => {
    const enough = c.frames.day >= 20 || c.frames.night >= 20, col = c.collecting, cam = escapeHtml(c.camera);
    return `<tr data-cam="${cam}"><td><div class="who-name">${cam}</div>${c.enabled ? '' : '<div class="who-sub">off</div>'}<div class="land-now">${landCell(c.now)}</div></td>
      <td>${c.zones.map(z => `<div>${escapeHtml(z.name)} <span class="muted">${z.side ? SIDE[z.side] : 'no perimeter line'}</span></div>`).join('')}<div class="who-sub">${c.tiles} tiles</div></td>
      <td class="nf-cell">${nfQuality(c, 'day')}${nfQuality(c, 'night')}${col ? collectCell(col) : ''}${takeCell(c.take)}</td>
      <td class="land-memo">${memo(c.modes.day)}</td><td class="land-memo">${memo(c.modes.night)}</td>
      <td class="land-acts"><div class="land-acts-in">${(d.pending || {})[c.camera] ? `<div class="who-sub" data-pending="${cam}">builds by itself in ${d.pending[c.camera].in_s} s — ${escapeHtml(d.pending[c.camera].reason)}</div>` : ''}
        ${col ? '' : `<button class="btn sm${enough ? '' : ' primary'}" data-collect="${cam}" title="The pipeline takes one picture every few minutes for days, by itself">Collect normal frames</button>`}
        <button class="btn sm" data-take="${cam}"${c.take && c.take.state === 'waiting' ? ' disabled' : ''} title="One picture now (when nobody is in a landing zone)">Take one now</button>
        <button class="btn sm ghost" data-frames="${cam}"${c.frames.day + c.frames.night ? '' : ' disabled'} title="See every normal frame; remove the ones that are not normal">See frames</button>
        <button class="btn sm${enough && !c.modes.day && !c.modes.night ? ' primary' : ''}" data-land="${cam}"${busy || !enough ? ' disabled' : ''}
        title="${enough ? 'Build the day and night memory from the Normal frames now (a few minutes; the pipeline keeps running)' : 'Collect normal frames first: at least 20 of day or of night'}">Build landing memory</button></div></td></tr>`;
  }).join('') : '<tr><td colspan="6" class="empty">No camera has a landing zone — draw one on the Perimeter zones tab (Landing zone).</td></tr>';
  const j = d.job, pre = $('land-job');
  $('land-job-head').hidden = pre.hidden = !j;
  if (j) {
    $('land-job-title').textContent = `${j.action} · ${j.status}${j.error ? ' — ' + j.error : ''}`;
    const atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
    pre.textContent = j.lines.join('\n'); if (atEnd) pre.scrollTop = pre.scrollHeight;
  }
}
/* Normal frames of one mode: count, how long they are spread over, and whether that is enough */
const fmtHours = (h) => h >= 48 ? `${Math.round(h / 24)} days` : h >= 1 ? `${Math.round(h)} h` : `${Math.round(h * 60)} min`;
function nfQuality(c, mode) {
  const n = c.frames[mode], h = (c.span_h || {})[mode] || 0, name = mode === 'day' ? 'Day' : 'Night';
  let tag = 'bad', text = n ? `${20 - n} more needed` : 'none yet';
  if (n >= 20) { tag = 'warn'; text = 'enough to start'; }
  if (n >= 20 && h < 20) { tag = 'warn'; text = `only ${fmtHours(h)} of light: collect longer`; }
  else if (n >= 100) { tag = 'on_desk'; text = 'good'; }
  return `<div class="nf-line"><span class="mono"><b>${name}</b> ${n.toLocaleString()}</span>${n > 1 ? `<span class="muted">over ${fmtHours(h)}</span>` : ''}
    <span class="tag ${tag}" data-q="${mode}">${escapeHtml(text)}</span></div>`;
}
function collectCell(col) {
  if (col.state === 'scheduled') return `<div class="who-sub">collection starts ${escapeHtml(fmtBuilt(col.start))}</div>`;
  const total = (new Date(col.end) - new Date(col.start)) / 1000, left = Math.max(0, (new Date(col.end) - Date.now()) / 1000);
  const p = total ? Math.round(100 * (total - left) / total) : 0;
  return `<div class="nf-line" style="margin-top:6px"><span class="tag on_desk" data-collecting><span class="rec-live"></span>Collecting</span>
      <span class="muted">until ${escapeHtml(fmtBuilt(col.end))} · one every ${col.every_s / 60} min</span></div>
    <div class="bar" style="margin:4px 0"><span class="good" style="width:${p}%"></span></div>
    <div class="who-sub">${col.kept} taken${col.skipped ? ` · ${col.skipped} turn(s) skipped (something in a landing zone)` : ''}${S.status && !S.status.running ? ' · <span style="color:var(--red)">the pipeline is not running: nothing is taken</span>' : ''}
      · <a href="#" data-stopcol="${escapeHtml(col.id)}">Stop</a></div>`;
}
function takeCell(t) {
  if (!t) return '';
  const age = (Date.now() - new Date(t.asked)) / 1000;
  if (t.state === 'waiting') return '<div class="who-sub" data-take-state="waiting">Taking a picture… (when nobody is in a landing zone)</div>';
  if (age > 600) return '';
  if (t.state === 'taken') return `<div class="who-sub" data-take-state="taken" style="color:var(--green)">✓ Picture taken (${escapeHtml(t.mode || '')})</div>`;
  return '<div class="who-sub" data-take-state="not" style="color:var(--red)">✗ No picture: a person or object stayed in a landing zone for 90 s, or the camera is offline — try again in a few minutes</div>';
}

/* Collect normal frames: a Normal-frames recording of the chosen cameras (the Recordings page shows it too) */
function openCollect(cam) {
  const f = $('nf-form').elements, cams = (S.land || []).map(c => c.camera);
  $('nf-cams').innerHTML = cams.map(c => `<label><input type="checkbox" name="cam" value="${escapeHtml(c)}"${c === cam ? ' checked' : ''}> ${escapeHtml(c)}</label>`).join('');
  $('nf-every').innerHTML = (S.nfEvery || [60, 120, 180, 300, 600]).map(n => `<option value="${n}"${n === 180 ? ' selected' : ''}>${n / 60} min${n === 180 ? ' (recommended)' : ''}</option>`).join('');
  f.minutes.value = '4320'; $('nf-msg').textContent = ''; $('nf-msg').className = 'form-result';
  nfSum(); $('nf-modal').hidden = false;
}
function nfSum() {
  const f = $('nf-form').elements, n = Math.round(Number(f.minutes.value) / (Number(f.every_s.value) / 60));
  $('nf-sum').innerHTML = `About <b>${n.toLocaleString()} pictures</b> per camera (roughly half day, half night), ~${Math.max(1, Math.round(n * 0.45 / 1024))} GB. ` +
    'Keep the pipeline running and the camera where it is. You can stop it early: the memory is then built from what was taken.';
}
async function startCollect(e) {
  e.preventDefault();
  const f = $('nf-form').elements, cams = [...$('nf-cams').querySelectorAll('input:checked')].map(x => x.value);
  if (!cams.length) { msg('nf-msg', 'Choose at least one camera', false); return; }
  try {
    await apiPost('/api/captures', { kind: 'normal', cameras: cams, minutes: Number(f.minutes.value), every_s: Number(f.every_s.value),
                                     name: 'Landing memory' });
    $('nf-modal').hidden = true; toast(`Collecting normal frames of ${cams.join(', ')}`);
  } catch (err) { msg('nf-msg', err.message, false); return; }
  loadLanding();
}
async function stopCollect(id) {
  if (!confirm('Stop collecting normal frames now? The memory is then built from the frames taken so far.')) return;
  try { await apiPost(`/api/captures/${encodeURIComponent(id)}/stop`, {}); toast('Collection stopped'); } catch (e) { toast(e.message); }
  loadLanding();
}
async function takeNow(cam) {
  try { await apiPost('/api/ds/landing/take', { camera: cam }); toast(`Taking a picture of ${cam}…`); } catch (e) { toast(e.message); return; }
  loadLanding();
  const t0 = Date.now(), poll = setInterval(async () => {          // quicker than the card's 5 s while it waits
    let t; try { t = await apiGet(`/api/ds/landing/take?camera=${encodeURIComponent(cam)}`); } catch (_) { return; }
    if (t.state !== 'waiting' || Date.now() - t0 > 120000) {
      clearInterval(poll); loadLanding();
      toast(t.state === 'taken' ? `Picture of ${cam} taken (${t.mode})` : `No picture of ${cam}: a person or object stayed in a landing zone, or the camera is offline`);
    }
  }, 2000);
}

/* See frames: every Normal frame of a camera, newest first; tick and Remove the ones that are not normal */
const FR = { cam: null, mode: '', items: [], total: 0, sel: new Set() };
async function openFrames(cam) {
  Object.assign(FR, { cam, mode: '', items: [], total: 0, sel: new Set() });
  document.querySelectorAll('#fr-mode button').forEach(b => b.classList.toggle('active', !b.dataset.mode));
  $('fr-title').textContent = `Normal frames — ${cam}`;
  $('fr-modal').hidden = false; await frLoad(true);
}
const frTs = (ts) => `${Number(ts.slice(6, 8))} ${new Date(2000, Number(ts.slice(4, 6)) - 1, 1).toLocaleString('en-GB', { month: 'short' })} ${ts.slice(9, 11)}:${ts.slice(11, 13)}`;
async function frLoad(reset) {
  if (reset) { FR.items = []; $('fr-grid').innerHTML = '<div class="empty">loading…</div>'; }
  let d; try { d = await apiGet(`/api/ds/landing/frames?camera=${encodeURIComponent(FR.cam)}&mode=${FR.mode}&offset=${FR.items.length}&limit=60`); }
  catch (e) { $('fr-grid').innerHTML = `<div class="empty">${escapeHtml(e.message)}</div>`; return; }
  FR.items.push(...d.frames); FR.total = d.total;
  $('fr-count').textContent = `${d.day.toLocaleString()} day · ${d.night.toLocaleString()} night${FR.mode ? ` · showing ${FR.mode}` : ''}`;
  const url = (f, full) => `/api/ds/landing/frame?camera=${encodeURIComponent(FR.cam)}&id=${encodeURIComponent(f.id)}${full ? '&full=1' : ''}`;
  $('fr-grid').innerHTML = FR.items.length ? FR.items.map(f => `<div class="fr-item${FR.sel.has(f.id) ? ' sel' : ''}" data-id="${escapeHtml(f.id)}">
      <a href="${url(f, true)}" target="_blank" rel="noopener"><img loading="lazy" src="${url(f)}" alt=""></a>
      <label class="fr-cap"><input type="checkbox"${FR.sel.has(f.id) ? ' checked' : ''}> ${escapeHtml(frTs(f.ts))}<span class="spacer"></span>
        <span class="tag ${f.mode === 'night' ? 'dept' : 'warn'}">${f.mode}</span></label>
      <div class="who-sub" style="padding:0 8px 6px">${escapeHtml(f.source)}</div></div>`).join('')
    : '<div class="empty">No normal frames yet.</div>';
  $('fr-more').hidden = FR.items.length >= FR.total;
  frSel();
}
function frSel() {
  $('fr-remove').disabled = !FR.sel.size; $('fr-none').hidden = !FR.sel.size;
  $('fr-remove').textContent = FR.sel.size ? `Remove selected (${FR.sel.size})` : 'Remove selected';
}
async function frRemove() {
  const n = FR.sel.size;
  if (!n || !confirm(`Remove ${n} normal frame(s) of ${FR.cam}? They are deleted; the landing memory is built again without them by itself.`)) return;
  try {
    const r = await apiPost('/api/ds/landing/frames/remove', { camera: FR.cam, ids: [...FR.sel] });
    toast(`${r.removed} frame(s) removed${r.rebuild ? ' — the memory is built again in a minute' : ''}`);
  } catch (e) { toast(e.message); return; }
  FR.sel.clear(); await frLoad(true); loadLanding();
}

const fmtBuilt = (iso) => { if (!iso) return ''; const d = new Date(iso); return `${d.getDate()} ${d.toLocaleString('en-GB', { month: 'short' })} ${hhmm(iso)}`; };
async function buildLanding(cam) {
  if (!confirm(`Build the landing memory of ${cam} from its Normal frames now? A few minutes per mode (day, night); the pipeline keeps running.`)) return;
  try { await apiPost('/api/ds/landing/build', { camera: cam }); toast(`Building the landing memory of ${cam}…`); } catch (e) { toast(e.message); }
  loadLanding();
}

async function loadStatus() {
  try { S.status = await apiGet('/api/ds/status'); } catch (e) { return; }
  const st = S.status, job = st.job, busy = job && job.status === 'running';
  if (S.cfg && $('cam-checklist')) renderChecklist();
  $('ds-unavailable').hidden = st.available;
  const dot = $('ds-dot'), on = (st.state.streams || []).filter(s => s.online).length;
  let text, sub = '', cls = '';
  if (busy) { cls = 'busy'; text = { start: 'Starting…', stop: 'Stopping…', 'build engine': 'Building the engine…' }[job.action] || 'Working…';
              sub = (job.lines.slice(-1)[0] || '').replace(/^\d\d:\d\d:\d\d /, ''); }
  else if (st.running) { cls = 'run'; text = 'Running'; sub = `since ${hhmm(st.state.started)} · ${on} of ${(st.state.streams || []).length} camera(s) delivering frames · ${st.model || ''}`; }
  else if (st.intent) { cls = 'busy'; text = 'Restarting…'; sub = `stopped (${st.exit_reason || 'dashboard restart'}); started again automatically within a minute`; }
  else { cls = st.exit_reason && !['stop', 'eos'].includes(st.exit_reason) ? 'bad' : ''; text = 'Stopped';
         sub = st.exit_reason && !['stop', 'eos'].includes(st.exit_reason) ? `last run ended: ${st.exit_reason} — see the log` : 'not running'; }
  dot.className = `ds-dot ${cls}`; $('ds-state').textContent = text; $('ds-state-sub').textContent = sub;
  $('ds-start').textContent = st.running ? '↻ Restart' : '▶ Start';
  $('ds-start').disabled = busy || !st.available; $('ds-build').disabled = busy || !st.available;
  $('ds-stop').disabled = !(st.running || busy || st.intent);
  const e = st.engine, note = $('ds-engine-note');
  note.className = 'ds-note';
  if (!st.cameras) { note.className = 'ds-note warn'; note.textContent = 'No camera switched on yet: add one on the Cameras tab, then draw its zones.'; }
  else if (!st.model) { note.className = 'ds-note warn'; note.textContent = 'No detector model found (data folder ds/models: <name>.onnx + <name>.labels.txt).'; }
  else if (e && e.ready) note.textContent = `Engine ready: ${st.model} for up to ${e.size} camera(s).`;
  else if (e) note.textContent = `Start builds the TensorRT engine of ${st.model} for ${e.size} camera(s) first — one time, about ${e.minutes} min.`;
  const missing = (S.cfg?.streams || []).filter(s => s.enabled && !st.zones_drawn.includes(s.name)).map(s => s.name);
  if (st.cameras && missing.length) { note.className = 'ds-note warn'; note.textContent += ` No zones drawn for ${missing.join(', ')}: nothing is reported from ${missing.length > 1 ? 'them' : 'it'} (Perimeter zones tab).`; }
  if ((st.throw_no_band || []).length) { note.className = 'ds-note warn'; note.textContent += ` Throw detection is on for ${st.throw_no_band.join(', ')} but no throw band is drawn (Perimeter zones tab → Throw band).`; }
  const rows = st.state.streams || [];
  $('ds-streams').innerHTML = rows.length ? rows.map(s => `<tr>
      <td class="who-name">${escapeHtml(s.name)}<div class="who-sub">${escapeHtml(s.type)}${s.reconnects ? ` · ${s.reconnects} reconnects` : ''}</div></td>
      <td>${s.online ? '<span class="tag on_desk">Online</span>' : `<span class="tag bad">Offline</span>${s.reachable === false ? ' <span class="muted">not reachable</span>' : ''}`}</td>
      <td class="mono">${s.fps ?? 0}${s.throw ? `<div class="who-sub">throw: every frame${s.online && s.fps && s.fps < 20 ? ' · <span style="color:var(--red)">low fps</span>' : ''}</div>` : ''}</td>
      <td>${s.mode ? `<span class="tag ${s.mode === 'night' ? 'dept' : 'warn'}">${s.mode === 'night' ? 'Night' : 'Day'}</span><div class="who-sub">colour ${s.saturation ?? '?'}</div>` : '<span class="muted">—</span>'}</td>
      <td>${throwCell(s.throw_stats)}${s.throw ? `<div class="who-sub">${DIR_TEXT[s.throw_dir || 'both']}</div>` : ''}</td>
      <td>${landCell(s.landing)}</td>
      <td>${Object.entries(s.images || {}).map(([c, n]) => `<span class="tag">${escapeHtml(c)} ${n}</span>`).join('') || '<span class="muted">none</span>'}</td></tr>`).join('')
    : `<tr><td colspan="7" class="empty">${st.running ? 'starting…' : 'not running'}</td></tr>`;
  if (job) { $('ds-job-title').textContent = `${job.action} · ${job.status}${job.error ? ' — ' + job.error : ''}`;
             const pre = $('ds-job'), atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
             pre.textContent = job.lines.join('\n'); if (atEnd) pre.scrollTop = pre.scrollHeight; }
  const h = st.health || {};
  $('ds-health').innerHTML = `<dt>Memory free</dt><dd>${h.mem_available_gb ?? '?'} of ${h.mem_total_gb ?? '?'} GB</dd>
    <dt>Temperature</dt><dd>${h.temp_c ?? '?'} °C</dd><dt>Disk free</dt><dd>${h.free_disk_gb ?? '?'} GB</dd>
    <dt>Images saved</dt><dd>${st.state.images_paused_low_disk ? '<span style="color:var(--red)">paused (disk low)</span>' : 'yes'}</dd>`;
  $('ds-updated').textContent = `updated ${new Date().toLocaleTimeString('en-GB')}`;
}

async function action(what) {
  if (what === 'stop' && !confirm('Stop the perimeter pipeline? No breach or outside alerts until it is started again.')) return;
  try { await apiPost(`/api/ds/${what}`, {}); toast(what === 'start' ? 'Starting the pipeline…' : what === 'stop' ? 'Stopping…' : 'Building the engine…'); }
  catch (e) { toast(e.message); }
  loadStatus();
}

async function loadLog() {
  try {
    const d = await apiGet(`/api/ds/log?kind=${S.logKind}&lines=300`);
    const pre = $('ds-log'), atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
    pre.textContent = d.text; $('ds-log-file').textContent = d.file || '';
    if (atEnd) pre.scrollTop = pre.scrollHeight;
  } catch (_) { }
}

function fillSettings() {
  const c = S.cfg, f = $('ds-settings').elements;
  $('ds-model').innerHTML = c.models.map(m => `<option value="${escapeHtml(m.name)}">${escapeHtml(m.name)} — ${m.kind}${m.engines.length ? ` · engines for ${m.engines.join(', ')}` : ''}</option>`).join('')
    || '<option value="">no model found</option>';
  f.model.value = c.model || (c.models[0]?.name || '');
  const m = c.models.find(x => x.name === f.model.value);
  $('ds-model-help').textContent = m ? `classes: ${m.labels.join(', ')}${m.kind === 'built-in' ? ' — stand-in until the perimeter model is ready' : ''}` : '';
  f.threshold.value = c.threshold; f.save_every_s.value = c.save_every_s; f.frame_skip.value = c.frame_skip; f.loop_files.checked = c.loop_files;
  f.nightly_restart.value = c.nightly_restart || '';
  f.night_saturation_max.value = c.night_saturation_max ?? 12; f.mode_hysteresis_s.value = c.mode_hysteresis_s ?? 30;
  f.detect_every.value = c.detect_every ?? 1;
  renderClasses(m, c.classes || []);
}
function renderClasses(m, keep) {
  const labels = m ? m.labels : [];
  $('ds-classes').innerHTML = labels.map(l => `<label class="rec-cam"><input type="checkbox" value="${escapeHtml(l)}"${keep.includes(l) ? ' checked' : ''}>
    <span class="rec-cam-text"><span>${escapeHtml(l)}</span></span></label>`).join('') || '<span class="muted">no model</span>';
  $('ds-classes-hint').textContent = labels.length ? (keep.length ? `${keep.length} of ${labels.length}` : `all ${labels.length}`) : '';
}
const keptClasses = () => [...$('ds-classes').querySelectorAll('input:checked')].map(i => i.value);

async function saveConfig(patch, msgId) {
  try {
    const out = await apiPut('/api/ds/config', { ...S.cfg, ...patch });
    S.cfg = out;
    if (msgId) msg(msgId, out.restart_needed ? 'Saved — restart the pipeline to use it.' : 'Saved.', true);
    return out;
  } catch (e) { if (msgId) msg(msgId, e.message, false); throw e; }
}

/* ════════ cameras ════════ */
const camPager = pager('cam-pager', () => renderCameras());     // the Workplace Analytics pager

function renderCameras() {
  const st = S.cfg.streams, drawn = S.status?.zones_drawn || [];
  $('cam-count').textContent = st.length;
  const rows = camPager.slice(st.map((s, i) => [s, i]));          // the index in the full list: Edit / Remove / Draw
  $('cam-body').innerHTML = st.length ? rows.map(([s, i]) => `<tr class="${s.enabled ? '' : 'off'}">
      <td class="who-name">${escapeHtml(s.name)}</td>
      <td class="url-cell" title="${escapeHtml(maskUri(s.uri))}">${escapeHtml(maskUri(s.uri))}</td>
      <td class="mono">${s.uri.startsWith('file://') ? 'file' : s.transport.toUpperCase()}</td>
      <td>${s.enabled ? '<span class="tag on_desk">On</span>' : '<span class="tag">Off</span>'}</td>
      <td>${s.throw ? `<span class="tag warn">Every frame</span><div class="who-sub">thrown ${DIR_TEXT[s.throw_dir || 'both']}</div>${(S.status?.throw_no_band || []).includes(s.name) ? '<div class="who-sub" style="color:var(--red)">no throw band drawn</div>' : ''}` : '<span class="muted">off</span>'}</td>
      <td>${drawn.includes(s.name) ? '<span class="tag on_desk">Drawn</span>' : '<span class="tag bad">Not drawn</span>'}</td>
      <td class="row-actions"><button class="btn sm" data-draw="${i}">Draw zones</button>
        <button class="btn sm" data-edit="${i}">Edit</button><button class="btn sm danger-ghost" data-del="${i}">Remove</button></td></tr>`).join('')
    : '<tr><td colspan="7" class="empty">No cameras yet — press “+ Add camera” (top right).</td></tr>';
  renderChecklist();
}

/* Add / edit a camera in 4 steps: name · how to connect (camera details → the RTSP link is built; or the link; or a test
   video) · Test connection (the picture, or what is wrong in plain words) · what it watches. Saved → the next steps. */
const BRANDS = {      // the RTSP path of each brand: channel (1…), main / sub stream
  hikvision: (ch, main) => `/Streaming/Channels/${ch}0${main ? 1 : 2}`,
  dahua: (ch, main) => `/cam/realmonitor?channel=${ch}&subtype=${main ? 0 : 1}`,
  uniview: (ch, main) => `/unicast/c${ch}/s${main ? 0 : 1}/live`,
};
const camHow = () => document.querySelector('#cam-how .active')?.dataset.how || 'easy';
function setHow(how) {
  document.querySelectorAll('#cam-how button').forEach(b => b.classList.toggle('active', b.dataset.how === how));
  $('cam-easy').hidden = how !== 'easy'; $('cam-link').hidden = how !== 'link'; $('cam-file').hidden = how !== 'file';
  camBuilt(); camResult(null);
}
function camBuilt() {        // the link from the camera's details (user + password encoded: @ # : / in a password work)
  const f = $('cam-form').elements, brand = f.brand.value, other = brand === 'other';
  $('cam-other').hidden = !other; $('cam-ch-row').hidden = f.via.value !== 'nvr';
  const ip = f.ip.value.trim(), user = f.user.value.trim();
  if (other || !ip) { $('cam-built').textContent = other ? 'choose "I have the RTSP link" above' : 'fill in the IP address'; return ''; }
  const ch = f.via.value === 'nvr' ? Math.max(1, Number(f.channel.value) || 1) : 1, port = Number(f.port.value) || 554;
  const auth = user ? `${encodeURIComponent(user)}${f.pass.value ? ':' + encodeURIComponent(f.pass.value) : ''}@` : '';
  const uri = `rtsp://${auth}${ip}:${port}${BRANDS[brand](ch, f.stream.value === 'main')}`;
  $('cam-built').textContent = maskUri(uri);
  return uri;
}
function camUri() {
  const how = camHow(), f = $('cam-form').elements;
  return how === 'easy' ? camBuilt() : how === 'link' ? f.uri.value.trim() : $('cam-sample').value;
}
function parseUri(uri) {      // an existing camera's link → the easy fields, when it is one of the known brands
  const m = /^rtsp:\/\/(?:([^:@/]*)(?::([^@/]*))?@)?([^:/?]+)(?::(\d+))?(\/.*)$/.exec(uri || '');
  if (!m) return null;
  const path = m[5]; let brand, ch, main, x;
  if ((x = /^\/Streaming\/Channels\/(\d+)0([12])$/i.exec(path))) { brand = 'hikvision'; ch = +x[1]; main = x[2] === '1'; }
  else if ((x = /^\/cam\/realmonitor\?channel=(\d+)&subtype=([01])$/.exec(path))) { brand = 'dahua'; ch = +x[1]; main = x[2] === '0'; }
  else if ((x = /^\/unicast\/c(\d+)\/s([01])\/live$/.exec(path))) { brand = 'uniview'; ch = +x[1]; main = x[2] === '0'; }
  else return null;
  const dec = (v) => { try { return decodeURIComponent(v || ''); } catch (_) { return v || ''; } };
  return { brand, ch, main, user: dec(m[1]), pass: dec(m[2]), ip: m[3], port: m[4] || '554' };
}

function openCam(i) {
  S.editing = i;
  const f = $('cam-form').elements, s = i == null ? null : S.cfg.streams[i];
  $('cam-form').reset(); $('cam-msg').textContent = ''; $('cam-msg').className = 'form-result';
  $('cam-steps').hidden = false; $('cam-next').hidden = true;
  $('cam-title').textContent = s ? `Edit ${s.name}` : 'Add camera';
  f.name.value = s?.name || ''; f.transport.value = s?.transport || 'tcp'; f.enabled.checked = s ? s.enabled : true;
  f.throw.checked = !!s?.throw; f.throw_dir.value = s?.throw_dir || 'both';
  $('cam-dir-row').hidden = !f.throw.checked;
  $('cam-sample').innerHTML = '<option value="">— choose a video —</option>' + (S.cfg.sample_videos || []).map(v => `<option value="file://${escapeHtml(v)}">${escapeHtml(v.split('/').pop())}</option>`).join('');
  let how = 'easy';
  if (s) {
    const p = parseUri(s.uri);
    if (p) {
      f.brand.value = p.brand; f.ip.value = p.ip; f.user.value = p.user; f.pass.value = p.pass; f.port.value = p.port;
      f.via.value = p.ch > 1 ? 'nvr' : 'cam'; f.channel.value = p.ch; f.stream.value = p.main ? 'main' : 'sub';
    } else if (s.uri.startsWith('file://')) { how = 'file'; $('cam-sample').value = s.uri; }
    else { how = 'link'; f.uri.value = s.uri; }
  } else { f.user.value = 'admin'; }
  f.pass.type = 'password'; $('cam-pw-eye').textContent = 'Show';
  setHow(how);
  $('cam-modal').hidden = false; f.name.focus();
}
const closeCam = () => { $('cam-modal').hidden = true; };

/* GStreamer's words → what to do */
function camAdvice(err) {
  const e = String(err || '');
  if (/unauthori[sz]ed|\b401\b|forbidden|\b403\b/i.test(e)) return ['Wrong username or password.', 'Use the camera\'s (or NVR\'s) login — the one for its web page. Passwords are case-sensitive.'];
  if (/no supported authentication/i.test(e)) return ['The camera refused this link.', 'Check the username and password, then the stream: the brand, the NVR channel number and Main / Sub.'];
  if (/not found|404|no such stream|bad request|400|454/i.test(e)) return ['The camera answered, but this stream does not exist.', 'Check the brand, the NVR channel number and Main / Sub stream; another brand: use its RTSP link from the manual.'];
  if (/could not (open|connect)|connection refused|resource|timed? ?out|no answer|no video within|no frame within|unreachable|host/i.test(e))
    return ['The camera could not be reached from the Jetson.', 'Check the IP address (open it in a browser on the same network), that the camera is powered and plugged into the cameras\' switch, and the RTSP port (554).'];
  if (/file|no such file/i.test(e)) return ['The video file could not be read.', 'Choose another test video.'];
  return ['No video from this address.', e];
}
function camResult(state, html) {
  const el = $('cam-result');
  el.className = `cam-result${state ? ' ' + state : ''}`;
  el.innerHTML = html || '<span class="muted">Press Test connection: you see the camera\'s picture here (about 10–20 s).</span>';
}
async function testCam() {
  const f = $('cam-form').elements, uri = camUri();
  if (!uri) { camResult('bad', '<div class="cam-r-title">Fill in step 2 first</div>' + (camHow() === 'easy' ? '<div>The IP address is needed.</div>' : '')); return; }
  camResult('', '<span class="muted">Connecting to the camera and getting a picture… (up to 20 s)</span>');
  $('cam-test').disabled = true;
  try {
    const r = await apiPost('/api/ds/probe', { uri, transport: f.transport.value, picture: true });
    if (!r.ok) {
      const [what, todo] = camAdvice(r.error);
      camResult('bad', `<div class="cam-r-title">✗ ${escapeHtml(what)}</div><div>${escapeHtml(todo)}</div><div class="who-sub">(${escapeHtml(r.error || '')})</div>`);
      return;
    }
    const notes = [];
    if (r.fps && r.fps < 25 && f.throw.checked) notes.push(`Only ${r.fps} fps: throw detection needs 25 or more — raise the frame rate on the camera's web page (Video settings).`);
    if (r.width && r.width < 1920) notes.push(`${r.width}×${r.height}: use the Main stream (1920×1080 or more) for the landing zones and small thrown objects.`);
    if (r.codec && !/H\.26[45]/.test(r.codec)) notes.push(`${r.codec}: set the camera to H.264 or H.265.`);
    camResult(notes.length ? '' : 'good', `<div class="cam-r-title">✓ Connected — ${r.width}×${r.height} · ${escapeHtml(r.codec || '')}${r.fps ? ` · ${r.fps} fps` : ''}</div>
      ${notes.length ? `<ul>${notes.map(n => `<li>${escapeHtml(n)}</li>`).join('')}</ul>` : '<div>All good. Check below that the picture is the right camera.</div>'}
      ${r.image ? `<img src="${r.image}" alt="the camera's picture">` : ''}`);
  } catch (e) { camResult('bad', `<div class="cam-r-title">✗ ${escapeHtml(e.message)}</div>`); }
  finally { $('cam-test').disabled = false; }
}

async function saveCam(ev) {
  ev.preventDefault();
  const f = $('cam-form').elements, name = f.name.value.trim(), uri = camUri();
  if (!/^[A-Za-z0-9-]{1,40}$/.test(name)) { msg('cam-msg', 'Step 1: a name of letters, numbers and dashes (no spaces), e.g. north-wall', false); f.name.focus(); return; }
  if (!uri) { msg('cam-msg', camHow() === 'easy' ? 'Step 2: fill in the IP address' : camHow() === 'link' ? 'Step 2: paste the RTSP link' : 'Step 2: choose a test video', false); return; }
  if (camHow() === 'link' && !/^rtsps?:\/\/\S+$/.test(uri)) { msg('cam-msg', 'Step 2: the link starts with rtsp://', false); return; }
  const cam = { name, uri, transport: f.transport.value, enabled: f.enabled.checked, throw: f.throw.checked, throw_dir: f.throw_dir.value || 'both' };
  const streams = S.cfg.streams.slice(), isNew = S.editing == null;
  if (isNew) streams.push(cam); else streams[S.editing] = cam;
  let out;
  try { out = await saveConfig({ streams }); } catch (e) { msg('cam-msg', e.message, false); return; }
  renderCameras(); fillZoneCams(); loadStatus();
  const drawn = (S.status?.zones_drawn || []).includes(name);
  if (!isNew && drawn) { closeCam(); toast(out.restart_needed && S.status?.running ? `${name} saved — restart the pipeline to use it` : `${name} saved`); return; }
  S.zcam = name;
  $('cam-next-name').textContent = name;
  const run = !!S.status?.running, need = !run || out.restart_needed;
  $('cam-next-restart').hidden = $('cam-next-restart-btn').hidden = !need;
  $('cam-next-restart').innerHTML = run ? '<b>Restart the pipeline</b> so it starts watching this camera.'
    : '<b>Start the pipeline</b> so it starts watching (the very first start may build the detector first — shown on the Pipeline tab).';
  $('cam-next-restart-btn').textContent = run ? '↻ Restart the pipeline' : '▶ Start the pipeline';
  $('cam-next-land').hidden = !cam.throw;
  $('cam-steps').hidden = true; $('cam-next').hidden = false;
}
async function restartFromCam() {
  try { await apiPost('/api/ds/start', {}); toast('Restarting the pipeline…'); } catch (e) { toast(e.message); }
  $('cam-next-restart-btn').hidden = true; loadStatus();
}

/* Cameras tab: the set-up steps, ticked as they are done */
function renderChecklist() {
  const st = S.cfg?.streams || [], drawn = S.status?.zones_drawn || [], on = st.filter(s => s.enabled);
  const steps = [
    ['Add a camera', st.length > 0],
    ['Draw its zones', on.length > 0 && on.every(s => drawn.includes(s.name))],
    ['Start the pipeline', !!S.status?.running],
    ['Landing: collect normal frames (Pipeline tab)', (S.land || []).length > 0 && (S.land || []).every(c => c.modes.day || c.modes.night || c.collecting)],
  ];
  const first = steps.findIndex(x => !x[1]);
  $('cam-checklist').innerHTML = `<b>Setting up a camera:</b><ol>${steps.map(([t, done], k) =>
    `<li class="${done ? 'ok' : k === first ? 'now' : 'todo'}">${done ? '✓' : k + 1 + '.'} ${escapeHtml(t)}${k === first ? ' ← next' : ''}</li>`).join('')}</ol>`;
}

async function removeCam(i) {
  const s = S.cfg.streams[i];
  if (!confirm(`Remove the camera ${s.name}? Its zones are removed too.`)) return;
  try { await saveConfig({ streams: S.cfg.streams.filter((_, k) => k !== i) }); renderCameras(); fillZoneCams(); loadStatus(); toast(`${s.name} removed`); }
  catch (e) { toast(e.message); }
}

/* ════════ perimeter zones (js/zone-editor.js) ════════ */
let ZE = null;
function fillZoneCams() { if (ZE) ZE.setCameras(S.cfg.streams.map(s => s.name), S.zcam); }
function openZones(cam) { if (!ZE) return; ZE.setCameras(S.cfg.streams.map(s => s.name), cam || S.zcam); ZE.open(ZE.camera); S.zcam = ZE.camera; }

/* ════════ live view ════════ */
function renderLive() {
  const cams = (S.cfg?.streams || []).filter(s => s.enabled), running = S.status?.running;
  $('live-grid').innerHTML = cams.length ? cams.map(s => `<div class="live-cell">
      ${running ? `<img data-live="${escapeHtml(s.name)}" alt="${escapeHtml(s.name)}">` : '<div class="live-off">pipeline stopped — start it on the Pipeline tab</div>'}
      <div class="live-cap"><b>${escapeHtml(s.name)}</b><span class="muted" data-cap="${escapeHtml(s.name)}"></span></div></div>`).join('')
    : '<div class="card-hint">No camera switched on.</div>';
  refreshLive();
}
function refreshLive() {
  if (S.tab !== 'live') return;
  const streams = S.status?.state?.streams || [];
  document.querySelectorAll('[data-live]').forEach(img => {
    const cam = img.dataset.live, n = new Image();
    n.onload = () => { img.src = n.src; };
    n.onerror = () => { img.removeAttribute('src'); };
    n.src = `/api/ds/live/${encodeURIComponent(cam)}?t=${Date.now()}`;
    const st = streams.find(s => s.name === cam), cap = document.querySelector(`[data-cap="${CSS.escape(cam)}"]`);
    if (cap) cap.textContent = st ? `${st.online ? 'online' : 'OFFLINE'} · ${st.fps} fps` : '';
  });
}

/* ════════ start ════════ */
onReady(async () => {
  try { S.cfg = await apiGet('/api/ds/config'); } catch (e) { return; }
  fillSettings(); renderCameras(); fillZoneCams();
  await loadStatus(); renderCameras();
  document.querySelectorAll('#ds-tabs button').forEach(b => b.addEventListener('click', () => showTab(b.dataset.tab)));
  $('ds-start').addEventListener('click', () => action('start'));
  $('ds-stop').addEventListener('click', () => action('stop'));
  $('ds-build').addEventListener('click', () => action('build'));
  document.querySelectorAll('#ds-log-kind button').forEach(b => b.addEventListener('click', () => {
    S.logKind = b.dataset.kind; document.querySelectorAll('#ds-log-kind button').forEach(x => x.classList.toggle('active', x === b)); loadLog(); }));
  $('ds-model').addEventListener('change', () => { const m = S.cfg.models.find(x => x.name === $('ds-model').value);
    $('ds-model-help').textContent = m ? `classes: ${m.labels.join(', ')}` : ''; renderClasses(m, []); });
  $('ds-classes').addEventListener('change', () => { const m = S.cfg.models.find(x => x.name === $('ds-model').value);
    const k = keptClasses(); $('ds-classes-hint').textContent = m ? (k.length ? `${k.length} of ${m.labels.length}` : `all ${m.labels.length}`) : ''; });
  $('ds-settings').addEventListener('submit', async (e) => {
    e.preventDefault(); const f = e.target.elements;
    try { await saveConfig({ model: f.model.value, threshold: Number(f.threshold.value), save_every_s: Number(f.save_every_s.value),
                             frame_skip: Number(f.frame_skip.value), loop_files: f.loop_files.checked, nightly_restart: f.nightly_restart.value,
                             classes: keptClasses(), night_saturation_max: Number(f.night_saturation_max.value),
                             mode_hysteresis_s: Number(f.mode_hysteresis_s.value), detect_every: Number(f.detect_every.value) }, 'ds-settings-msg'); fillSettings(); loadStatus(); } catch (_) { }
  });
  // cameras
  $('cam-add').addEventListener('click', () => openCam(null));
  $('cam-body').addEventListener('click', (e) => {
    const b = e.target.closest('[data-edit],[data-del],[data-draw]'); if (!b) return;
    if (b.dataset.edit) openCam(Number(b.dataset.edit));
    else if (b.dataset.del) removeCam(Number(b.dataset.del));
    else { S.zcam = S.cfg.streams[Number(b.dataset.draw)].name; fillZoneCams(); showTab('zones'); }
  });
  $('cam-how').addEventListener('click', (e) => { const b = e.target.closest('[data-how]'); if (b) setHow(b.dataset.how); });
  ['brand', 'ip', 'user', 'pass', 'via', 'channel', 'stream', 'port'].forEach(n => $('cam-form').elements[n].addEventListener('input', camBuilt));
  ['brand', 'via', 'stream'].forEach(n => $('cam-form').elements[n].addEventListener('change', camBuilt));
  $('cam-pw-eye').addEventListener('click', () => { const p = $('cam-form').elements.pass; p.type = p.type === 'password' ? 'text' : 'password'; $('cam-pw-eye').textContent = p.type === 'password' ? 'Show' : 'Hide'; });
  $('cam-next-draw').addEventListener('click', () => { closeCam(); fillZoneCams(); showTab('zones'); });
  $('cam-next-restart-btn').addEventListener('click', restartFromCam);
  $('cam-form').elements.throw.addEventListener('change', (e) => { $('cam-dir-row').hidden = !e.target.checked; });
  $('land-body').addEventListener('click', (e) => {
    const b = e.target.closest('[data-land],[data-collect],[data-take],[data-frames],[data-stopcol]'); if (!b) return;
    e.preventDefault();
    if (b.dataset.land) buildLanding(b.dataset.land);
    else if (b.dataset.collect) openCollect(b.dataset.collect);
    else if (b.dataset.take) takeNow(b.dataset.take);
    else if (b.dataset.frames) openFrames(b.dataset.frames);
    else stopCollect(b.dataset.stopcol);
  });
  $('nf-form').addEventListener('submit', startCollect);
  $('nf-form').addEventListener('change', nfSum);
  $('nf-modal').querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', () => { $('nf-modal').hidden = true; }));
  $('fr-modal').querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', () => { $('fr-modal').hidden = true; }));
  $('fr-mode').addEventListener('click', (e) => {
    const b = e.target.closest('button'); if (!b) return;
    document.querySelectorAll('#fr-mode button').forEach(x => x.classList.toggle('active', x === b));
    FR.mode = b.dataset.mode; frLoad(true);
  });
  $('fr-grid').addEventListener('change', (e) => {
    const it = e.target.closest('.fr-item'); if (!it) return;
    if (e.target.checked) FR.sel.add(it.dataset.id); else FR.sel.delete(it.dataset.id);
    it.classList.toggle('sel', e.target.checked); frSel();
  });
  $('fr-more').addEventListener('click', () => frLoad(false));
  $('fr-none').addEventListener('click', () => { FR.sel.clear(); frLoad(true); });
  $('fr-remove').addEventListener('click', frRemove);
  $('cam-test').addEventListener('click', testCam);
  $('cam-form').addEventListener('submit', saveCam);
  $('cam-modal').querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', closeCam));
  // zones: the shared editor (team: the DeepStream zone API)
  ZE = ZoneEditor(document.getElementById('zone-editor'), {
    team: true,                                         // the Trinetra team: near-wall, throw band, landing zone too
    zoneUrl: (cam) => `/api/ds/zones/${encodeURIComponent(cam)}`,
    frameUrl: (cam, refresh) => `/api/ds/frame/${encodeURIComponent(cam)}?refresh=${refresh ? 1 : 0}`,
    onSaved: () => loadStatus(),
  });
  fillZoneCams();
  // timers: status every 3 s, log every 5 s (Pipeline tab), live frames every 2 s (Live tab)
  setInterval(loadStatus, 3000);
  setInterval(() => { if (S.tab === 'pipeline') loadLog(); }, 5000);
  loadLanding(); setInterval(() => { if (S.tab === 'pipeline') loadLanding(); }, 5000);
  setInterval(refreshLive, 2000);
  const fromHash = () => {                              // #zones=<camera> (links, the Draw button) and back / forward
    const h = location.hash.slice(1).split('=');
    if (h[1]) { S.zcam = decodeURIComponent(h[1]); fillZoneCams(); }
    showTab(['pipeline', 'cameras', 'zones', 'live'].includes(h[0]) ? h[0] : 'pipeline');
  };
  window.addEventListener('hashchange', fromHash);
  fromHash();
});
