/* CLIENT ACCESS (Settings, Trinetra team; 29 Nov 2026): one switch per team tool — on = the client's admins have it,
   and users whom an admin gives its permission (Users page). /api/site/features */
(function () {
  const $ = (id) => document.getElementById(id);
  function render(list) {
    $('feat-list').innerHTML = list.map(f => `<div class="setting-row">
        <div><div class="setting-label">${escapeHtml(f.label)}</div><div class="setting-hint">${escapeHtml(f.help)}</div></div>
        <label class="as-switch" title="${f.on ? 'On: the client has it' : 'Off: the Trinetra team only'}"><input type="checkbox" data-feat="${escapeHtml(f.key)}"${f.on ? ' checked' : ''}><span class="as-track"></span></label>
      </div>`).join('');
  }
  async function load() {
    try { const r = await fetch('/api/site/features', { credentials: 'same-origin' }); render((await r.json()).features); }
    catch (e) { $('feat-list').textContent = 'Not available: ' + e.message; }
  }
  document.addEventListener('DOMContentLoaded', () => {
    load();
    $('feat-list').addEventListener('change', async (e) => {
      const t = e.target.closest('[data-feat]'); if (!t) return;
      try {
        const d = await apiPut('/api/site/features', { [t.dataset.feat]: t.checked });
        render(d.features);
        toast(`${d.features.find(f => f.key === t.dataset.feat).label}: ${t.checked ? 'on for the client' : 'Trinetra team only'}`);
      } catch (err) { toast(err.message); load(); }
    });
  });
})();
