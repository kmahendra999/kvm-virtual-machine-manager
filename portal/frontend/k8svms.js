// VMs on Kubernetes: the customer's machines on the clusters of their regions (backend: k8svms.py).
// Pages: k8s-vms (list, launch, details, start/stop, firewall, console) and k8s-images (the image catalogue).
const kv = { vms: null, errors: [], targets: null, images: null, sizes: null, timer: 0 };

async function loadK8sVms() {
  try {
    const [list, targets, images, sizes] = await Promise.all([api('/k8s/vms'), api('/k8s/clusters'), api('/k8s/images'), api('/k8s/sizes')]);
    Object.assign(kv, { vms: list.vms, errors: list.errors, targets, images, sizes });
  } catch (err) { kv.vms = kv.vms || []; kv.targets = kv.targets || []; toast(err.message, true); }
  if (!state.groups) await loadGroups();
  if (!state.keys) await loadKeys();
  if (['k8s-vms', 'k8s-images', 'k8s'].includes(state.view)) render();
  clearTimeout(kv.timer);      // VMs that are starting or importing their disk are looked at again shortly
  if (state.view === 'k8s-vms' && (kv.vms || []).some((v) => !['Running', 'Stopped'].includes(v.status))) kv.timer = setTimeout(loadK8sVms, 8000);
}

const KV_STATE = { Running: 'on', Stopped: 'off', Provisioning: 'warn', Starting: 'warn', Stopping: 'warn', WaitingForVolumeBinding: 'warn', DataVolumeError: 'off', ErrorUnschedulable: 'off', CrashLoopBackOff: 'off' };
const kvDot = (v) => `<span class="dot ${KV_STATE[v.status] || 'warn'}"></span>`;
const kvId = (v) => `data-cluster="${esc(v.cluster)}" data-ns="${esc(v.namespace)}" data-id="${esc(v.name)}"`;
const kvPath = (el) => `/k8s/vms/${encodeURIComponent(el.dataset.cluster)}/${encodeURIComponent(el.dataset.ns)}/${encodeURIComponent(el.dataset.id)}`;

function renderK8sVms() {
  $('#view-title').textContent = 'VMs on Kubernetes';
  $('#view-actions').innerHTML = '<button data-act="kv-refresh">↻ Refresh</button>' + (can('instances.create') ? '<button class="primary" data-act="kv-launch">Launch VM</button>' : '');
  if (!kv.vms) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; loadK8sVms(); return; }
  const list = kv.vms.filter((v) => (!state.region || v.region === state.region) && (!state.tenant || v.tenant === state.tenant));
  const errors = kv.errors.length ? `<div class="panel warn-note">Some clusters did not answer: ${kv.errors.map(esc).join('; ')}</div>` : '';
  const ready = (kv.targets || []).filter((t) => t.ready);
  if (!list.length) {
    $('#view').innerHTML = errors + `<div class="panel empty"><p>No VM on Kubernetes${state.region ? ' in this region' : ''} yet.</p>
      <p class="muted">${ready.length ? `You can launch in ${[...new Set(ready.map((t) => t.region))].map(esc).join(', ')}.` : 'No cluster of your regions is ready for VMs yet.'}</p></div>`;
    return;
  }
  $('#view').innerHTML = errors + `<div class="panel table-wrap"><table>
    <thead><tr><th>Name</th><th>Region</th><th>Size</th><th>Image</th><th>Address</th><th>SSH</th><th></th></tr></thead>
    <tbody>${list.map((v) => `<tr class="clickable" data-act="kv-open" ${kvId(v)}>
      <td>${kvDot(v)} <span class="name">${esc(v.name)}</span><br><span class="muted">${esc(v.status)}${showTenant() ? ' · ' + esc(v.tenant) : ''}</span></td>
      <td>${esc(v.region)}<br><span class="muted">${esc(v.cluster)}</span></td>
      <td>${esc(v.size || '')}<br><span class="muted">${v.vcpus} vCPU · ${v.memory_gb} GB · ${v.disk_gb} GB disk</span></td>
      <td>${esc(v.image)}</td><td>${esc(v.ips.join(', ') || '-')}</td><td><code>${esc(v.ssh || '-')}</code></td>
      <td class="row-actions">${v.running ? `<button class="small" data-act="kv-console" ${kvId(v)}>Console</button>` : v.status === 'Stopped' ? `<button class="small" data-act="kv-start" ${kvId(v)}>Start</button>` : ''}</td></tr>`).join('')}</tbody></table></div>`;
}

