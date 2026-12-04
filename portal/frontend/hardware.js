'use strict';
// The Hardware section: physical servers managed through their controller (Dell iDRAC). Loaded before app.js; it only
// defines functions, which use app.js's helpers ($, esc, api, toast, can, state, store, openDrawer, closeDrawer, made) when called.

const hw = { list: null, sel: null, tab: 'dashboard', logKind: 'sel', data: {}, tabError: '', loadedAt: 0, listAt: 0, busy: false };
const HW_TABS = [['dashboard', 'Dashboard'], ['system', 'System'], ['history', 'History'], ['storage', 'Storage'], ['config', 'Configuration'], ['bios', 'BIOS'], ['maintenance', 'Maintenance'], ['idrac', 'iDRAC settings'], ['logs', 'Logs and jobs']];
// While something on the Configuration or BIOS tab is edited and not yet saved, the page is not refreshed under the user.
['input', 'change'].forEach((kind) => document.addEventListener(kind, (event) => { if (event.target.closest && event.target.closest('#hw-root .hw-edit')) hw.dirty = true; }, true));
const HW_POWER = {      // action -> label, and a question to ask first when it interrupts the server
  on: ['Power on', ''], shutdown: ['Graceful shutdown', 'Shut the operating system down and power the server off?'],
  restart: ['Restart', 'Restart the server? The operating system is asked to restart where the controller supports it.'],
  off: ['Power off (forced)', 'Cut the power now? The operating system gets no chance to shut down, as if the power cable was pulled.'],
  reset: ['Reset (forced)', 'Reset the server now? The operating system gets no chance to shut down.'],
  cycle: ['Power cycle', 'Power the server off and on again now? The operating system gets no chance to shut down.'],
  nmi: ['Send NMI', 'Send a non-maskable interrupt? Most operating systems stop and write a crash dump.'],
};
const HW_HEALTH = { ok: ['online', 'Healthy'], warning: ['paused', 'Warning'], critical: ['offline', 'Critical'], unknown: ['', 'Unknown'] };
const hwHealth = (word, text) => { const [cls, label] = HW_HEALTH[word] || HW_HEALTH.unknown; return `<span class="badge ${cls}">${esc(text || label)}</span>`; };
const hwPowerBadge = (power) => `<span class="badge ${power === 'on' ? 'running' : power === 'off' ? 'stopped' : ''}">${power === 'on' ? 'On' : power === 'off' ? 'Off' : esc(power || 'unknown')}</span>`;
const hwTime = (text) => { const d = new Date(text); return text && !Number.isNaN(d.getTime()) ? d.toLocaleString() : esc(text || '-'); };
const hwNum = (value, unit) => (value === null || value === undefined || value === '' ? '-' : `${esc(value)}${unit ? ' ' + unit : ''}`);
const hwPath = (rest = '') => `/hardware/${encodeURIComponent(hw.sel)}${rest}`;

async function loadHardware(fresh) {
  try { hw.list = await api('/hardware' + (fresh ? '?fresh=1' : '')); } catch (err) { hw.list = hw.list || []; }
  hw.listAt = Date.now();
  if (hw.sel && !hw.list.some((s) => s.name === hw.sel)) hw.sel = null;
  if (hw.sel) await loadHwTab();
}

async function loadHwTab() {
  const name = hw.sel, tab = hw.tab, kind = hw.logKind;
  if (!name) return;
  try {
    if (tab === 'dashboard') hw.data.dashboard = await api(hwPath('/dashboard'));
    else if (tab === 'system') hw.data.system = await api(hwPath('/system'));
    else if (tab === 'history' && hw.span === 'archive') {      // history that left the portal: read from the bucket for the chosen days
      hw.data.history = hw.arFirst && hw.arLast ? await api(`/archive/history/server/${encodeURIComponent(name)}?first=${hw.arFirst}&last=${hw.arLast}`)
        : { metrics: {}, archive: true, choose: true, interval: 300, keep_days: 0, since: 0, until: 1 };
    } else if (tab === 'history') hw.data.history = await api(`/history/server/${encodeURIComponent(name)}?span=${hw.span || '24h'}`);
    else if (tab === 'storage') hw.data.storage = await api(hwPath('/storage'));
    else if (tab === 'config') { hw.data.config = await api(hwPath('/config')); hw.order = null; }
    else if (tab === 'bios') hw.data.bios = await api(hwPath('/bios'));
    else if (tab === 'maintenance') hw.data.maintenance = await api(hwPath('/maintenance'));
    else if (tab === 'idrac') hw.data.idrac = await api(hwPath('/settings'));
    else if (kind === 'jobs') hw.data.jobs = await api(hwPath('/jobs'));
    else hw.data[kind] = await api(hwPath('/logs/' + kind));
    hw.tabError = '';
  } catch (err) { hw.tabError = err.message; }
  hw.loadedAt = Date.now();
  if (state.view === 'hardware' && hw.sel === name) renderHardware();
}

function renderHardware() {
  // Keep what is being typed (a note) across the page's background refreshes, and fetch again when what is shown got old.
  const typing = document.activeElement && document.activeElement.closest && document.activeElement.closest('#hw-root') && ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName);
  if (hw.dirty && hw.sel && ['config', 'bios', 'maintenance', 'idrac'].includes(hw.tab) && $('#hw-root')) return;      // unsaved edits: leave the page as it is
  const fromArchive = hw.sel && hw.tab === 'history' && hw.span === 'archive';      // read once on request, not again every few seconds
  if (!hw.busy && state.user && !fromArchive && ((hw.sel && Date.now() - hw.loadedAt > 15000) || (!hw.sel && Date.now() - hw.listAt > 20000))) {
    hw.busy = true;
    (hw.sel ? loadHwTab() : loadHardware()).finally(() => { hw.busy = false; if (state.view === 'hardware' && !hw.sel) renderHardware(); });
  }
  if (typing) return;
  if (hw.sel) drawHwServer(); else drawHwList();
}

const HW_BOOT = { Pxe: 'Network (PXE)', Cd: 'Virtual CD/DVD', Hdd: 'Hard disk', BiosSetup: 'BIOS setup', None: 'Normal boot order' };
const hwScope = () => (hw.list || []).filter((s) => !state.region || s.region === state.region);

function drawHwList() {
  $('#view-title').textContent = 'Servers';
  $('#view-actions').innerHTML = '<button class="primary" data-act="hw-add" data-perm="hardware.manage">Add a server</button>';
  const list = hw.list;
  const inScope = hwScope();
  const operate = can('hardware.operate'), manage = can('hardware.manage');
  hw.picked = new Set([...(hw.picked || [])].filter((n) => inScope.some((s) => s.name === n)));      // a server that left the list is no longer chosen
  const picked = hw.picked, what = ($('#hw-bulk-what') || {}).value || '';
  const bulk = operate && picked.size ? `<div class="hw-bulk" role="group" aria-label="Action on the chosen servers"><strong>${picked.size} server${picked.size === 1 ? '' : 's'} chosen</strong>
      <select id="hw-bulk-what" aria-label="What to do on the chosen servers" style="width:auto"><option value="">Choose what to do...</option>
        <optgroup label="Power">${Object.entries(HW_POWER).filter(([key]) => key !== 'nmi').map(([key, v]) => `<option value="power:${key}">${v[0]}</option>`).join('')}</optgroup>
        <optgroup label="Identify light"><option value="led:on">Blink the identify light</option><option value="led:off">Stop the identify light</option></optgroup>
        ${manage ? `<optgroup label="At the next start only, start from">${Object.entries(HW_BOOT).map(([key, label]) => `<option value="boot:${key}">${label}</option>`).join('')}</optgroup>
        <optgroup label="Maintenance"><option value="firmware">Update firmware from the catalogue...</option><option value="settings">Change controller settings...</option></optgroup>` : ''}</select>
      <button class="small primary" data-act="hw-bulk-go">Apply</button><button class="small" data-act="hw-pick-none">Clear the choice</button></div>` : '';
  $('#view').innerHTML = `<div id="hw-root"><p class="muted" style="margin-top:0">Physical servers, managed through their own controller (Dell iDRAC) over the network. Nothing is installed on the server: the portal reads its health, sensors, logs and inventory, and can power it on and off.${operate && inScope.length > 1 ? ' Tick servers to do one thing on several at once.' : ''}</p>
    ${bulk}
    <div class="panel table-wrap"><table><thead><tr>${operate ? `<th style="width:36px" data-act="hw-pick-all"><input type="checkbox" style="width:auto;margin:0" aria-label="Choose all servers" ${inScope.length && picked.size === inScope.length ? 'checked' : ''}></th>` : ''}<th>Name</th><th>Health</th><th>Power</th><th>Model</th><th>Service tag</th><th>Controller</th><th>Address</th><th>Region</th><th>KVM node</th><th></th></tr></thead>
    <tbody>${!list ? '<tr><td colspan="11" class="muted">Loading...</td></tr>' : inScope.map((s) => `<tr class="clickable" data-act="hw-open" data-name="${esc(s.name)}">
      ${operate ? `<td data-act="hw-pick" data-name="${esc(s.name)}"><input type="checkbox" style="width:auto;margin:0" aria-label="Choose ${esc(s.name)}" ${picked.has(s.name) ? 'checked' : ''}></td>` : ''}
      <td><span class="name">${esc(s.name)}</span>${s.host_name ? `<br><span class="muted">${esc(s.host_name)}</span>` : ''}</td>
      <td>${s.online ? hwHealth(s.health) : `<span class="badge offline" title="${esc(s.error || '')}">Not reachable</span>`}</td>
      <td>${s.online ? hwPowerBadge(s.power) : '-'}</td>
      <td>${esc(s.model)}</td><td class="mono">${esc(s.service_tag)}</td>
      <td>${esc(s.controller)}<br><span class="muted">${esc(s.firmware)}</span></td>
      <td class="mono">${esc(s.host)}</td><td>${esc(s.region)}</td><td>${esc(s.node || '-')}</td>
      <td class="actions"><button class="small" data-act="hw-edit" data-name="${esc(s.name)}" data-perm="hardware.manage">Edit</button>
        <button class="small danger" data-act="hw-remove" data-name="${esc(s.name)}" data-perm="hardware.manage">Remove</button></td>
    </tr>`).join('') || `<tr><td colspan="11" class="muted">${list.length ? 'No server in this region.' : 'No server yet. Add one with the address of its iDRAC.'}</td></tr>`}</tbody></table></div></div>`;
  if (what && $('#hw-bulk-what')) $('#hw-bulk-what').value = what;
}

// ------------------------------------------------ many servers at once ---
// Sends one action for the chosen servers and shows, server by server, how it went.
async function hwBulkRun(label, servers, body, button) {
  if (button) button.disabled = true;
  let done;
  try { done = await api('/hardware/bulk', { method: 'POST', body: { servers, ...body } }); } finally { if (button) button.disabled = false; }
  openDrawer(label, `<p style="margin-top:0"><strong>${done.ok} of ${done.results.length} done</strong>${done.failed ? `, <span class="error">${done.failed} not done</span>` : ''}.</p>
    <ul class="hw-results">${done.results.map((r) => `<li><span class="name">${esc(r.server)}</span><span class="badge ${r.ok ? 'online' : 'offline'}">${r.ok ? 'done' : 'not done'}</span><span>${esc(r.detail === 'done' ? '' : r.detail)}</span></li>`).join('')}</ul>
    ${body.action === 'firmware' ? '<p class="hint">A firmware update runs as a job on each controller: follow it on the page of each server under Logs and jobs, Job queue.</p>' : ''}
    <div class="toolbar"><button class="primary" data-act="close">Close</button></div>`);
  await loadHardware(true);
  if (state.view === 'hardware' && !hw.sel) drawHwList();
}

function drawHwBulkFirmware() {
  const b = store.hwb;
  openDrawer('Update firmware on several servers', `<p class="muted" style="margin-top:0">The file is sent to the controller of each chosen server. Every controller checks by itself that the file fits its server and refuses it otherwise, so a file for another model does no harm.</p>
    <p><strong>${b.servers.length} server${b.servers.length === 1 ? '' : 's'}:</strong> ${esc(b.servers.join(', '))}</p>
    ${b.files.length ? `<label class="field"><span>Update file from the catalogue</span><select id="hw-bulk-fw">${b.files.map((f) => `<option value="${esc(f.id)}">${esc([f.component, f.version].filter(Boolean).join(' ') || f.filename)} (${esc(f.filename)}${f.models ? ', for ' + esc(f.models) : ''})</option>`).join('')}</select></label>`
      : '<p class="error">The firmware catalogue is empty. Add an update file under Hardware, Firmware catalogue first.</p>'}
    <p class="hint">Do not power the servers off while a firmware job runs. Some components are updated at the next restart.</p>
    <span class="error" id="hw-error" role="alert"></span>
    <div class="toolbar">${b.files.length ? '<button class="primary" data-act="hw-bulk-fw-go">Start the update</button>' : ''}<button data-act="close">Cancel</button></div>`);
}

function drawHwBulkSettings() {
  const b = store.hwb;
  const control = (f) => {
    const attrs = `data-hw-bulk-set="${esc(f.name)}" data-kind="${esc(f.kind)}" aria-label="${esc(f.label)}"`;
    if (f.kind === 'switch') return `<select ${attrs} style="width:auto"><option value="Enabled" ${f.value === 'Enabled' ? 'selected' : ''}>On</option><option value="Disabled" ${f.value === 'Disabled' ? 'selected' : ''}>Off</option></select>`;
    if (f.kind === 'choice') return `<select ${attrs} style="width:auto">${f.options.map((o) => `<option ${o === f.value ? 'selected' : ''}>${esc(o)}</option>`).join('')}</select>`;
    return `<input ${attrs} ${f.kind === 'port' || f.kind === 'number' ? 'type="number" min="1"' : 'maxlength="254"'} value="${esc(f.value)}" autocomplete="off" spellcheck="false" style="width:auto;min-width:200px">`;
  };
  const shared = (f) => f.kind !== 'fixed' && !f.name.startsWith('IPv4.') && !f.name.startsWith('NIC.');      // the address of a controller is its own
  openDrawer('Change controller settings on several servers', `<p class="muted" style="margin-top:0">Tick the settings to change and give their new value. Only the ticked ones are sent, to the controller of every chosen server. The values shown are those of ${esc(b.servers[0])}.</p>
    <p><strong>${b.servers.length} server${b.servers.length === 1 ? '' : 's'}:</strong> ${esc(b.servers.join(', '))}</p>
    ${b.settings.groups.filter((g) => g.fields.some(shared)).map((g) => `<h3>${esc(g.title)}</h3>${g.fields.filter(shared).map((f) => `<div class="line-item">
      <label style="flex:1;display:flex;gap:8px;align-items:center;font-weight:400"><input type="checkbox" style="width:auto;margin:0" data-hw-bulk-tick="${esc(f.name)}">${esc(f.label)}</label>${control(f)}</div>`).join('')}`).join('')}
    <p class="hint">Network settings (address, VLAN) differ per server and are changed on each server's own page. Servers with an iDRAC8 refuse settings changes here.</p>
    <span class="error" id="hw-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="hw-bulk-set-go">Change on all chosen servers</button><button data-act="close">Cancel</button></div>`);
}

