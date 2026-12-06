/* ────────────────────────────────────────────────────────────────────────────
 * ALERTS — the alert settings (6 Dec 2026, the user: the alert log moved to Logs & Charts; this page only says what
 * is alerted, made very plain): each built-in alert as a card — On / Off, a few time choices, last alert, "Saved".
 * Custom rules (presence, dwell, count, offline; region, who, cameras, days / hours …) and the Bluetooth speaker:
 * the Trinetra team only.
 * ──────────────────────────────────────────────────────────────────────────── */
const $ = (id) => document.getElementById(id);
const S = { tab: 'rules', rules: [], cams: {}, special: {}, editing: null, saved: null };
const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const TYPE = { presence: 'In the region', dwell: 'Stays in the region', count: 'Too many in the region', offline: 'Camera offline' };
const WHO = { person: 'a person', object: 'an object', any: 'a person or an object' };
const rulePager = pager('rule-pager', () => renderRules());

function fmtTs(iso) {
  const d = new Date(iso.endsWith('Z') ? iso : iso + 'Z');
  return `${fmtDay(d)} · ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
/* "today 14:41" · "yesterday 18:02" · "5 Dec 10:33" */
function whenShort(iso) {
  const d = new Date(iso.endsWith('Z') ? iso : iso + 'Z'), hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const t = isoDay(d), now = new Date();
  return t === isoDay(now) ? `today ${hm}` : t === isoDay(addDays(now, -1)) ? `yesterday ${hm}` : `${fmtDay(d)} ${hm}`;
}
const sevTag = (s) => s === 'critical' ? '<span class="tag bad">Main</span>' : '<span class="tag">Minor</span>';

/* ════════ tabs (the Speaker tab: Trinetra team only) ════════ */
function showTab(t) {
  if (t === 'speaker' && !can('support')) t = 'rules';
  S.tab = t;
  document.querySelectorAll('#al-tabs button').forEach(b => b.classList.toggle('active', b.dataset.tab === t));
  ['rules', 'speaker'].forEach(x => { const e = $(`tab-${x}`); if (e) e.hidden = x !== t; });   // (admins: no speaker)
  history.replaceState(null, '', `${location.search}#${t}`);
  if (t === 'rules') loadRules();
  clearInterval(SPK.timer);
  if (t === 'speaker') { loadSpeaker(); SPK.timer = setInterval(() => { if (!document.hidden) loadSpeaker(); }, 3000); }
}

/* ════════ rules ════════ */
async function loadRules() {
  try {
    const d = await apiGet('/api/alert-rules');
    S.rules = d.rules; S.cams = d.cameras; S.special = d.special_regions;
  } catch (e) { toast(`Could not load the rules: ${e.message}`); return; }
  renderRules();
}
function regionKnown(r) {
  if (r.type === 'offline' || S.special[r.region]) return true;
  const cams = r.cameras.length ? r.cameras : Object.keys(S.cams);
  return cams.some(c => (S.cams[c] || []).some(x => x.name.toLowerCase() === r.region.toLowerCase()));
}
function whenText(r) {
  const who = WHO[r.target];
  return r.type === 'presence' ? `${who} is in the region`
    : r.type === 'dwell' ? `${who} stays ${r.minutes} min`
    : r.type === 'count' ? `${r.count}+ ${r.target === 'person' ? 'people' : r.target === 'object' ? 'objects' : 'people / objects'} at once`
    : `no video for ${r.minutes} min`;
}
function activeText(r) {
  const days = r.days.length === 7 ? 'every day' : r.days.length === 5 && r.days.every(d => d < 5) ? 'Mon–Fri' : r.days.map(d => DAYS[d]).join(', ');
  return `${days} · ${r.start ? `${r.start}–${r.end}` : 'all day'}`;
}
/* the built-in alerts (rule.key from the server). 29 Nov 2026 (the user): Unattended object = an object near the wall
   OR a new object in a landing zone, one time for both; loitering = a person near the wall; climbing = a person on the
   perimeter line. times: the quick choices in seconds (any other time: "Other"). */
