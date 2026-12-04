/* ────────────────────────────────────────────────────────────────────────────
 * ZONE EDITOR — the perimeter line (+ its outside side) and named regions drawn on a camera's picture.
 * Used by DeepStream → Perimeter zones (Trinetra team) and Alerts → Regions (the client's admins).
 *   ZoneEditor(root, { cameras: [names], zoneUrl: cam => url, frameUrl: (cam, refresh) => url, onSaved, team })
 * Regions: alert (anything there = breach), watch (the alert rules decide), ignore (never reported) and — drawn by the
 * Trinetra team only (team: true, the DeepStream page) — near (near the wall: a watch region the throw / loitering logic
 * also uses), band (throw band: the strip along the wall top watched for thrown objects, every frame) and landing
 * (landing zone: the ground — inside or outside the wall — where a thrown / left object is looked for; its side comes
 * from the perimeter line and the OUTSIDE point). The client's editor shows those three
 * but cannot change them (the server keeps them as they are).
 * Counting lines (4 Dec 2026, team only; the Vehicles tab): a line across a road / gate + a click on its In side — a
 * vehicle crossing it towards that side is counted In, the other way Out (zones.VehicleCounter). Up to 4 per camera.
 * Points are fractions of the frame; the outside-side rule is the same as backend/pipeline/zones.py.
 * ──────────────────────────────────────────────────────────────────────────── */