// ---------------------------------------------------- firmware catalogue ---
const fw = { list: null, loadedAt: 0, busy: false, error: '' };
const fwSize = (bytes) => (bytes >= 1048576 ? `${(bytes / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`);

async function loadFirmware() {
  try { fw.list = await api('/firmware'); fw.error = ''; } catch (err) { fw.error = err.message; }
  fw.loadedAt = Date.now();
}

function renderFirmware() {
  $('#view-title').textContent = 'Firmware catalogue';
  $('#view-actions').innerHTML = '<button class="primary" data-act="fw-add" data-perm="hardware.manage">Add an update file</button>';
  if (!fw.busy && state.user && Date.now() - fw.loadedAt > 30000) { fw.busy = true; loadFirmware().finally(() => { fw.busy = false; if (state.view === 'firmware') renderFirmware(); }); }
  if (!fw.list) { $('#view').innerHTML = `<div class="panel empty">${fw.error ? esc(fw.error) : 'Loading...'}</div>`; return; }
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">Dell update files kept in the portal. Add a file once, then pick it on a server's Maintenance page or for several servers at once from the Servers list, instead of uploading it again for every server. The files stay on this system, in the portal's data folder.</p>
    <div class="panel table-wrap"><table><thead><tr><th>Component</th><th>Version</th><th>File</th><th>For models</th><th>Notes</th><th>Size</th><th>Added</th><th></th></tr></thead><tbody>
    ${fw.list.map((f) => `<tr><td class="name">${esc(f.component || '-')}</td><td class="mono">${esc(f.version || '-')}</td><td class="mono wrap" style="font-size:12.5px">${esc(f.filename)}</td><td>${esc(f.models || 'not said')}</td><td class="wrap">${esc(f.notes || '')}</td>
      <td class="nowrap">${fwSize(f.size)}</td><td class="nowrap">${esc(f.created || '')}${f.created_by ? `<br><span class="muted">${esc(f.created_by)}</span>` : ''}</td>
      <td class="actions"><button class="small danger" data-act="fw-delete" data-id="${esc(f.id)}" data-name="${esc(f.filename)}" data-perm="hardware.manage">Delete</button></td></tr>`).join('')
      || '<tr><td colspan="8" class="muted">No update file yet. Download the files for your server models from Dell\'s support site, then add them here.</td></tr>'}</tbody></table></div>`;
}

function drawFwAdd() {
  openDrawer('Add an update file', `<p class="muted" style="margin-top:0">A Dell update file for a server component, as downloaded from Dell's support site (a name such as BIOS_XXXXX_WN64_2.20.1.EXE).</p>
    <label class="field"><span>Update file</span><input type="file" id="fw-file" accept=".exe,.bin,.d9,.d10,.efi"><div class="hint">Up to 2 GB. What it is for and its version are read from the file name when the boxes below are left empty.</div></label>
    <div class="row"><label class="field"><span>Component (optional)</span><input id="fw-component" maxlength="200" placeholder="BIOS" autocomplete="off"></label>
      <label class="field"><span>Version (optional)</span><input id="fw-version" maxlength="200" placeholder="2.20.1" autocomplete="off" spellcheck="false"></label></div>
    <label class="field"><span>For models (optional)</span><input id="fw-models" maxlength="200" placeholder="R640, R740" autocomplete="off"><div class="hint">Shown beside the file so the right one is picked. The controller itself checks that a file fits before it updates.</div></label>
    <label class="field"><span>Notes (optional)</span><input id="fw-notes" maxlength="200" autocomplete="off"></label>
    <p class="hint" id="fw-note"></p><span class="error" id="hw-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="fw-upload">Add to the catalogue</button><button data-act="close">Cancel</button></div>`);
}

// What the history drawer of a KVM node shows: from the portal's own store, or read back from the S3 bucket for chosen days.
function drawHwNodeHistory(name, span, h) {
  const m = h.metrics, gbs = (m['memory.used_mb'] || []).map((p) => [p[0], p[1] / 1024, p[2] / 1024, p[3] / 1024]);
  const reach = m.reachable || [];
  const days = h.archive && !h.choose ? `${h.days_found.length} day${h.days_found.length === 1 ? '' : 's'} read from the bucket${h.days_missing.length ? `, ${h.days_missing.length} not there` : ''}. ` : '';
  openDrawer(`History of ${name}`, `<div class="toolbar" style="margin-top:0">${HW_SPANS.map(([key, label]) => `<button class="small ${key === span ? 'primary' : ''}" data-act="hw-node-history" data-name="${esc(name)}" data-kind="${key}">${key === 'archive' ? 'Older (archive)' : label.replace('Last ', '')}</button>`).join('')}</div>
    ${h.archive ? `<div class="toolbar"><input type="date" id="hw-nar-first" value="${esc(h.first || '')}" aria-label="First day" style="width:auto"><span style="align-self:center">to</span>
      <input type="date" id="hw-nar-last" value="${esc(h.last || '')}" aria-label="Last day" style="width:auto"><button data-act="hw-node-history" data-name="${esc(name)}" data-kind="archive" data-id="load">Load from the archive</button></div>
      <span class="error" id="hw-error" role="alert"></span>` : ''}
    ${h.choose ? '<p class="muted">Choose the first and the last day (up to 31 days), then press "Load from the archive". This reads the daily history files that the portal sent to your S3 bucket. Set the bucket up under Hardware monitoring, Archive to S3.</p>'
    : !Object.keys(m).length ? `<p class="muted">${h.archive ? `The bucket has no history of this node for those days.${h.days_missing.length ? ` No file for: ${esc(h.days_missing.slice(0, 8).join(', '))}${h.days_missing.length > 8 ? ' ...' : ''}` : ''}` : 'Nothing has been measured for this node in the chosen time yet.'}</p>` : `
    <p class="muted">${days}${reach.length ? `The node answered ${Math.round((reach.reduce((t, p) => t + p[1], 0) / reach.length) * 1000) / 10}% of the looks. ` : ''}Measured every ${Math.max(1, Math.round(h.interval / 60))} minutes.</p>
    ${hwChart('node-mem', 'Memory in use', 'GB', [{ name: 'Memory in use', points: gbs }], h.since, h.until)}
    ${hwChart('node-cpu', 'vCPUs given to instances', 'vCPUs', [{ name: 'vCPUs given to instances', points: m['vcpus.allocated'] || [] }], h.since, h.until)}
    ${hwChart('node-vms', 'Instances', 'instances', [{ name: 'Running', points: m['instances.running'] || [] }, { name: 'All', points: m['instances.total'] || [] }], h.since, h.until)}
    ${hwChart('node-disk', 'Storage in use', 'GB', [{ name: 'Storage in use', points: m['storage.used_gb'] || [] }], h.since, h.until)}`}`);
}

function drawHwServer() {
  const server = (hw.list || []).find((s) => s.name === hw.sel) || { name: hw.sel };
  $('#view-title').textContent = `Server ${hw.sel}`;
  $('#view-actions').innerHTML = '<button data-act="hw-list">&lsaquo; All servers</button>';
  const body = hw.tabError ? `<div class="panel empty"><p class="error" style="margin:0 0 10px">${esc(hw.tabError)}</p><button data-act="hw-reload">Try again</button></div>`
    : hw.tab === 'dashboard' ? drawHwDashboard() : hw.tab === 'system' ? drawHwSystem() : hw.tab === 'history' ? drawHwHistory() : hw.tab === 'storage' ? drawHwStorage()
      : hw.tab === 'config' ? drawHwConfig() : hw.tab === 'bios' ? drawHwBios() : hw.tab === 'maintenance' ? drawHwMaintenance() : hw.tab === 'idrac' ? drawHwIdrac() : drawHwLogs();
  $('#view').innerHTML = `<div id="hw-root">
    <div class="panel" style="margin-bottom:16px"><div class="hw-head"><div><strong class="name">${esc(server.name)}</strong>
        <span class="muted">${esc([server.model, server.service_tag, server.controller].filter(Boolean).join(' · '))}</span></div>
      <span class="muted mono">${esc(server.host || '')}</span></div>
      <div class="tabs" role="tablist">${HW_TABS.filter(([key]) => key !== 'idrac' || can('hardware.manage')).map(([key, label]) => `<button role="tab" aria-selected="${key === hw.tab}" class="tab ${key === hw.tab ? 'active' : ''}" data-act="hw-tab" data-id="${key}">${label}</button>`).join('')}</div></div>
    ${body}</div>`;
}

function drawHwDashboard() {
  const d = hw.data.dashboard;
  if (!d || d.server.name !== hw.sel) return '<div class="panel empty">Loading...</div>';
  const i = d.info;
  const row = (label, value) => (value === '' || value === null || value === undefined ? '' : `<dt>${label}</dt><dd>${value}</dd>`);
  const powerOptions = d.power_actions.filter((a) => (d.power === 'on' ? a !== 'on' : a === 'on'));
  return `<div class="toolbar" style="margin-top:0">
      <select data-hw-power aria-label="Power actions" style="width:auto" data-perm="hardware.operate"><option value="">Power actions...</option>${powerOptions.map((a) => `<option value="${a}">${HW_POWER[a][0]}</option>`).join('')}</select>
      <button data-act="hw-led" data-perm="hardware.operate">${d.led ? 'Turn identify light off' : 'Turn identify light on'}</button>
      <span class="spacer"></span><span class="muted" style="align-self:center">Read ${new Date(hw.loadedAt).toLocaleTimeString()}</span>
    </div>
    <div class="hw-grid">
      <div class="panel box"><div class="box-head"><h2>Health</h2></div><div class="box-body">
        <div class="hw-health ${esc(d.health)}">${d.health === 'ok' ? 'System is healthy' : d.health === 'warning' ? 'System needs attention' : d.health === 'critical' ? 'System has a critical problem' : 'Health is not known'}</div>
        <dl class="kv" style="margin-top:12px">${d.rollups.map((r) => `<dt>${esc(r.name)}</dt><dd>${hwHealth(r.health)}</dd>`).join('')}</dl></div></div>
      <div class="panel box"><div class="box-head"><h2>System information</h2></div><div class="box-body"><dl class="kv">
        ${row('Power state', hwPowerBadge(d.power) + (d.led ? ' <span class="badge paused">identify light on</span>' : ''))}
        ${row('Model', esc(i.model))}${row('Host name', esc(i.host_name))}${row('Operating system', esc([i.os, i.os_version].filter(Boolean).join(' ')))}
        ${row('Service tag', `<span class="mono">${esc(i.service_tag)}</span>`)}${row('Asset tag', esc(i.asset_tag))}
        ${row('Processors', i.cpu ? `${i.cpu_count} x ${esc(i.cpu)}` : '')}${row('Memory', i.memory_gb ? `${esc(i.memory_gb)} GB` : '')}
        ${row('Power draw', i.watts === null || i.watts === undefined ? '' : `${esc(i.watts)} W`)}
        ${row('BIOS version', esc(i.bios))}${row('Controller', esc([i.controller, i.firmware].filter(Boolean).join(', firmware ')))}
        ${row('Controller address', i.ip ? `<span class="mono">${esc(i.ip)}</span>` : '')}${row('Controller MAC', i.mac ? `<span class="mono">${esc(i.mac)}</span>` : '')}
        ${row('License', esc(i.licenses.join(', ')))}${row('KVM node', esc(d.server.node))}${row('Region', esc(d.server.region))}
      </dl></div></div>
      <div class="panel box"><div class="box-head"><h2>Task summary</h2><button class="link" data-act="hw-log" data-id="jobs">View all jobs</button></div><div class="box-body"><dl class="kv">
        <dt>Pending</dt><dd>${d.jobs.pending}</dd><dt>In progress</dt><dd>${d.jobs.running}</dd>
        <dt>Completed</dt><dd>${d.jobs.completed}</dd><dt>Failed</dt><dd>${d.jobs.failed ? `<span class="badge failed">${d.jobs.failed}</span>` : 0}</dd></dl></div></div>
    </div>
    <div class="panel box" style="margin-top:20px"><div class="box-head"><h2>Recent logs</h2><button class="link" data-act="hw-log" data-id="sel">View all</button></div>
      <div class="table-wrap"><table><thead><tr><th>Severity</th><th>Description</th><th>Date and time</th></tr></thead><tbody>
      ${d.logs.map((e) => `<tr><td>${hwHealth(e.severity, e.severity === 'ok' ? 'OK' : '')}</td><td class="wrap">${esc(e.message)}</td><td class="nowrap">${hwTime(e.time)}</td></tr>`).join('') || '<tr><td colspan="3" class="muted">The system event log is empty.</td></tr>'}</tbody></table></div></div>
    <div class="panel box" style="margin-top:20px"><div class="box-head"><h2>Notes</h2></div><div class="box-body">
      ${can('hardware.manage') ? `<div class="line-item"><input id="hw-note" maxlength="500" placeholder="Write a note about this server, for example a planned part replacement" aria-label="New note" autocomplete="off"><button class="small" data-act="hw-note-add">Add note</button></div>` : ''}
      ${d.notes.map((n) => `<div class="line-item"><span class="wrap" style="flex:1">${esc(n.text)}<br><span class="muted">${esc(n.time)} by ${esc(n.by)}</span></span>
        <button class="small" data-act="hw-note-del" data-id="${esc(n.id)}" data-perm="hardware.manage">Delete</button></div>`).join('') || '<p class="hint" style="margin-bottom:0">There are no notes. Notes are kept in the portal, not on the server.</p>'}</div></div>`;
}

