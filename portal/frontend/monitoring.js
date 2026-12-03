'use strict';
// Alerts and notifications: where alerts are sent (channels), what raises one (rules), what is wrong right now and what
// was sent. Loaded before app.js; it only defines functions, which use app.js's helpers when called.

const al = { data: null, loadedAt: 0, busy: false, dirty: false };
['input', 'change'].forEach((kind) => document.addEventListener(kind, (event) => { if (event.target.closest && event.target.closest('#al-root .al-edit')) al.dirty = true; }, true));

async function loadAlerts() {
  try { al.data = await api('/notify'); al.error = ''; } catch (err) { al.error = err.message; }
  al.loadedAt = Date.now();
}

function renderAlerts() {
  $('#view-title').textContent = 'Alerts and notifications';
  $('#view-actions').innerHTML = '';
  if (al.dirty && $('#al-root')) return;                          // unsaved ticks and limits: leave the page as it is
  if (!al.busy && state.user && Date.now() - al.loadedAt > 20000) { al.busy = true; loadAlerts().finally(() => { al.busy = false; if (state.view === 'alerts') renderAlerts(); }); }
  const d = al.data;
  if (!d) { $('#view').innerHTML = `<div class="panel empty">${al.error ? esc(al.error) : 'Loading...'}</div>`; return; }
  const sev = (s) => `<span class="badge ${s === 'critical' ? 'offline' : 'paused'}">${esc(s)}</span>`;
  const groups = [...new Set(d.rules.map((r) => r.group))];
  const minutes = Math.round(d.monitor.interval / 60);
  const pick = (r) => (d.channels.length ? d.channels.map((c) => `<label style="display:inline-flex;align-items:center;gap:6px;margin:2px 16px 2px 0;white-space:nowrap;font-weight:400"><input type="checkbox" style="width:auto;margin:0" data-al-rule="${esc(r.id)}" data-al-channel="${esc(c.id)}" ${r.channels.includes(c.id) ? 'checked' : ''}>${esc(c.name)}</label>`).join('')
    : '<span class="muted">Add a channel first</span>');
  $('#view').innerHTML = `<div id="al-root">
    <p class="muted" style="margin-top:0">The portal looks at every node and server every ${minutes} minute${minutes === 1 ? '' : 's'}. When something a rule watches goes wrong, one message goes to the channels chosen for that rule, and another when it is fine again.</p>
    ${d.public_address ? `<div class="panel box" style="margin-bottom:20px"><div class="box-body"><strong>Public address of the portal now:</strong> <a href="${esc(d.public_address)}" target="_blank" rel="noopener noreferrer" class="mono">${esc(d.public_address)}</a>
      <div class="hint">A temporary Cloudflare link: it comes back by itself after a restart, under a new address. Switch on the rule "The public address of the portal changes" below to get the new address sent to your channel each time. An address that never changes needs your own domain in Cloudflare.</div></div></div>` : ''}

    <div class="panel box" style="margin-bottom:20px"><div class="box-head"><h2>Wrong right now</h2></div>
      <div class="table-wrap"><table><thead><tr><th>Since</th><th>Severity</th><th>What</th><th>Details</th></tr></thead><tbody>
      ${d.active.map((a) => `<tr><td class="nowrap">${esc(a.since)}</td><td>${sev(a.severity)}</td><td class="name">${esc(a.subject)}</td><td class="wrap">${esc(a.message)}</td></tr>`).join('')
        || '<tr><td colspan="4" class="muted">Nothing that an enabled rule watches is wrong.</td></tr>'}</tbody></table></div></div>

    <div class="panel box" style="margin-bottom:20px"><div class="box-head"><div><h2>Notification channels</h2><span class="muted">Where alerts are sent.</span></div><button class="small primary" data-act="al-channel-open">Add a channel</button></div>
      <div class="table-wrap"><table><thead><tr><th>Name</th><th>Kind</th><th>Sends to</th><th>State</th><th></th></tr></thead><tbody>
      ${d.channels.map((c) => `<tr><td class="name">${esc(c.name)}</td><td>${esc(c.kind_name)}</td><td class="mono wrap" style="font-size:12.5px">${esc(c.where)}</td>
        <td><span class="badge ${c.enabled ? 'online' : ''}">${c.enabled ? 'on' : 'off'}</span></td>
        <td class="actions"><button class="small" data-act="al-channel-test" data-id="${esc(c.id)}" data-name="${esc(c.name)}">Send a test</button><button class="small" data-act="al-channel-open" data-id="${esc(c.id)}">Edit</button>
          <button class="small danger" data-act="al-channel-delete" data-id="${esc(c.id)}" data-name="${esc(c.name)}">Delete</button></td></tr>`).join('')
        || '<tr><td colspan="5" class="muted">No channel yet. Add a Slack or Teams webhook, another webhook, or e-mail.</td></tr>'}</tbody></table></div></div>

    <div class="al-edit">
    <div class="panel box" style="margin-bottom:20px"><div class="box-head"><div><h2>Alert rules</h2><span class="muted">What raises an alert, and where it is sent. A rule that is off sends nothing.</span></div></div>
      <div class="table-wrap"><table><thead><tr><th style="width:70px">On</th><th>Alert when</th><th style="width:210px">Level or limit</th><th>Send to</th></tr></thead><tbody>
      ${groups.map((g) => `<tr><td colspan="4" style="background:var(--bg)"><strong>${esc(g)}</strong></td></tr>${d.rules.filter((r) => r.group === g).map((r) => `<tr>
        <td><input type="checkbox" data-al-on="${esc(r.id)}" ${r.enabled ? 'checked' : ''} aria-label="${esc(r.label)}"></td>
        <td>${esc(r.label)}${r.hint ? `<br><span class="muted" style="font-size:12.5px">${esc(r.hint)}</span>` : ''}</td>
        <td>${r.kind === 'health' ? `<select data-al-level="${esc(r.id)}" aria-label="Level for ${esc(r.label)}" style="width:auto"><option value="warning" ${r.level === 'warning' ? 'selected' : ''}>Warning and critical</option><option value="critical" ${r.level === 'critical' ? 'selected' : ''}>Critical only</option></select>`
          : r.kind === 'above' ? `<input type="number" min="1" data-al-value="${esc(r.id)}" value="${esc(r.value ?? '')}" aria-label="Limit for ${esc(r.label)}" style="width:110px"> ${esc(r.unit)}` : '<span class="muted">-</span>'}</td>
        <td>${pick(r)}</td></tr>`).join('')}`).join('')}</tbody></table></div>
      <div class="box-body">
        <div class="line-item"><label><input type="checkbox" id="al-recovery" ${d.recovery ? 'checked' : ''}> Also send a message when it is fine again</label></div>
        <div class="line-item"><label for="al-confirm" style="flex:1">A node or controller counts as not answering after this many looks in a row</label><input type="number" id="al-confirm" min="1" max="10" value="${esc(d.confirm_looks)}" style="width:90px"></div>
        <div class="toolbar"><button class="primary" data-act="al-rules-save">Save alert rules</button><button data-act="al-reload">Undo my edits</button></div></div></div>

    <div class="panel box" style="margin-bottom:20px"><div class="box-head"><div><h2>Monitoring</h2><span class="muted">How often the portal looks, and how long it keeps the history it measures.</span></div></div>
      <div class="box-body"><div class="row"><label class="field"><span>Look every (minutes)</span><input type="number" id="al-interval" min="1" max="60" value="${esc(Math.max(1, minutes))}">
          <div class="hint">1 to 60. Shorter finds a problem sooner and asks the controllers more often.</div></label>
        <label class="field"><span>Keep history for (days)</span><input type="number" id="al-keep" min="1" max="365" value="${esc(d.monitor.keep_days)}">
          <div class="hint">Now stored: ${esc(d.monitor.samples.toLocaleString())} measurements, ${esc(d.monitor.file_mb)} MB.</div></label></div>
        <div class="toolbar"><button data-act="al-monitor-save">Save monitoring settings</button></div></div></div>
    </div>

    <div class="panel box"><div class="box-head"><h2>Sent alerts</h2></div>
      <div class="table-wrap"><table><thead><tr><th>Time</th><th>What happened</th><th>What</th><th>Details</th><th>Sent to</th></tr></thead><tbody>
      ${d.log.map((e) => `<tr><td class="nowrap">${esc(e.time)}</td><td>${e.state === 'resolved' ? '<span class="badge online">fine again</span>' : sev(e.severity)}</td><td class="name">${esc(e.subject)}</td><td class="wrap">${esc(e.message)}</td>
        <td class="wrap">${esc(e.sent.join(', ') || (e.failed.length ? '' : 'no channel chosen'))}${e.failed.length ? `<br><span class="error">Not delivered: ${esc(e.failed.join('; '))}</span>` : ''}</td></tr>`).join('')
        || '<tr><td colspan="5" class="muted">No alert has been raised yet.</td></tr>'}</tbody></table></div></div>
  </div>`;
}

