'use strict';
// The Hardware section: physical servers managed through their controller (Dell iDRAC). Loaded before app.js; it only
// defines functions, which use app.js's helpers ($, esc, api, toast, can, state, store, openDrawer, closeDrawer, made) when called.

const hw = { list: null, sel: null, tab: 'dashboard', logKind: 'sel', data: {}, tabError: '', loadedAt: 0, listAt: 0, busy: false };
const HW_TABS = [['dashboard', 'Dashboard'], ['system', 'System'], ['storage', 'Storage'], ['logs', 'Logs and jobs']];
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
    else if (tab === 'storage') hw.data.storage = await api(hwPath('/storage'));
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
  if (!hw.busy && state.user && ((hw.sel && Date.now() - hw.loadedAt > 15000) || (!hw.sel && Date.now() - hw.listAt > 20000))) {
    hw.busy = true;
    (hw.sel ? loadHwTab() : loadHardware()).finally(() => { hw.busy = false; if (state.view === 'hardware' && !hw.sel) renderHardware(); });
  }
  if (typing) return;
  if (hw.sel) drawHwServer(); else drawHwList();
}

function drawHwList() {
  $('#view-title').textContent = 'Servers';
  $('#view-actions').innerHTML = '<button class="primary" data-act="hw-add" data-perm="hardware.manage">Add a server</button>';
  const list = hw.list;
  const inScope = (list || []).filter((s) => !state.region || s.region === state.region);
  $('#view').innerHTML = `<div id="hw-root"><p class="muted" style="margin-top:0">Physical servers, managed through their own controller (Dell iDRAC) over the network. Nothing is installed on the server: the portal reads its health, sensors, logs and inventory, and can power it on and off.</p>
    <div class="panel table-wrap"><table><thead><tr><th>Name</th><th>Health</th><th>Power</th><th>Model</th><th>Service tag</th><th>Controller</th><th>Address</th><th>Region</th><th>KVM node</th><th></th></tr></thead>
    <tbody>${!list ? '<tr><td colspan="10" class="muted">Loading...</td></tr>' : inScope.map((s) => `<tr class="clickable" data-act="hw-open" data-name="${esc(s.name)}">
      <td><span class="name">${esc(s.name)}</span>${s.host_name ? `<br><span class="muted">${esc(s.host_name)}</span>` : ''}</td>
      <td>${s.online ? hwHealth(s.health) : `<span class="badge offline" title="${esc(s.error || '')}">Not reachable</span>`}</td>
      <td>${s.online ? hwPowerBadge(s.power) : '-'}</td>
      <td>${esc(s.model)}</td><td class="mono">${esc(s.service_tag)}</td>
      <td>${esc(s.controller)}<br><span class="muted">${esc(s.firmware)}</span></td>
      <td class="mono">${esc(s.host)}</td><td>${esc(s.region)}</td><td>${esc(s.node || '-')}</td>
      <td class="actions"><button class="small" data-act="hw-edit" data-name="${esc(s.name)}" data-perm="hardware.manage">Edit</button>
        <button class="small danger" data-act="hw-remove" data-name="${esc(s.name)}" data-perm="hardware.manage">Remove</button></td>
    </tr>`).join('') || `<tr><td colspan="10" class="muted">${list.length ? 'No server in this region.' : 'No server yet. Add one with the address of its iDRAC.'}</td></tr>`}</tbody></table></div></div>`;
}

function drawHwServer() {
  const server = (hw.list || []).find((s) => s.name === hw.sel) || { name: hw.sel };
  $('#view-title').textContent = `Server ${hw.sel}`;
  $('#view-actions').innerHTML = '<button data-act="hw-list">&lsaquo; All servers</button>';
  const body = hw.tabError ? `<div class="panel empty"><p class="error" style="margin:0 0 10px">${esc(hw.tabError)}</p><button data-act="hw-reload">Try again</button></div>`
    : hw.tab === 'dashboard' ? drawHwDashboard() : hw.tab === 'system' ? drawHwSystem() : hw.tab === 'storage' ? drawHwStorage() : drawHwLogs();
  $('#view').innerHTML = `<div id="hw-root">
    <div class="panel" style="margin-bottom:16px"><div class="hw-head"><div><strong class="name">${esc(server.name)}</strong>
        <span class="muted">${esc([server.model, server.service_tag, server.controller].filter(Boolean).join(' · '))}</span></div>
      <span class="muted mono">${esc(server.host || '')}</span></div>
      <div class="tabs" role="tablist">${HW_TABS.map(([key, label]) => `<button role="tab" aria-selected="${key === hw.tab}" class="tab ${key === hw.tab ? 'active' : ''}" data-act="hw-tab" data-id="${key}">${label}</button>`).join('')}</div></div>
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

function drawHwLogs() {
  const kinds = [['sel', 'System event log'], ['lifecycle', 'Lifecycle log'], ['jobs', 'Job queue']];
  const data = hw.data[hw.logKind];
  const picker = `<div class="toolbar" style="margin-top:0">${kinds.map(([key, label]) => `<button class="${key === hw.logKind ? 'primary' : ''}" data-act="hw-log" data-id="${key}">${label}</button>`).join('')}
    <span class="spacer"></span>${hw.logKind === 'sel' ? '<button class="danger" data-act="hw-clear-sel" data-perm="hardware.manage">Clear this log</button>' : ''}</div>`;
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
      case 'hw-open': hw.sel = name; hw.tab = 'dashboard'; hw.data = {}; hw.tabError = ''; hw.loadedAt = Date.now(); renderHardware(); await loadHwTab(); break;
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
