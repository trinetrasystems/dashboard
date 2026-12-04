/* ────────────────────────────────────────────────────────────────────────────
 * GPIO / RELAY PAGE (5 Dec 2026, Trinetra team only) — relay outputs on the Jetson's 40-pin header: a siren, buzzer or
 * light on a relay module switches ON when an alert comes. Plain words, big controls (the team hands it over on site).
 *   /api/gpio                    the settings, the helper's status (per pin ON / OFF, locked or not), the header
 *   PUT  /api/gpio               which alerts · how long · unlock the pins now
 *   PUT  /api/gpio/pins/N        name · use for alerts · relay type        DELETE: stop using the pin
 *   POST /api/gpio/pins/N/switch {on} · /test · /api/gpio/test-alerts · /api/gpio/off-all
 * The pins are driven by the host helper (host/gpio/perimeter-gpio.py); research: ~/Trinetra/plans/GPIO_RELAY_PLAN.md
 * ──────────────────────────────────────────────────────────────────────────── */
const $ = (id) => document.getElementById(id);
const G = { d: null, filter: null, sel: null, keys: '', timer: null, busy: 0 };
const pinPager = pager('pin-pager', () => drawPins(true), 10);

const cfg = () => G.d.config;
const st = () => G.d.status || {};
const pst = (n) => (st().pins || {})[n] || {};
const used = (n) => !!cfg().pins[n];
const pcfg = (n) => cfg().pins[n] || { label: '', alerts: false, relay: 'high' };
const isBest = (n) => G.d.best.includes(Number(n));
const allPins = () => Object.keys(G.d.pins).map(Number).sort((a, b) => a - b).map(String);
const alertPins = () => allPins().filter(n => pcfg(n).alerts);
const agentUp = () => !!st().agent && !st().chip_error;
const mins = (s) => s >= 90 ? `${Math.round(s / 60)} min` : `${Math.max(1, Math.round(s))} s`;
const WHY = { manual: 'switched on by hand', alert: 'switched on by an alert', test: 'test' };

async function load() {
  try { G.d = await apiGet('/api/gpio'); } catch (e) { $('gp-status').innerHTML = `<span class="tag bad">${escapeHtml(e.message)}</span>`; return; }
  if (G.filter === null) setFilter(allPins().some(used) ? 'used' : 'best', false);
  draw();
}

function draw() {
  drawStatus();
  drawPinmux();
  drawSettings();
  drawHeader();
  drawPins();
}

/* ─── top: helper running? ─── */
function drawStatus() {
  const s = st(), nAlert = alertPins().length, nOn = allPins().filter(n => pst(n).on).length;
  const alertOn = allPins().some(n => pst(n).on && pst(n).why === 'alert');
  let html;
  if (!s.agent) {
    html = `<span class="tag bad big">${icon('alert', 'inline')}Relay helper is not running on the Jetson</span>
      <span class="gp-hint">${s.agent_age_s != null ? `Last heard ${mins(s.agent_age_s)} ago.` : 'Not installed on this Jetson.'}
      Alerts still work — only the relay pins do not switch. Trinetra team: install it with the perimeter skill (install step 6d)
      or <code>sudo bash host/gpio/setup.sh</code> on the Jetson.</span>`;
  } else if (s.chip_error) {
    html = `<span class="tag bad big">${icon('alert', 'inline')}The helper cannot reach the pins</span><span class="gp-hint">${escapeHtml(s.chip_error)}</span>`;
  } else {
    html = `<span class="tag ok big">${icon('check', 'inline')}Relay helper running</span>
      <span class="gp-fact"><b>${nAlert}</b> ${nAlert === 1 ? 'pin' : 'pins'} used for alerts</span>
      <span class="gp-fact"><b>${nOn}</b> ON now</span>
      ${alertOn ? `<span class="tag bad big">${icon('bell', 'inline')}Alert pins ON — ${cfg().mode === 'ack' ? 'until someone presses Ack' : 'for a short time'}</span>` : ''}
      ${s.backend === 'fake' ? '<span class="tag warn">test mode — no real pins</span>' : ''}`;
  }
  if ($('gp-status').__h !== html) { $('gp-status').innerHTML = html; $('gp-status').__h = html; }
}