function hwTable(title, head, rows, empty) {
  return `<div class="panel box" style="margin-top:20px"><div class="box-head"><h2>${title}</h2></div><div class="table-wrap"><table><thead><tr>${head.map((h) => `<th>${h}</th>`).join('')}</tr></thead>
    <tbody>${rows.join('') || `<tr><td colspan="${head.length}" class="muted">${empty}</td></tr>`}</tbody></table></div></div>`;
}

function drawHwSystem() {
  const s = hw.data.system;
  if (!s) return '<div class="panel empty">Loading...</div>';
  const p = s.power;
  return `<div class="toolbar" style="margin-top:0"><span class="spacer"></span><span class="muted" style="align-self:center">Read ${new Date(hw.loadedAt).toLocaleTimeString()}</span></div>
    <div class="panel box"><div class="box-head"><h2>Power</h2></div><div class="box-body"><div class="res-grid">
      ${[['Drawing now', hwNum(p.watts, 'W')], [`Average${p.minutes ? ` (${p.minutes} min)` : ''}`, hwNum(p.average_watts, 'W')], ['Peak', hwNum(p.peak_watts, 'W')], ['Lowest', hwNum(p.lowest_watts, 'W')],
        ['Capacity', hwNum(p.capacity_watts, 'W')], ['Power cap', p.cap_watts ? hwNum(p.cap_watts, 'W') : 'None'], ['Redundancy', esc(p.redundancy || '-')]]
        .map(([label, value]) => `<div class="res"><span>${label}</span><strong>${value}</strong></div>`).join('')}</div></div></div>
    ${hwTable('Temperatures', ['Sensor', 'Reading', 'Warning at', 'Critical at', 'Health'], s.temperatures.map((t) => `<tr><td>${esc(t.name)}</td><td>${hwNum(t.celsius, '°C')}</td><td>${hwNum(t.warning, '°C')}</td><td>${hwNum(t.critical, '°C')}</td><td>${hwHealth(t.health)}</td></tr>`), 'No temperature sensor reported.')}
    ${hwTable('Fans', ['Fan', 'Speed', 'Health'], s.fans.map((f) => `<tr><td>${esc(f.name)}</td><td>${hwNum(f.rpm, 'RPM')}</td><td>${hwHealth(f.health)}</td></tr>`), 'No fan reported.')}
    ${hwTable('Power supplies', ['Supply', 'Model', 'Capacity', 'Input', 'Output', 'Firmware', 'Serial', 'Health'], s.power_supplies.map((u) => `<tr><td>${esc(u.name)}</td><td>${esc(u.model)}</td><td>${hwNum(u.capacity_watts, 'W')}</td>
      <td>${hwNum(u.input_watts, 'W')}${u.input_volts ? ` <span class="muted">${esc(u.input_volts)} V</span>` : ''}</td><td>${hwNum(u.output_watts, 'W')}</td><td>${esc(u.firmware)}</td><td class="mono">${esc(u.serial)}</td><td>${hwHealth(u.health)}</td></tr>`), 'No power supply reported.')}
    ${hwTable('Voltages', ['Sensor', 'Reading', 'Health'], s.voltages.map((v) => `<tr><td>${esc(v.name)}</td><td>${hwNum(v.volts, 'V')}</td><td>${hwHealth(v.health)}</td></tr>`), 'No voltage sensor reported.')}
    ${hwTable('Processors', ['Socket', 'Model', 'Cores', 'Threads', 'Health'], s.processors.map((c) => `<tr><td>${esc(c.name)}</td><td>${esc(c.model)}</td><td>${hwNum(c.cores)}</td><td>${hwNum(c.threads)}</td><td>${hwHealth(c.health)}</td></tr>`), 'No processor reported.')}
    ${hwTable(`Memory (${s.memory.reduce((t, m) => t + (m.gb || 0), 0)} GB in ${s.memory.length} modules)`, ['Slot', 'Size', 'Type', 'Speed', 'Maker', 'Part number', 'Serial', 'Health'],
      s.memory.map((m) => `<tr><td>${esc(m.name)}</td><td>${hwNum(m.gb, 'GB')}</td><td>${esc(m.type)}</td><td>${hwNum(m.mhz, 'MHz')}</td><td>${esc(m.maker)}</td><td class="mono">${esc(m.part)}</td><td class="mono">${esc(m.serial)}</td><td>${hwHealth(m.health)}</td></tr>`), 'No memory module reported.')}
    ${hwTable('Network ports', ['Port', 'Description', 'MAC address', 'Link', 'Speed', 'Health'], s.nics.map((n) => `<tr><td>${esc(n.name)}</td><td>${esc(n.description)}</td><td class="mono">${esc(n.mac)}</td>
      <td><span class="badge ${n.link === 'LinkUp' ? 'online' : ''}">${n.link === 'LinkUp' ? 'Up' : 'Down'}</span></td><td>${n.mbps ? hwNum(n.mbps >= 1000 ? n.mbps / 1000 : n.mbps, n.mbps >= 1000 ? 'Gbit/s' : 'Mbit/s') : '-'}</td><td>${hwHealth(n.health)}</td></tr>`), 'No network port reported.')}
    ${hwTable('Installed firmware', ['Component', 'Version'], s.firmware.map((f) => `<tr><td>${esc(f.name)}</td><td class="mono">${esc(f.version)}</td></tr>`), 'No firmware reported.')}`;
}

// ---------------------------------------------------------------- history ---
// Line charts of what the portal measured over time. One measure per chart, one axis; colours name the series only and
// every series is also named in the legend with its latest value, so nothing depends on colour alone.
const HW_SERIES_COLORS = ['#2a78d6', '#eb6834', '#1baf7a', '#eda100'];
const HW_SPANS = [['6h', 'Last 6 hours'], ['24h', 'Last 24 hours'], ['7d', 'Last 7 days'], ['30d', 'Last 30 days'], ['90d', 'Last 90 days'], ['archive', 'Older: from the archive...']];
const hwCharts = {};      // what each chart on the page shows, for the pointer read-out