function drawAlChannel() {
  const f = store.alc;
  const field = (label, bind, extra = '', hint = '') => `<label class="field"><span>${label}</span><input data-bind="alc.${bind}" value="${esc(f[bind])}" autocomplete="off" spellcheck="false" ${extra}>${hint ? `<div class="hint">${hint}</div>` : ''}</label>`;
  const hook = { slack: 'In Slack: add an "Incoming Webhook" to the channel and paste its address here.',
    teams: 'In Teams: on the channel choose Workflows, "Post to a channel when a webhook request is received", and paste the address it gives you here.',
    webhook: 'The portal sends a JSON message (state, severity, subject, message, time) with POST to this address.' }[f.kind];
  openDrawer(f.id ? `Channel ${f.original}` : 'Add a notification channel', `
    <div class="row">${field('Name', 'name', 'maxlength="40" placeholder="NOC Slack"')}
      <label class="field"><span>Kind</span><select data-bind="alc.kind" data-al-kind ${f.id ? 'disabled' : ''}>${al.data.kinds.map((k) => `<option value="${esc(k.id)}" ${k.id === f.kind ? 'selected' : ''}>${esc(k.name)}</option>`).join('')}</select></label></div>
    ${f.kind === 'email' ? `<h3>Mail server</h3>
      <div class="row">${field('Server (SMTP)', 'host', 'placeholder="smtp.example.com"')}${field('Port', 'port', 'type="number" min="1" max="65535"')}</div>
      <div class="row"><label class="field"><span>Connection</span><select data-bind="alc.security"><option value="starttls" ${f.security === 'starttls' ? 'selected' : ''}>STARTTLS (usual on port 587)</option>
          <option value="ssl" ${f.security === 'ssl' ? 'selected' : ''}>TLS from the start (usual on port 465)</option><option value="none" ${f.security === 'none' ? 'selected' : ''}>Not encrypted (port 25, inside your own network only)</option></select></label>
        ${field('User name (if the server asks for one)', 'user')}</div>
      ${field('Password', 'password', 'type="password" autocomplete="new-password"', f.id ? 'Leave empty to keep the saved password.' : '')}
      <h3>Message</h3>
      ${field('From address', 'sender', 'placeholder="kvm-portal@example.com"')}
      ${field('To addresses', 'to', 'placeholder="noc@example.com, oncall@example.com"', 'Separate several with commas.')}`
    : `${field('Webhook address', 'url', 'type="password" autocomplete="new-password" placeholder="https://..."', f.id ? 'Leave empty to keep the saved address. It is kept secret and never shown again.' : 'Kept secret: anyone who has this address can post to your channel.')}
      <p class="hint">${hook}</p>`}
    <div class="line-item"><label><input type="checkbox" data-bind="alc.enabled" ${f.enabled ? 'checked' : ''}> Send alerts to this channel</label></div>
    <span class="error" id="al-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="al-channel-save">${f.id ? 'Save' : 'Add channel'}</button><button data-act="close">Cancel</button></div>`);
}