/* ─── JetPack 6: the pins start locked (inputs) until the pinmux is set ─── */
function drawPinmux() {
  const s = st(), box = $('gp-pinmux');
  if (!s.agent || s.chip_error) { box.hidden = true; box.__h = ''; return; }
  const look = allPins().some(used) ? allPins().filter(used) : G.d.best.map(String);
  const needs = look.filter(n => pst(n).pinmux === 'needs');
  const unknown = look.filter(n => pst(n).pinmux === 'unknown');
  const cmdPins = (needs.length ? needs : look).join(' ');
  const cmd = `sudo bash /usr/local/lib/trinetra/gpio-pinmux.sh --apply ${cmdPins}`;
  const sw = `<label class="as-switch gp-unlock"><input type="checkbox" id="unlock" ${cfg().unlock ? 'checked' : ''} ${s.unlock_allowed || cfg().unlock ? '' : 'disabled'}><span class="as-track"></span>
      <span><b>Unlock the pins now</b><small>no restart · the helper does it again after every restart of the Jetson${s.unlock_allowed ? '' : ` · not possible here: ${escapeHtml(s.unlock_why_not || '')}`}</small></span></label>`;
  let html = '';
  if (needs.length) {
    html = `<div class="gp-pm-head">${icon('lock')}<div><b>${needs.length === 1 ? 'Pin' : 'Pins'} ${needs.join(', ')} ${needs.length === 1 ? 'is' : 'are'} still locked.</b>
        The Jetson (JetPack 6) starts every header pin as an input, so switching ON here does not reach the relay yet.</div></div>
      <ol class="gp-pm-steps">
        <li><b>For good (recommended)</b> — needs one restart of the Jetson, so ask the client first. On the Jetson run:
          <div class="gp-cmd"><code id="pm-cmd">${escapeHtml(cmd)}</code><button class="btn sm" id="pm-copy" type="button">${icon('copy')}Copy</button></div>
          then restart the Jetson. Every pin in the command can drive a relay from then on.</li>
        <li><b>For now, without a restart</b>: ${sw}</li>
      </ol>`;
  } else if (cfg().unlock) {
    html = `<div class="gp-pm-head">${icon('info')}<div>The helper unlocks the pins at every start (a stop-gap). For good, run
      <code>${escapeHtml(`sudo bash /usr/local/lib/trinetra/gpio-pinmux.sh --apply ${look.join(' ')}`)}</code> on the Jetson and restart it, then switch this off.</div></div>${sw}`;
  } else if (unknown.length && s.backend !== 'fake') {
    html = `<div class="gp-pm-head">${icon('info')}<div>The helper could not read whether the pins are unlocked. If a relay does not click on Test,
      the pins need the pinmux: <code>${escapeHtml(cmd)}</code> on the Jetson, then restart it.</div></div>`;
  }
  box.hidden = !html;
  box.classList.toggle('calm', !needs.length);
  if (box.__h !== html) {
    box.innerHTML = html; box.__h = html;
    $('unlock')?.addEventListener('change', (e) => saveSettings({ unlock: e.target.checked }, e.target));
    $('pm-copy')?.addEventListener('click', async () => toast(await copyToClipboard($('pm-cmd').textContent) ? 'Copied' : 'Could not copy'));
  }
}

/* ─── when an alert comes ─── */
function drawSettings() {
  const c = cfg();
  document.querySelectorAll('#set-which button').forEach(b => { b.classList.toggle('active', b.dataset.v === c.which); b.setAttribute('aria-checked', b.dataset.v === c.which); });
  document.querySelectorAll('#set-mode button').forEach(b => { b.classList.toggle('active', b.dataset.v === c.mode); b.setAttribute('aria-checked', b.dataset.v === c.mode); });
  $('set-ack-wrap').hidden = c.mode !== 'ack';
  $('set-sec-wrap').hidden = c.mode !== 'seconds';
  if (document.activeElement !== $('set-ack-max')) $('set-ack-max').value = c.ack_max_min;
  if (document.activeElement !== $('set-seconds')) $('set-seconds').value = c.seconds;
  const n = alertPins().length;
  $('test-alerts').disabled = !n;
  $('test-alerts').title = n ? `Pins ${alertPins().join(', ')} ON for 3 seconds` : 'Switch on “Use for alerts” on a pin first';
}