// ------------------------------------------------------------- launch ---
function showK8sLaunch() {
  const ready = (kv.targets || []).filter((t) => t.ready);
  if (!ready.length) { toast('No Kubernetes cluster of your regions is ready for VMs yet.', true); return; }
  const tenants = (state.tenants || []).map((t) => t.name);
  const region = ready.some((t) => t.region === state.region) ? state.region : ready[0].region;
  const myKey = (state.keys || [])[0];
  store.kl = { name: '', region, image: (kv.images[0] || {}).id, size: 'g1.small', disk_gb: 20, tenant: state.tenant || tenants[0] || '',
    key_name: myKey ? myKey.name : '', password_login: true, groups: [] };
  drawK8sLaunch();
}
function drawK8sLaunch() {
  const f = store.kl;
  const regions = [...new Set((kv.targets || []).filter((t) => t.ready).map((t) => t.region))];
  const image = kv.images.find((i) => i.id === f.image) || {};
  const opt = (value, label, sel) => `<option value="${esc(value)}" ${value === sel ? 'selected' : ''}>${esc(label)}</option>`;
  openDrawer('Launch VM on Kubernetes', `<form id="kv-launch-form" class="form" autocomplete="off">
    <label class="field"><span>Name</span><input data-bind="kl.name" value="${esc(f.name)}" required pattern="[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?" placeholder="web-1" spellcheck="false">
      <div class="hint">Lowercase letters, digits and dashes.</div></label>
    <div class="row"><label class="field"><span>Region</span><select data-bind="kl.region">${regions.map((r) => opt(r, r, f.region)).join('')}</select></label>
      ${(state.tenants || []).length > 1 ? `<label class="field"><span>Tenant</span><select data-bind="kl.tenant">${state.tenants.map((t) => opt(t.name, t.name, f.tenant)).join('')}</select></label>` : ''}</div>
    <label class="field"><span>Image</span><select data-bind="kl.image" data-redraw="kl">${kv.images.map((i) => opt(i.id, i.label, f.image)).join('')}</select></label>
    <h3>Size</h3><div class="kv-sizes">${kv.sizes.map((s) => `<label class="kv-size ${s.id === f.size ? 'sel' : ''}"><input type="radio" name="kv-size" value="${s.id}" ${s.id === f.size ? 'checked' : ''}>
      <strong>${s.id}</strong><span>${s.vcpus} vCPU · ${s.memory_gb} GB</span></label>`).join('')}</div>
    <label class="field"><span>Disk (GB)</span><input type="number" data-bind="kl.disk_gb" value="${f.disk_gb}" min="${image.min_disk_gb || 10}" max="2000" required></label>
    <h3>Sign-in</h3>
    <label class="field"><span>Key pair</span><select data-bind="kl.key_name"><option value="">No key</option>${(state.keys || []).map((k) => opt(k.name, k.name, f.key_name)).join('')}</select>
      <div class="hint">The user is <code>labadmin</code>. Add keys on the Key pairs page.</div></label>
    <div class="line-item"><label><input type="checkbox" data-bind="kl.password_login" ${f.password_login ? 'checked' : ''}> Also make a password (shown on the VM's page)</label></div>
    <h3>Firewall groups</h3>
    ${(state.groups || []).length ? (state.groups || []).map((g) => `<div class="line-item"><label><input type="checkbox" name="kv-group" value="${esc(g.name)}" ${f.groups.includes(g.name) ? 'checked' : ''}> ${esc(g.name)}
      <span class="muted">${esc(g.rules.map((r) => r.description || `${r.protocol} ${r.port_from || ''}`).join(', '))}</span></label></div>`).join('') : '<p class="muted">No firewall group: every port is open.</p>'}
    <div class="hint">No group chosen: nothing is filtered. Chosen groups allow only their rules (as a Kubernetes NetworkPolicy).</div>
  </form>`, '<button data-act="close">Cancel</button><button class="primary" type="submit" form="kv-launch-form">Launch</button>');
}