// ---------------------------------------------------------------- archive ---
const ar = { data: null, loadedAt: 0, busy: false, dirty: false };
['input', 'change'].forEach((kind) => document.addEventListener(kind, (event) => { if (event.target.closest && event.target.closest('#ar-root')) ar.dirty = true; }, true));

async function loadArchive() {
  try { ar.data = await api('/archive'); ar.error = ''; } catch (err) { ar.error = err.message; }
  ar.loadedAt = Date.now();
}

function renderArchive() {
  $('#view-title').textContent = 'Archive to S3';
  $('#view-actions').innerHTML = '';
  if (ar.dirty && $('#ar-root')) return;                          // unsaved entries: leave the form as it is
  if (!ar.busy && state.user && Date.now() - ar.loadedAt > (ar.data && ar.data.running ? 4000 : 20000)) { ar.busy = true; loadArchive().finally(() => { ar.busy = false; if (state.view === 'archive') renderArchive(); }); }
  const d = ar.data;
  if (!d) { $('#view').innerHTML = `<div class="panel empty">${ar.error ? esc(ar.error) : 'Loading...'}</div>`; return; }
  const field = (label, id, value, extra = '', hint = '') => `<label class="field"><span>${label}</span><input id="${id}" value="${esc(value)}" autocomplete="off" spellcheck="false" ${extra}>${hint ? `<div class="hint">${hint}</div>` : ''}</label>`;
  const tick = (id, on, label) => `<div class="line-item"><label><input type="checkbox" id="${id}" ${on ? 'checked' : ''}> ${label}</label></div>`;
  const r = d.result;
  $('#view').innerHTML = `<div id="ar-root">
    <p class="muted" style="margin-top:0">Once a day the portal sends the servers' logs and the measured history to a bucket on S3-compatible storage, and removes files there that are older than you want to keep. The portal itself keeps ${esc(d.keep_days)} days of history; older history can be looked at again from the bucket, on a server's History tab.</p>

    <div class="panel box" style="margin-bottom:20px"><div class="box-head"><h2>Last run</h2>${d.running ? '<span class="badge creating">running now</span>' : ''}</div><div class="box-body">
      ${r ? `<dl class="kv"><dt>When</dt><dd>${esc(r.time)} ${r.by_hand ? '<span class="muted">(started by hand)</span>' : ''}</dd><dt>Result</dt><dd><span class="badge ${r.ok ? 'online' : 'offline'}">${r.ok ? 'completed' : 'completed with errors'}</span></dd>
        <dt>Files sent</dt><dd>${esc(r.uploaded)}</dd><dt>Old files removed</dt><dd>${esc(r.deleted)}</dd>${r.errors.length ? `<dt>Errors</dt><dd class="wrap error">${r.errors.map(esc).join('<br>')}</dd>` : ''}</dl>` : '<p class="muted" style="margin:0">No run yet.</p>'}
      <div class="toolbar"><button data-act="ar-test" ${d.ready ? '' : 'disabled'}>Test the bucket</button><button data-act="ar-run" ${d.ready && !d.running ? '' : 'disabled'}>Run now</button></div>
      ${d.ready ? '' : '<p class="hint">Save the storage settings below first.</p>'}</div></div>

    <div class="panel box"><div class="box-head"><h2>Storage</h2></div><div class="box-body">
      ${field('Storage address', 'ar-endpoint', d.endpoint, 'placeholder="https://s3.ap-south-1.amazonaws.com"', 'The address of the S3 service, without the bucket. For MinIO or similar, for example https://minio.example.com:9000.')}
      <div class="row">${field('Bucket', 'ar-bucket', d.bucket, 'placeholder="kvm-portal-archive"', 'It must already exist.')}${field('Folder in the bucket (optional)', 'ar-prefix', d.prefix, 'placeholder="portal"')}</div>
      <div class="row">${field('Region', 'ar-region', d.region, '', 'us-east-1 when your storage has no regions.')}${field('Access key', 'ar-access', d.access_key)}</div>
      ${field('Secret key', 'ar-secret', '', 'type="password" autocomplete="new-password"', d.has_secret ? 'Leave empty to keep the saved secret key. It is never shown again.' : 'Kept in the portal\'s data folder and never shown again.')}
      ${tick('ar-path', d.path_style, 'Put the bucket name in the address path (usual for MinIO, Ceph and other S3-compatible storage; switch off for Amazon S3 with a dotted bucket host)')}
      ${tick('ar-verify', d.verify_tls, 'Check the storage\'s certificate (switch off only for your own storage with a self-signed certificate)')}
      <h3>What is sent, and when</h3>
      <div class="row">${field('Every day at', 'ar-time', d.time, 'type="time"', `Your local time. The portal's clock for this now shows ${esc(d.portal_time)}.`)}<div></div></div>
      ${tick('ar-logs', d.logs, 'Server logs: the system event log and the lifecycle log of every server, as CSV files')}
      ${tick('ar-history', d.history, 'History: everything measured (power, temperatures, fans, health, node load), one compressed file per day')}
      <h3>How long files stay in the bucket</h3>
      <div class="row">${field('Keep logs for (days)', 'ar-logs-days', d.logs_days, 'type="number" min="1" max="3650"')}${field('Keep history for (days)', 'ar-history-days', d.history_days, 'type="number" min="1" max="3650"')}</div>
      <p class="hint">At every run the portal removes its own files that are older than this from the bucket. Other files in the bucket are not touched.</p>
      ${tick('ar-enabled', d.enabled, '<strong>Send to the bucket every day</strong>')}
      <div class="toolbar"><button class="primary" data-act="ar-save">Save</button><button data-act="ar-reload">Undo my edits</button></div></div></div>
  </div>`;
}

function alFail(err) { const box = $('#al-error'); if (box && !$('#overlay').hidden) box.textContent = err.message; else toast(err.message, true); }

async function alAction(act, el) {
  const { id, name } = el.dataset;
  try {
    switch (act) {
      case 'al-reload': al.dirty = false; await loadAlerts(); renderAlerts(); break;
      case 'al-channel-open': {
        const c = id ? al.data.channels.find((x) => x.id === id) : null;
        const s = (c && c.smtp) || {};
        store.alc = { id: c ? c.id : '', original: c ? c.name : '', name: c ? c.name : '', kind: c ? c.kind : 'slack', enabled: c ? c.enabled : true, url: '',
          host: s.host || '', port: s.port || 587, security: s.security || 'starttls', user: s.user || '', password: '', sender: s.sender || '', to: (s.to || []).join(', ') };
        drawAlChannel(); break;
      }
      case 'al-channel-save': {
        syncInputs();
        const f = store.alc;
        const body = { name: f.name, kind: f.kind, enabled: f.enabled, url: f.kind === 'email' ? null : f.url || null,
          smtp: f.kind === 'email' ? { host: f.host, port: Number(f.port), security: f.security, user: f.user, password: f.password || null, sender: f.sender, to: f.to.split(',').map((x) => x.trim()).filter(Boolean) } : null };
        await api('/notify/channels/' + (f.id || 'new'), { method: 'PUT', body });
        toast('Channel saved. Use "Send a test" to check that it arrives.'); closeDrawer(); store.alc = null; if (!al.dirty) { await loadAlerts(); renderAlerts(); } else toast('Channel saved. Save or undo your rule edits to see it in the list.');
        break;
      }
      case 'al-channel-test':
        el.disabled = true;
        try { await api(`/notify/channels/${encodeURIComponent(id)}/test`, { method: 'POST' }); toast(`A test message was sent to ${name}.`); } finally { el.disabled = false; }
        break;
      case 'al-channel-delete':
        if (!confirm(`Delete the channel "${name}"? Rules that send to it stop sending there.`)) break;
        await api('/notify/channels/' + encodeURIComponent(id), { method: 'DELETE' }); toast('Channel deleted.'); al.dirty = false; await loadAlerts(); renderAlerts(); break;
      case 'al-rules-save': {
        const rules = {};
        al.data.rules.forEach((r) => {
          const level = document.querySelector(`[data-al-level="${CSS.escape(r.id)}"]`), value = document.querySelector(`[data-al-value="${CSS.escape(r.id)}"]`);
          rules[r.id] = { enabled: document.querySelector(`[data-al-on="${CSS.escape(r.id)}"]`).checked, level: level ? level.value : 'warning', value: value && value.value !== '' ? Number(value.value) : null,
            channels: [...document.querySelectorAll(`[data-al-rule="${CSS.escape(r.id)}"]:checked`)].map((box) => box.dataset.alChannel) };
        });
        const silent = Object.entries(rules).filter(([, r]) => r.enabled && !r.channels.length).length;
        await api('/notify/rules', { method: 'PUT', body: { rules, recovery: $('#al-recovery').checked, confirm_looks: Number($('#al-confirm').value) } });
        toast(silent ? `Saved. ${silent} rule${silent === 1 ? ' is' : 's are'} on without a channel: ${silent === 1 ? 'it is' : 'they are'} listed on this page but sent nowhere.` : 'Alert rules saved.');
        al.dirty = false; await loadAlerts(); renderAlerts(); break;
      }
      case 'ar-reload': ar.dirty = false; await loadArchive(); renderArchive(); break;
      case 'ar-save': {
        const v = (id2) => $('#' + id2).value.trim();
        await api('/archive', { method: 'PUT', body: { enabled: $('#ar-enabled').checked, endpoint: v('ar-endpoint'), region: v('ar-region'), bucket: v('ar-bucket'), prefix: v('ar-prefix'), access_key: v('ar-access'),
          secret_key: $('#ar-secret').value || null, path_style: $('#ar-path').checked, verify_tls: $('#ar-verify').checked, time: v('ar-time') || '02:00', utc_offset: -new Date().getTimezoneOffset(),
          logs: $('#ar-logs').checked, history: $('#ar-history').checked, logs_days: Number(v('ar-logs-days')), history_days: Number(v('ar-history-days')) } });
        toast('Archive settings saved. Use "Test the bucket" to check them.'); ar.dirty = false; await loadArchive(); renderArchive(); break;
      }
      case 'ar-test':
        el.disabled = true;
        try { await api('/archive/test', { method: 'POST' }); toast('The bucket works: a test file was written, read back, listed and removed.'); } finally { el.disabled = false; }
        break;
      case 'ar-run':
        await api('/archive/run', { method: 'POST' }); toast('The archive run has started.');
        setTimeout(async () => { ar.loadedAt = 0; if (state.view === 'archive' && !ar.dirty) { await loadArchive(); renderArchive(); } }, 2500);
        break;
      case 'al-monitor-save':
        await api('/monitor/settings', { method: 'PUT', body: { interval: Number($('#al-interval').value) * 60, keep_days: Number($('#al-keep').value) } });
        toast('Monitoring settings saved.'); break;
      default: break;
    }
  } catch (err) { alFail(err); }
}