async function saveSettings(patch, el) {
  if (el) el.disabled = true;
  try { G.d = await apiPut('/api/gpio', patch); toast('Saved'); }
  catch (e) { toast(e.message); }
  finally { if (el) el.disabled = false; draw(); }
}

/* ─── the 40-pin header, drawn: odd pins on the left, even on the right ─── */
function drawHeader() {
  const H = G.d.header, row = (a, b) => {
    const cell = (p, side) => {
      const n = String(p.n), gp = p.kind === 'gpio', s = pst(n), c = pcfg(n);
      const cls = ['gp-hp', `k-${p.kind === 'i2c' || p.kind === 'uart' ? 'sys' : p.kind}`];
      if (gp && isBest(n)) cls.push('best');
      if (gp && s.on) cls.push('on');
      if (G.sel === n) cls.push('sel');
      const name = gp ? (c.label || p.text) : p.text;
      const txt = `<span class="gp-ht ${gp && c.label ? 'named' : ''}">${gp && c.alerts ? icon('bell', 'inline') : ''}${escapeHtml(name)}</span>`;
      const dot = gp ? `<button type="button" class="${cls.join(' ')}" data-pin="${n}" aria-label="Pin ${n} ${escapeHtml(name)}">${n}</button>`
                     : `<span class="${cls.join(' ')}" title="${escapeHtml(p.text)}">${n}</span>`;
      return side === 'l' ? `${txt}${dot}` : `${dot}${txt}`;
    };
    return `<div class="gp-hrow">${cell(a, 'l')}${cell(b, 'r')}</div>`;
  };
  let html = '';
  for (let i = 0; i < 40; i += 2) html += row(H[i], H[i + 1]);
  if ($('gp-header').__h !== html) { $('gp-header').innerHTML = html; $('gp-header').__h = html; }
}

function selectPin(n) {
  G.sel = n;
  const list = filtered();
  if (!list.includes(n)) { setFilter('all', false); }
  const idx = filtered().indexOf(n);
  pinPager.go(Math.floor(idx / pinPager.size) + 1);
  drawHeader();
  const r = $(`pin-row-${n}`);
  if (r) r.scrollIntoView({ block: 'nearest', behavior: 'smooth' });          // (no focus: a phone would open its keyboard)
}

/* ─── the pins list ─── */
function setFilter(f, redraw = true) {
  G.filter = f;
  document.querySelectorAll('#pin-filter button').forEach(b => b.classList.toggle('active', b.dataset.f === f));
  pinPager.reset();
  if (redraw) drawPins(true);
}
function filtered() {
  const all = allPins();
  if (G.filter === 'used') return all.filter(used);
  if (G.filter === 'best') return G.d.best.map(String).concat(all.filter(n => used(n) && !isBest(n)));
  return all;
}

function rowHtml(n) {
  const p = G.d.pins[n];
  return `<div class="gp-row" id="pin-row-${n}" data-pin="${n}">
    <div class="gp-id"><span class="gp-dot" aria-hidden="true"></span>
      <div><div class="gp-pin">Pin ${n}${isBest(n) ? ' <span class="tag dept">best</span>' : ''}</div>
        <small>${escapeHtml(p.line)} · line ${p.offset} · ${escapeHtml(p.use)}</small></div></div>
    <label class="gp-namebox"><span class="sr-only">Name of pin ${n}</span>
      <input class="gp-label" maxlength="40" placeholder="Name it, e.g. Siren at the gate" autocomplete="off"></label>
    <button type="button" class="gp-power" aria-pressed="false"><span class="gp-power-knob"></span><span class="gp-power-text">OFF</span></button>
    <label class="as-switch sm gp-alerts"><input type="checkbox"><span class="as-track"></span><span><b>Use for alerts</b></span></label>
    <label class="gp-relaybox"><span class="sr-only">Relay type</span><select class="gp-relay">
      <option value="high">Relay: turns on with HIGH (most)</option><option value="low">Relay: turns on with LOW</option></select></label>
    <button type="button" class="btn gp-test">${icon('zap')}Test 3 s</button>
    <div class="gp-notes"></div>
  </div>`;
}

