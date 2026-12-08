/* ────────────────────────────────────────────────────────────────────────────
 * ON-SCREEN KEYBOARD — kiosk monitor only (7 Dec 2026, the user: the site monitor has no keyboard).
 * On only in the browser opened with ?kiosk=1 (the Jetson's kiosk launcher); remembered by that browser
 * (localStorage), ?kiosk=0 switches it off. Everywhere else this file does nothing.
 * A tap on a text field (search, names, IDs, passwords, sign-in, numbers, the time filter) slides the keyboard up;
 * Enter / OK runs the search or submits the form, Clear empties the field, Hide closes it. Time fields get a number
 * pad (type 4 digits: 0930 → 09:30). Typed text goes into the field like real typing (the page's own search /
 * filter code sees every key).
 * ──────────────────────────────────────────────────────────────────────────── */
(() => {
  const q = new URLSearchParams(location.search).get('kiosk');
  try {
    if (q === '1') localStorage.setItem('trn-kiosk', '1');
    if (q === '0') localStorage.removeItem('trn-kiosk');
    if (localStorage.getItem('trn-kiosk') !== '1') return;
  } catch { return; }
  document.documentElement.classList.add('kiosk');

  // (7 Dec 2026, the user) the kiosk monitor goes back to the Live page when nobody touched it for a while — someone
  // tapped Vehicles / Alerts / Users and walked away. While someone uses it (any tap, move, scroll, key) it stays where
  // it is. (9 Dec 2026, the user: "10-15 minutes" idle, was 3.) Never from the sign-in page.
  (() => {
    const IDLE_MS = 10 * 60 * 1000;
    const page = location.pathname.replace(/^.*\//, '') || 'index.html';
    if (page === 'index.html' || page === 'login.html') return;
    let last = Date.now();
    for (const ev of ['pointerdown', 'pointermove', 'keydown', 'wheel', 'touchstart', 'scroll'])
      addEventListener(ev, () => { last = Date.now(); }, { capture: true, passive: true });
    setInterval(() => { if (Date.now() - last >= IDLE_MS) location.href = 'index.html'; }, 10000);
  })();

  const TEXT = new Set(['text', 'search', 'password', 'email', 'url', 'tel', 'number', 'time']);
  const eligible = (t) => t && ((t.tagName === 'INPUT' && TEXT.has((t.getAttribute('type') || 'text').toLowerCase()))
    || t.tagName === 'TEXTAREA') && !t.disabled && !t.readOnly;
  const kindOf = (t) => t.type === 'time' ? 'time' : (t.type === 'number' || t.type === 'tel' || t.inputMode === 'numeric') ? 'num' : 'text';

  const ROWS = {
    abc: [['1', '2', '3', '4', '5', '6', '7', '8', '9', '0', 'BS'],
          ['q', 'w', 'e', 'r', 't', 'y', 'u', 'i', 'o', 'p', '@'],
          ['a', 's', 'd', 'f', 'g', 'h', 'j', 'k', 'l', '.', '-'],
          ['SHIFT', 'z', 'x', 'c', 'v', 'b', 'n', 'm', '_', ',', 'SHIFT'],
          ['SYM', 'CLEAR', 'SPACE', 'HIDE', 'ENTER']],
    sym: [['1', '2', '3', '4', '5', '6', '7', '8', '9', '0', 'BS'],
          ['!', '#', '$', '%', '&', '*', '(', ')', '+', '=', '@'],
          ['/', ':', ';', '?', "'", '"', '~', '[', ']', '.', '-'],
          ['\\', '|', '<', '>', '{', '}', '^', '`', '_', ','],
          ['ABC', 'CLEAR', 'SPACE', 'HIDE', 'ENTER']],
    num:  [['1', '2', '3'], ['4', '5', '6'], ['7', '8', '9'], ['CLEAR', '0', 'BS'], ['HIDE', 'ENTER']],
  };
  const LABEL = { BS: '⌫', SHIFT: '⇧', SYM: '?123', ABC: 'ABC', CLEAR: 'Clear', SPACE: 'Space', HIDE: 'Hide ▾', ENTER: 'Enter ⏎' };

  document.head.insertAdjacentHTML('beforeend', `<style>
    #osk { position: fixed; left: 0; right: 0; bottom: 0; z-index: 100000; background: var(--surface, #fff);
      border-top: 1px solid var(--border, #ccd); box-shadow: 0 -8px 28px rgba(0,0,0,.18); padding: 10px 10px 12px;
      transform: translateY(105%); transition: transform .18s ease-out; touch-action: manipulation; user-select: none; }
    #osk.open { transform: translateY(0); }
    #osk .osk-head { display: flex; align-items: center; gap: 12px; max-width: 1180px; margin: 0 auto 8px;
      font-size: 17px; color: var(--text-muted, #667); min-height: 26px; }
    #osk .osk-head b { color: var(--text, #111); font-size: 22px; letter-spacing: .04em; }
    #osk .osk-keys { max-width: 1180px; margin: 0 auto; display: flex; flex-direction: column; gap: 7px; }
    #osk.num .osk-keys { max-width: 420px; }
    #osk .osk-row { display: flex; gap: 7px; }
    #osk button { flex: 1 1 0; min-width: 0; height: 58px; border-radius: 10px; font-size: 23px; font-weight: 500;
      border: 1px solid var(--border, #ccd); background: var(--bg, #f6f8fc); color: var(--text, #111); cursor: pointer; }
    #osk button:active, #osk button.down { background: var(--primary-bg, #dbe6ff); transform: translateY(1px); }
    #osk button.wide { flex-grow: 1.6; font-size: 19px; }
    #osk button.space { flex-grow: 5; }
    #osk button.enter { flex-grow: 2.2; background: var(--primary, #2563eb); border-color: var(--primary, #2563eb); color: #fff; }
    #osk button.on { background: var(--primary, #2563eb); color: #fff; }
    html.osk-open body { padding-bottom: var(--osk-h, 0px); }
    html.osk-open .modal-backdrop, html.osk-open .modal-overlay { padding-bottom: var(--osk-h, 0px); }
  </style>`);

  const box = document.createElement('div');
  box.id = 'osk'; box.setAttribute('role', 'group'); box.setAttribute('aria-label', 'On-screen keyboard');
  box.innerHTML = '<div class="osk-head"><span class="osk-what"></span><b class="osk-show"></b></div><div class="osk-keys"></div>';
  const S = { t: null, layout: 'abc', shift: false, time: '', open: false };

  const fire = (t, type) => t.dispatchEvent(new Event(type, { bubbles: true }));
  const labelOf = (t) => {
    const l = t.closest('label');
    const txt = t.getAttribute('aria-label') || t.placeholder || (l && [...l.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ').trim()) || '';
    return txt.replace(/\s+/g, ' ').slice(0, 60);
  };

  function draw() {
    const rows = S.layout === 'num' ? ROWS.num : ROWS[S.layout];
    box.classList.toggle('num', S.layout === 'num');
    box.querySelector('.osk-keys').innerHTML = rows.map(r => `<div class="osk-row">${r.map(k => {
      const special = k in LABEL && k.length > 1;
      const cls = [special && k !== 'SPACE' && k !== 'ENTER' ? 'wide' : '', k === 'SPACE' ? 'space' : '', k === 'ENTER' ? 'enter' : '',
                   k === 'SHIFT' && S.shift ? 'on' : ''].join(' ').trim();
      const txt = special ? (k === 'ENTER' && S.t && S.t.type === 'time' ? 'OK' : LABEL[k]) : (S.shift ? k.toUpperCase() : k);
      return `<button type="button" tabindex="-1" data-k="${k.replace(/"/g, '&quot;')}" class="${cls}">${txt.replace(/</g, '&lt;')}</button>`;
    }).join('')}</div>`).join('');
  }

  function head() {
    const t = S.t; if (!t) return;
    box.querySelector('.osk-what').textContent = labelOf(t);
    let show = '';
    if (t.type === 'time') {
      const d = S.time.padEnd(4, '_');
      show = S.time ? `${d.slice(0, 2)}:${d.slice(2)}` : (t.value || '--:--');
    }
    box.querySelector('.osk-show').textContent = show;
  }

  function open(t) {
    if (!document.body.contains(box)) document.body.appendChild(box);
    const kind = kindOf(t);
    if (S.t !== t || !S.open) { S.time = ''; S.shift = false; S.layout = kind === 'text' ? 'abc' : 'num'; }
    S.t = t; S.open = true;
    draw(); head();
    box.classList.add('open');
    requestAnimationFrame(() => {
      document.documentElement.style.setProperty('--osk-h', `${box.offsetHeight + 8}px`);
      document.documentElement.classList.add('osk-open');
      const r = t.getBoundingClientRect();
      if (r.bottom > window.innerHeight - box.offsetHeight - 8 || r.top < 0) t.scrollIntoView({ block: 'center', behavior: 'smooth' });
    });
  }

  function close(blur = true) {
    S.open = false;
    box.classList.remove('open');
    document.documentElement.classList.remove('osk-open');
    if (blur && S.t && document.activeElement === S.t) S.t.blur();
    S.t = null;
  }

  function insert(s) {
    const t = S.t; if (!t) return;
    if (t.type === 'time') { S.time = (S.time + s).replace(/\D/g, '').slice(0, 4); head(); return; }
    if (t.type === 'number' && !/[0-9.\-]/.test(s)) return;
    try { t.setRangeText(s, t.selectionStart, t.selectionEnd, 'end'); }
    catch { t.value += s; }                                  // number / email fields: no cursor position
    if (t.maxLength > 0 && t.value.length > t.maxLength) t.value = t.value.slice(0, t.maxLength);
    fire(t, 'input');
  }

  function backspace() {
    const t = S.t; if (!t) return;
    if (t.type === 'time') { S.time = S.time.slice(0, -1); head(); return; }
    try {
      const a = t.selectionStart, b = t.selectionEnd;
      if (a !== b) t.setRangeText('', a, b, 'end');
      else if (a > 0) t.setRangeText('', a - 1, a, 'end');
      else return;
    } catch { t.value = t.value.slice(0, -1); }
    fire(t, 'input');
  }

  function clear() {
    const t = S.t; if (!t) return;
    if (t.type === 'time') { S.time = ''; t.value = ''; fire(t, 'input'); fire(t, 'change'); head(); return; }
    t.value = ''; fire(t, 'input');
  }

  function enter() {
    const t = S.t; if (!t) return;
    if (t.type === 'time') {
      if (S.time) {
        if (S.time.length < 3) S.time = S.time.padStart(2, '0') + '00';            // "9" → 09:00, "18" → 18:00
        else if (S.time.length === 3) S.time = '0' + S.time;                      // "930" → 09:30
        const h = +S.time.slice(0, 2), m = +S.time.slice(2);
        if (h > 23 || m > 59) { box.querySelector('.osk-show').textContent = 'not a time'; S.time = ''; return; }
        t.value = `${S.time.slice(0, 2)}:${S.time.slice(2)}`; fire(t, 'input'); fire(t, 'change');
      }
      close(); return;
    }
    if (t.tagName === 'TEXTAREA') { insert('\n'); return; }
    const ev = new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true });
    const handled = !t.dispatchEvent(ev);
    t.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }));
    fire(t, 'change');
    const form = t.form;
    close();
    if (!handled && form) {
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
    }
  }

  function press(k) {
    switch (k) {
      case 'BS': return backspace();
      case 'SHIFT': S.shift = !S.shift; return draw();
      case 'SYM': S.layout = 'sym'; S.shift = false; return draw();
      case 'ABC': S.layout = 'abc'; return draw();
      case 'CLEAR': return clear();
      case 'SPACE': return insert(' ');
      case 'HIDE': return close();
      case 'ENTER': return enter();
      default:
        insert(S.shift ? k.toUpperCase() : k);
        if (S.shift) { S.shift = false; draw(); }
    }
  }

  // keys: act on press (fast, no lost taps); never take the focus from the field; ⌫ repeats while held
  let rep = 0, repT = 0;
  const stopRep = () => { clearTimeout(repT); clearInterval(rep); repT = rep = 0; box.querySelectorAll('.down').forEach(b => b.classList.remove('down')); };
  box.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    const b = e.target.closest('button[data-k]'); if (!b) return;
    b.classList.add('down');
    const k = b.dataset.k;
    press(k);
    if (k === 'BS') repT = setTimeout(() => { rep = setInterval(backspace, 70); }, 450);
  });
  ['pointerup', 'pointerleave', 'pointercancel'].forEach(ev => box.addEventListener(ev, stopRep));
  box.addEventListener('mousedown', (e) => e.preventDefault());
  box.addEventListener('click', (e) => e.stopPropagation());   // never a page's "click outside closes it"

  document.addEventListener('focusin', (e) => { if (eligible(e.target)) open(e.target); });
  document.addEventListener('pointerdown', (e) => {            // a tap on the field after Hide: open again
    if (eligible(e.target) && !S.open) setTimeout(() => open(e.target), 0);
  }, true);
  document.addEventListener('focusout', () => {
    setTimeout(() => {
      if (!S.open) return;
      const a = document.activeElement;
      if (eligible(a)) { if (a !== S.t) open(a); return; }
      close(false);
    }, 120);
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && S.open && e.isTrusted) close(); });
  const first = () => {                                     // the sign-in page's autofocused field: keyboard up at once
    const t = eligible(document.activeElement) ? document.activeElement : document.querySelector('[autofocus]');
    if (eligible(t)) { if (document.activeElement !== t) t.focus(); open(t); }
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => setTimeout(first, 50)); else setTimeout(first, 50);
  window.trnKeyboard = { open, close };
})();