// ------------------------------------------------------------- details ---
async function showK8sVm(el) {
  const path = kvPath(el);
  let v;
  try { v = await api(path); } catch (err) { toast(err.message, true); return; }
  const id = kvId(v);
  const disk = v.disk_import && v.disk_import.phase && v.disk_import.phase !== 'Succeeded' ? `<dt>Disk</dt><dd>${esc(v.disk_import.phase)} ${esc(v.disk_import.progress || '')}</dd>` : '';
  const groups = (state.groups || []).map((g) => `<div class="line-item"><label><input type="checkbox" name="kv-fw" value="${esc(g.name)}" ${v.groups.includes(g.name) ? 'checked' : ''}> ${esc(g.name)}</label></div>`).join('');
  openDrawer(v.name, `<dl class="kv-facts">
      <dt>Status</dt><dd>${kvDot(v)} ${esc(v.status)}</dd>${disk}
      <dt>Region</dt><dd>${esc(v.region)} <span class="muted">(${esc(v.cluster)}${v.node ? ', on ' + esc(v.node) : ''})</span></dd>
      <dt>Tenant</dt><dd>${esc(v.tenant)}</dd>
      <dt>Size</dt><dd>${esc(v.size)}: ${v.vcpus} vCPU, ${v.memory_gb} GB memory, ${v.disk_gb} GB disk</dd>
      <dt>Image</dt><dd>${esc(v.image)}</dd>
      <dt>Address</dt><dd>${esc(v.ips.join(', ') || '-')}</dd>
      <dt>SSH</dt><dd>${v.ssh ? `<code>ssh -p ${esc(v.ssh.split(':')[1])} ${esc(v.login)}@${esc(v.ssh.split(':')[0])}</code>` : '-'}</dd>
      <dt>Created</dt><dd>${esc(v.created)}${v.created_by ? ' by ' + esc(v.created_by) : ''}</dd></dl>
    ${can('instances.operate') ? `<p><button data-act="kv-cred" ${id}>Show login</button> <span id="kv-cred"></span></p>` : ''}
    ${can('instances.modify') ? `<h3>Firewall groups</h3><form id="kv-fw-form" class="form kv-fw" ${id}>${groups || '<p class="muted">No firewall group yet.</p>'}
      ${groups ? '<button type="submit">Save firewall</button>' : ''}</form>` : ''}
    <h3>Events</h3>${v.events.length ? `<div class="table-wrap"><table><tbody>${v.events.map((e) => `<tr><td class="muted kv-when">${esc(e.time.replace('T', ' ').replace('Z', ''))}</td>
      <td>${e.type === 'Warning' ? '<span class="dot off"></span> ' : ''}${esc(e.reason)}</td><td>${esc(e.message)}</td></tr>`).join('')}</tbody></table></div>` : '<p class="muted">None.</p>'}`,
  [v.running && can('instances.operate') ? `<button data-act="kv-console" ${id}>Console</button>` : '',
    can('instances.operate') ? (v.running ? `<button data-act="kv-restart" ${id}>Restart</button><button data-act="kv-stop" ${id}>Stop</button>` : v.status === 'Stopped' ? `<button data-act="kv-start" ${id}>Start</button>` : '') : '',
    can('instances.delete') ? `<button class="danger" data-act="kv-delete" ${id}>Delete</button>` : ''].join(''));
}

// -------------------------------------------------------------- images ---
function renderK8sImages() {
  $('#view-title').textContent = 'Images for VMs on Kubernetes';
  $('#view-actions').innerHTML = isSuper() ? '<button class="primary" data-act="kv-image-add">Add image</button>' : '';
  if (!kv.images) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; loadK8sVms(); return; }
  $('#view').innerHTML = `<div class="panel table-wrap"><table><thead><tr><th>Image</th><th>Source</th><th>Smallest disk</th><th></th></tr></thead>
    <tbody>${kv.images.map((i) => `<tr><td><span class="name">${esc(i.label)}</span><br><span class="muted">${esc(i.id)}</span></td><td><code class="kv-src">${esc(i.source)}</code></td>
      <td>${i.min_disk_gb} GB</td><td class="row-actions">${i.custom && isSuper() ? `<button class="small danger" data-act="kv-image-del" data-id="${esc(i.id)}">Remove</button>` : '<span class="muted">built in</span>'}</td></tr>`).join('')}</tbody></table></div>
    <p class="muted">Each cluster imports an image (CDI) the first time a VM is launched from it. Sources: container disks (<code>docker://quay.io/containerdisks/...</code>) or an http(s) address of a qcow2, raw or iso image.</p>`;
}
function showK8sImageAdd() {
  openDrawer('Add image', `<form id="kv-image-form" class="form" autocomplete="off">
    <label class="field"><span>Id</span><input name="id" required pattern="[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?" placeholder="rocky-9" spellcheck="false"></label>
    <label class="field"><span>Name</span><input name="label" required placeholder="Rocky Linux 9"></label>
    <label class="field"><span>Source</span><input name="source" required placeholder="https://.../Rocky-9-GenericCloud.latest.x86_64.qcow2" spellcheck="false">
      <div class="hint">A cloud image with cloud-init, so the login and key can be set.</div></label>
    <label class="field"><span>Smallest disk (GB)</span><input name="min_disk_gb" type="number" value="10" min="1" max="2000"></label></form>`,
  '<button data-act="close">Cancel</button><button class="primary" type="submit" form="kv-image-form">Add</button>');
}