function drawPins(force = false) {
  if (!G.d) return;
  const rows = pinPager.slice(filtered());
  const keys = G.filter + '|' + rows.join(',');
  const box = $('gp-list');
  $('pins-sub').textContent = { used: 'the pins you use', best: 'the plain GPIO pins — the best for a relay', all: 'every pin that can switch a relay' }[G.filter];
  if (!rows.length) {
    const h = G.filter === 'used' ? '<div class="gp-empty">No pin in use yet — pick one under “Best for a relay”, name it and switch on “Use for alerts”.</div>'
                                  : '<div class="gp-empty">No pins.</div>';
    if (box.__h !== h) { box.innerHTML = h; box.__h = h; G.keys = ''; }
    return;
  }
  if (force || keys !== G.keys) { box.innerHTML = rows.map(rowHtml).join(''); box.__h = ''; G.keys = keys; }
  rows.forEach(updateRow);
}

function updateRow(n) {
  const r = $(`pin-row-${n}`); if (!r) return;
  const s = pst(n), c = pcfg(n), up = agentUp();
  r.classList.toggle('on', !!s.on);
  r.classList.toggle('used', used(n));
  r.classList.toggle('sel', G.sel === n);
  const dot = r.querySelector('.gp-dot');
  dot.className = 'gp-dot ' + (s.error ? 'err' : s.on ? 'on' : '');
  dot.title = s.error ? 'problem' : s.on ? 'ON' : 'OFF';
  const lab = r.querySelector('.gp-label');
  if (document.activeElement !== lab && lab.value !== c.label) lab.value = c.label;
  const pw = r.querySelector('.gp-power');
  pw.classList.toggle('on', !!s.on);
  pw.setAttribute('aria-pressed', s.on ? 'true' : 'false');
  pw.setAttribute('aria-label', `Pin ${n}: ${s.on ? 'ON — switch OFF' : 'OFF — switch ON'}`);
  pw.querySelector('.gp-power-text').textContent = s.on ? 'ON' : 'OFF';
  pw.disabled = !up || G.busy > 0;
  r.querySelector('.gp-alerts input').checked = !!c.alerts;
  const sel = r.querySelector('.gp-relay');
  if (document.activeElement !== sel) sel.value = c.relay;
  r.querySelector('.gp-test').disabled = !up;
  // the plain-words notes under the row
  const notes = [];
  if (s.on) notes.push(`<span class="tag ok">${icon('zap', 'inline')}ON · ${WHY[s.why] || 'on'}${s.until ? ` · switches off by itself in ${mins(s.until - Date.now() / 1000)}` : ''}</span>`);
  if (s.error) notes.push(`<span class="tag bad">${escapeHtml(s.error)}</span>`);
  if (s.pinmux === 'needs') notes.push(used(n) ? `<span class="tag warn">${icon('lock', 'inline')}Locked — switching does not reach the relay yet (see the top)</span>`
                                                : `<span class="muted">${icon('lock', 'inline')}locked for now</span>`);
  if (s.unlocked) notes.push('<span class="muted">unlocked by the helper</span>');
  // the level the pin has while the Jetson starts (before the helper drives it): a relay of the wrong type clicks on then
  const clash = (s.rest === 'high' && c.relay === 'high') || (s.rest === 'low' && c.relay === 'low');
  if (clash && used(n)) notes.push(s.rest === 'high'
    ? '<span class="tag warn">Rests HIGH while the Jetson starts: a HIGH relay here would click on at every restart — choose a LOW relay, or pin 33, 32 or 15</span>'
    : '<span class="tag warn">Rests LOW while the Jetson starts: a LOW relay here would click on at every restart — choose a HIGH relay, or pin 29, 31 or 7</span>');
  else if (s.rest === 'high' || s.rest === 'low') notes.push(`<span class="muted">rests ${s.rest.toUpperCase()} while the Jetson starts — ${clash ? `for a ${s.rest === 'high' ? 'LOW' : 'HIGH'} relay` : 'good for this relay'}</span>`);
  if (used(n)) notes.push('<button type="button" class="linkish gp-forget">Stop using this pin</button>');
  const h = notes.join('');
  const nb = r.querySelector('.gp-notes');
  if (nb.__h !== h) { nb.innerHTML = h; nb.__h = h; }
}