function hwChart(id, title, unit, series, since, until) {
  series = series.filter((s) => s.points.length);
  if (!series.length) return `<div class="panel box" style="margin-bottom:20px"><div class="box-head"><h2>${esc(title)}</h2></div><div class="box-body muted">Nothing was measured for this in the chosen time.</div></div>`;
  const W = 760, H = 230, left = 56, right = 14, top = 12, bottom = 28;
  const values = series.flatMap((s) => s.points.map((p) => p[1]));
  let low = Math.min(...values), high = Math.max(...values);
  if (low === high) { low -= 1; high += 1; }
  const pad = (high - low) * 0.1;
  low = low >= 0 ? Math.max(0, low - pad) : low - pad;      // a measure that is never negative keeps its axis at or above zero
  high += pad;
  const x = (t) => left + ((t - since) / Math.max(1, until - since)) * (W - left - right);
  const y = (v) => top + (1 - (v - low) / (high - low)) * (H - top - bottom);
  const days = (until - since) > 2 * 86400;
  const stamp = (t) => { const d = new Date(t * 1000); return days ? d.toLocaleDateString(undefined, { day: 'numeric', month: 'short' }) : d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' }); };
  const round = (v) => (Math.abs(v) >= 100 && high - low >= 4 ? Math.round(v) : Math.round(v * 10) / 10);
  const yTicks = [0, 1, 2, 3].map((i) => low + ((high - low) * i) / 3);
  const xTicks = [0, 1, 2, 3, 4].map((i) => since + ((until - since) * i) / 4);
  hwCharts[id] = { series, unit, since, until, left, right, W };
  return `<div class="panel box hw-chart" style="margin-bottom:20px" data-chart="${id}"><div class="box-head"><h2>${esc(title)}</h2></div><div class="box-body" style="position:relative">
    ${series.length > 1 || series[0].name !== title ? `<div class="hw-legend">${series.map((s, i) => `<span><i style="background:${HW_SERIES_COLORS[i]}"></i>${esc(s.name)} <strong>${round(s.points[s.points.length - 1][1])} ${esc(unit)}</strong></span>`).join('')}</div>`
      : `<div class="hw-legend"><span>Latest <strong>${round(series[0].points[series[0].points.length - 1][1])} ${esc(unit)}</strong></span></div>`}
    <svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(title)} over time, in ${esc(unit)}" style="width:100%;max-width:980px;height:auto;display:block">
      ${yTicks.map((v) => `<line x1="${left}" x2="${W - right}" y1="${y(v)}" y2="${y(v)}" stroke="var(--line)" stroke-width="1"/><text x="${left - 8}" y="${y(v) + 4}" text-anchor="end" font-size="11" fill="var(--muted)">${round(v)}</text>`).join('')}
      ${xTicks.map((t, i) => `<text x="${x(t)}" y="${H - 8}" text-anchor="${i === 0 ? 'start' : i === 4 ? 'end' : 'middle'}" font-size="11" fill="var(--muted)">${esc(stamp(t))}</text>`).join('')}
      ${series.map((s, i) => `<polyline fill="none" stroke="${HW_SERIES_COLORS[i]}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke" points="${s.points.map((p) => `${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join(' ')}"/>`).join('')}
      ${series.map((s, i) => (s.points.length <= 2 ? s.points.map((p) => `<circle cx="${x(p[0]).toFixed(1)}" cy="${y(p[1]).toFixed(1)}" r="4" fill="${HW_SERIES_COLORS[i]}" stroke="var(--panel)" stroke-width="2"/>`).join('') : '')).join('')}
      <line class="hw-cross" x1="0" x2="0" y1="${top}" y2="${H - bottom}" stroke="var(--muted)" stroke-width="1" visibility="hidden" vector-effect="non-scaling-stroke"/>
    </svg><div class="hw-tip" hidden></div>
    <details style="margin-top:8px"><summary class="muted">Show the numbers</summary><div class="table-wrap"><table><thead><tr><th>Time</th>${series.map((s) => `<th>${esc(s.name)} (${esc(unit)})</th>`).join('')}</tr></thead><tbody>
      ${series[0].points.slice(-40).reverse().map((p) => `<tr><td class="nowrap">${new Date(p[0] * 1000).toLocaleString()}</td>${series.map((s) => { const hit = s.points.find((q) => q[0] === p[0]); return `<td>${hit ? round(hit[1]) : '-'}</td>`; }).join('')}</tr>`).join('')}</tbody></table></div></details>
  </div></div>`;
}

// The read-out under the pointer: a vertical line and the value of every series at that time.
document.addEventListener('mousemove', (event) => {
  const box = event.target.closest && event.target.closest('.hw-chart');
  document.querySelectorAll('.hw-chart').forEach((other) => { if (other !== box) { other.querySelector('.hw-tip').hidden = true; other.querySelector('.hw-cross').setAttribute('visibility', 'hidden'); } });
  const chart = box && hwCharts[box.dataset.chart], svg = box && box.querySelector('svg');
  if (!chart || !svg) return;
  const area = svg.getBoundingClientRect(), tip = box.querySelector('.hw-tip'), cross = box.querySelector('.hw-cross');
  const inside = (event.clientX - area.left) / area.width * chart.W;
  if (event.clientY < area.top || event.clientY > area.bottom || inside < chart.left || inside > chart.W - chart.right) { tip.hidden = true; cross.setAttribute('visibility', 'hidden'); return; }
  const time = chart.since + ((inside - chart.left) / (chart.W - chart.left - chart.right)) * (chart.until - chart.since);
  const near = (points) => points.reduce((best, p) => (Math.abs(p[0] - time) < Math.abs(best[0] - time) ? p : best), points[0]);
  const at = near(chart.series[0].points);
  const px = chart.left + ((at[0] - chart.since) / Math.max(1, chart.until - chart.since)) * (chart.W - chart.left - chart.right);
  cross.setAttribute('x1', px); cross.setAttribute('x2', px); cross.setAttribute('visibility', 'visible');
  tip.innerHTML = `<strong>${new Date(at[0] * 1000).toLocaleString()}</strong>${chart.series.map((s, i) => { const p = near(s.points); return `<div><i style="background:${HW_SERIES_COLORS[i]}"></i>${esc(s.name)}: <strong>${Math.round(p[1] * 10) / 10} ${esc(chart.unit)}</strong>${p[2] !== p[3] ? ` <span class="muted">(${Math.round(p[2])} to ${Math.round(p[3])})</span>` : ''}</div>`; }).join('')}`;
  tip.hidden = false;
  const leftPx = (px / chart.W) * area.width;
  tip.style.left = `${Math.min(Math.max(8, leftPx + 14), area.width - 230)}px`;
});

function drawHwHistory() {
  const h = hw.data.history;
  if (!h) return '<div class="panel empty">Loading...</div>';
  const m = h.metrics;
  const pick = (name) => m[name] || [];
  const temps = Object.keys(m).filter((k) => k.startsWith('temp.')).sort((a, b) => (a.includes('Inlet') ? -1 : b.includes('Inlet') ? 1 : a.localeCompare(b)));
  const looks = pick('reachable');
  const reached = looks.length ? Math.round((looks.reduce((t, p) => t + p[1], 0) / looks.length) * 1000) / 10 : null;
  const minutes = Math.round(h.interval / 60);
  return `<div class="toolbar" style="margin-top:0"><select data-hw-span aria-label="Time range" style="width:auto">${HW_SPANS.map(([key, label]) => `<option value="${key}" ${key === (hw.span || '24h') ? 'selected' : ''}>${label}</option>`).join('')}</select>
      ${h.archive ? `<input type="date" id="hw-ar-first" value="${esc(hw.arFirst || '')}" aria-label="First day" style="width:auto"><span style="align-self:center">to</span>
        <input type="date" id="hw-ar-last" value="${esc(hw.arLast || '')}" aria-label="Last day" style="width:auto"><button data-act="hw-ar-load">Load from the archive</button>` : ''}
      <span class="spacer"></span><span class="muted" style="align-self:center">${h.archive ? (h.choose ? 'Choose up to 31 days' : `${h.days_found.length} day${h.days_found.length === 1 ? '' : 's'} read from the bucket${h.days_missing.length ? `, ${h.days_missing.length} not there` : ''}`)
        : `${reached === null ? '' : `Controller answered ${reached}% of the looks · `}measured every ${minutes < 1 ? `${h.interval} seconds` : minutes === 1 ? 'minute' : `${minutes} minutes`}, kept ${h.keep_days} days`}</span></div>
    ${h.choose ? '<div class="panel empty">Choose the first and the last day, then press "Load from the archive".<br><span class="muted">This reads the daily history files that the portal sent to your S3 bucket. Set the bucket up under Hardware monitoring, Archive to S3.</span></div>'
    : h.archive && !Object.keys(m).length ? `<div class="panel empty">The bucket has no history of this server for those days.${h.days_missing.length ? `<br><span class="muted">No file for: ${esc(h.days_missing.slice(0, 8).join(', '))}${h.days_missing.length > 8 ? ' ...' : ''}</span>` : ''}</div>`
    : !Object.keys(m).length ? `<div class="panel empty">Nothing has been measured for this server in the chosen time yet.<br><span class="muted">The portal looks at every server every ${minutes < 1 ? `${h.interval} seconds` : `${minutes} minute${minutes === 1 ? '' : 's'}`}. History starts when a server is added.</span></div>` : `
    ${hwChart('power', 'Power draw', 'W', [{ name: 'Power draw', points: pick('power.watts') }], h.since, h.until)}
    ${hwChart('temps', 'Temperatures', '°C', temps.slice(0, 4).map((k) => ({ name: k.slice(5).replace(/^System Board /, '').replace(/ Temp$/, ''), points: m[k] })), h.since, h.until)}
    ${temps.length > 4 ? `<p class="hint">Showing 4 of the ${temps.length} temperature sensors that are recorded.</p>` : ''}
    ${hwChart('fans', 'Fan speed', 'RPM', [{ name: 'Average', points: pick('fan.average_rpm') }, { name: 'Slowest fan', points: pick('fan.lowest_rpm') }, { name: 'Fastest fan', points: pick('fan.highest_rpm') }], h.since, h.until)}`}`;
}

const hwSize = (gb) => (gb >= 1024 ? `${(gb / 1024).toFixed(gb % 1024 ? 2 : 0)} TB` : `${gb} GB`);

function drawHwStorage() {
  const s = hw.data.storage;
  if (!s) return '<div class="panel empty">Loading...</div>';
  const manage = s.changes && can('hardware.manage');
  const note = s.changes ? '' : '<p class="muted">This server has an iDRAC8. The portal shows its storage; creating and deleting virtual disks is done on the controller\'s own page for now.</p>';
  return `<div class="toolbar" style="margin-top:0"><span class="spacer"></span><span class="muted" style="align-self:center">Read ${new Date(hw.loadedAt).toLocaleTimeString()}</span></div>${note}
    ${s.controllers.map((c) => {
      const slot = Object.fromEntries(c.drives.map((d) => [d.id, d.slot === null || d.slot === undefined ? d.name : `bay ${d.slot}`]));
      const free = c.drives.filter((d) => d.free).length;
      return `<div class="panel box" style="margin-bottom:20px"><div class="box-head"><div><h2>${esc(c.model || c.name)}</h2><span class="muted">${esc(c.id)}${c.firmware ? `, firmware ${esc(c.firmware)}` : ''}</span></div>${hwHealth(c.health)}</div>
        <div class="box-body">
        <div class="toolbar" style="margin-top:0"><h3 style="margin:0;align-self:center">Virtual disks</h3><span class="spacer"></span>
          ${manage ? `<button class="small primary" data-act="hw-vd-new" data-id="${esc(c.id)}" ${free ? '' : 'disabled title="No physical disk is free"'}>Create virtual disk</button>` : ''}</div>
        <div class="table-wrap"><table><thead><tr><th>Name</th><th>RAID level</th><th>Size</th><th>Physical disks</th><th>Health</th><th></th></tr></thead><tbody>
        ${c.volumes.map((v) => `<tr><td><span class="name">${esc(v.name)}</span><br><span class="muted mono" style="font-size:12px">${esc(v.id)}</span></td><td>${esc(v.level)}</td><td>${hwSize(v.gb)}</td>
          <td>${esc(v.drives.map((d) => slot[d] || d).join(', '))}</td><td>${hwHealth(v.health)}${v.working ? `<br><span class="muted">${esc(v.working)}</span>` : ''}</td>
          <td class="actions">${manage ? `<button class="small" data-act="hw-vd-init" data-root="${esc(c.id)}" data-id="${esc(v.id)}" data-name="${esc(v.name)}">Initialize</button>
            <button class="small danger" data-act="hw-vd-delete" data-root="${esc(c.id)}" data-id="${esc(v.id)}" data-name="${esc(v.name)}">Delete</button>` : ''}</td></tr>`).join('')
          || '<tr><td colspan="6" class="muted">No virtual disk on this controller.</td></tr>'}</tbody></table></div>
        <h3>Physical disks</h3>
        <div class="table-wrap"><table><thead><tr><th>Bay</th><th>Size</th><th>Type</th><th>Model</th><th>Serial</th><th>State</th><th>Health</th><th></th></tr></thead><tbody>
        ${c.drives.map((d) => `<tr><td>${d.slot === null || d.slot === undefined ? esc(d.name) : d.slot}</td><td>${hwSize(d.gb)}</td><td>${esc([d.protocol, d.media].filter(Boolean).join(' '))}</td>
          <td>${esc(d.maker)} ${esc(d.model)}<br><span class="muted">firmware ${esc(d.firmware)}</span></td><td class="mono">${esc(d.serial)}</td>
          <td>${d.spare ? '<span class="badge paused">Hot spare</span>' : d.free ? '<span class="badge">Ready (free)</span>' : `<span class="badge online">${esc(d.state)}</span>`}${d.blinking ? ' <span class="badge paused">blinking</span>' : ''}</td>
          <td>${hwHealth(d.failing ? 'warning' : d.health, d.failing ? 'Failure predicted' : '')}${d.life_left !== null && d.life_left !== undefined ? `<br><span class="muted">${esc(d.life_left)}% life left</span>` : ''}</td>
          <td class="actions">${manage ? `<button class="small" data-act="hw-drive-blink" data-id="${esc(d.id)}" data-kind="${d.blinking ? 'off' : 'on'}">${d.blinking ? 'Stop blinking' : 'Blink'}</button>
            ${d.spare ? `<button class="small" data-act="hw-drive-spare" data-id="${esc(d.id)}" data-kind="off">Remove hot spare</button>` : d.free ? `<button class="small" data-act="hw-drive-spare" data-id="${esc(d.id)}" data-kind="on">Make hot spare</button>` : ''}` : ''}</td></tr>`).join('')
          || '<tr><td colspan="8" class="muted">No physical disk on this controller.</td></tr>'}</tbody></table></div></div></div>`;
    }).join('') || '<div class="panel empty">This server reports no storage controller.</div>'}`;
}

// What a RAID level leaves of the chosen disks, and why a choice does not fit; the controller checks again.
function hwRaidRoom(level, sizes) {
  const n = sizes.length, small = Math.min(...sizes);
  const rule = { RAID0: [n >= 1, 'at least 1 disk', small * n], RAID1: [n === 2, 'exactly 2 disks', small], RAID5: [n >= 3, 'at least 3 disks', small * (n - 1)],
    RAID6: [n >= 4, 'at least 4 disks', small * (n - 2)], RAID10: [n >= 4 && n % 2 === 0, 'an even number of disks, 4 or more', (small * n) / 2],
    RAID50: [n >= 6 && n % 2 === 0, 'an even number of disks, 6 or more', small * (n - 2)], RAID60: [n >= 8 && n % 2 === 0, 'an even number of disks, 8 or more', small * (n - 4)] }[level];
  return !rule ? { ok: false, why: 'Choose a RAID level.' } : n && rule[0] ? { ok: true, gb: rule[2] } : { ok: false, why: `${level.replace('RAID', 'RAID ')} needs ${rule[1]}.` };
}

function drawHwVolumeForm() {
  const f = store.hwv;
  const c = hw.data.storage.controllers.find((x) => x.id === f.controller);
  const free = c.drives.filter((d) => d.free);
  const room = hwRaidRoom(f.level, free.filter((d) => f.drives.includes(d.id)).map((d) => d.gb));
  openDrawer('Create virtual disk', `<p class="muted" style="margin-top:0">On ${esc(c.model || c.name)} of ${esc(hw.sel)}. A virtual disk joins physical disks into one volume that the operating system sees as a single disk.</p>
    <div class="row"><label class="field"><span>Name (optional)</span><input data-bind="hwv.name" value="${esc(f.name)}" maxlength="15" placeholder="data2" autocomplete="off" spellcheck="false"><div class="hint">Letters, digits, '-' and '_'.</div></label>
      <label class="field"><span>RAID level</span><select data-bind="hwv.level" data-hw-redraw="volume">${c.levels.map((l) => `<option value="${esc(l.id)}" ${l.id === f.level ? 'selected' : ''}>${esc(l.name)}</option>`).join('')}</select></label></div>
    <h3>Physical disks to use</h3>
    ${free.map((d) => `<div class="line-item"><label><input type="checkbox" data-hw-drive="${esc(d.id)}" ${f.drives.includes(d.id) ? 'checked' : ''}>
      <span>Bay ${esc(d.slot)}: <strong>${hwSize(d.gb)}</strong> <span class="muted">${esc([d.protocol, d.media].filter(Boolean).join(' '))}, ${esc(d.model)}</span></span></label></div>`).join('') || '<p class="hint">No physical disk is free. Free disks are those not in a virtual disk and not a hot spare.</p>'}
    <p class="hint" id="hw-room">${room.ok ? `This gives a virtual disk of <strong>${hwSize(Math.floor(room.gb))}</strong>.` : esc(f.drives.length ? room.why : 'Tick the disks to use.')}</p>
    <label class="field"><span>Size in GB (optional)</span><input type="number" min="1" data-bind="hwv.size" value="${esc(f.size)}" placeholder="All the room"><div class="hint">Leave empty to use all the room the disks give.</div></label>
    <p class="hint">Everything on the chosen physical disks is erased. The controller builds the virtual disk as a job; it appears here in a few seconds and is then initialized in the background.</p>
    <span class="error" id="hw-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="hw-vd-save" ${room.ok ? '' : 'disabled'}>Create virtual disk</button><button data-act="close">Cancel</button></div>`);
}

function hwVolumeRedraw() {       // a tick or another RAID level: keep what is typed, show the new size
  syncInputs();
  store.hwv.drives = [...document.querySelectorAll('[data-hw-drive]:checked')].map((box) => box.dataset.hwDrive);
  drawHwVolumeForm();
}

function drawHwConfig() {
  const c = hw.data.config;
  if (!c) return '<div class="panel empty">Loading...</div>';
  const manage = can('hardware.manage');
  const off = manage ? '' : 'disabled';
  if (!hw.order) hw.order = c.boot.order.map((o) => o.id);
  const names = Object.fromEntries(c.boot.order.map((o) => [o.id, o.name]));
  const moved = hw.order.join() !== c.boot.order.map((o) => o.id).join();
  const box = (title, body) => `<div class="panel box" style="margin-bottom:20px"><div class="box-head"><h2>${title}</h2></div><div class="box-body">${body}</div></div>`;
  const old = c.changes ? '' : '<p class="muted">This server has an iDRAC8: the boot order, virtual media and configuration profiles are changed on the controller\'s own page for now. One-time boot, the power cap and the asset tag work here.</p>';
  return `<div class="hw-edit">${old}
    ${box('Boot', `<div class="row"><label class="field"><span>At the next start only, start from</span><select id="hw-once" ${off}>${c.boot.targets.map((t) => `<option value="${esc(t.id)}" ${t.id === c.boot.once ? 'selected' : ''}>${esc(t.name)}</option>`).join('')}</select>
        <div class="hint">Used once, at the next start or restart; after that the normal boot order applies again.</div></label>
        <div style="align-self:center">${manage ? '<button data-act="hw-once-save">Apply</button>' : ''}</div></div>
      ${hw.order.length ? `<h3>Boot order</h3>
        ${hw.order.map((id, i) => `<div class="line-item"><span style="width:22px" class="muted">${i + 1}.</span><span style="flex:1">${esc(names[id] || id)} <span class="muted mono" style="font-size:12px">${esc(id)}</span></span>
          ${c.changes && manage ? `<button class="small" data-act="hw-order-move" data-id="${i}" data-kind="up" ${i ? '' : 'disabled'} aria-label="Move up">&uarr;</button>
          <button class="small" data-act="hw-order-move" data-id="${i}" data-kind="down" ${i < hw.order.length - 1 ? '' : 'disabled'} aria-label="Move down">&darr;</button>` : ''}</div>`).join('')}
        ${c.changes && manage ? `<div class="toolbar"><button class="primary" data-act="hw-order-save" ${moved ? '' : 'disabled'}>Save boot order</button>${moved ? '<button data-act="hw-order-reset">Undo</button>' : ''}</div>
          <p class="hint">A new boot order is applied by the BIOS at the next restart of the server.</p>` : ''}` : ''}`)}
    ${box('Power', `<div class="row"><label class="field"><span>Power cap (watts)</span><input type="number" id="hw-cap" min="1" value="${esc(c.power.cap_watts || '')}" placeholder="No cap" ${off}>
        <div class="hint">The controller slows the processors to keep the server below this. Empty: no cap. Drawing ${hwNum(c.power.watts, 'W')} now${c.power.capacity_watts ? `, the power supplies give ${esc(c.power.capacity_watts)} W` : ''}.</div></label>
        <label class="field"><span>Power supply redundancy</span><select id="hw-policy" ${off}>${[...new Set([c.power.policy, ...c.power.policies].filter(Boolean))].map((p) => `<option ${p === c.power.policy ? 'selected' : ''}>${esc(p)}</option>`).join('')}</select>
        <div class="hint">How the two power supplies share the load and what counts as a loss of redundancy.</div></label></div>
      ${manage ? '<div class="toolbar"><button data-act="hw-power-save">Save power settings</button></div>' : ''}`)}
    ${box('Virtual media', c.media.length ? `<p class="muted" style="margin-top:0">Gives the server a CD or disk whose content is an image file on the network, for example to install an operating system. The controller fetches the image itself, so the address must be reachable from the controller.</p>
      ${c.media.map((m) => `<div class="line-item"><span style="width:190px"><strong>${esc(m.name)}</strong><br>${m.inserted ? '<span class="badge online">connected</span>' : '<span class="badge">empty</span>'}</span>
        ${m.inserted ? `<span class="mono wrap" style="flex:1">${esc(m.image)}</span>${manage ? `<button class="small" data-act="hw-media-eject" data-id="${esc(m.id)}">Disconnect</button>` : ''}`
          : manage ? `<input data-hw-media="${esc(m.id)}" placeholder="http://10.0.0.5/isos/ubuntu-24.04.iso" aria-label="Image address for ${esc(m.name)}" autocomplete="off" spellcheck="false" style="flex:1">
            <button class="small" data-act="hw-media-insert" data-id="${esc(m.id)}">Connect</button>` : '<span class="spacer"></span>'}</div>`).join('')}
      <p class="hint">To start the server from a connected image, choose "Virtual CD/DVD" under Boot above and restart the server.</p>`
      : `<p class="muted" style="margin:0">${c.changes ? 'This controller reports no virtual drives.' : 'Not available through the portal on iDRAC8.'}</p>`)}
    ${box('Asset tag', `<div class="row"><label class="field"><span>Asset tag</span><input id="hw-tag" maxlength="63" value="${esc(c.asset_tag)}" autocomplete="off" ${off}><div class="hint">Your own inventory number for this server.</div></label>
      <div style="align-self:center">${manage ? '<button data-act="hw-tag-save">Save</button>' : ''}</div></div>`)}
    ${c.changes && manage ? box('Configuration profile', `<p class="muted" style="margin-top:0">All the settings of this server in one file: a backup before changes, or a way to give another server of the same model the same settings.</p>
      <div class="toolbar" style="margin-top:0"><button data-act="hw-profile-export">Export profile</button>
        <input type="file" id="hw-profile-file" accept=".json,application/json" hidden><button type="button" data-act="hw-profile-pick">Import profile...</button></div>
      <p class="hint">Importing changes many settings at once and the controller may restart the server to apply them.</p>`) : ''}</div>`;
}

function drawHwBios() {
  const b = hw.data.bios;
  if (!b) return '<div class="panel empty">Loading...</div>';
  const edit = b.changes && can('hardware.manage');
  const groups = [...new Set(b.attributes.map((a) => a.group))];
  const control = (a) => {
    const shown = a.has_pending ? a.pending : a.value;
    if (a.read_only || !edit) return `<span class="${a.read_only ? 'muted' : ''}">${esc((a.options.find((o) => o.id === a.value) || { name: a.value }).name)}</span>`;
    if (a.kind === 'choice') return `<select data-hw-bios="${esc(a.name)}" data-kind="choice" aria-label="${esc(a.label)}" style="width:auto;min-width:220px">${a.options.map((o) => `<option value="${esc(o.id)}" ${o.id === shown ? 'selected' : ''}>${esc(o.name)}</option>`).join('')}</select>`;
    return `<input data-hw-bios="${esc(a.name)}" data-kind="${a.kind}" ${a.kind === 'number' ? `type="number" ${a.low !== null && a.low !== undefined ? `min="${esc(a.low)}"` : ''} ${a.high !== null && a.high !== undefined ? `max="${esc(a.high)}"` : ''}` : `maxlength="${esc(a.length || 255)}"`}
      value="${esc(shown)}" aria-label="${esc(a.label)}" autocomplete="off" spellcheck="false" style="width:auto;min-width:220px">`;
  };
  return `<div class="hw-edit">
    ${b.changes ? '' : '<p class="muted">This server has an iDRAC8: its BIOS settings are shown here and changed on the controller\'s own page for now.</p>'}
    ${b.pending ? `<div class="panel box" style="margin-bottom:16px"><div class="box-body"><strong>${b.pending} BIOS setting${b.pending === 1 ? ' is' : 's are'} waiting for the next restart.</strong>
      <span class="muted">Restart the server from its Dashboard to apply ${b.pending === 1 ? 'it' : 'them'}.</span>
      ${edit ? '<button class="small" data-act="hw-bios-discard" style="margin-left:10px">Discard waiting changes</button>' : ''}</div></div>` : ''}
    ${groups.map((g) => `<div class="panel box" style="margin-bottom:16px"><div class="box-head"><h2>${esc(g)}</h2></div><div class="table-wrap"><table><thead><tr><th style="width:38%">Setting</th><th>Value</th><th style="width:30%">Now in use</th></tr></thead><tbody>
      ${b.attributes.filter((a) => a.group === g).map((a) => `<tr><td>${esc(a.label)}<br><span class="muted mono" style="font-size:12px">${esc(a.name)}</span></td><td>${control(a)}</td>
        <td>${a.has_pending ? `<span class="badge paused">changes at restart</span> <span class="muted">now ${esc((a.options.find((o) => o.id === a.value) || { name: a.value }).name)}</span>` : '<span class="muted">as shown</span>'}</td></tr>`).join('')}</tbody></table></div></div>`).join('')}
    ${edit ? `<div class="toolbar"><button class="primary" data-act="hw-bios-save">Save changes</button><button data-act="hw-reload">Undo my edits</button></div>
      <p class="hint">The controller keeps the changes and the BIOS applies them at the next restart of the server. Nothing changes on the running server until then.</p>` : ''}</div>`;
}

function drawHwMaintenance() {
  const m = hw.data.maintenance;
  if (!m) return '<div class="panel empty">Loading...</div>';
  const manage = m.changes && can('hardware.manage');
  const box = (title, body) => `<div class="panel box" style="margin-bottom:20px"><div class="box-head"><h2>${title}</h2></div><div class="box-body">${body}</div></div>`;
  const shot = hw.shot || {};
  return `<div class="hw-edit">
    ${m.changes ? '' : '<p class="muted">This server has an iDRAC8: firmware updates, diagnostics, the support report and screen pictures are done on the controller\'s own page for now. Restarting the controller works here.</p>'}
    <div class="panel box" style="margin-bottom:20px"><div class="box-head"><h2>Firmware</h2></div>
      <div class="table-wrap"><table><thead><tr><th>Component</th><th>Installed version</th><th>Version before</th><th></th></tr></thead><tbody>
      ${m.firmware.map((f) => `<tr><td>${esc(f.name)}</td><td class="mono">${esc(f.version)}</td><td class="mono">${f.previous ? esc(f.previous.version) : '<span class="muted">-</span>'}</td>
        <td class="actions">${manage && f.previous ? `<button class="small" data-act="hw-fw-back" data-id="${esc(f.previous.id)}" data-name="${esc(f.name)}" data-kind="${esc(f.previous.version)}">Go back to ${esc(f.previous.version)}</button>` : ''}</td></tr>`).join('')
        || '<tr><td colspan="4" class="muted">No firmware reported.</td></tr>'}</tbody></table></div>
      ${manage ? `<div class="box-body"><h3 style="margin-top:0">Update firmware</h3>
        <p class="muted" style="margin-top:0">Use a Dell update file for this server model (a name such as BIOS_XXXXX_WN64_2.20.1.EXE). The controller checks that the file fits the server and runs the update as a job; some components are updated at the next restart.</p>
        <div class="line-item"><span style="width:150px">From this computer</span><input type="file" id="hw-fw-file" accept=".exe,.bin,.d9,.d10,.efi" style="flex:1"><button class="small" data-act="hw-fw-upload">Upload and update</button></div>
        <div class="line-item"><span style="width:150px">From an address</span><input id="hw-fw-url" placeholder="http://10.0.0.5/firmware/BIOS_2.20.1.EXE" aria-label="Address of the update file" autocomplete="off" spellcheck="false" style="flex:1"><button class="small" data-act="hw-fw-url">Update</button></div>
        <div class="line-item"><span style="width:150px">From the catalogue</span>${m.catalogue.length ? `<select id="hw-fw-cat" aria-label="Update file from the catalogue" style="flex:1">${m.catalogue.map((f) => `<option value="${esc(f.id)}">${esc([f.component, f.version].filter(Boolean).join(' ') || f.filename)} (${esc(f.filename)}${f.models ? ', for ' + esc(f.models) : ''})</option>`).join('')}</select><button class="small" data-act="hw-fw-cat">Update</button>`
          : '<span class="muted" style="flex:1">The catalogue is empty. <a href="#firmware">Add update files to the firmware catalogue</a> to pick them here.</span>'}</div>
        <p class="hint" id="hw-fw-note">Follow the update under Logs and jobs, Job queue. Do not power the server off while a firmware job runs.</p></div>` : ''}</div>
    ${manage ? box('Screen', `<p class="muted" style="margin-top:0">A picture of what the server's own screen shows, taken by the controller. To work on the screen with keyboard and mouse, open the controller's page and start its virtual console there.</p>
      <div class="toolbar" style="margin-top:0"><button data-act="hw-screen" data-kind="now">Show the screen now</button><button data-act="hw-screen" data-kind="crash">Show the last crash screen</button>
        ${m.host ? `<a href="https://${esc(m.host)}" target="_blank" rel="noopener noreferrer" style="align-self:center">Open the controller's page</a>` : ''}</div>
      ${shot.png ? `<p class="hint">${shot.kind === 'crash' ? 'Last crash screen' : 'Screen'}, taken ${esc(shot.at)}</p><img alt="${shot.kind === 'crash' ? 'Last crash screen of the server' : 'Screen of the server'}" src="data:image/png;base64,${shot.png}" style="max-width:100%;border:1px solid var(--line);border-radius:6px;background:#000">`
        : shot.none ? `<p class="hint">${esc(shot.none)}</p>` : ''}`) : ''}
    ${manage ? box('Diagnostics', `<p class="muted" style="margin-top:0">Dell's built-in hardware tests for processors, memory, disks, fans and power supplies. <strong>The server is restarted</strong> to run them and is not available meanwhile: about 5 minutes for the express run, an hour or more for the extended one.</p>
      <div class="toolbar" style="margin-top:0"><button data-act="hw-diag-run" data-kind="express">Run express diagnostics</button><button data-act="hw-diag-run" data-kind="extended">Run extended diagnostics</button><button data-act="hw-diag-result">Show the last result</button></div>
      ${hw.diag ? (hw.diag.text ? `<pre class="mono" style="white-space:pre-wrap;max-height:340px;overflow:auto;margin-bottom:0">${esc(hw.diag.text)}</pre>` : `<p class="hint">${esc(hw.diag.none)}</p>`) : ''}`) : ''}
    ${manage ? box('Support report', `<p class="muted" style="margin-top:0">The controller collects its hardware inventory, settings and logs into one archive, the file Dell support asks for. Collecting takes a few minutes on a real server.</p>
      <div class="toolbar" style="margin-top:0"><button data-act="hw-support">Collect and download</button></div>`) : ''}
    ${m.simulator && can('hardware.manage') ? box('Simulated faults', `<p class="muted" style="margin-top:0">This is a simulated server, so it can pretend that something is wrong: use it to see the health pages and to try the alert rules without real hardware. The portal notices at its next look and sends the alerts that are switched on. A real server does not show this box.</p>
      <div class="line-item"><span style="width:150px">Component</span><select id="hw-sim-part" aria-label="Component" style="flex:1">${m.simulator.parts.map((p) => `<option>${esc(p)}</option>`).join('')}</select>
        <select id="hw-sim-health" aria-label="Health to report" style="width:auto"><option value="Warning">Warning</option><option value="Critical">Critical</option><option value="OK">Healthy again</option></select><button class="small" data-act="hw-sim-set">Apply</button></div>
      <div class="line-item"><span style="width:150px">Inlet temperature</span><input type="number" id="hw-sim-inlet" min="1" max="120" value="${esc(m.simulator.inlet ?? '')}" placeholder="41" aria-label="Inlet temperature in degrees Celsius" style="flex:1"><span>°C</span>
        <button class="small" data-act="hw-sim-inlet">Apply</button><button class="small" data-act="hw-sim-inlet" data-kind="normal">Back to normal</button></div>
      <p style="margin-bottom:0">${Object.keys(m.simulator.faults).length || m.simulator.inlet ? `Pretended now: ${Object.entries(m.simulator.faults).map(([part, level]) => `${esc(part)} ${hwHealth(level.toLowerCase())}`).join(' &nbsp; ')}${m.simulator.inlet ? ` &nbsp; Inlet ${esc(m.simulator.inlet)} °C` : ''}
        &nbsp; <button class="small" data-act="hw-sim-clear">Clear all</button>` : '<span class="muted">Nothing is pretended now: the server reports itself healthy.</span>'}</p>`) : ''}
    ${can('hardware.manage') ? box('Controller', `<p class="muted" style="margin-top:0">Restart the controller itself (${esc(m.controller)}) when it stops answering properly. The server and its operating system keep running; the controller is away for about two minutes.</p>
      <div class="toolbar" style="margin-top:0"><button class="danger" data-act="hw-idrac-restart">Restart the controller</button></div>`) : ''}</div>`;
}

function drawHwIdrac() {
  const s = hw.data.idrac;
  if (!s) return '<div class="panel empty">Loading...</div>';
  const edit = can('hardware.manage') && !s.lockdown;
  const control = (f) => {
    if (f.kind === 'fixed' || !edit) return `<span class="${f.kind === 'fixed' ? 'muted' : ''}">${f.value === 'Enabled' ? 'On' : f.value === 'Disabled' ? 'Off' : esc(f.value)}</span>`;
    if (f.kind === 'switch') return `<select data-hw-set="${esc(f.name)}" data-kind="switch" aria-label="${esc(f.label)}" style="width:auto;min-width:120px"><option value="Enabled" ${f.value === 'Enabled' ? 'selected' : ''}>On</option><option value="Disabled" ${f.value === 'Disabled' ? 'selected' : ''}>Off</option></select>`;
    if (f.kind === 'choice') return `<select data-hw-set="${esc(f.name)}" data-kind="choice" aria-label="${esc(f.label)}" style="width:auto;min-width:160px">${f.options.map((o) => `<option ${o === f.value ? 'selected' : ''}>${esc(o)}</option>`).join('')}</select>`;
    const number = f.kind === 'port' || f.kind === 'number';
    return `<input data-hw-set="${esc(f.name)}" data-kind="${f.kind}" ${number ? 'type="number" min="1"' : 'maxlength="254"'} value="${esc(f.value)}" aria-label="${esc(f.label)}" autocomplete="off" spellcheck="false" style="width:auto;min-width:240px">`;
  };
  const c = s.certificate || {};
  const free = s.users.find((u) => !u.name);
  return `<div class="hw-edit">
    ${s.lockdown ? '<div class="panel box" style="margin-bottom:16px"><div class="box-body"><strong>System lockdown is on.</strong> <span class="muted">The controller refuses changes to its settings until lockdown is switched off on the controller\'s own page.</span></div></div>' : ''}
    ${s.groups.map((g) => `<div class="panel box" style="margin-bottom:16px"><div class="box-head"><div><h2>${esc(g.title)}</h2><span class="muted">${esc(g.about)}</span></div></div>
      <div class="table-wrap"><table><tbody>${g.fields.map((f) => `<tr><td style="width:38%">${esc(f.label)}${f.hint ? `<br><span class="muted" style="font-size:12.5px">${esc(f.hint)}</span>` : ''}</td><td>${control(f)}</td></tr>`).join('')}</tbody></table></div></div>`).join('')}
    ${edit ? `<div class="toolbar"><button class="primary" data-act="hw-set-save">Save changes</button><button data-act="hw-reload">Undo my edits</button></div>
      <p class="hint">Changes take effect on the controller at once. The server and its operating system are not affected.</p>` : ''}
    <div class="panel box" style="margin:20px 0"><div class="box-head"><div><h2>Accounts on the controller</h2><span class="muted">Who can sign in to this controller. These are not portal users.</span></div>
        ${edit && free ? `<button class="small primary" data-act="hw-user-open" data-id="${esc(free.id)}">Add account</button>` : ''}</div>
      <div class="table-wrap"><table><thead><tr><th>Place</th><th>User name</th><th>Role</th><th>State</th><th></th></tr></thead><tbody>
      ${s.users.filter((u) => u.name).map((u) => `<tr><td>${esc(u.id)}</td><td><span class="name">${esc(u.name)}</span>${u.portal ? ' <span class="badge online">used by the portal</span>' : ''}</td>
        <td>${esc((s.roles.find((r) => r.id === u.role) || { name: u.role }).name)}</td><td><span class="badge ${u.enabled ? 'online' : ''}">${u.enabled ? 'enabled' : 'disabled'}</span></td>
        <td class="actions">${edit ? `<button class="small" data-act="hw-user-open" data-id="${esc(u.id)}">Edit</button>${u.portal ? '' : `<button class="small danger" data-act="hw-user-remove" data-id="${esc(u.id)}" data-name="${esc(u.name)}">Remove</button>`}` : ''}</td></tr>`).join('')
        || '<tr><td colspan="5" class="muted">The controller reported no accounts.</td></tr>'}</tbody></table></div></div>
    <div class="hw-grid" style="grid-template-columns:1fr 1fr">
      <div class="panel box"><div class="box-head"><h2>Certificate</h2></div><div class="box-body">${c.fingerprint ? `<dl class="kv">
        ${c.subject ? `<dt>Issued to</dt><dd class="wrap">${esc(c.subject)}</dd><dt>Issued by</dt><dd class="wrap">${esc(c.issuer)}${c.self_signed ? ' <span class="muted">(self-signed)</span>' : ''}</dd>
          <dt>Valid</dt><dd>${esc(c.valid_from)} to ${esc(c.valid_until)} ${c.days_left < 0 ? '<span class="badge offline">expired</span>' : c.days_left < 30 ? `<span class="badge paused">${esc(c.days_left)} days left</span>` : ''}</dd>` : ''}
        <dt>Fingerprint</dt><dd class="mono" style="font-size:12px">${esc((c.fingerprint.match(/.{1,2}/g) || []).join(':'))}</dd>
        <dt>Portal</dt><dd>${c.trusted ? '<span class="badge online">the certificate the portal trusts</span>' : '<span class="badge offline">not the certificate the portal trusts</span>'}</dd></dl>
        <p class="hint" style="margin-bottom:0">A new certificate is installed on the controller's own page. Afterwards, edit the server in the portal and tick the box to trust the new one.</p>` : '<p class="muted" style="margin:0">The certificate could not be read.</p>'}</div></div>
      <div class="panel box"><div class="box-head"><h2>Security status</h2></div><div class="box-body"><dl class="kv">${s.security.map((x) => `<dt>${esc(x.label)}</dt><dd><span class="badge ${x.on ? 'online' : ''}">${x.on ? 'on' : 'off'}</span>${x.hint ? `<br><span class="muted">${esc(x.hint)}</span>` : ''}</dd>`).join('')}</dl>
        <p class="hint" style="margin-bottom:0">These are shown only. Lockdown, directory sign-in and two-factor sign-in are set on the controller's own page, because a mistake there can lock everyone out.</p></div></div>
    </div></div>`;
}

function drawHwUserForm() {
  const f = store.hwu;
  const roles = hw.data.idrac.roles;
  openDrawer(f.isNew ? 'Add an account on the controller' : `Account ${f.original}`, `<p class="muted" style="margin-top:0">An account on the controller of ${esc(hw.sel)} (place ${esc(f.id)}). It signs in to the controller's own page and tools, not to the portal.</p>
    ${f.portal ? '<p class="hint">The portal itself signs in with this account, so its name, role and state stay as they are. If you give it a new password here, the portal starts using the new one.</p>' : ''}
    <div class="row"><label class="field"><span>User name</span><input data-bind="hwu.name" value="${esc(f.name)}" maxlength="16" autocomplete="off" spellcheck="false" autocapitalize="none" ${f.portal ? 'disabled' : ''}></label>
      <label class="field"><span>Role</span><select data-bind="hwu.role" ${f.portal ? 'disabled' : ''}>${roles.filter((r) => r.id !== 'None').map((r) => `<option value="${esc(r.id)}" ${r.id === f.role ? 'selected' : ''}>${esc(r.name)}</option>`).join('')}</select>
        <div class="hint">Administrator: everything. Operator: everything except accounts. Read only: look only.</div></label></div>
    <label class="field"><span>${f.isNew ? 'Password' : 'New password (optional)'}</span><input type="password" data-bind="hwu.password" autocomplete="new-password"><div class="hint">8 to 127 characters, no spaces.${f.isNew ? '' : ' Leave empty to keep the password.'}</div></label>
    <div class="line-item"><label><input type="checkbox" data-bind="hwu.enabled" ${f.enabled ? 'checked' : ''} ${f.portal ? 'disabled' : ''}> This account may sign in</label></div>
    <span class="error" id="hw-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="hw-user-save">${f.isNew ? 'Add account' : 'Save'}</button><button data-act="close">Cancel</button></div>`);
}

function hwSaveBlob(filename, blob) {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = filename;
  document.body.appendChild(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 5000);
}

// Requests that do not speak JSON both ways (a file upload, an archive download) go past app.js's api().
async function hwRaw(route, options) {
  const res = await fetch('/api' + route, options);
  if (!res.ok) { let detail = ''; try { detail = (await res.json()).detail; } catch (err) { /* not JSON */ } throw new Error(detail || `The portal answered ${res.status}.`); }
  return res;
}

function hwDownload(filename, text) {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob([text], { type: 'application/json' }));
  link.download = filename;
  document.body.appendChild(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 5000);
}