// ------------------------------------------------------------- actions ---
async function k8sVmAction(act, el) {
  try {
    if (act === 'kv-refresh') { kv.vms = null; render(); return; }
    if (act === 'kv-launch') { if (!kv.targets) await loadK8sVms(); showK8sLaunch(); return; }
    if (act === 'kv-open') { await showK8sVm(el); return; }
    if (act === 'kv-console') { window.open(`console.html?cluster=${encodeURIComponent(el.dataset.cluster)}&ns=${encodeURIComponent(el.dataset.ns)}&name=${encodeURIComponent(el.dataset.id)}`, `console-k8s-${el.dataset.id}`, 'width=1060,height=800'); return; }
    if (act === 'kv-cred') { const c = await api(kvPath(el) + '/credentials'); $('#kv-cred').innerHTML = `user <code>${esc(c.user)}</code>${c.password ? `, password <code>${esc(c.password)}</code>` : ' (key only)'}`; return; }
    if (['kv-start', 'kv-stop', 'kv-restart'].includes(act)) {
      const what = act.slice(3);
      if (what !== 'start' && !confirm(`${what === 'stop' ? 'Stop' : 'Restart'} ${el.dataset.id}?`)) return;
      await api(kvPath(el) + '/' + what, { method: 'POST' });
      toast(`${el.dataset.id}: ${what} sent`); closeDrawer(); loadK8sVms(); return;
    }
    if (act === 'kv-delete') {
      if (prompt(`Deleting ${el.dataset.id} also deletes its disk; it cannot be undone. Type the name to delete it:`) !== el.dataset.id) return;
      await api(kvPath(el), { method: 'DELETE' });
      toast(`${el.dataset.id} deleted`); closeDrawer(); loadK8sVms(); return;
    }
    if (act === 'kv-image-add') { showK8sImageAdd(); return; }
    if (act === 'kv-image-del') {
      if (!confirm(`Remove image ${el.dataset.id} from the catalogue? VMs made from it keep running.`)) return;
      await api('/k8s/images/' + encodeURIComponent(el.dataset.id), { method: 'DELETE' }); kv.images = null; loadK8sVms(); return;
    }
  } catch (err) { toast(err.message, true); }
}

document.addEventListener('change', (event) => {
  if (event.target.closest('#kv-launch-form')) {
    if (event.target.name === 'kv-size') store.kl.size = event.target.value;
    store.kl.groups = [...document.querySelectorAll('input[name="kv-group"]:checked')].map((i) => i.value);
    if (event.target.name === 'kv-size' || event.target.dataset.redraw === 'kl') { syncInputs(); drawK8sLaunch(); }
  }
});
document.addEventListener('submit', async (event) => {
  const form = event.target;
  if (!['kv-launch-form', 'kv-fw-form', 'kv-image-form'].includes(form.id)) return;
  event.preventDefault();
  const button = document.querySelector(`[form="${form.id}"], #${form.id} button[type="submit"]`);
  if (button) button.disabled = true;
  try {
    if (form.id === 'kv-launch-form') {
      syncInputs();
      const f = store.kl;
      store.kl.groups = [...form.querySelectorAll('input[name="kv-group"]:checked')].map((i) => i.value);
      const groups = [...form.querySelectorAll('input[name="kv-group"]:checked')].map((i) => i.value);
      const out = await api('/k8s/vms', { method: 'POST', body: { name: f.name.trim(), region: f.region, image: f.image, size: f.size, disk_gb: Number(f.disk_gb),
        tenant: f.tenant || null, key_name: f.key_name || null, password_login: !!f.password_login, firewall_groups: groups } });
      closeDrawer();
      toast(`${out.name} is starting on ${out.cluster}. The disk is imported first; it takes a few minutes the first time.`);
      loadK8sVms();
    } else if (form.id === 'kv-fw-form') {
      await api(kvPath(form) + '/firewall', { method: 'PUT', body: { groups: [...form.querySelectorAll('input[name="kv-fw"]:checked')].map((i) => i.value) } });
      toast('Firewall saved'); loadK8sVms();
    } else {
      const data = Object.fromEntries(new FormData(form));
      await api('/k8s/images', { method: 'POST', body: { ...data, min_disk_gb: Number(data.min_disk_gb) } });
      closeDrawer(); kv.images = null; loadK8sVms();
    }
  } catch (err) { toast(err.message, true); } finally { if (button) button.disabled = false; }
});