const MAIN = [
  { key: 'throw', also: ['landed'], icon: 'upload', title: 'Something thrown over the wall',
    help: 'A person near the wall throws an object over it — in or out. If it lands inside, the alert also says where.' },
  { key: 'climb', icon: 'arrow-up', title: 'Person climbing the wall',
    help: 'A person is on top of the wall or climbs over it. Alerts at once.' },
  { key: 'unattended', also: ['unattended_near'], time: 'unattended_near', icon: 'package', title: 'Unattended object',
    help: 'A bag or object is left near the wall, or lands on the ground inside, and stays there.',
    times: [30, 60, 120, 300, 600], ask: 'Alert when it stays longer than' },
  { key: 'parked', time: 'parked', icon: 'car', title: 'Unattended vehicle',
    help: 'A vehicle stays parked in one place outside the wall. The alert says since when.',
    times: [300, 600, 900, 1800, 3600], ask: 'Alert when it stays parked longer than' },
  { key: 'loiter', time: 'loiter', icon: 'walk', title: 'Person loitering near the wall',
    help: 'A person keeps standing or walking around outside, near the wall.',
    times: [60, 120, 300, 600, 900], ask: 'Alert when the person stays longer than' },
];
const MINOR = [
  { key: 'offline', icon: 'wifi-off', title: 'Camera offline', help: 'A camera stops sending video for 5 minutes.' },
];
const ALL = [...MAIN, ...MINOR];
const secsText = (s) => s < 60 ? `${s} sec` : s % 3600 === 0 && s >= 3600 ? `${s / 3600} hour${s > 3600 ? 's' : ''}` : s % 60 === 0 ? `${s / 60} min` : `${s} sec`;