async function hwImportProfile(input) {
  const file = input.files && input.files[0];
  input.value = '';
  if (!file) return;
  if (file.size > 5000000) { toast('That file is too large to be a configuration profile.', true); return; }
  const content = await file.text();
  if (!confirm(`Import "${file.name}" into ${hw.sel}?\n\nThe settings in the file replace the server's settings, and the controller may shut the server down and restart it to apply them.`)) return;
  try {
    toast('The controller is applying the profile. This can take a minute.');
    await api(hwPath('/profile/import'), { method: 'POST', body: { content } });
    toast('Configuration profile imported.'); hw.dirty = false; await loadHwTab();
  } catch (err) { toast(err.message, true); }
}

function drawHwLogs() {
  const kinds = [['sel', 'System event log'], ['lifecycle', 'Lifecycle log'], ['jobs', 'Job queue']];
  const data = hw.data[hw.logKind];
  const picker = `<div class="toolbar" style="margin-top:0">${kinds.map(([key, label]) => `<button class="${key === hw.logKind ? 'primary' : ''}" data-act="hw-log" data-id="${key}">${label}</button>`).join('')}
    <span class="spacer"></span>${hw.logKind === 'jobs' ? '' : '<button data-act="hw-log-download">Download this log</button>'}
    ${hw.logKind === 'sel' ? '<button class="danger" data-act="hw-clear-sel" data-perm="hardware.manage">Clear this log</button>' : ''}</div>`;
  if (!data) return picker + '<div class="panel empty">Loading...</div>';
  if (hw.logKind === 'jobs') {
    const badge = { pending: 'creating', running: 'creating', completed: 'done', failed: 'failed' };
    return picker + `<div class="panel table-wrap"><table><thead><tr><th>Job</th><th>Name</th><th>State</th><th>Message</th><th>Started</th><th>Ended</th><th></th></tr></thead><tbody>
      ${data.map((j) => `<tr><td class="mono">${esc(j.id)}</td><td>${esc(j.name)}</td><td><span class="badge ${badge[j.group]}">${esc(j.state)}${j.group === 'running' ? ` ${esc(j.percent)}%` : ''}</span></td>
        <td class="wrap">${esc(j.message)}</td><td class="nowrap">${hwTime(j.started)}</td><td class="nowrap">${j.ended ? hwTime(j.ended) : '-'}</td>
        <td class="actions"><button class="small danger" data-act="hw-job-delete" data-id="${esc(j.id)}" data-perm="hardware.manage" ${j.group === 'running' ? 'disabled' : ''}>Delete</button></td></tr>`).join('')
        || '<tr><td colspan="7" class="muted">The job queue is empty.</td></tr>'}</tbody></table></div>`;
  }
  return picker + `<p class="muted">${hw.logKind === 'sel' ? 'Hardware events recorded by the server: power, fans, temperatures, power supplies, disks, memory.' : 'Everything done to the server and its controller: configuration changes, updates, sign-ins, hardware events.'}
      ${data.total > data.entries.length ? ` Showing the newest ${data.entries.length} of ${data.total}.` : ''}</p>
    <div class="panel table-wrap"><table><thead><tr><th>Severity</th><th>Date and time</th><th>Description</th><th>Message ID</th></tr></thead><tbody>
    ${data.entries.map((e) => `<tr><td>${hwHealth(e.severity, e.severity === 'ok' ? 'OK' : '')}</td><td class="nowrap">${hwTime(e.time)}</td><td class="wrap">${esc(e.message)}</td><td class="mono">${esc(e.message_id)}</td></tr>`).join('')
      || '<tr><td colspan="4" class="muted">This log is empty.</td></tr>'}</tbody></table></div>`;
}