async function pinCall(n, fn, el) {
  G.busy++;
  if (el) el.disabled = true;
  try { G.d = await fn(); }
  catch (e) { toast(e.message); }
  finally { G.busy--; if (el) el.disabled = false; draw(); }
}

/* ─── events ─── */
function wire() {
  document.querySelectorAll('#set-which button').forEach(b => b.addEventListener('click', () => { if (b.dataset.v !== cfg().which) saveSettings({ which: b.dataset.v }); }));
  document.querySelectorAll('#set-mode button').forEach(b => b.addEventListener('click', () => { if (b.dataset.v !== cfg().mode) saveSettings({ mode: b.dataset.v }); }));
  const num = (id, key, lo, hi, what) => $(id).addEventListener('change', (e) => {
    const v = Number(e.target.value);
    if (!Number.isInteger(v) || v < lo || v > hi) { toast(`${what}: ${lo} to ${hi}`); e.target.value = cfg()[key]; return; }
    saveSettings({ [key]: v });
  });
  num('set-ack-max', 'ack_max_min', 1, 30, 'Minutes');
  num('set-seconds', 'seconds', 5, 300, 'Seconds');
  $('test-alerts').addEventListener('click', (e) => pinCall(null, async () => { const d = await apiPost('/api/gpio/test-alerts', {}); toast(`Pins ${alertPins().join(', ')} ON for 3 seconds`); return d; }, e.currentTarget));
  $('off-all').addEventListener('click', (e) => pinCall(null, async () => { const d = await apiPost('/api/gpio/off-all', {}); toast('Every pin OFF'); return d; }, e.currentTarget));
  document.querySelectorAll('#pin-filter button').forEach(b => b.addEventListener('click', () => setFilter(b.dataset.f)));
  $('gp-header').addEventListener('click', (e) => { const b = e.target.closest('button[data-pin]'); if (b) selectPin(b.dataset.pin); });
  const list = $('gp-list');
  list.addEventListener('click', (e) => {
    const r = e.target.closest('.gp-row'); if (!r) return;
    const n = r.dataset.pin;
    if (e.target.closest('.gp-power')) {
      const on = !pst(n).on;
      pinCall(n, () => apiPost(`/api/gpio/pins/${n}/switch`, { on }), e.target.closest('.gp-power'));
    } else if (e.target.closest('.gp-test')) {
      pinCall(n, async () => { const d = await apiPost(`/api/gpio/pins/${n}/test`, {}); toast(`Pin ${n} ON for 3 seconds`); return d; }, e.target.closest('.gp-test'));
    } else if (e.target.closest('.gp-forget')) {
      if (confirm(`Stop using pin ${n}? It is switched OFF and its name and alert setting are removed.`))
        pinCall(n, () => apiDelete(`/api/gpio/pins/${n}`));
    }
  });
  list.addEventListener('change', (e) => {
    const r = e.target.closest('.gp-row'); if (!r) return;
    const n = r.dataset.pin;
    if (e.target.matches('.gp-label')) {
      if (e.target.value.trim() === pcfg(n).label) return;
      pinCall(n, async () => { const d = await apiPut(`/api/gpio/pins/${n}`, { label: e.target.value }); toast('Name saved'); return d; });
    } else if (e.target.matches('.gp-alerts input')) {
      pinCall(n, async () => { const d = await apiPut(`/api/gpio/pins/${n}`, { alerts: e.target.checked }); toast(e.target.checked ? `Pin ${n} switches on with alerts` : `Pin ${n} no longer used for alerts`); return d; }, e.target);
    } else if (e.target.matches('.gp-relay')) {
      pinCall(n, () => apiPut(`/api/gpio/pins/${n}`, { relay: e.target.value }), e.target);
    }
  });
  list.addEventListener('keydown', (e) => { if (e.key === 'Enter' && e.target.matches('.gp-label')) e.target.blur(); });
}

onReady(() => {
  wire();
  load();
  G.timer = setInterval(() => { if (!document.hidden && !G.busy) load(); }, 2000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
});