function whenBox(m, r, edit) {
  const t = S.rules.find(x => x.key === m.time);
  if (!t) return '';
  const secs = Math.round(t.minutes * 60), preset = m.times.includes(secs), other = !preset || S.other === m.key;
  const inSec = secs < 60 || secs % 60 !== 0, dis = edit && r.enabled ? '' : 'disabled';
  return `<div class="as-when">
      <div class="as-ask">${escapeHtml(m.ask)}</div>
      <div class="as-chips" role="radiogroup" aria-label="${escapeHtml(m.ask)}">
        ${m.times.map(v => `<button type="button" class="as-chip${v === secs && !other ? ' on' : ''}" data-tkey="${m.key}" data-secs="${v}" role="radio" aria-checked="${v === secs && !other}" ${dis}>${secsText(v)}</button>`).join('')}
        <button type="button" class="as-chip${other ? ' on' : ''}" data-other="${m.key}" role="radio" aria-checked="${other}" ${dis}>Other${other && !preset ? `: ${secsText(secs)}` : '…'}</button>
      </div>
      ${other ? `<label class="as-min">Other time <input type="number" min="1" max="${inSec ? 3600 : 1440}" value="${inSec ? secs : secs / 60}" data-mkey="${m.key}" ${dis}>
        <select data-mkey="${m.key}" data-unit ${dis}><option value="s"${inSec ? ' selected' : ''}>sec</option><option value="m"${inSec ? '' : ' selected'}>min</option></select></label>` : ''}
    </div>`;
}
function settingCard(m, edit, loud) {
  const r = S.rules.find(x => x.key === m.key);
  if (!r) return '';
  const saved = S.saved && S.saved.key === m.key && Date.now() - S.saved.at < 2500;
  return `<div class="as-card ${r.enabled ? 'on' : 'off'} ${loud ? 'loud' : 'quiet'}" data-key="${m.key}">
      <div class="as-top">
        <div class="as-ic">${icon(m.icon)}</div>
        <div class="as-name"><div class="as-title">${escapeHtml(m.title)}</div>
          <div class="as-state">${r.enabled ? (loud ? 'On — siren + flashing bar' : 'On — listed in the alert log') : 'Off — you will not be alerted'}</div></div>
        <label class="as-switch as-big" title="${r.enabled ? 'Switch off' : 'Switch on'}">
          <input type="checkbox" data-skey="${m.key}" ${r.enabled ? 'checked' : ''} ${edit ? '' : 'disabled'} aria-label="${escapeHtml(m.title)}">
          <span class="as-track"></span><span class="as-onoff">${r.enabled ? 'ON' : 'OFF'}</span></label>
      </div>
      <p class="as-help">${escapeHtml(m.help)}</p>
      ${m.time ? whenBox(m, r, edit) : ''}
      <div class="as-foot"><span>${icon('clock')}${r.last_alert ? `Last alert: ${whenShort(r.last_alert)}` : 'No alert yet'}</span>
        ${saved ? '<span class="as-saved">✓ Saved</span>' : ''}</div>
    </div>`;
}
function renderSettings() {
  const edit = can('alert_rules');
  $('as-main').innerHTML = MAIN.map(m => settingCard(m, edit, true)).join('') || '<div class="empty">—</div>';
  $('as-minor').innerHTML = MINOR.map(m => settingCard(m, edit, false)).join('') || '<div class="empty">—</div>';
  const shown = ALL.map(m => S.rules.find(x => x.key === m.key)).filter(Boolean), on = shown.filter(r => r.enabled).length;
  $('as-summary').innerHTML = `<div class="as-sum-ic ${on ? 'ok' : 'bad'}">${icon(on ? 'shield' : 'alert')}</div>
    <div class="as-sum-text"><div class="as-sum-big">${on} of ${shown.length} alerts are on</div>
      <div class="as-sum-sub">${edit ? 'Tap a switch to turn an alert on or off. Changes work at once — nothing to save.'
        : 'Only an admin can change these settings.'}</div></div>`;
  $('rules-custom').hidden = !can('support');
}
async function setRule(key, patch) {
  const m = ALL.find(x => x.key === key);
  const rules = S.rules.filter(x => x.key === key || (m.also || []).includes(x.key));   // one switch / time for both
  try {
    for (const r of rules) await apiPut(`/api/alert-rules/${r.id}`, { ...r, ...patch });
    S.saved = { key, at: Date.now() };
    toast(patch.minutes ? `${m.title}: alert after ${secsText(Math.round(patch.minutes * 60))}` : `${m.title}: ${patch.enabled ? 'ON' : 'OFF'}`);
    setTimeout(() => { if (S.saved && S.saved.key === key) renderSettings(); }, 2600);
  } catch (e) { toast(e.message); }
  if (patch.minutes && m.times.includes(Math.round(patch.minutes * 60)) && S.other === key) S.other = null;
  loadRules();
}
function renderRules() {
  renderSettings();
  const edit = can('alert_rules');
  const custom = S.rules.filter(r => !r.key);
  $('rule-count').textContent = custom.length;
  const rows = rulePager.slice(custom);
  $('rule-body').innerHTML = rows.length ? rows.map(r => `<tr class="${r.enabled ? '' : 'disabled-row'}">
      <td><label class="as-switch" title="${r.enabled ? 'On' : 'Off'}"><input type="checkbox" data-toggle="${r.id}" ${r.enabled ? 'checked' : ''} ${edit ? '' : 'disabled'}><span class="as-track"></span></label></td>
      <td><div class="who-name">${escapeHtml(r.name)}</div><div class="emp-cell-sub">${TYPE[r.type]}${r.sound ? ' · sound' : ''}</div></td>
      <td>${escapeHtml(whenText(r))}${['presence', 'dwell'].includes(r.type) ? `<div class="emp-cell-sub">gone after ${r.gap} s unseen${r.repeat ? ` · repeats every ${r.repeat} min` : ''}</div>` : ''}</td>
      <td>${r.type === 'offline' ? '—' : escapeHtml(r.region_label)}${regionKnown(r) ? '' : ' <span class="tag bad" title="No camera has a region with this name">no such region</span>'}
        <div class="emp-cell-sub">${r.cameras.length ? escapeHtml(r.cameras.join(', ')) : 'all cameras'}</div></td>
      <td class="nowrap">${escapeHtml(activeText(r))}${r.cooldown ? `<div class="emp-cell-sub">quiet ${r.cooldown} min after an alert</div>` : ''}</td>
      <td>${sevTag(r.severity)}</td>
      <td class="nowrap">${r.last_alert ? fmtTs(r.last_alert) : '<span class="muted">never</span>'}</td>
      <td class="row-actions">${edit ? `<button class="btn sm" data-edit="${r.id}">${icon('pencil')}Edit</button>
        <button class="icon-btn sm" data-del="${r.id}" aria-label="Delete rule" title="Delete rule">${icon('trash')}</button>` : ''}</td>
    </tr>`).join('') : `<tr><td colspan="8" class="empty">No custom rules — the alerts above are enough for most sites.</td></tr>`;
}