// ------------------------------------------------------- add and edit ---
function drawHwAdd() {
  const f = store.hwf;
  const field = (label, bind, extra = '', hint = '') => `<label class="field"><span>${label}</span><input data-bind="hwf.${bind}" value="${esc(f[bind])}" autocomplete="off" spellcheck="false" autocapitalize="none" ${extra}>${hint ? `<div class="hint">${hint}</div>` : ''}</label>`;
  const regions = (state.regions || []).map((r) => `<option ${r.name === f.region ? 'selected' : ''}>${esc(r.name)}</option>`).join('');
  const nodes = `<option value="">None</option>${(state.allNodes || state.nodes || []).map((n) => `<option ${n.name === f.node ? 'selected' : ''}>${esc(n.name)}</option>`).join('')}`;
  const placement = `<div class="row"><label class="field"><span>Region</span><select data-bind="hwf.region">${regions}</select></label>
      <label class="field"><span>KVM node on this server (optional)</span><select data-bind="hwf.node">${nodes}</select><div class="hint">Shown beside the server so you know which node it carries.</div></label></div>`;
  if (f.editing) {
    openDrawer(`Edit server ${f.editing}`, `${placement}
      <h3>Controller</h3>${field('Address', 'host')}
      <div class="row">${field('User name', 'user')}${field('Password', 'password', 'type="password" autocomplete="new-password"', 'Leave empty to keep the saved password.')}</div>
      <div class="line-item"><label><input type="checkbox" data-bind="hwf.accept"> The controller's certificate was renewed: trust the one it shows now</label></div>
      <span class="error" id="hw-error" role="alert"></span>
      <div class="toolbar"><button class="primary" data-act="hw-edit-save">Save</button><button data-act="close">Cancel</button></div>`);
    return;
  }
  if (!f.found) {
    openDrawer('Add a server', `<p class="muted" style="margin-top:0">Step 1 of 2. Give the address of the server's controller (its iDRAC), not of its operating system, and an account on that controller.</p>
      ${field('Controller address', 'host', 'placeholder="10.20.30.40"', 'IP address or name. Add :port only if it is not 443.')}
      <div class="row">${field('User name', 'user', 'placeholder="root"')}${field('Password', 'password', 'type="password" autocomplete="new-password"')}</div>
      <p class="hint">The portal keeps this password in its own data folder to talk to the controller, and never shows it again. An account with the Operator role is enough for health and power; settings need Administrator.</p>
      <span class="error" id="hw-error" role="alert"></span>
      <div class="toolbar"><button class="primary" data-act="hw-connect">Connect</button><button data-act="close">Cancel</button></div>`);
    return;
  }
  const x = f.found;
  openDrawer('Add a server', `<p class="muted" style="margin-top:0">Step 2 of 2. The controller answered. Check that this is the server you mean, then name it.</p>
    <dl class="kv"><dt>Model</dt><dd>${esc(x.model)}</dd><dt>Service tag</dt><dd class="mono">${esc(x.service_tag)}</dd>
      <dt>Controller</dt><dd>${esc(x.controller)}, firmware ${esc(x.firmware)}</dd><dt>BIOS</dt><dd>${esc(x.bios)}</dd>
      <dt>Power</dt><dd>${hwPowerBadge(x.power)}</dd><dt>Health</dt><dd>${hwHealth(x.health)}</dd>
      <dt>Certificate</dt><dd class="mono" style="font-size:12px">${esc(((x.fingerprint || '').match(/.{1,2}/g) || []).slice(0, 16).join(':'))}...</dd></dl>
    <p class="hint">The controller identifies itself with this certificate. The portal remembers it and will not send the password to anything that shows a different one.</p>
    ${field('Name in the portal', 'name', 'maxlength="30"', 'Lowercase letters, digits and dashes.')}
    ${placement}
    <span class="error" id="hw-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="hw-save">Add server</button><button data-act="hw-back">Back</button><button data-act="close">Cancel</button></div>`);
}