function ZoneEditor(root, opts) {
  const COL = { line: '#f59e0b', alert: '#ef4444', watch: '#3b82f6', ignore: '#8a8f99', draft: '#14b8a6',
                near: '#a855f7', inside: '#06b6d4', band: '#facc15', landing: '#84cc16', count: '#00dcff' };
  const KIND = { alert: 'Old no-go area (no longer used)', watch: 'Watch region', ignore: 'No-detection region', near: 'Outside region', inside: 'Inside region',
                 band: 'Throw band', landing: 'Landing zone' };
  const SHORT = { alert: 'old no-go area — not used, removed on save', watch: 'watch', ignore: 'no detection', near: 'outside region', inside: 'inside region', band: 'throw band', landing: 'landing zone' };
  const TEAM_KINDS = ['near', 'inside', 'band', 'landing'], REGION_TOOLS = ['watch', 'ignore', ...TEAM_KINDS];   // (no-go areas: gone 29 Nov 2026)
  const team = !!opts.team;
  const HELP = {    // what to click, and WHY it is drawn (which alert needs it) — 29 Nov 2026: the user's order
    null: 'Draw in the numbered order: 1 and 2 for every camera, 3 recommended, 4 for throws. Objects left or thrown on the ground: keep “Also watch the ground” ticked on the outside / inside region. Pick a tool, then click on the picture.',
    line: '<b>1 · Perimeter line</b> — the top of the wall. A person <b>on</b> this line = <b>Person climbing over the wall</b>, at once; an object flying over it = a throw (in or out). Click along the wall top point by point; <b>double-click</b> or <b>Enter</b> to finish.',
    near: '<b>2 · Outside region</b> — the strip OUTSIDE along the wall that is watched. A person here longer than the set time = <b>Person loitering near the wall</b>; an object here longer than the set time = <b>Unattended object</b>; a person here in the minute before a throw = the thrower. It also tells the line which side is outside. With <b>“Also watch the ground”</b> (ticked by default) the landing memory also finds anything new left or thrown here = <b>Unattended object</b> / where a throw landed. Click its corners, close it (first point or double-click), name it.',
    inside: '<b>3 · Inside region</b> (recommended) — the strip INSIDE along the wall. No alert of its own: it shows the inside, and a person here in the minute before a throw <b>out</b> is that throw\'s thrower (without it a throw out is only alerted when the thrower is in the outside region). With <b>“Also watch the ground”</b> (ticked by default) anything new left or thrown in here = <b>Unattended object</b> / where a throw landed. Click its corners, close it, name it.',
    band: '<b>4 · Throw band</b> — needed for <b>Person throws something over the wall</b>. A thin strip along the wall top, a little above and below it — the perimeter line must run through it. Every frame is checked here for a small fast object crossing the line, thrown in or out. Keep it tight: trees, the road and lights must stay out.',
    landing: '<b>Landing zone</b> (only if needed: ground the outside / inside regions do not cover) — the ground where something thrown or left would lie (up to 4, inside and / or outside). The landing memory finds ANY new thing there — also what the detector has no name for (a packet, a bottle): right after a throw it says where the object landed; still there after the set time = <b>Unattended object</b>. Then collect its pictures on the Landing memory tab. Leave out moving things (trees, a busy path).',
    outside: '<b>Outside side</b> (only if no outside region is drawn) — click once anywhere outside the wall.',
    ignore: '<b>No-detection region</b> (only if needed) — stops false alerts from a place you do not watch: a road, a neighbour\'s plot, a moving tree. Nothing there ever alerts — no person or object, no person on the line, no throw, no landing / left object. Click its corners, close it, name it.',
    count: '<b>Counting line</b> (Vehicles tab) — a line across the road or the gate where vehicles pass. Click its two ends (more points for a bend); <b>double-click</b> or <b>Enter</b> to finish. Then <b>click the In side</b>: a vehicle crossing the line towards that side counts <b>In</b>, the other way <b>Out</b>. Draw it where every vehicle passes fully in view, not at the picture\'s edge; parked vehicles are never counted.',
    countIn: '<b>Counting line — In side</b>: click once on the side vehicles go TO when they come <b>in</b>.',
    watch: '<b>Watch region</b> (rarely needed) — a special place for a custom rule (Alerts → Alert settings → Custom rules, Trinetra team), e.g. “a vehicle at the gate for 30 min”. On its own it does nothing. Click its corners, close it, name it.',
  };
  const S = { cam: null, zone: null, draft: null, tool: null, hist: [], dirty: false, hover: null, countPts: null };
  const empty = () => ({ line: [], outside: null, regions: [], counts: [] });
  const id = (x) => root.querySelector(`[data-ze="${x}"]`);

  root.innerHTML = `
    <div class="zone-bar">
      <select class="ds-input" data-ze="cam" aria-label="Camera"></select>
      <button class="btn sm" data-ze="refresh" title="Take a new picture from the camera">↻ New picture</button>
      <div class="seg zone-tools" data-ze="tools">
        <button data-tool="line" title="Needed: the top of the wall">1 · Perimeter line</button>
        ${team ? `<button data-tool="near" title="Needed: loitering, unattended objects, the thrower; tells the line which side is outside">2 · Outside region</button>
        <button data-tool="inside" title="Recommended: the thrower of a throw out">3 · Inside region</button>
        <button data-tool="band" title="For throw alerts">4 · Throw band</button>` : `<button data-tool="outside" title="Needed: which side is outside">2 · Outside side</button>`}
      </div>
      <div class="seg zone-tools zone-more" data-ze="tools2" title="Only if needed">
        <button data-tool="ignore" title="Only if needed: nothing there ever alerts">No-detection</button>
        <button data-tool="watch" title="Rarely: a place for a custom rule">Watch</button>
        ${team ? '<button data-tool="count" title="Vehicles tab: count vehicles In / Out over a line">Counting line</button>' : ''}
      </div>
      <button class="btn sm" data-ze="undo" title="Remove the last point (Ctrl+Z)">Undo</button>
      <button class="btn sm danger-ghost" data-ze="clear">Clear all</button>
      <span class="spacer" style="flex:1"></span>
      <span class="form-result" data-ze="msg"></span>
      <button class="btn primary" data-ze="save">Save</button>
    </div>
    <div class="zone-help"><div data-ze="help">${HELP.null}</div><div class="zone-pointer mono" data-ze="pointer">&nbsp;</div></div>
    <div class="zone-wrap">
      <div class="zone-stage" data-ze="stage">
        <img data-ze="img" alt="Camera picture">
        <canvas data-ze="canvas"></canvas>
        <div class="zone-empty" data-ze="empty" hidden></div>
      </div>
      <div class="zone-side">
        <b>What is drawn</b>
        <div class="zone-list" data-ze="list"></div>
        <b>Why each one is drawn</b>
        <div class="legend">
          <div><span class="sw" style="background:${COL.line}"></span><b>1 Perimeter line</b> → a person on it = Climbing over the wall; throws in / out</div>
          <div><span class="sw" style="background:${COL.near}"></span><b>2 Outside region</b> → Loitering, the thrower (throws in); with “ground”: Unattended object, where a throw landed</div>
          <div><span class="sw" style="background:${COL.inside}"></span><b>3 Inside region</b> → the thrower of a throw out; with “ground”: Unattended object, where a throw landed</div>
          <div><span class="sw" style="background:${COL.band}"></span><b>4 Throw band</b> → Person throws something over the wall</div>
          <div><span class="sw" style="background:${COL.ignore}"></span><b>No-detection</b> (if needed) → nothing there alerts</div>
          <div><span class="sw" style="background:${COL.watch}"></span><b>Watch</b> (rarely) → only for a custom rule</div>
          <div><span class="sw" style="background:${COL.count}"></span><b>Counting line</b> → Vehicles tab: In (towards the arrow) / Out</div>
          <div>Inside the wall with no region: people are not reported (they belong there).</div>
        </div>
      </div>
    </div>
    <div class="modal-backdrop" data-ze="name-modal" hidden>
      <form class="modal form" data-ze="name-form" autocomplete="off">
        <div class="card-head"><h2 class="card-title" data-ze="name-title">Name this region</h2></div>
        <label>Name <input name="name" required maxlength="40" pattern="[A-Za-z0-9][A-Za-z0-9 ._\\-]{0,39}"
          title="1–40 letters, numbers, spaces, dots, dashes"></label>
        <label class="check" data-ze="ground-wrap" hidden><input type="checkbox" name="ground" checked>
          <span><b>Also watch the ground here for objects</b> (landing memory) — anything new left or thrown here, even what the
          detector has no name for. Untick for ground that is never empty: a road, a busy path, parked vehicles, plants that move.</span></label>
        <div class="form-result bad" data-ze="name-msg"></div>
        <div class="pop-actions"><button type="button" class="btn ghost" data-ze="name-cancel">Cancel</button>
          <button type="submit" class="btn primary">Save name</button></div>
      </form>
    </div>`;

  const regions = () => S.zone.regions;
  const msg = (t, ok) => { const e = id('msg'); e.className = `form-result ${ok ? 'good' : 'bad'}`; e.textContent = t; };

  /* ─── geometry (zones.py) ─── */
  function closestSeg(p, line) {
    let best = null, seg = null;
    for (let i = 0; i < line.length - 1; i++) {
      const a = line[i], b = line[i + 1], dx = b[0] - a[0], dy = b[1] - a[1], L = dx * dx + dy * dy;
      const t = L ? Math.max(0, Math.min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L)) : 0;
      const d = (p[0] - a[0] - t * dx) ** 2 + (p[1] - a[1] - t * dy) ** 2;
      if (best === null || d < best) { best = d; seg = [a, b]; }
    }
    return seg;
  }
  const sideOf = (p, [a, b]) => (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0]);
  function isOutside(p, z) {
    if (z.line.length < 2 || !z.outside) return null;
    const so = sideOf(z.outside, closestSeg(z.outside, z.line)), sp = sideOf(p, closestSeg(p, z.line));
    return so !== 0 && sp * so > 0;
  }
  function inPoly(p, poly) {
    let ins = false;
    for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
      const [xi, yi] = poly[i], [xj, yj] = poly[j];
      if ((yi > p[1]) !== (yj > p[1]) && p[0] < (xj - xi) * (p[1] - yi) / ((yj - yi) || 1e-12) + xi) ins = !ins;
    }
    return ins;
  }
  function meaning(p) {
    const z = S.zone;
    if (regions().some(r => r.kind === 'ignore' && inPoly(p, r.points))) return 'ignored';
    const names = regions().filter(r => !['ignore', 'band', 'landing'].includes(r.kind) && inPoly(p, r.points));
    const o = isOutside(p, z);
    const parts = [];
    names.filter(r => r.kind === 'near').forEach(r => parts.push(`OUTSIDE REGION “${r.name}” → loitering / unattended object after the time set`));
    regions().filter(r => r.kind === 'inside' && inPoly(p, r.points)).forEach(r => parts.push(`inside region “${r.name}” (a thrower of a throw out)`));
    names.filter(r => r.kind === 'watch').forEach(r => parts.push(`in watch region “${r.name}” (custom rules only)`));
    if (o === true) parts.push('outside the wall');
    regions().filter(r => (r.kind === 'band' || r.kind === 'landing') && inPoly(p, r.points))
      .forEach(r => parts.push(r.kind === 'band' ? `throw band “${r.name}” (thrown objects)` : `landing zone “${r.name}” (new objects)`));
    if (!parts.length) return o === null && !regions().length ? 'draw the perimeter line and the outside region' : 'inside → not reported';
    return parts.join(' · ');
  }

  /* ─── drawing ─── */
  function sizeCanvas() {
    const c = id('canvas'), img = id('img'), r = devicePixelRatio || 1;
    const w = img.clientWidth || id('stage').clientWidth, h = img.clientHeight || Math.round(w * 9 / 16);
    c.width = Math.round(w * r); c.height = Math.round(h * r);
    if (!img.naturalWidth) id('stage').style.minHeight = `${h}px`;
  }
  const centroid = (pts) => [pts.reduce((s, p) => s + p[0], 0) / pts.length, pts.reduce((s, p) => s + p[1], 0) / pts.length];
  function draw() {
    const c = id('canvas'), ctx = c.getContext('2d'), W = c.width, H = c.height, r = devicePixelRatio || 1, z = S.zone || empty();
    ctx.clearRect(0, 0, W, H);
    const P = (p) => [p[0] * W, p[1] * H];
    const poly = (pts, fill, stroke, closed = true, dash = []) => {
      if (!pts.length) return;
      ctx.beginPath(); pts.forEach((p, i) => { const [x, y] = P(p); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
      if (closed) ctx.closePath();
      if (fill) { ctx.fillStyle = fill; ctx.fill(); }
      ctx.setLineDash(dash.map(d => d * r)); ctx.strokeStyle = stroke; ctx.lineWidth = 2.5 * r; ctx.stroke(); ctx.setLineDash([]);
    };
    const dots = (pts, col) => pts.forEach(p => { const [x, y] = P(p); ctx.beginPath(); ctx.arc(x, y, 4.5 * r, 0, 7); ctx.fillStyle = col; ctx.fill();
                                                   ctx.lineWidth = 1.5 * r; ctx.strokeStyle = '#000'; ctx.stroke(); });
    const label = (text, p, col) => { const [x, y] = P(p); ctx.font = `600 ${14.5 * r}px "Open Sans", sans-serif`;
      const w = ctx.measureText(text).width + 10 * r; ctx.fillStyle = 'rgba(0,0,0,.65)'; ctx.fillRect(x - w / 2, y - 10 * r, w, 20 * r);
      ctx.fillStyle = col; ctx.textAlign = 'center'; ctx.textBaseline = 'middle'; ctx.fillText(text, x, y); };
    const fill = { alert: 'rgba(239,68,68,.28)', watch: 'rgba(59,130,246,.25)', ignore: 'rgba(138,143,153,.35)',
                   near: 'rgba(168,85,247,.22)', band: 'rgba(250,204,21,.16)', landing: 'rgba(132,204,22,.14)' };
    z.regions.forEach(rg => { poly(rg.points, fill[rg.kind], COL[rg.kind], true, rg.kind === 'band' || rg.kind === 'landing' ? [8, 5] : []);
                              label(rg.name, centroid(rg.points), '#fff'); });
    if (z.line.length >= 2) {
      poly(z.line, null, COL.line, false); dots(z.line, COL.line);
      if (z.outside) {
        for (let i = 0; i < z.line.length - 1; i++) {
          const a = z.line[i], b = z.line[i + 1], m = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
          const dxp = (b[0] - a[0]) * W, dyp = (b[1] - a[1]) * H, L = Math.hypot(dxp, dyp) || 1;
          let n = [-dyp / L * 34 * r, dxp / L * 34 * r];
          const test = [m[0] + n[0] / W * 0.5, m[1] + n[1] / H * 0.5];
          if (!isOutside(test, z)) n = [-n[0], -n[1]];
          const [mx, my] = P(m); arrow(ctx, mx, my, mx + n[0], my + n[1], COL.line, r);
        }
      }
    } else if (z.line.length === 1) dots(z.line, COL.line);
    if (z.outside) { const [x, y] = P(z.outside); ctx.beginPath(); ctx.arc(x, y, 7 * r, 0, 7); ctx.fillStyle = COL.line; ctx.fill();
                     label('OUTSIDE', [z.outside[0], Math.max(0.03, z.outside[1] - 0.05)], COL.line); }
    (z.counts || []).forEach(c => {
      poly(c.points, null, COL.count, false); dots(c.points, COL.count);
      const i = Math.floor((c.points.length - 1) / 2), a = c.points[i], b = c.points[i + 1], m = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
      const dxp = (b[0] - a[0]) * W, dyp = (b[1] - a[1]) * H, L = Math.hypot(dxp, dyp) || 1;
      let n = [-dyp / L * 40 * r, dxp / L * 40 * r];
      if (Math.sign(sideOf([m[0] + n[0] / W, m[1] + n[1] / H], closestSeg(c.in, c.points))) !== Math.sign(sideOf(c.in, closestSeg(c.in, c.points)))) n = [-n[0], -n[1]];
      const [mx, my] = P(m); arrow(ctx, mx, my, mx + n[0], my + n[1], COL.count, r);
      label(`${c.name} · IN`, [m[0] + n[0] * 1.6 / W, m[1] + n[1] * 1.6 / H], COL.count);
    });
    if (S.countPts) { poly(S.countPts, null, COL.count, false, [6, 4]); dots(S.countPts, COL.count); }
    if (S.draft && S.draft.pts.length) {
      const pts = S.hover ? [...S.draft.pts, S.hover] : S.draft.pts;
      poly(pts, null, COL.draft, false, [6, 4]); dots(S.draft.pts, COL.draft);
    }
  }
  function arrow(ctx, x1, y1, x2, y2, col, r) {
    ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.strokeStyle = col; ctx.lineWidth = 2.5 * r; ctx.stroke();
    const a = Math.atan2(y2 - y1, x2 - x1), h = 9 * r;
    ctx.beginPath(); ctx.moveTo(x2, y2); ctx.lineTo(x2 - h * Math.cos(a - 0.5), y2 - h * Math.sin(a - 0.5));
    ctx.lineTo(x2 - h * Math.cos(a + 0.5), y2 - h * Math.sin(a + 0.5)); ctx.closePath(); ctx.fillStyle = col; ctx.fill();
  }

  function renderList() {
    const z = S.zone || empty(), rows = [];
    rows.push(`<div class="zone-item"><span><span class="sw" style="background:${COL.line}"></span>Perimeter line · ${z.line.length >= 2 ? `${z.line.length} points` : '<i>not drawn</i>'}</span>
      ${z.line.length ? '<button class="btn sm danger-ghost" data-zdel="line" title="Delete">✕</button>' : ''}</div>`);
    rows.push(`<div class="zone-item"><span><span class="sw" style="background:${COL.line}"></span>Outside side · ${z.outside ? 'set' : '<i>not set — draw the outside region</i>'}</span>
      ${z.outside ? '<button class="btn sm danger-ghost" data-zdel="outside" title="Delete">✕</button>' : ''}</div>`);
    z.regions.forEach((rg, i) => {
      const locked = !team && TEAM_KINDS.includes(rg.kind);           // the team's: shown, not changed here
      rows.push(`<div class="zone-item"><span><span class="sw" style="background:${COL[rg.kind] || '#999'}"></span>
      ${locked ? `<b>${escapeHtml(rg.name)}</b>` : `<button class="link-btn" data-zren="${i}" title="Rename">${escapeHtml(rg.name)}</button>`}
      · ${SHORT[rg.kind] || rg.kind} · ${rg.points.length} corners${locked ? ' · <span class="muted">set by Trinetra</span>' : ''}
      ${['near', 'inside'].includes(rg.kind) ? `<label class="zone-ground" title="Also watch the ground here for objects (landing memory)"><input type="checkbox" data-zground="${i}"${rg.ground ? ' checked' : ''}${locked ? ' disabled' : ''}> ground</label>` : ''}</span>
      ${locked ? '' : `<button class="btn sm danger-ghost" data-zdel="r:${i}" title="Delete">✕</button>`}</div>`);
    });
    (z.counts || []).forEach((c, i) => {
      rows.push(`<div class="zone-item"><span><span class="sw" style="background:${COL.count}"></span>
      ${team ? `<button class="link-btn" data-zcren="${i}" title="Rename">${escapeHtml(c.name)}</button>` : `<b>${escapeHtml(c.name)}</b>`}
      · counting line · ${c.points.length} points${team ? '' : ' · <span class="muted">set by Trinetra</span>'}</span>
      ${team ? `<span><button class="btn sm" data-zcflip="${i}" title="Swap In and Out">⇄ In / Out</button>
      <button class="btn sm danger-ghost" data-zdel="c:${i}" title="Delete">✕</button></span>` : ''}</div>`);
    });
    const tl = groundTiles(z);
    if (tl.areas) {
      const ms = 70 + 21 * tl.tiles, big = tl.tiles > 16;
      rows.push(`<div class="zone-item zone-cost${big ? ' warn' : ''}" data-ze="cost"><span>Landing memory: <b>${tl.areas}</b> area${tl.areas > 1 ? 's' : ''},
        <b>${tl.tiles}</b> tile${tl.tiles > 1 ? 's' : ''} · about ${ms} ms a check${big ? ' — <b>too big</b> for 25 fps next to a throw camera: make the areas smaller, or untick “ground” where it is not needed' : ''}</span></div>`);
    }
    id('list').innerHTML = rows.join('');
  }
  /* the landing memory's tiles — the same grid as backend/pipeline/patchcore.py tile_grid + bank.py _touches: 288 px
     tiles, 32 px overlap, over 1920x1080, only those an area reaches into (a size guard for the Jetson) */
  function groundTiles(z) {
    const FW = 1920, FH = 1080, T = 288, STEP = 256;
    const starts = (lo, hi) => { if (hi - lo <= T) return [lo]; const o = []; let x = lo; while (x + T < hi) { o.push(x); x += STEP; } o.push(hi - T); return o; };
    const areas = (z.regions || []).filter(r => r.kind === 'landing' || (['near', 'inside'].includes(r.kind) && r.ground));
    const set = new Set();
    for (const r of areas) {
      const xs = r.points.map(p => p[0] * FW), ys = r.points.map(p => p[1] * FH);
      let l = Math.max(0, Math.round(Math.min(...xs))), t = Math.max(0, Math.round(Math.min(...ys)));
      let rr = Math.min(FW, Math.round(Math.max(...xs))), b = Math.min(FH, Math.round(Math.max(...ys)));
      if (rr - l < T) { l = Math.max(0, Math.min(l - Math.floor((T - (rr - l)) / 2), FW - T)); rr = l + T; }
      if (b - t < T) { t = Math.max(0, Math.min(t - Math.floor((T - (b - t)) / 2), FH - T)); b = t + T; }
      for (const y of starts(t, b)) for (const x of starts(l, rr)) {
        const touch = r.points.some(p => p[0] * FW >= x && p[0] * FW <= x + T && p[1] * FH >= y && p[1] * FH <= y + T)
          || [...Array(9).keys()].some(i => [...Array(9).keys()].some(j => inPoly([(x + T * i / 8) / FW, (y + T * j / 8) / FH], r.points)));
        if (touch) set.add(`${x},${y}`);
      }
    }
    return { areas: areas.length, tiles: set.size };
  }
  function remember() { S.hist.push(JSON.stringify(S.zone)); if (S.hist.length > 60) S.hist.shift(); S.dirty = true; msg('not saved', false); }
  const changed = () => { renderList(); draw(); };

  /* ─── naming ─── */
  function askName(title, value, ground) {          // ground: undefined = no tick box, else its starting state
    return new Promise(res => {
      const m = id('name-modal'), f = id('name-form');
      id('name-title').textContent = title; f.elements.name.value = value; id('name-msg').textContent = '';
      id('ground-wrap').hidden = ground === undefined; f.elements.ground.checked = ground !== false;
      m.hidden = false; f.elements.name.focus(); f.elements.name.select();
      const done = (v) => { m.hidden = true; f.onsubmit = null; id('name-cancel').onclick = null; res(v); };
      id('name-cancel').onclick = () => done(null);
      f.onsubmit = (e) => {
        e.preventDefault();
        const v = f.elements.name.value.trim();
        const others = askName.counts ? (S.zone.counts || []) : S.zone.regions;
        if (others.some(r => r.name.toLowerCase() === v.toLowerCase() && r.name !== value)) { id('name-msg').textContent = `Another ${askName.counts ? 'counting line' : 'region'} already has this name.`; return; }
        done(v);
      };
    });
  }
  function nextName(kind) {
    const base = { alert: 'Alert', watch: 'Gate', ignore: 'No detection', near: 'Outside', inside: 'Inside', band: 'Band', landing: 'Landing', count: 'Line' }[kind];
    const list = kind === 'count' ? (S.zone.counts || []) : S.zone.regions;
    for (let i = 1; ; i++) if (!list.some(r => r.name.toLowerCase() === `${base} ${i}`.toLowerCase())) return `${base} ${i}`;
  }
  async function askCountName(title, value) { askName.counts = true; try { return await askName(title, value); } finally { askName.counts = false; } }

  async function finishDraft() {
    const d = S.draft; S.draft = null;
    if (!d) return;
    if (d.tool === 'line' && d.pts.length >= 2) { remember(); S.zone.line = d.pts; }
    if (d.tool === 'count' && d.pts.length >= 2) {
      if ((S.zone.counts || []).length >= 4) { msg('At most 4 counting lines per camera.', false); changed(); return; }
      S.countPts = d.pts; id('help').innerHTML = HELP.countIn; changed(); return;     // next click: the In side
    }
    if (REGION_TOOLS.includes(d.tool) && d.pts.length >= 3) {
      changed();
      const gk = ['near', 'inside'].includes(d.tool);
      const name = await askName(`Name this ${KIND[d.tool].toLowerCase()}`, nextName(d.tool), gk ? true : undefined);
      if (name) {
        remember();
        S.zone.regions.push({ name, kind: d.tool, points: d.pts, ...(gk && id('name-form').elements.ground.checked ? { ground: true } : {}) });
        if (d.tool === 'near' && !S.zone.outside)        // the first outside region tells the line which side is outside
          S.zone.outside = [d.pts.reduce((a, p) => a + p[0], 0) / d.pts.length, d.pts.reduce((a, p) => a + p[1], 0) / d.pts.length];
      }
    }
    changed();
  }
  const pointAt = (ev) => { const rc = id('canvas').getBoundingClientRect();
    return [Math.min(1, Math.max(0, (ev.clientX - rc.left) / rc.width)), Math.min(1, Math.max(0, (ev.clientY - rc.top) / rc.height))]; };
  const nearPx = (a, b) => { const rc = id('canvas').getBoundingClientRect(); return Math.hypot((a[0] - b[0]) * rc.width, (a[1] - b[1]) * rc.height); };

  function setTool(t) {
    finishDraft(); S.countPts = null;
    S.tool = S.tool === t ? null : t;
    root.querySelectorAll('.zone-tools button').forEach(b => b.classList.toggle('active', b.dataset.tool === S.tool));
    id('help').innerHTML = HELP[S.tool];
  }
  async function onClick(ev) {
    if (!S.tool || !S.cam || !id('name-modal').hidden) return;
    const p = pointAt(ev);
    if (S.tool === 'outside') { remember(); S.zone.outside = p; changed(); return; }
    if (S.countPts) {                                        // the In side of the counting line just drawn
      const pts = S.countPts;
      if (Math.abs(sideOf(p, closestSeg(p, pts))) < 1e-4) { msg('Click beside the line, not on it.', false); return; }
      S.countPts = null;
      const name = await askCountName('Name this counting line', nextName('count'));
      if (name) { remember(); S.zone.counts = [...(S.zone.counts || []), { name, points: pts, in: p }]; }
      id('help').innerHTML = HELP[S.tool]; changed(); return;
    }
    if (!S.draft) S.draft = { tool: S.tool, pts: [] };
    const pts = S.draft.pts;
    if (S.tool !== 'line' && S.tool !== 'count' && pts.length >= 3 && nearPx(p, pts[0]) < 12) { finishDraft(); return; }
    if (pts.length && nearPx(p, pts[pts.length - 1]) < 3) return;      // the second click of a double-click
    pts.push(p); draw();
  }
  function onMove(ev) {
    const p = pointAt(ev); S.hover = S.draft ? p : null;
    if (S.draft) draw();
    if (S.zone) id('pointer').textContent = `Pointer: a person standing here → ${meaning(p)}`;
  }
  function undo() {
    if (S.draft && S.draft.pts.length) { S.draft.pts.pop(); if (!S.draft.pts.length) S.draft = null; draw(); return; }
    if (!S.hist.length) return;
    S.zone = JSON.parse(S.hist.pop()); S.dirty = true; changed();
  }
  async function save() {
    await finishDraft();
    if (S.countPts) { msg('Click the In side of the new counting line first (or Esc to drop it).', false); return; }
    const nr = team && !S.zone.outside && S.zone.regions.find(r => r.kind === 'near');   // side removed from the list: the outside region gives it again
    if (nr) S.zone.outside = [nr.points.reduce((a, p) => a + p[0], 0) / nr.points.length, nr.points.reduce((a, p) => a + p[1], 0) / nr.points.length];
    if (S.zone.line.length >= 2 && !S.zone.outside) { msg(team ? 'Draw the outside region (2) — it tells the line which side is outside.' : 'Mark the outside side first (tool “Outside side”).', false); return; }
    if (S.zone.regions.some(r => r.kind === 'band') && S.zone.line.length < 2) { msg('A throw band needs the perimeter line (the wall top) through it.', false); return; }
    try {
      const out = await apiPut(opts.zoneUrl(S.cam), S.zone);
      S.zone = { ...empty(), ...out.zone }; S.dirty = false; S.hist = [];
      msg(`Saved — used by the pipeline ${out.applied}.`, true); changed();
      opts.onSaved && opts.onSaved(S.cam, S.zone);
    } catch (e) { msg(e.message, false); }
  }
  function showEmpty(text) { const e = id('empty'); e.hidden = false; e.textContent = text; }

  async function open(cam, refresh = false) {
    if (S.dirty && cam !== S.cam && !confirm('The zones of this camera are not saved. Leave them?')) { id('cam').value = S.cam; return; }
    S.cam = cam || S.cam; S.draft = null; S.dirty = false; S.hist = []; id('msg').textContent = '';
    if (!S.cam) { S.zone = empty(); showEmpty('No camera yet: cameras are added on the DeepStream page (Trinetra team).'); changed(); return; }
    try {
      const z = await apiGet(opts.zoneUrl(S.cam));
      S.zone = { ...empty(), ...z, regions: [...(z.regions || []),
        ...(z.alert || []).map((p, i) => ({ name: `Alert ${i + 1}`, kind: 'alert', points: p })),
        ...(z.ignore || []).map((p, i) => ({ name: `Ignore ${i + 1}`, kind: 'ignore', points: p }))] };
      delete S.zone.alert; delete S.zone.ignore;
    } catch (_) { S.zone = empty(); }
    showEmpty('Taking a picture from the camera…');
    const img = id('img');
    img.onload = () => { id('empty').hidden = true; id('stage').style.minHeight = ''; sizeCanvas(); draw(); };
    img.onerror = async () => {
      let why = 'no picture from this camera';
      try { const r = await fetch(img.src, { credentials: 'same-origin' }); why = (await r.json()).detail || why; } catch (_) { }
      showEmpty(`${why}\nCheck the camera, then “New picture”.`); sizeCanvas(); draw();
    };
    img.src = opts.frameUrl(S.cam, refresh) + `${opts.frameUrl(S.cam, refresh).includes('?') ? '&' : '?'}t=${Date.now()}`;
    changed();
  }
  function setCameras(names, pick) {
    const sel = id('cam');
    sel.innerHTML = names.map(n => `<option value="${escapeHtml(n)}">${escapeHtml(n)}</option>`).join('') || '<option value="">no cameras</option>';
    S.cam = (pick && names.includes(pick)) ? pick : (names.includes(S.cam) ? S.cam : names[0] || null);
    sel.value = S.cam || '';
  }

  /* ─── wiring ─── */
  id('cam').addEventListener('change', (e) => open(e.target.value));
  id('refresh').addEventListener('click', () => open(S.cam, true));
  root.querySelectorAll('.zone-tools button').forEach(b => b.addEventListener('click', () => setTool(b.dataset.tool)));
  id('undo').addEventListener('click', undo);
  id('clear').addEventListener('click', () => {
    if (!confirm(team ? 'Clear every zone of this camera? (Save to keep it that way.)'
                      : 'Clear the perimeter line and your regions of this camera? (Trinetra\'s regions stay. Save to keep it that way.)')) return;
    remember(); S.zone = { ...empty(), regions: team ? [] : S.zone.regions.filter(r => TEAM_KINDS.includes(r.kind)), counts: team ? [] : (S.zone.counts || []) };
    S.draft = null; S.countPts = null; changed(); });
  id('save').addEventListener('click', save);
  id('list').addEventListener('change', (e) => {
    const g = e.target.closest('[data-zground]'); if (!g) return;
    remember(); const rg = S.zone.regions[Number(g.dataset.zground)];
    if (g.checked) rg.ground = true; else delete rg.ground;
    changed();
  });
  id('list').addEventListener('click', async (e) => {
    const ren = e.target.closest('[data-zren]');
    if (ren) {
      const rg = S.zone.regions[Number(ren.dataset.zren)];
      const name = await askName('Rename the region', rg.name);
      if (name && name !== rg.name) { remember(); rg.name = name; changed(); }
      return;
    }
    const cr = e.target.closest('[data-zcren]');
    if (cr) {
      const c = S.zone.counts[Number(cr.dataset.zcren)];
      const name = await askCountName('Rename the counting line', c.name);
      if (name && name !== c.name) { remember(); c.name = name; changed(); }
      return;
    }
    const fl = e.target.closest('[data-zcflip]');
    if (fl) {                                                // In ⇄ Out: the In point mirrored through the line
      remember(); const c = S.zone.counts[Number(fl.dataset.zcflip)];
      const [a, b2] = closestSeg(c.in, c.points), dx = b2[0] - a[0], dy = b2[1] - a[1], L = dx * dx + dy * dy || 1;
      const t = ((c.in[0] - a[0]) * dx + (c.in[1] - a[1]) * dy) / L, q = [a[0] + t * dx, a[1] + t * dy];
      c.in = [Math.min(0.99, Math.max(0.01, 2 * q[0] - c.in[0])), Math.min(0.99, Math.max(0.01, 2 * q[1] - c.in[1]))];
      changed(); return;
    }
    const b = e.target.closest('[data-zdel]'); if (!b) return; remember();
    const k = b.dataset.zdel;
    if (k === 'line') S.zone.line = []; else if (k === 'outside') S.zone.outside = null;
    else if (k.startsWith('c:')) S.zone.counts.splice(Number(k.split(':')[1]), 1);
    else S.zone.regions.splice(Number(k.split(':')[1]), 1);
    changed();
  });
  const cv = id('canvas');
  cv.addEventListener('click', onClick);
  cv.addEventListener('dblclick', (e) => { e.preventDefault(); finishDraft(); });
  cv.addEventListener('mousemove', onMove);
  cv.addEventListener('mouseleave', () => { S.hover = null; id('pointer').innerHTML = '&nbsp;'; draw(); });
  document.addEventListener('keydown', (e) => {
    if (!root.offsetParent || e.target.closest('input,select,textarea')) return;
    if (e.key === 'Enter') finishDraft();
    if (e.key === 'Escape') { S.draft = null; S.countPts = null; if (S.tool) id('help').innerHTML = HELP[S.tool]; draw(); }
    if ((e.ctrlKey || e.metaKey) && e.key === 'z') { e.preventDefault(); undo(); }
  });
  window.addEventListener('resize', () => { sizeCanvas(); draw(); });
  window.addEventListener('beforeunload', (e) => { if (S.dirty) { e.preventDefault(); e.returnValue = ''; } });
  return { open, setCameras, get camera() { return S.cam; }, get dirty() { return S.dirty; } };
}