function regionOptions(sel) {
  const names = new Map();
  Object.values(S.cams).forEach(rs => rs.forEach(r => names.set(r.name.toLowerCase(), r)));
  return Object.entries(S.special).map(([k, v]) => `<option value="${k}">${escapeHtml(v[0].toUpperCase() + v.slice(1))}</option>`).join('')
    + [...names.values()].map(r => `<option value="${escapeHtml(r.name)}">${escapeHtml(r.name)} (${r.kind} region)</option>`).join('')
    + (sel && !S.special[sel] && !names.has(sel.toLowerCase()) ? `<option value="${escapeHtml(sel)}">${escapeHtml(sel)} (no such region now)</option>` : '');
}
function openRule(r) {
  S.editing = r || null;
  const f = $('rule-form').elements, d = r || { name: '', type: 'dwell', target: 'person', region: '*outside', minutes: 10, count: 3,
    cameras: [], days: [0, 1, 2, 3, 4, 5, 6], start: '', end: '', gap: 60, repeat: 0, cooldown: 0, severity: 'warning', sound: true, enabled: true };
  $('rule-title').textContent = r ? `Edit “${r.name}”` : 'New alert rule';
  f.name.value = d.name; f.type.value = d.type; f.target.value = d.target;
  f.region.innerHTML = regionOptions(d.region); f.region.value = d.region || '*alert';
  f.minutes.value = d.minutes || 5; f.count.value = d.count || 3; f.start.value = d.start; f.end.value = d.end;
  f.gap.value = d.gap ?? 60; f.repeat.value = d.repeat || 0; f.cooldown.value = d.cooldown || 0;
  f.sound.checked = d.sound; f.enabled.checked = d.enabled;
  $('rule-cams').innerHTML = `<label class="radio"><input type="checkbox" value="" ${d.cameras.length ? '' : 'checked'} data-allcams> All cameras</label>`
    + Object.keys(S.cams).map(c => `<label class="radio"><input type="checkbox" value="${escapeHtml(c)}" ${d.cameras.includes(c) ? 'checked' : ''}> ${escapeHtml(c)}</label>`).join('');
  $('rule-days').innerHTML = DAYS.map((n, i) => `<label class="day"><input type="checkbox" value="${i}" ${d.days.includes(i) ? 'checked' : ''}><span>${n}</span></label>`).join('');
  document.querySelectorAll('#rule-sev button').forEach(b => b.classList.toggle('active', b.dataset.sev === d.severity));
  $('rule-result').textContent = '';
  syncForm();
  $('rule-modal').hidden = false; f.name.focus();
}
function closeRule() { $('rule-modal').hidden = true; S.editing = null; }
function ruleBody() {
  const f = $('rule-form').elements;
  const cams = [...$('rule-cams').querySelectorAll('input:checked')].map(x => x.value).filter(Boolean);
  return { name: f.name.value.trim(), type: f.type.value, target: f.target.value, region: f.region.value,
           minutes: Number(f.minutes.value), count: Number(f.count.value), cameras: $('rule-cams').querySelector('[data-allcams]').checked ? [] : cams,
           days: [...$('rule-days').querySelectorAll('input:checked')].map(x => Number(x.value)), start: f.start.value, end: f.end.value,
           gap: Number(f.gap.value), repeat: Number(f.repeat.value), cooldown: Number(f.cooldown.value),
           severity: document.querySelector('#rule-sev button.active')?.dataset.sev || 'warning', sound: f.sound.checked, enabled: f.enabled.checked };
}
function syncForm() {
  const t = $('rule-form').elements.type.value;
  document.querySelectorAll('#rule-form [data-for]').forEach(e => { e.hidden = !e.dataset.for.split(' ').includes(t); });
  document.querySelectorAll('#rule-form [data-show]').forEach(e => { e.hidden = e.dataset.show !== t; });
  const b = ruleBody(), reg = S.special[b.region] || `region “${b.region}”`;
  const cams = b.cameras.length ? `on ${b.cameras.join(', ')}` : 'on any camera';
  const days = b.days.length === 7 ? 'every day' : b.days.map(d => DAYS[d]).join(', ');
  const hours = b.start && b.end ? `${b.start}–${b.end}` : 'all day';
  const what = b.type === 'presence' ? `${WHO[b.target]} is in ${reg}`
    : b.type === 'dwell' ? `${WHO[b.target]} stays in ${reg} for ${b.minutes} min (short gaps up to ${b.gap} s in the tracking do not restart the count)`
    : b.type === 'count' ? `${b.count} or more (${WHO[b.target].replace('a ', '').replace('an ', '')}) are in ${reg} at once`
    : `a camera has no video for ${b.minutes} min`;
  $('rule-preview').innerHTML = `<b>${b.severity === 'critical' ? 'Main (loud)' : 'Minor (quiet)'} alert</b> when ${escapeHtml(what)}, ${escapeHtml(cams)}, ${escapeHtml(days)}, ${escapeHtml(hours)}.`
    + (['presence', 'dwell'].includes(b.type) ? ` ${b.repeat ? `Repeats every ${b.repeat} min while it lasts.` : 'Once per presence.'}` : '')
    + (b.cooldown ? ` Then quiet for ${b.cooldown} min.` : '');
}
async function saveRule(ev) {
  ev.preventDefault();
  const res = $('rule-result'); res.className = 'form-result bad';
  $('rule-save').disabled = true;
  try {
    const b = ruleBody();
    if (S.editing) await apiPut(`/api/alert-rules/${S.editing.id}`, b); else await apiPost('/api/alert-rules', b);
    closeRule(); toast(`Rule “${b.name}” saved`); loadRules();
  } catch (e) { res.textContent = e.message; }
  finally { $('rule-save').disabled = false; }
}
async function toggleRule(id, on) {
  const r = S.rules.find(x => x.id === Number(id)); if (!r) return;
  try { await apiPut(`/api/alert-rules/${r.id}`, { ...r, enabled: on }); toast(`${r.name}: ${on ? 'on' : 'off'}`); loadRules(); }
  catch (e) { toast(e.message); loadRules(); }
}
async function deleteRule(id) {
  const r = S.rules.find(x => x.id === Number(id));
  if (!r || !confirm(`Delete the rule “${r.name}”? Its past alerts stay.`)) return;
  try { await apiDelete(`/api/alert-rules/${r.id}`); toast(`${r.name} deleted`); loadRules(); } catch (e) { toast(e.message); }
}