function hwFail(err) { const box = $('#hw-error'); if (box && !$('#overlay').hidden) box.textContent = err.message; else toast(err.message, true); }

async function hwPower(select) {
  const action = select.value;
  select.value = '';
  select.blur();
  if (!action || !HW_POWER[action]) return;
  if (HW_POWER[action][1] && !confirm(`${hw.sel}: ${HW_POWER[action][1]}`)) return;
  try {
    await api(hwPath('/power'), { method: 'POST', body: { action } });
    toast(`${HW_POWER[action][0]}: sent to ${hw.sel}.`);
    await loadHwTab();
    setTimeout(() => { if (state.view === 'hardware' && hw.sel) loadHwTab(); }, 7000);      // a shutdown or power cycle takes a moment to show
  } catch (err) { toast(err.message, true); }
}

// After a storage change: show it now, and once more when the controller's job has had time to finish.
async function hwStorageSettle() {
  await loadHwTab();
  setTimeout(() => { if (state.view === 'hardware' && hw.sel && hw.tab === 'storage') loadHwTab(); }, 5000);
}

async function hwAction(act, el) {
  const { name, id } = el.dataset;
  const f = store.hwf;
  if (['hw-open', 'hw-list', 'hw-tab', 'hw-log', 'hw-reload'].includes(act)) hw.dirty = false;      // leaving the tab drops unsaved edits
  try {
    switch (act) {
      case 'hw-add':
        store.hwf = { host: '', user: 'root', password: '', name: '', region: state.region || ((state.regions || [])[0] || { name: 'default' }).name, node: '', found: null };
        drawHwAdd(); break;
      case 'hw-connect': {
        syncInputs();
        el.disabled = true;
        try {
          f.found = await api('/hardware/inspect', { method: 'POST', body: { host: f.host, user: f.user, password: f.password } });
          f.host = f.found.host;
          if (!f.name) f.name = `${(f.found.model || 'server').replace(/^PowerEdge\s+/i, '')}-${f.found.service_tag || ''}`.toLowerCase().replace(/[^a-z0-9-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 30);
          drawHwAdd();
        } catch (err) { el.disabled = false; hwFail(err); }
        break;
      }
      case 'hw-back': syncInputs(); f.found = null; drawHwAdd(); break;
      case 'hw-save':
        syncInputs();
        await api('/hardware', { method: 'POST', body: { name: f.name.trim(), host: f.host, user: f.user, password: f.password, region: f.region, node: f.node, fingerprint: f.found.fingerprint } });
        toast(`Server ${f.name.trim()} added.`); closeDrawer(); store.hwf = null; await loadHardware(); renderHardware(); break;
      case 'hw-edit': {
        const s = (hw.list || []).find((x) => x.name === name);
        store.hwf = { editing: name, host: s.host, user: s.user, password: '', region: s.region, node: s.node, accept: false };
        drawHwAdd(); break;
      }
      case 'hw-edit-save':
        syncInputs();
        await api('/hardware/' + encodeURIComponent(f.editing), { method: 'PUT', body: { host: f.host, user: f.user, password: f.password || null, region: f.region, node: f.node, accept_certificate: f.accept } });
        toast('Server saved.'); closeDrawer(); store.hwf = null; await loadHardware(true); renderHardware(); break;
      case 'hw-remove':
        if (!confirm(`Remove server "${name}" from the portal? Nothing changes on the server itself; the portal forgets its address, password and notes.`)) break;
        await api('/hardware/' + encodeURIComponent(name), { method: 'DELETE' });
        toast('Server removed.'); if (hw.sel === name) hw.sel = null; await loadHardware(); renderHardware(); break;
      case 'hw-open': hw.sel = name; hw.tab = 'dashboard'; hw.data = {}; hw.shot = null; hw.diag = null; hw.tabError = ''; hw.loadedAt = Date.now(); renderHardware(); await loadHwTab(); break;
      case 'hw-list': hw.sel = null; renderHardware(); loadHardware().then(() => { if (state.view === 'hardware' && !hw.sel) renderHardware(); }); break;
      case 'hw-tab': hw.tab = id; hw.tabError = ''; hw.loadedAt = Date.now(); renderHardware(); await loadHwTab(); break;
      case 'hw-log': hw.tab = 'logs'; hw.logKind = id; hw.tabError = ''; hw.data[id] = null; hw.loadedAt = Date.now(); renderHardware(); await loadHwTab(); break;
      case 'hw-reload': hw.tabError = ''; hw.loadedAt = Date.now(); renderHardware(); await loadHwTab(); break;
      case 'hw-led': {
        const on = !(hw.data.dashboard && hw.data.dashboard.led);
        await api(hwPath('/led'), { method: 'POST', body: { on } });
        toast(on ? 'The identify light is blinking.' : 'The identify light is off.'); await loadHwTab(); break;
      }
      case 'hw-clear-sel':
        if (!confirm(`Clear the system event log of ${hw.sel}? The entries cannot be brought back. The lifecycle log keeps its own record.`)) break;
        await api(hwPath('/logs/sel/clear'), { method: 'POST' }); toast('System event log cleared.'); await loadHwTab(); break;
      case 'hw-job-delete':
        if (!confirm(`Delete job ${id} from the queue of ${hw.sel}?`)) break;
        await api(hwPath('/jobs/' + encodeURIComponent(id)), { method: 'DELETE' }); toast('Job deleted.'); await loadHwTab(); break;
      case 'hw-once-save':
        await api(hwPath('/config/boot-once'), { method: 'PUT', body: { target: $('#hw-once').value } });
        toast($('#hw-once').value === 'None' ? 'The server starts from its normal boot order.' : 'Set for the next start only.'); hw.dirty = false; await loadHwTab(); break;
      case 'hw-order-move': { const i = Number(id), j = el.dataset.kind === 'up' ? i - 1 : i + 1; [hw.order[i], hw.order[j]] = [hw.order[j], hw.order[i]]; hw.dirty = true; drawHwServer(); break; }
      case 'hw-order-reset': hw.order = null; hw.dirty = false; drawHwServer(); break;
      case 'hw-order-save':
        await api(hwPath('/config/boot-order'), { method: 'PUT', body: { order: hw.order } });
        toast('Boot order saved. It is applied at the next restart of the server.'); hw.dirty = false; await loadHwTab(); break;
      case 'hw-power-save': {
        const cap = $('#hw-cap').value.trim();
        await api(hwPath('/config/power'), { method: 'PUT', body: { cap_watts: cap ? Number(cap) : null, policy: $('#hw-policy').value || null } });
        toast('Power settings saved.'); hw.dirty = false; await loadHwTab(); break;
      }
      case 'hw-tag-save':
        await api(hwPath('/config/asset-tag'), { method: 'PUT', body: { value: $('#hw-tag').value } });
        toast('Asset tag saved.'); hw.dirty = false; await loadHwTab(); break;
      case 'hw-media-insert': {
        const url = (document.querySelector(`[data-hw-media="${CSS.escape(id)}"]`) || {}).value || '';
        await api(hwPath(`/config/media/${encodeURIComponent(id)}/insert`), { method: 'POST', body: { url } });
        toast('The image is connected.'); hw.dirty = false; await loadHwTab(); break;
      }
      case 'hw-media-eject':
        await api(hwPath(`/config/media/${encodeURIComponent(id)}/eject`), { method: 'POST' });
        toast('The image is disconnected.'); hw.dirty = false; await loadHwTab(); break;
      case 'hw-profile-export': {
        el.disabled = true;
        try { const made = await api(hwPath('/profile/export'), { method: 'POST' }); hwDownload(made.filename, made.content); toast(`Saved as ${made.filename}.`); } finally { el.disabled = false; }
        break;
      }
      case 'hw-profile-pick': $('#hw-profile-file').onchange = (event) => hwImportProfile(event.target); $('#hw-profile-file').click(); break;
      case 'hw-bios-save': {
        const shown = Object.fromEntries(hw.data.bios.attributes.map((a) => [a.name, a.has_pending ? a.pending : a.value]));
        const changed = {};
        document.querySelectorAll('[data-hw-bios]').forEach((box) => {
          const value = box.dataset.kind === 'number' ? Number(box.value) : box.value;
          if (String(value) !== String(shown[box.dataset.hwBios])) changed[box.dataset.hwBios] = value;
        });
        if (!Object.keys(changed).length) { toast('Nothing was changed.'); break; }
        await api(hwPath('/bios'), { method: 'PUT', body: { attributes: changed } });
        toast(`${Object.keys(changed).length} BIOS setting${Object.keys(changed).length === 1 ? '' : 's'} saved. Applied at the next restart of the server.`); hw.dirty = false; await loadHwTab(); break;
      }
      case 'hw-bios-discard':
        if (!confirm(`Discard the BIOS changes of ${hw.sel} that are waiting for a restart? A waiting boot order change is discarded too.`)) break;
        await api(hwPath('/bios/pending'), { method: 'DELETE' }); toast('The waiting changes were discarded.'); hw.dirty = false; await loadHwTab(); break;
      case 'hw-node-history': {      // from the Nodes page: what the monitor measured on a KVM node
        const span = el.dataset.kind || '24h';
        if (span !== 'archive') { drawHwNodeHistory(name, span, await api(`/history/node/${encodeURIComponent(name)}?span=${span}`)); break; }
        const first = ($('#hw-nar-first') || {}).value || '', last = ($('#hw-nar-last') || {}).value || '';
        if (id !== 'load') { drawHwNodeHistory(name, span, { metrics: {}, archive: true, choose: true, first, last }); break; }
        if (!first || !last) throw new Error('Choose the first and the last day.');
        el.disabled = true; el.textContent = 'Reading...';
        try { drawHwNodeHistory(name, span, { ...(await api(`/archive/history/node/${encodeURIComponent(name)}?first=${first}&last=${last}`)), archive: true, first, last }); }
        catch (err) { el.disabled = false; el.textContent = 'Load from the archive'; throw err; }
        break;
      }
      case 'hw-pick': if (hw.picked.has(name)) hw.picked.delete(name); else hw.picked.add(name); drawHwList(); break;
      case 'hw-pick-all': { const all = hwScope().map((s) => s.name); hw.picked = new Set(hw.picked.size === all.length ? [] : all); drawHwList(); break; }
      case 'hw-pick-none': hw.picked = new Set(); drawHwList(); break;
      case 'hw-bulk-go': {
        const what = $('#hw-bulk-what').value, servers = [...hw.picked];
        if (!what) { toast('Choose what to do first.', true); break; }
        if (what === 'firmware') { store.hwb = { servers, files: await api('/firmware') }; drawHwBulkFirmware(); break; }
        if (what === 'settings') { store.hwb = { servers, settings: await api(`/hardware/${encodeURIComponent(servers[0])}/settings`) }; drawHwBulkSettings(); break; }
        const [kind, value] = what.split(':');
        const label = kind === 'power' ? HW_POWER[value][0] : kind === 'led' ? (value === 'on' ? 'Blink the identify light' : 'Stop the identify light') : `Start once from: ${HW_BOOT[value]}`;
        if ((kind !== 'led') && !confirm(`${label} on ${servers.length} server${servers.length === 1 ? '' : 's'}?\n\n${servers.join(', ')}${kind === 'power' && HW_POWER[value][1] ? '\n\nEverything running on these servers is interrupted.' : ''}`)) break;
        await hwBulkRun(label, servers, kind === 'power' ? { action: 'power', power: value } : kind === 'led' ? { action: 'led', on: value === 'on' } : { action: 'boot-once', target: value }, el);
        break;
      }
      case 'hw-bulk-fw-go': {
        const b = store.hwb, file = b.files.find((x) => x.id === $('#hw-bulk-fw').value);
        if (!confirm(`Update firmware on ${b.servers.length} server${b.servers.length === 1 ? '' : 's'} with "${file.filename}"?\n\n${b.servers.join(', ')}\n\nDo not power the servers off while the update runs.`)) break;
        el.textContent = 'Sending the file to the controllers...';
        await hwBulkRun(`Firmware update: ${file.filename}`, b.servers, { action: 'firmware', firmware: file.id }, el);
        break;
      }
      case 'hw-bulk-set-go': {
        const b = store.hwb, attributes = {};
        document.querySelectorAll('[data-hw-bulk-tick]:checked').forEach((tick) => {
          const box = document.querySelector(`[data-hw-bulk-set="${CSS.escape(tick.dataset.hwBulkTick)}"]`);
          attributes[tick.dataset.hwBulkTick] = ['port', 'number'].includes(box.dataset.kind) ? Number(box.value) : box.value;
        });
        const count = Object.keys(attributes).length;
        if (!count) throw new Error('Tick at least one setting to change.');
        if (!confirm(`Change ${count} setting${count === 1 ? '' : 's'} on the controllers of ${b.servers.length} server${b.servers.length === 1 ? '' : 's'}?\n\n${b.servers.join(', ')}`)) break;
        await hwBulkRun('Controller settings', b.servers, { action: 'settings', attributes }, el);
        break;
      }
      case 'fw-add': drawFwAdd(); break;
      case 'fw-upload': {
        const file = ($('#fw-file').files || [])[0];
        if (!file) throw new Error('Choose an update file first.');
        const query = new URLSearchParams({ filename: file.name, component: $('#fw-component').value, version: $('#fw-version').value, models: $('#fw-models').value, notes: $('#fw-notes').value });
        el.disabled = true; $('#fw-note').textContent = `Sending ${file.name} (${fwSize(file.size)}) to the portal...`;
        try { await hwRaw('/firmware/upload?' + query, { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file }); }
        catch (err) { el.disabled = false; if ($('#fw-note')) $('#fw-note').textContent = ''; throw err; }
        toast(`${file.name} is in the catalogue.`); closeDrawer(); await loadFirmware(); if (state.view === 'firmware') renderFirmware(); break;
      }
      case 'fw-delete':
        if (!confirm(`Delete "${name}" from the firmware catalogue? The file is removed from the portal. Servers already updated with it are not changed.`)) break;
        await api('/firmware/' + encodeURIComponent(id), { method: 'DELETE' }); toast('File deleted from the catalogue.'); await loadFirmware(); renderFirmware(); break;
      case 'hw-fw-cat': {
        const file = hw.data.maintenance.catalogue.find((x) => x.id === $('#hw-fw-cat').value);
        if (!file) break;
        if (!confirm(`Update the firmware of ${hw.sel} with "${file.filename}" from the catalogue?\n\nThe controller checks that the file fits this server. Do not power the server off while the update runs.`)) break;
        el.disabled = true;
        try { const done = await api(hwPath('/firmware/catalogue'), { method: 'POST', body: { id: file.id } }); toast(`The controller took the file and started job ${done.job}.`); hw.dirty = false; await loadHwTab(); } finally { el.disabled = false; }
        break;
      }
      case 'hw-sim-set':
        await api(hwPath('/simulator'), { method: 'POST', body: { part: $('#hw-sim-part').value, health: $('#hw-sim-health').value } });
        toast(`${$('#hw-sim-part').value}: now reported as ${$('#hw-sim-health').value === 'OK' ? 'healthy' : $('#hw-sim-health').value.toLowerCase()}. Alerts follow at the portal's next look.`); hw.dirty = false; await loadHardware(true); break;
      case 'hw-sim-inlet': {
        const degrees = el.dataset.kind === 'normal' ? null : Number($('#hw-sim-inlet').value);
        if (degrees !== null && !(degrees >= 1 && degrees <= 120)) throw new Error('Inlet temperature: 1 to 120 degrees.');
        await api(hwPath('/simulator'), { method: 'POST', body: { set_inlet: true, inlet: degrees } });
        toast(degrees === null ? 'The inlet temperature is back to normal.' : `The inlet temperature is now reported as ${degrees} °C.`); hw.dirty = false; await loadHardware(true); break;
      }
      case 'hw-sim-clear':
        for (const part of Object.keys(hw.data.maintenance.simulator.faults)) await api(hwPath('/simulator'), { method: 'POST', body: { part, health: 'OK' } });
        await api(hwPath('/simulator'), { method: 'POST', body: { set_inlet: true, inlet: null } });
        toast('All pretended faults are cleared.'); hw.dirty = false; await loadHardware(true); break;
      case 'hw-ar-load':
        hw.arFirst = $('#hw-ar-first').value; hw.arLast = $('#hw-ar-last').value;
        if (!hw.arFirst || !hw.arLast) { toast('Choose the first and the last day.', true); break; }
        el.disabled = true; el.textContent = 'Reading...'; document.activeElement.blur();
        await loadHwTab(); break;
      case 'hw-goto': hw.sel = name; hw.tab = 'dashboard'; hw.data = {}; hw.tabError = ''; hw.loadedAt = Date.now(); hw.dirty = false;
        if (location.hash === '#hardware') { renderHardware(); await loadHwTab(); } else location.hash = '#hardware';
        break;
      case 'hw-log-download': {
        el.disabled = true;
        try {
          const res = await hwRaw(hwPath(`/logs/${hw.logKind}/download`), {});
          const named = /filename="([^"]+)"/.exec(res.headers.get('Content-Disposition') || '');
          hwSaveBlob(named ? named[1] : `${hw.sel}-${hw.logKind}.csv`, await res.blob()); toast('Log saved as a CSV file.');
        } finally { el.disabled = false; }
        break;
      }
      case 'hw-set-save': {
        const now = Object.fromEntries(hw.data.idrac.groups.flatMap((g) => g.fields).map((x) => [x.name, x.value]));
        const changed = {};
        document.querySelectorAll('[data-hw-set]').forEach((box) => {
          const value = ['port', 'number'].includes(box.dataset.kind) ? Number(box.value) : box.value;
          if (String(value) !== String(now[box.dataset.hwSet])) changed[box.dataset.hwSet] = value;
        });
        const names = Object.keys(changed);
        if (!names.length) { toast('Nothing was changed.'); break; }
        const network = names.some((n) => n.startsWith('IPv4.') || n.startsWith('NIC.1.Selection') || n.startsWith('NIC.1.VLan'));
        if (network && !confirm(`Change the network settings of the controller of ${hw.sel}?\n\nIf the new settings are wrong, the portal and everyone else lose the connection to this controller, and it can only be put right at the server itself. After a change of address, edit the server in the portal and give the new address.`)) break;
        const done = await api(hwPath('/settings'), { method: 'PUT', body: { attributes: changed } });
        toast(done.address_changed ? 'Saved. The controller has a new address: edit the server in the portal and give that address.' : `${names.length} setting${names.length === 1 ? '' : 's'} saved.`);
        hw.dirty = false; await loadHwTab(); break;
      }
      case 'hw-user-open': {
        const u = hw.data.idrac.users.find((x) => x.id === id);
        store.hwu = { id, isNew: !u.name, original: u.name, name: u.name, role: u.name ? u.role : 'ReadOnly', enabled: u.name ? u.enabled : true, password: '', portal: u.portal };
        drawHwUserForm(); break;
      }
      case 'hw-user-save': {
        syncInputs();
        const u = store.hwu;
        await api(hwPath('/settings/users/' + encodeURIComponent(u.id)), { method: 'PUT', body: { name: u.name.trim(), role: u.role, enabled: u.enabled, password: u.password || null } });
        toast(u.isNew ? `Account ${u.name.trim()} added.` : 'Account saved.'); closeDrawer(); store.hwu = null; hw.dirty = false; await loadHwTab(); break;
      }
      case 'hw-user-remove':
        if (!confirm(`Remove the account "${name}" from the controller of ${hw.sel}? It can no longer sign in to the controller.`)) break;
        await api(hwPath('/settings/users/' + encodeURIComponent(id)), { method: 'DELETE' }); toast(`Account ${name} removed.`); hw.dirty = false; await loadHwTab(); break;
      case 'hw-fw-upload': {
        const file = ($('#hw-fw-file').files || [])[0];
        if (!file) { toast('Choose an update file first.', true); break; }
        if (!confirm(`Update the firmware of ${hw.sel} with "${file.name}"?\n\nThe controller checks that the file fits this server. Do not power the server off while the update runs.`)) break;
        el.disabled = true; $('#hw-fw-note').textContent = `Sending ${file.name} (${(file.size / 1048576).toFixed(1)} MB) to the controller...`;
        try {
          const done = await (await hwRaw(hwPath('/firmware/upload?filename=' + encodeURIComponent(file.name)), { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file })).json();
          toast(`The controller took the file and started job ${done.job}.`); hw.dirty = false; await loadHwTab();
        } finally { el.disabled = false; if ($('#hw-fw-note')) $('#hw-fw-note').textContent = 'Follow the update under Logs and jobs, Job queue.'; }
        break;
      }
      case 'hw-fw-url': {
        const url = $('#hw-fw-url').value.trim();
        if (!confirm(`Update the firmware of ${hw.sel} from ${url}?\n\nDo not power the server off while the update runs.`)) break;
        const done = await api(hwPath('/firmware/url'), { method: 'POST', body: { url } });
        toast(`The controller started job ${done.job}.`); hw.dirty = false; await loadHwTab(); break;
      }
      case 'hw-fw-back': {
        if (!confirm(`Go back to version ${el.dataset.kind} of ${name} on ${hw.sel}?\n\nThe controller installs the earlier version as a job; the BIOS needs a restart of the server for it.`)) break;
        const done = await api(hwPath('/firmware/rollback'), { method: 'POST', body: { id } });
        toast(`The controller started job ${done.job}.`); await loadHwTab(); setTimeout(() => { if (hw.tab === 'maintenance' && !hw.dirty) loadHwTab(); }, 6000); break;
      }
      case 'hw-screen': {
        el.disabled = true;
        try { hw.shot = { ...(await api(hwPath('/screen?kind=' + el.dataset.kind))), kind: el.dataset.kind, at: new Date().toLocaleTimeString() }; } finally { el.disabled = false; }
        drawHwServer(); break;
      }
      case 'hw-diag-run': {
        const extended = el.dataset.kind === 'extended';
        if (!confirm(`Run ${extended ? 'extended' : 'express'} diagnostics on ${hw.sel}?\n\nTHE SERVER IS RESTARTED NOW and runs the tests instead of its operating system: about ${extended ? 'an hour or more' : '5 minutes'}. Everything running on it stops.`)) break;
        const done = await api(hwPath('/diagnostics/run'), { method: 'POST', body: { extended } });
        toast(`Diagnostics started as job ${done.job}.`); break;
      }
      case 'hw-diag-result': hw.diag = await api(hwPath('/diagnostics/result')); drawHwServer(); break;
      case 'hw-support': {
        el.disabled = true; toast('The controller is collecting the report. This can take a few minutes.');
        try {
          const res = await hwRaw(hwPath('/support-report'), { method: 'POST' });
          const named = /filename="([^"]+)"/.exec(res.headers.get('Content-Disposition') || '');
          hwSaveBlob(named ? named[1] : `${hw.sel}-support.zip`, await res.blob()); toast('Support report saved.');
        } finally { el.disabled = false; }
        break;
      }
      case 'hw-idrac-restart':
        if (!confirm(`Restart the controller of ${hw.sel}?\n\nThe server keeps running. The portal cannot reach this server for about two minutes.`)) break;
        await api(hwPath('/controller/restart'), { method: 'POST' }); toast('The controller is restarting.'); break;
      case 'hw-vd-new': {
        const c = hw.data.storage.controllers.find((x) => x.id === id);
        store.hwv = { controller: id, name: '', level: (c.levels.find((l) => l.id === 'RAID1') || c.levels[0] || {}).id || '', drives: [], size: '' };
        drawHwVolumeForm(); break;
      }
      case 'hw-vd-save': {
        syncInputs();
        const v = store.hwv;
        v.drives = [...document.querySelectorAll('[data-hw-drive]:checked')].map((box) => box.dataset.hwDrive);
        el.disabled = true;
        try {
          await api(hwPath(`/storage/${encodeURIComponent(v.controller)}/volumes`), { method: 'POST', body: { name: v.name.trim(), level: v.level, drives: v.drives, size_gb: v.size ? Number(v.size) : null } });
        } catch (err) { el.disabled = false; throw err; }
        toast('The controller is creating the virtual disk.'); closeDrawer(); store.hwv = null; await hwStorageSettle(); break;
      }
      case 'hw-vd-delete': {
        const typed = prompt(`Delete virtual disk "${name}" on ${hw.sel}?\n\nEVERYTHING STORED ON IT IS LOST and cannot be brought back. If the operating system starts from this disk, the server will no longer start.\n\nType the name of the virtual disk to delete it:`);
        if (typed === null) break;
        if (typed.trim() !== name) { toast('The name did not match. Nothing was deleted.', true); break; }
        await api(hwPath(`/storage/${encodeURIComponent(el.dataset.root)}/volumes/${encodeURIComponent(id)}`), { method: 'DELETE' });
        toast(`Virtual disk ${name} is being deleted.`); await hwStorageSettle(); break;
      }
      case 'hw-vd-init':
        if (!confirm(`Initialize virtual disk "${name}" on ${hw.sel}?\n\nA fast initialization clears the start of the disk: its partitions and file system are gone and the data on it is no longer reachable.`)) break;
        await api(hwPath(`/storage/${encodeURIComponent(el.dataset.root)}/volumes/${encodeURIComponent(id)}/initialize`), { method: 'POST', body: { full: false } });
        toast(`Virtual disk ${name} is being initialized.`); await hwStorageSettle(); break;
      case 'hw-drive-blink':
        await api(hwPath(`/storage/drives/${encodeURIComponent(id)}/blink`), { method: 'POST', body: { on: el.dataset.kind === 'on' } });
        toast(el.dataset.kind === 'on' ? 'The light of that disk is blinking.' : 'The light of that disk stopped blinking.'); await loadHwTab(); break;
      case 'hw-drive-spare':
        await api(hwPath(`/storage/drives/${encodeURIComponent(id)}/spare`), { method: 'POST', body: { on: el.dataset.kind === 'on' } });
        toast(el.dataset.kind === 'on' ? 'That disk is now a hot spare: it takes over when a disk of a virtual disk fails.' : 'That disk is no longer a hot spare.'); await hwStorageSettle(); break;
      case 'hw-note-add': {
        const text = ($('#hw-note') || {}).value || '';
        if (!text.trim()) break;
        hw.data.dashboard.notes = await api(hwPath('/notes'), { method: 'POST', body: { text } });
        $('#hw-note').value = ''; $('#hw-note').blur(); renderHardware(); break;
      }
      case 'hw-note-del':
        hw.data.dashboard.notes = await api(hwPath('/notes/' + encodeURIComponent(id)), { method: 'DELETE' }); renderHardware(); break;
      default: break;
    }
  } catch (err) { hwFail(err); }
}