/* ════════ the Bluetooth speaker (the host agent on the Jetson does the Bluetooth; see backend/speaker.py) ════════ */
const SPK = { timer: null, d: null, busy: false };
const ago = (t) => { if (!t) return ''; const s = Math.max(0, Math.round(Date.now() / 1000 - t));
  return s < 60 ? `${s} s ago` : s < 3600 ? `${Math.round(s / 60)} min ago` : `${Math.round(s / 3600)} h ago`; };
async function loadSpeaker() {
  try { SPK.d = await apiGet('/api/speaker'); } catch (e) { $('spk-status').textContent = e.message; return; }
  renderSpeaker();
}
function renderSpeaker() {
  const { config: c, status: st } = SPK.d, dev = st.device;
  const tag = (ok, yes, no, warn) => `<span class="tag ${ok ? 'on_desk' : (warn ? 'warn' : 'bad')}">${ok ? yes : no}</span>`;
  $('spk-status').innerHTML = !st.agent
    ? `<span class="tag bad">Speaker service not running on the Jetson</span><span class="muted">${st.agent_age_s != null ? `last seen ${ago(Date.now() / 1000 - st.agent_age_s)}` : 'not installed here'}${st.pending ? ` · ${st.pending} job(s) waiting` : ''}</span>`
    : [tag(st.bluetooth, 'Bluetooth on', 'Bluetooth off'), tag(st.bluealsa, 'Audio ready', 'Audio service off'),
       c.device ? tag(dev && dev.connected, 'Speaker connected', dev && dev.paired ? 'Speaker not connected (it reconnects for each beep)' : 'Speaker not paired', dev && dev.paired) : '<span class="tag warn">No speaker chosen</span>',
       st.job ? `<span class="tag warn">Working: ${escapeHtml(st.job)}…</span>` : '',
       st.last_beep ? `<span class="tag ${st.last_beep.ok ? 'on_desk' : 'bad'}">Last ${st.last_beep.test ? 'test ' : ''}beep ${ago(st.last_beep.at)}: ${escapeHtml(st.last_beep.message)}</span>` : '',
       st.error ? `<span class="tag bad">${escapeHtml(st.error)}</span>` : ''].join('');
  if (!SPK.busy) {
    $('spk-enabled').checked = c.enabled;
    $('spk-repeat').value = String(c.repeat_s);
  }
  $('spk-device').innerHTML = c.device
    ? `${escapeHtml(c.device_name || (dev && dev.name) || 'Bluetooth speaker')}<small class="mono">${escapeHtml(c.device)}</small>`
    : '<span class="muted">none — Find speakers, then Connect</span>';
  $('spk-forget').hidden = !c.device;
  $('spk-test').disabled = !c.device;
  const sc = st.scan || {};
  $('spk-scan').disabled = !!sc.running || st.job === 'scan';
  $('spk-scan').lastChild.textContent = sc.running || st.job === 'scan' ? 'Searching… (12 s)' : 'Find speakers';
  const box = $('spk-found');
  if (sc.at && (sc.devices || []).length) {
    box.hidden = false;
    box.innerHTML = sc.devices.map(d => `<div class="spk-row"><span data-icon="${d.audio ? 'speaker' : 'info'}"></span>
        <div class="grow"><b>${escapeHtml(d.name)}</b><small class="mono">${escapeHtml(d.mac)}${d.audio ? ' · audio' : ''}${d.paired ? ' · paired' : ''}${d.connected ? ' · connected' : ''}</small></div>
        ${d.mac === c.device ? '<span class="tag on_desk">In use</span>' : `<button class="btn sm" data-connect="${escapeHtml(d.mac)}" data-name="${escapeHtml(d.name)}">Connect</button>`}</div>`).join('');
    hydrateIcons && hydrateIcons(box);
  } else if (sc.at) { box.hidden = false; box.innerHTML = '<div class="spk-row muted">No Bluetooth device found — is the speaker in pairing mode?</div>'; }
  else box.hidden = true;
}
async function speakerSave(patch) {
  SPK.busy = true;
  try { SPK.d = await apiPut('/api/speaker', patch); toast('Saved'); }
  catch (e) { toast(e.message); }
  SPK.busy = false; renderSpeaker();
}
async function speakerJob(path, body = {}, msg) {
  try { SPK.d = await apiPost(path, body); if (msg) toast(msg); renderSpeaker(); } catch (e) { toast(e.message); }
}

/* ════════ start ════════ */
onReady(() => {
  const team = can('support');
  $('al-tabs').hidden = !team;                            // the client's admins: one plain page, no tabs
  if (!team) $('tab-speaker').remove();
  document.querySelectorAll('#al-tabs button').forEach(b => b.addEventListener('click', () => showTab(b.dataset.tab)));
  // custom rules (team)
  $('rule-new').addEventListener('click', () => openRule(null));
  $('rule-body').addEventListener('click', (e) => {
    const ed = e.target.closest('[data-edit]'); if (ed) return openRule(S.rules.find(r => r.id === Number(ed.dataset.edit)));
    const del = e.target.closest('[data-del]'); if (del) deleteRule(del.dataset.del);
  });
  $('rule-body').addEventListener('change', (e) => { const t = e.target.closest('[data-toggle]'); if (t) toggleRule(t.dataset.toggle, t.checked); });
  $('rule-form').addEventListener('submit', saveRule);
  // the alert cards: on / off, a time choice, "Other" time
  $('tab-rules').addEventListener('click', (e) => {
    const c = e.target.closest('[data-tkey]');
    if (c && !c.disabled) { S.other = null; return setRule(c.dataset.tkey, { minutes: Number(c.dataset.secs) / 60 }); }
    const o = e.target.closest('[data-other]');
    if (o && !o.disabled) { S.other = o.dataset.other; renderSettings(); const i = document.querySelector(`.as-card[data-key="${o.dataset.other}"] .as-min input`); if (i) i.focus(); }
  });
  $('tab-rules').addEventListener('change', (e) => {
    const t = e.target.closest('[data-skey]'); if (t) return setRule(t.dataset.skey, { enabled: t.checked });
    const n = e.target.closest('[data-mkey]');
    if (n) {                                              // the "Other" time: a number + sec / min → minutes (5 s … 1440 min)
      const box = n.closest('.as-min'), v = Number(box.querySelector('input').value), unit = box.querySelector('select').value;
      const secs = Math.round(unit === 's' ? v : v * 60);
      if (secs >= 5 && secs <= 1440 * 60) setRule(n.dataset.mkey, { minutes: secs / 60 });
      else { toast('Time: 5 seconds to 1440 minutes'); loadRules(); }
    }
  });
  // speaker (team)
  if (team) {
    $('spk-enabled').addEventListener('change', (e) => speakerSave({ enabled: e.target.checked }));
    $('spk-repeat').addEventListener('change', (e) => speakerSave({ repeat_s: Number(e.target.value) }));
    $('spk-test').addEventListener('click', () => speakerJob('/api/speaker/test', { severity: 'critical' }, 'Test beep sent to the speaker'));
    $('spk-scan').addEventListener('click', () => speakerJob('/api/speaker/scan', {}, 'Searching for speakers (12 s)…'));
    $('spk-forget').addEventListener('click', () => { if (confirm('Remove this speaker from the Jetson? The beep switches off.')) speakerJob('/api/speaker/forget', {}, 'Speaker removed'); });
    $('spk-found').addEventListener('click', (e) => { const b = e.target.closest('[data-connect]');
      if (b) speakerJob('/api/speaker/connect', { mac: b.dataset.connect, name: b.dataset.name }, `Connecting ${b.dataset.name}… (up to 40 s)`); });
  }
  $('rule-form').addEventListener('input', syncForm);
  $('rule-form').addEventListener('change', syncForm);
  $('rule-cams').addEventListener('change', (e) => {
    const all = $('rule-cams').querySelector('[data-allcams]');
    if (e.target === all && all.checked) $('rule-cams').querySelectorAll('input:not([data-allcams])').forEach(x => { x.checked = false; });
    else if (e.target !== all) all.checked = ![...$('rule-cams').querySelectorAll('input:not([data-allcams])')].some(x => x.checked);
    syncForm();
  });
  document.querySelectorAll('#rule-sev button').forEach(b => b.addEventListener('click', () => {
    document.querySelectorAll('#rule-sev button').forEach(x => x.classList.toggle('active', x === b)); syncForm(); }));
  $('rule-close').addEventListener('click', closeRule); $('rule-cancel').addEventListener('click', closeRule);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !$('rule-modal').hidden) closeRule(); });
  const t = location.hash.slice(1);
  showTab(t === 'speaker' && team ? 'speaker' : 'rules');
});
