// Kubernetes: the Kubernetes dashboard, the Clusters page and one cluster's page (overview, nodes, versions and
// upgrades, the resource browser with YAML, and a command console). The server: backend/clusters.py.
const cl = { list: null, sel: null, tab: 'overview', detail: null, log: null, versions: null, kinds: null, kind: 'Pod', ns: '', items: null, out: '', timer: 0 };
const isSuper = () => !!state.me && state.me.role === 'superadmin';

// The menu shows one service at a time; the choice is remembered on this browser.
const K8S_VIEWS = ['k8s', 'clusters', 'k8s-vms', 'k8s-images'];
const KVM_VIEWS = ['dashboard', 'instances', 'images', 'scripts', 'networks', 'directories', 'nodes', 'storage', 'launch', 'topology'];
const myServices = () => (state.me ? (state.me.services || ['kvm', 'k8s']) : ['kvm', 'k8s']);
function currentService() {
  const saved = localStorage.getItem('vmm-service');
  return myServices().includes(saved) ? saved : myServices()[0] || 'kvm';
}
function syncServiceMenu() {
  const mine = myServices();
  const fromView = K8S_VIEWS.includes(state.view) ? 'k8s' : KVM_VIEWS.includes(state.view) ? 'kvm' : null;
  if (fromView && mine.includes(fromView)) localStorage.setItem('vmm-service', fromView);
  const show = currentService();
  document.querySelectorAll('[data-svc-menu]').forEach((m) => { m.hidden = m.dataset.svcMenu !== show; });
  const k8sPage = K8S_VIEWS.includes(state.view);
  if ($('#jobs')) $('#jobs').hidden = k8sPage;                     // KVM jobs and the node picker belong to the KVM pages
  const nodePick = $('#node-select') && $('#node-select').closest('label');
  if (nodePick) nodePick.hidden = k8sPage;
  const sw = $('#svc-switch');
  if (!sw) return;
  sw.querySelectorAll('[data-svc]').forEach((b) => { b.hidden = !mine.includes(b.dataset.svc); b.classList.toggle('active', b.dataset.svc === show); b.setAttribute('aria-selected', String(b.dataset.svc === show)); });
  sw.classList.toggle('single', mine.length < 2);
}
document.addEventListener('click', (event) => {
  const b = event.target.closest('#svc-switch [data-svc]');
  if (b) {
    localStorage.setItem('vmm-service', b.dataset.svc);
    if (location.hash === (b.dataset.svc === 'k8s' ? '#k8s' : '#dashboard')) route(); else location.hash = b.dataset.svc === 'k8s' ? '#k8s' : '#dashboard';
    return;
  }
  const h = event.target.closest('.nav-common .nav-group h4');
  if (h) {
    h.parentElement.classList.toggle('collapsed');
    localStorage.setItem('vmm-nav-closed', JSON.stringify([...document.querySelectorAll('.nav-common .nav-group.collapsed')].map((g) => g.dataset.group)));
  }
});
(function restoreNavGroups() {
  let closed = [];
  try { closed = JSON.parse(localStorage.getItem('vmm-nav-closed') || '[]'); } catch (err) { /* none */ }
  document.querySelectorAll('.nav-common .nav-group').forEach((g) => g.classList.toggle('collapsed', closed.includes(g.dataset.group)));
}());

// ------------------------------------------------------------ loading ---
async function loadClusters(fresh = false) {
  try { cl.list = await api('/clusters' + (fresh ? '?fresh=1' : '')); } catch (err) { cl.list = cl.list || []; toast(err.message, true); }
  if (K8S_VIEWS.includes(state.view)) render();
  clearTimeout(cl.listTimer);
  if ((cl.list || []).some((c) => c.task && c.task.status === 'running') && K8S_VIEWS.includes(state.view) && !cl.sel) cl.listTimer = setTimeout(() => loadClusters(), 10000);
}
async function loadCluster(fresh = false) {
  if (!cl.sel) return;
  const name = cl.sel;
  try {
    const [detail, log] = await Promise.all([api(`/clusters/${encodeURIComponent(name)}${fresh ? '?fresh=1' : ''}`), api(`/clusters/${encodeURIComponent(name)}/log`)]);
    if (cl.sel !== name) return;
    cl.detail = detail; cl.log = log;
  } catch (err) { cl.detail = { name, error: err.message, nodes: [], reachable: false }; }
  if (state.view === 'clusters' && !(cl.tab === 'console' || cl.tab === 'apply') || state.view === 'clusters' && !$('#cl-body')) render();
  else if (state.view === 'clusters' && $('.cl-task')) $('.cl-task').outerHTML = clTaskPanel();
  clearTimeout(cl.timer);
  if (cl.log && cl.log.status === 'running') cl.timer = setTimeout(() => { if (state.view === 'clusters' && cl.sel === name) loadCluster(); }, 5000);
}

const clGb = (n) => `${n >= 100 ? Math.round(n) : n} GB`;
const healthDot = (c) => (!c.reachable ? '<span class="dot off" title="The API does not answer"></span>' : c.ready === (c.nodes || []).length ? '<span class="dot on"></span>' : '<span class="dot warn"></span>');
const STATUS_WORD = { building: 'Building', joining: 'Adding nodes', installing: 'Installing KubeVirt', ready: 'Ready', failed: 'Build failed' };

// ------------------------------------------------- Kubernetes dashboard ---
function renderK8sDashboard() {
  $('#view-title').textContent = 'Kubernetes dashboard';
  $('#view-actions').innerHTML = can('infra.manage') ? '<a class="button" href="#clusters">Clusters</a>' : '';
  if (!can('infra.manage')) {
    $('#view').innerHTML = `<div class="panel su-welcome"><h2>VMs on Kubernetes</h2>
      <p class="muted">Launch machines on the Kubernetes clusters of your regions, reach them over SSH or in the browser console.</p>
      <p><a class="button primary" href="#k8s-vms">Open VMs on Kubernetes</a></p></div>`;
    return;
  }
  if (!cl.list) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; loadClusters(); return; }
  const list = cl.list.filter((c) => !state.region || c.region === state.region);
  const sum = (k) => list.reduce((t, c) => t + (c[k] || 0), 0);
  const nodes = list.flatMap((c) => c.nodes || []);
  const regions = [...new Set(list.map((c) => c.region))];
  const tile = (label, value, sub) => `<div class="panel stat"><div class="stat-label">${label}</div><div class="stat-value">${value}</div><div class="muted">${sub}</div></div>`;
  $('#view').innerHTML = `<div class="k8s-tiles">
      ${tile('Clusters', list.length, `${list.filter((c) => c.reachable).length} answering · ${regions.length} region${regions.length === 1 ? '' : 's'}`)}
      ${tile('Nodes', nodes.length, `${nodes.filter((n) => n.ready).length} ready · ${nodes.filter((n) => n.master).length} masters`)}
      ${tile('Capacity', `${sum('cpus')} CPUs`, `${clGb(Math.round(sum('memory_gb')))} memory`)}
      ${tile('Virtual machines', sum('vms'), `${sum('vms_running')} running`)}</div>
    ${list.length ? `<div class="panel table-wrap"><table><thead><tr><th>Cluster</th><th>Region</th><th>Kubernetes</th><th>Nodes</th><th>KubeVirt</th><th>VMs</th></tr></thead>
      <tbody>${list.map((c) => `<tr class="clickable" data-act="cl-open" data-id="${esc(c.name)}"><td>${healthDot(c)} <span class="name">${esc(c.name)}</span></td><td>${esc(c.region)}</td>
        <td>${esc(c.version || '-')}</td><td>${c.reachable ? `${c.ready}/${(c.nodes || []).length} ready` : `<span class="muted">${esc(STATUS_WORD[c.status] || 'not answering')}</span>`}</td>
        <td>${esc(((c.components || {}).kubevirt || {}).version || '-')}</td><td>${c.vms ?? '-'}</td></tr>`).join('')}</tbody></table></div>`
      : `<div class="panel empty"><p>No Kubernetes cluster${state.region ? ' in this region' : ''} yet.</p><p><a href="#clusters">Build one on your servers, or register an existing one</a>.</p></div>`}`;
}

// ------------------------------------------------------- Clusters page ---
function renderClusters() {
  if (cl.sel) return renderCluster();
  $('#view-title').textContent = 'Kubernetes clusters';
  $('#view-actions').innerHTML = '<button data-act="cl-refresh">↻ Refresh</button><button data-act="cl-register">Register existing cluster</button><button class="primary" data-act="cl-build">Build cluster</button>';
  if (!cl.list) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; loadClusters(); return; }
  const list = cl.list.filter((c) => !state.region || c.region === state.region);
  const comp = (c, key) => { const x = (c.components || {})[key] || {}; return x.installed ? `${esc(x.version || '?')}${x.phase && x.phase !== 'Deployed' ? ` <span class="muted">${esc(x.phase)}</span>` : ''}` : '<span class="muted">-</span>'; };
  $('#view').innerHTML = list.length ? `<div class="panel table-wrap"><table>
    <thead><tr><th>Cluster</th><th>Region</th><th>Kubernetes</th><th>Masters</th><th>Workers</th><th>Capacity</th><th>KubeVirt</th><th>VMs</th><th>Task</th></tr></thead>
    <tbody>${list.map((c) => `<tr class="clickable" data-act="cl-open" data-id="${esc(c.name)}">
      <td>${healthDot(c)} <span class="name">${esc(c.name)}</span><br><span class="muted">${c.kind === 'built' ? 'built by the portal' : 'registered'} · ${esc(STATUS_WORD[c.status] || c.status || '')}</span></td>
      <td>${esc(c.region)}</td><td>${esc(c.version || '-')}</td>
      <td>${c.reachable ? c.masters : '-'}</td><td>${c.reachable ? c.workers : '-'}</td>
      <td>${c.reachable ? `${c.cpus} CPUs<br><span class="muted">${clGb(c.memory_gb)}</span>` : `<span class="muted">${esc((c.error || '').slice(0, 80))}</span>`}</td>
      <td>${comp(c, 'kubevirt')}</td><td>${c.vms ?? '-'}</td>
      <td>${c.task ? `<span class="badge ${c.task.status === 'running' ? 'paused' : c.task.status === 'done' ? 'done' : 'failed'}">${esc(c.task.task)}</span>` : ''}</td></tr>`).join('')}</tbody></table></div>`
    : `<div class="panel empty"><p>No Kubernetes cluster${state.region ? ' in this region' : ''} yet.</p>
       <p class="muted">Build one: the portal installs RKE2 over SSH on servers you give (3 masters and any workers), then KubeVirt, CDI and Longhorn, so it can run VMs.<br>Or register a cluster you already have, with its kubeconfig.</p></div>`;
}

// -------------------------------------------------------- one cluster ---
const CL_TABS = [['overview', 'Overview'], ['versions', 'Versions and upgrades'], ['resources', 'Resources'], ['apply', 'Apply YAML'], ['console', 'Console']];
function renderCluster() {
  const c = cl.detail;
  $('#view-title').textContent = `Cluster ${cl.sel}`;
  $('#view-actions').innerHTML = '<button data-act="cl-back">← All clusters</button><button data-act="cl-refresh">↻ Refresh</button>'
    + (c && c.kind === 'built' ? '<button data-act="cl-add-hosts">Add servers</button>' : '') + '<button class="danger" data-act="cl-remove">Remove from portal</button>';
  if (!c) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; return; }
  const tabs = CL_TABS.filter(([id]) => isSuper() || !['resources', 'apply', 'console'].includes(id));
  if (!tabs.some(([id]) => id === cl.tab)) cl.tab = 'overview';
  const body = { overview: clOverview, versions: clVersions, resources: clResources, apply: clApply, console: clConsole }[cl.tab];
  $('#view').innerHTML = `<div class="su-tabs cl-tabs" role="tablist">${tabs.map(([id, label]) => `<button class="su-tab ${cl.tab === id ? 'active' : ''}" data-act="cl-tab" data-id="${id}">${label}</button>`).join('')}</div>
    ${clTaskPanel()}<div id="cl-body">${body(c)}</div>`;
}

function clTaskPanel() {
  const log = cl.log;
  if (!log || !log.task) return '<div class="cl-task" hidden></div>';
  const [word, cls] = { running: ['Running', 'paused'], done: ['Done', 'done'], failed: ['Failed', 'failed'] }[log.status] || [log.status, ''];
  return `<details class="panel cl-task" ${log.status !== 'done' ? 'open' : ''}><summary><span class="badge ${cls}">${word}</span> <strong>${esc(log.task)}</strong>
    <span class="muted">started ${esc(log.started)}${log.finished ? `, ended ${esc(log.finished)}` : ''}</span></summary>
    <pre class="cl-log">${esc((log.lines || []).slice(-200).join('\n'))}</pre></details>`;
}

function clOverview(c) {
  if (!c.reachable) return `<div class="panel"><p class="${c.status === 'building' || c.status === 'joining' ? 'muted' : 'error'}">${c.status === 'building' || c.status === 'joining' ? 'The cluster is being built; its log is above.' : `The cluster's API does not answer: ${esc(c.error || '')}`}</p></div>`;
  const comps = c.components || {};
  const node = (n) => `<tr><td>${n.ready ? '<span class="dot on"></span>' : '<span class="dot off"></span>'} <span class="name">${esc(n.name)}</span><br><span class="muted mono">${esc(n.address)}</span></td>
    <td>${esc(n.roles.join(', '))}</td><td>${n.ready ? 'Ready' : '<span class="error">Not ready</span>'}${n.unschedulable ? ' <span class="nt-tag" title="No new work is placed here">cordoned</span>' : ''}${n.problems.length ? `<br><span class="error">${esc(n.problems.join(', '))}</span>` : ''}</td>
    <td>${n.cpus} CPUs<br><span class="muted">${clGb(n.memory_gb)}</span></td><td>${esc(n.version)}<br><span class="muted">${esc(n.os)}</span></td>
    <td>${n.kvm ? 'KVM' : '<span class="muted">emulation</span>'}</td>
    <td class="actions">${n.unschedulable ? `<button class="small" data-act="cl-node" data-op="uncordon" data-id="${esc(n.name)}">Uncordon</button>`
      : `<button class="small" data-act="cl-node" data-op="cordon" data-id="${esc(n.name)}">Cordon</button>`}
      <button class="small" data-act="cl-node" data-op="drain" data-id="${esc(n.name)}">Drain</button></td></tr>`;
  return `<div class="k8s-tiles">
      <div class="panel stat"><div class="stat-label">Kubernetes</div><div class="stat-value">${esc(c.version)}</div><div class="muted">${c.kind === 'built' ? 'RKE2, built by the portal' : 'registered'} · ${esc(c.region)}</div></div>
      <div class="panel stat"><div class="stat-label">Nodes</div><div class="stat-value">${c.ready}/${c.nodes.length}</div><div class="muted">ready · ${c.masters} masters, ${c.workers} workers</div></div>
      <div class="panel stat"><div class="stat-label">Capacity</div><div class="stat-value">${c.cpus} CPUs</div><div class="muted">${clGb(c.memory_gb)} memory</div></div>
      <div class="panel stat"><div class="stat-label">Virtual machines</div><div class="stat-value">${c.vms}</div><div class="muted">${c.vms_running} running</div></div></div>
    <div class="panel table-wrap"><table><thead><tr><th>Node</th><th>Roles</th><th>State</th><th>Size</th><th>Version</th><th>VMs run with</th><th></th></tr></thead>
      <tbody>${c.nodes.map(node).join('')}</tbody></table></div>
    <h3>Components</h3>
    <div class="panel table-wrap"><table><thead><tr><th>Component</th><th>Version</th><th>State</th></tr></thead><tbody>
      ${[['kubevirt', 'KubeVirt', 'runs the VMs'], ['cdi', 'CDI', 'imports disk images'], ['longhorn', 'Longhorn', 'stores VM disks, replicated']].map(([k, label, what]) => {
        const x = comps[k] || {};
        return `<tr><td><strong>${label}</strong><br><span class="muted">${what}</span></td><td>${x.installed ? esc(x.version || '?') : '<span class="muted">not installed</span>'}</td>
          <td>${x.installed ? `<span class="badge ${x.phase === 'Deployed' ? 'done' : 'paused'}">${esc(x.phase || '?')}</span>` : ''}</td></tr>`;
      }).join('')}</tbody></table></div>
    <p class="hint">Install or upgrade these, and Kubernetes itself, under <button type="button" class="link" data-act="cl-tab" data-id="versions">Versions and upgrades</button>.</p>`;
}

function clVersions(c) {
  if (!cl.versions) { loadVersions(); return '<div class="panel empty">Looking up the releases available...</div>'; }
  const v = cl.versions;
  const comps = c.components || {};
  const pick = (id, list, current) => `<select id="${id}">${list.map((x) => `<option ${x === current ? 'selected' : ''}>${esc(x)}</option>`).join('')}</select>`;
  // only the running version and newer ones are offered: going back is not an upgrade
  const num = (x) => String(x || '').replace(/^v/, '').split(/[.+-]/).map((p) => parseInt(p.replace(/\D/g, ''), 10) || 0);
  const newer = (a, b) => { const x = num(a), y = num(b); for (let i = 0; i < Math.max(x.length, y.length); i += 1) { if ((x[i] || 0) !== (y[i] || 0)) return (x[i] || 0) > (y[i] || 0); } return false; };
  const ahead = (list, current) => (current ? list.filter((x) => x === current || newer(x, current)) : list);
  const k8s = c.kind === 'built'
    ? `<div class="panel cl-upgrade"><h3>Kubernetes (RKE2)</h3><p>Now: <strong>${esc(c.version || '?')}</strong></p>
        ${ahead(v.kubernetes, c.version).filter((x) => x !== c.version).length ? `<div class="cl-pick">${pick('cl-k8s-version', ahead(v.kubernetes, c.version).filter((x) => x !== c.version), '')}<button class="primary" data-act="cl-upgrade">Upgrade</button></div>` : v.kubernetes.length ? '<p class="muted">This is the newest version.</p>' : `<p class="error">${esc(v.kubernetes_error || 'No versions found.')}</p>`}
        <p class="hint">One node at a time, masters first: each node's work moves off (drain), it is upgraded, becomes Ready and takes work again. One minor version at a time (for example 1.30 to 1.31).</p></div>`
    : `<div class="panel cl-upgrade"><h3>Kubernetes</h3><p>Now: <strong>${esc(c.version || '?')}</strong></p><p class="muted">This cluster was registered, not built by the portal: upgrade Kubernetes with the tools it was installed with.</p></div>`;
  const row = (key, label, note) => {
    const x = comps[key] || {};
    const list = ahead(v.components[key] || [], x.installed ? x.version : '');
    return `<div class="panel cl-upgrade"><h3>${label}</h3><p>Now: <strong>${x.installed ? esc(x.version || '?') : 'not installed'}</strong></p>
      ${list.length ? `<div class="cl-pick">${pick(`cl-v-${key}`, list, x.version)}<button class="primary" data-act="cl-component" data-id="${key}">${x.installed ? 'Upgrade' : 'Install'}</button></div>` : '<p class="error">Could not look up its releases.</p>'}
      <p class="hint">${note}</p></div>`;
  };
  return `<div class="cl-upgrades">${k8s}
    ${row('kubevirt', 'KubeVirt', 'Applies that release\'s operator; the operator updates KubeVirt and moves running VMs to the new version.')}
    ${row('cdi', 'CDI', 'Imports disk images (cloud images, ISOs) into VM disks.')}
    ${row('longhorn', 'Longhorn', 'Upgrade one minor version at a time. Its volumes are under Resources, namespace longhorn-system.')}</div>`;
}
async function loadVersions() {
  try { cl.versions = await api(`/clusters/${encodeURIComponent(cl.sel)}/versions`); } catch (err) { cl.versions = { kubernetes: [], components: {}, kubernetes_error: err.message }; }
  if (state.view === 'clusters' && cl.tab === 'versions') render();
}

// The resource browser: any kind, any namespace; YAML to view, edit and apply; delete; logs of pods.
function clResources() {
  if (!cl.kinds) { loadKinds(); return '<div class="panel empty">Reading what the cluster serves...</div>'; }
  const kind = cl.kinds.find((k) => k.kind === cl.kind) || cl.kinds[0];
  if (!kind) return '<div class="panel empty">The cluster serves nothing the portal can list.</div>';
  cl.kind = kind.kind;
  if (cl.items === null && !cl.loadingItems) loadItems();
  const items = cl.items || [];
  const age = (t) => { const s = (Date.now() - Date.parse(t)) / 1000; return s < 3600 ? `${Math.round(s / 60)}m` : s < 86400 ? `${Math.round(s / 3600)}h` : `${Math.round(s / 86400)}d`; };
  const status = (o) => (o.status ? (o.status.phase || o.status.printableStatus || (o.status.conditions || []).filter((x) => x.status === 'True').map((x) => x.type).slice(0, 2).join(', ') || '') : '');
  return `<div class="panel cl-browser">
    <div class="cl-filters">
      <label class="field"><span>Kind</span><select id="cl-kind">${cl.kinds.map((k) => `<option value="${esc(k.kind)}" ${k.kind === kind.kind ? 'selected' : ''}>${esc(k.kind)} · ${esc(k.group_version)}</option>`).join('')}</select></label>
      ${kind.namespaced ? `<label class="field"><span>Namespace</span><select id="cl-ns"><option value="">All namespaces</option>${(cl.nsList || []).map((n) => `<option ${n === cl.ns ? 'selected' : ''}>${esc(n)}</option>`).join('')}</select></label>` : ''}
    </div>
    ${cl.items === null ? '<p class="muted">Loading...</p>' : `<div class="table-wrap bordered"><table><thead><tr>${kind.namespaced ? '<th>Namespace</th>' : ''}<th>Name</th><th>Status</th><th>Age</th><th></th></tr></thead>
      <tbody>${items.slice(0, 500).map((o, i) => `<tr>${kind.namespaced ? `<td>${esc(o.metadata.namespace)}</td>` : ''}<td class="name">${esc(o.metadata.name)}</td><td>${esc(status(o))}</td><td class="nowrap">${o.metadata.creationTimestamp ? age(o.metadata.creationTimestamp) : ''}</td>
        <td class="actions"><button class="small" data-act="cl-yaml" data-id="${i}">YAML</button>${kind.kind === 'Pod' ? `<button class="small" data-act="cl-logs" data-id="${i}">Logs</button>` : ''}
          <button class="small danger" data-act="cl-delete" data-id="${i}">Delete</button></td></tr>`).join('') || '<tr><td colspan="5" class="muted">None.</td></tr>'}</tbody></table></div>
      ${items.length > 500 ? `<p class="hint">Showing 500 of ${items.length}.</p>` : ''}`}</div>`;
}
async function loadKinds() {
  try {
    const [kinds, ns] = await Promise.all([api(`/clusters/${encodeURIComponent(cl.sel)}/api-resources`), api(`/clusters/${encodeURIComponent(cl.sel)}/raw?path=${encodeURIComponent('/api/v1/namespaces')}`)]);
    cl.kinds = kinds;
    cl.nsList = (ns.items || []).map((n) => n.metadata.name);
  } catch (err) { cl.kinds = []; toast(err.message, true); }
  if (state.view === 'clusters' && cl.tab === 'resources') render();
}
function kindPath(kind, ns, name) {
  return `${kind.base}${kind.namespaced && ns ? `/namespaces/${encodeURIComponent(ns)}` : ''}/${kind.name}${name ? `/${encodeURIComponent(name)}` : ''}`;
}
async function loadItems() {
  const kind = (cl.kinds || []).find((k) => k.kind === cl.kind);
  if (!kind) return;
  cl.loadingItems = true;
  try { cl.items = (await api(`/clusters/${encodeURIComponent(cl.sel)}/raw?path=${encodeURIComponent(kindPath(kind, cl.ns))}`)).items || []; }
  catch (err) { cl.items = []; toast(err.message, true); }
  cl.loadingItems = false;
  if (state.view === 'clusters' && cl.tab === 'resources') render();
}
async function showYaml(index) {
  const kind = cl.kinds.find((k) => k.kind === cl.kind);
  const o = cl.items[+index];
  const text = (await api(`/clusters/${encodeURIComponent(cl.sel)}/raw?format=yaml&path=${encodeURIComponent(kindPath(kind, o.metadata.namespace, o.metadata.name))}`)).text;
  openDrawer(`${kind.kind} ${o.metadata.name}`, `<form id="cl-yaml-form" data-ns="${esc(o.metadata.namespace || 'default')}">
    <textarea id="cl-yaml-text" class="cl-code" spellcheck="false" rows="28">${esc(text)}</textarea>
    <span class="error" id="cl-yaml-error" role="alert"></span>
    <div class="toolbar"><button class="primary" type="submit">Apply changes</button><button type="button" data-act="close">Close</button></div>
    <p class="hint">Saved with server-side apply, as kubectl apply does.</p></form>`);
}
async function showLogs(index) {
  const o = cl.items[+index];
  const containers = ((o.spec || {}).containers || []).map((x) => x.name);
  const draw = async (container) => {
    const path = `/api/v1/namespaces/${encodeURIComponent(o.metadata.namespace)}/pods/${encodeURIComponent(o.metadata.name)}/log?tailLines=1000&container=${encodeURIComponent(container)}`;
    let text;
    try { text = (await api(`/clusters/${encodeURIComponent(cl.sel)}/raw?path=${encodeURIComponent(path)}`)).text; } catch (err) { text = err.message; }
    openDrawer(`Logs of ${o.metadata.name}`, `${containers.length > 1 ? `<label class="field"><span>Container</span><select id="cl-log-container">${containers.map((x) => `<option ${x === container ? 'selected' : ''}>${esc(x)}</option>`).join('')}</select></label>` : ''}
      <pre class="cl-log tall">${esc(text || '(empty)')}</pre>`);
    const sel = $('#cl-log-container');
    if (sel) sel.onchange = () => draw(sel.value);
  };
  draw(containers[0]);
}

function clApply() {
  return `<form id="cl-apply-form" class="panel">
    <p class="muted" style="margin-top:0">Paste one or more Kubernetes objects (YAML, separated by <span class="mono">---</span>). They are created or updated with server-side apply, like <span class="mono">kubectl apply</span>.</p>
    <label class="field"><span>Namespace for objects that name none</span><input id="cl-apply-ns" value="default" autocomplete="off" spellcheck="false"></label>
    <textarea id="cl-apply-text" class="cl-code" spellcheck="false" rows="20" placeholder="apiVersion: v1&#10;kind: Namespace&#10;metadata:&#10;  name: team-a"></textarea>
    <span class="error" id="cl-apply-error" role="alert"></span>
    <div class="toolbar"><button class="primary" type="submit">Apply</button></div>
    <div id="cl-applied">${cl.applied ? `<strong>Applied:</strong><ul>${cl.applied.map((x) => `<li class="mono">${esc(x)}</li>`).join('')}</ul>` : ''}</div></form>`;
}

function clConsole(c) {
  if (c.kind !== 'built') return '<div class="panel"><p class="muted">The console runs commands on a master of clusters the portal built. This cluster was registered: use the Resources and Apply YAML tabs.</p></div>';
  const examples = [['kubectl get nodes -o wide', 'nodes'], ['kubectl get vmi -A', 'running VMs'], ['kubectl get pods -A | grep -v Running', 'pods not running'], ['kubectl top nodes', 'usage'], ['crictl ps', 'containers here']];
  return `<form id="cl-console-form" class="panel">
    <div class="cl-filters"><label class="field"><span>Run on</span><select id="cl-console-host">${(c.hosts || []).map((h) => `<option value="${esc(h.name)}">${esc(h.name)} (${esc(h.role)}, ${esc(h.host)})</option>`).join('')}</select></label></div>
    <div class="cl-console-line"><span class="mono">#</span><input id="cl-console-cmd" class="mono" placeholder="kubectl get pods -A" autocomplete="off" spellcheck="false" autocapitalize="none" aria-label="Command"><button class="primary" type="submit">Run</button></div>
    <p class="hint">Runs as root on that server, with <span class="mono">kubectl</span>, <span class="mono">crictl</span> and the RKE2 tools pointed at this cluster. Stopped after 2 minutes; every command goes to the activity log.<br>
      Try: ${examples.map(([cmd, label]) => `<button type="button" class="link" data-act="cl-cmd" data-id="${esc(cmd)}">${esc(label)}</button>`).join(' · ')}</p>
    <pre class="cl-log tall" id="cl-console-out">${esc(cl.out || '')}</pre></form>`;
}

// --------------------------------------------------------- forms ---
const blankHost = (role, user = 'ubuntu') => ({ host: '', user, password: '', role });
function showBuild() {
  store.cb = { name: '', region: state.region || ((state.regions || [])[0] || {}).name || 'default', version: 'stable', jump: '', api: '',
    hosts: [blankHost('master'), blankHost('master'), blankHost('master'), blankHost('worker')] };
  drawBuild();
}
function hostRows(hosts) {
  return hosts.map((h, i) => `<div class="cl-host"><div class="row">
      <label class="field"><span>Address</span><input data-bind="cb.hosts.${i}.host" value="${esc(h.host)}" placeholder="10.0.0.${11 + i}" autocomplete="off" spellcheck="false"></label>
      <label class="field"><span>Role</span><select data-bind="cb.hosts.${i}.role"><option value="master" ${h.role === 'master' ? 'selected' : ''}>Master</option><option value="worker" ${h.role === 'worker' ? 'selected' : ''}>Worker</option></select></label></div>
    <div class="row"><label class="field"><span>User</span><input data-bind="cb.hosts.${i}.user" value="${esc(h.user)}" autocomplete="off" spellcheck="false"></label>
      <label class="field"><span>Password (used once, optional)</span><input data-bind="cb.hosts.${i}.password" type="password" autocomplete="new-password"></label></div>
    ${hosts.length > 1 ? `<button type="button" class="small" data-act="cl-host-remove" data-id="${i}">Remove</button>` : ''}</div>`).join('');
}
function drawBuild() {
  const b = store.cb;
  openDrawer(b.adding ? `Add servers to ${cl.sel}` : 'Build a Kubernetes cluster', `<form id="${b.adding ? 'cl-add-form' : 'cl-build-form'}">
    ${b.adding ? '' : `<p class="muted" style="margin-top:0">The portal installs RKE2 on these servers over SSH, then KubeVirt, CDI and Longhorn, so the cluster can run VMs. Each server needs Ubuntu, Debian or a RHEL-like system, internet access, and a user that may use sudo without a password.</p>
    <div class="row"><label class="field"><span>Cluster name</span><input data-bind="cb.name" value="${esc(b.name)}" placeholder="mumbai-k8s-1" maxlength="30" autocomplete="off" spellcheck="false"></label>
      <label class="field"><span>Region</span><select data-bind="cb.region">${(state.regions || []).map((r) => `<option ${r.name === b.region ? 'selected' : ''}>${esc(r.name)}</option>`).join('')}</select></label></div>
    <label class="field"><span>Kubernetes version</span><select data-bind="cb.version">${['stable', 'latest'].map((v) => `<option ${v === b.version ? 'selected' : ''}>${v}</option>`).join('')}</select>
      <div class="hint">stable: the newest release RKE2 recommends. It can be upgraded later from the cluster's page.</div></label>
    <details class="cl-more" ${b.jump || b.api ? 'open' : ''}><summary>Network: jump host and API address (optional)</summary>
      <div class="row"><label class="field"><span>Reach the servers through (jump host)</span><input data-bind="cb.jump" value="${esc(b.jump)}" placeholder="admin@bastion.example" autocomplete="off" spellcheck="false">
        <div class="hint">When the servers are on a network the portal cannot reach directly. The portal signs in with its SSH key.</div></label>
      <label class="field"><span>API address (load balancer)</span><input data-bind="cb.api" value="${esc(b.api)}" placeholder="k8s-api.example:6443" autocomplete="off" spellcheck="false">
        <div class="hint">Where the portal reaches the masters' API; empty: the first master.</div></label></div></details>
    <h3>Servers</h3>`}
    ${hostRows(b.hosts)}
    <button type="button" class="small" data-act="cl-host-add">Add server</button>
    <p class="hint">${b.adding ? 'Masters are added two at a time, so their number stays odd.' : '3 masters keep the cluster working when one fails (1 is allowed for a test). Workers run the VMs; with no workers, the masters run them.'} The password lets the portal's SSH key in once and is not kept.</p>
    <span class="error" id="cb-error" role="alert"></span>
    <div class="toolbar"><button class="primary" type="submit">${b.adding ? 'Add servers' : 'Build cluster'}</button><button type="button" data-act="close">Cancel</button></div></form>`);
}
function showRegister() {
  openDrawer('Register an existing cluster', `<form id="cl-register-form">
    <div class="row"><label class="field"><span>Cluster name</span><input id="cr-name" maxlength="30" autocomplete="off" spellcheck="false" placeholder="frankfurt-k8s-1"></label>
      <label class="field"><span>Region</span><select id="cr-region">${(state.regions || []).map((r) => `<option ${r.name === state.region ? 'selected' : ''}>${esc(r.name)}</option>`).join('')}</select></label></div>
    <label class="field"><span>Kubeconfig</span><textarea id="cr-config" class="cl-code" rows="14" spellcheck="false" placeholder="apiVersion: v1&#10;kind: Config&#10;clusters: ..."></textarea>
      <div class="hint">With the credentials inside it (a token, or client certificate and key data) and rights to manage the cluster. It is kept only on the portal's server.</div></label>
    <span class="error" id="cr-error" role="alert"></span>
    <div class="toolbar"><button class="primary" type="submit">Register</button><button type="button" data-act="close">Cancel</button></div></form>`);
}
const hostBodies = () => store.cb.hosts.filter((h) => h.host.trim()).map((h) => ({ host: h.host.trim(), user: h.user.trim(), password: h.password || null, role: h.role }));

// --------------------------------------------------------- actions ---
async function clusterAction(act, el) {
  const name = encodeURIComponent(cl.sel || '');
  if (act === 'cl-open') {
    Object.assign(cl, { sel: el.dataset.id, tab: 'overview', detail: null, log: null, versions: null, kinds: null, items: null, out: '', applied: null });
    if (state.view !== 'clusters') location.hash = '#clusters'; else render();
    loadCluster();
    return;
  }
  if (act === 'cl-back') { cl.sel = null; clearTimeout(cl.timer); render(); loadClusters(); return; }
  if (act === 'cl-refresh') { cl.versions = null; cl.items = null; cl.kinds = cl.tab === 'resources' ? null : cl.kinds; if (cl.sel) loadCluster(true); else loadClusters(true); return; }
  if (act === 'cl-tab') { cl.tab = el.dataset.id; render(); return; }
  if (act === 'cl-build') { showBuild(); return; }
  if (act === 'cl-register') { showRegister(); return; }
  if (act === 'cl-add-hosts') { store.cb = { adding: true, hosts: [blankHost('worker')] }; drawBuild(); return; }
  if (act === 'cl-host-add') { syncInputs(); store.cb.hosts.push(blankHost('worker', (store.cb.hosts[0] || {}).user || 'ubuntu')); drawBuild(); return; }
  if (act === 'cl-host-remove') { syncInputs(); store.cb.hosts.splice(+el.dataset.id, 1); drawBuild(); return; }
  if (act === 'cl-cmd') { $('#cl-console-cmd').value = el.dataset.id; $('#cl-console-cmd').focus(); return; }
  if (act === 'cl-yaml') { showYaml(el.dataset.id).catch((err) => toast(err.message, true)); return; }
  if (act === 'cl-logs') { showLogs(el.dataset.id); return; }
  if (act === 'cl-delete') {
    const kind = cl.kinds.find((k) => k.kind === cl.kind);
    const o = cl.items[+el.dataset.id];
    if (!confirm(`Delete ${kind.kind} ${o.metadata.namespace ? `${o.metadata.namespace}/` : ''}${o.metadata.name} from ${cl.sel}? This cannot be undone.`)) return;
    try { await api(`/clusters/${name}/raw?path=${encodeURIComponent(kindPath(kind, o.metadata.namespace, o.metadata.name))}`, { method: 'DELETE' }); toast('Deleted.'); cl.items = null; render(); } catch (err) { toast(err.message, true); }
    return;
  }
  if (act === 'cl-node') {
    const op = el.dataset.op;
    if (op === 'drain' && !confirm(`Drain ${el.dataset.id}? No new work is placed on it, and its pods move to other nodes (VMs live-migrate where they can).`)) return;
    try {
      const r = await api(`/clusters/${name}/nodes/${encodeURIComponent(el.dataset.id)}/${op}`, { method: 'POST' });
      toast(op === 'drain' ? `Drained: ${r.evicted} moved${r.not_evicted.length ? `, ${r.not_evicted.length} could not move` : ''}.` : op === 'cordon' ? 'Cordoned: no new work goes there.' : 'Uncordoned.');
      loadCluster(true);
    } catch (err) { toast(err.message, true); }
    return;
  }
  if (act === 'cl-upgrade') {
    const version = $('#cl-k8s-version').value;
    if (!confirm(`Upgrade Kubernetes on ${cl.sel} to ${version}? Nodes are upgraded one at a time; each one's work moves to the others meanwhile.`)) return;
    try { await api(`/clusters/${name}/upgrade`, { method: 'POST', body: { version } }); toast('Upgrade started; follow it in the log.'); loadCluster(); } catch (err) { toast(err.message, true); }
    return;
  }
  if (act === 'cl-component') {
    const key = el.dataset.id;
    const version = $(`#cl-v-${key}`).value;
    if (!confirm(`Apply ${key} ${version} on ${cl.sel}?`)) return;
    try { await api(`/clusters/${name}/components/${key}`, { method: 'POST', body: { version } }); toast('Started; follow it in the log.'); loadCluster(); } catch (err) { toast(err.message, true); }
    return;
  }
  if (act === 'cl-remove') {
    if (!confirm(`Remove ${cl.sel} from the portal? The cluster itself and its VMs keep running; the portal forgets it and its credentials.`)) return;
    try { await api(`/clusters/${name}`, { method: 'DELETE' }); toast('Removed from the portal.'); cl.sel = null; loadClusters(); } catch (err) { toast(err.message, true); }
  }
}

document.addEventListener('change', (event) => {
  if (event.target.id === 'cl-kind') { cl.kind = event.target.value; cl.items = null; render(); }
  else if (event.target.id === 'cl-ns') { cl.ns = event.target.value; cl.items = null; render(); }
});
document.addEventListener('submit', async (event) => {
  const form = event.target;
  const id = form.id;
  if (!['cl-build-form', 'cl-register-form', 'cl-add-form', 'cl-yaml-form', 'cl-apply-form', 'cl-console-form'].includes(id)) return;
  event.preventDefault();
  const button = form.querySelector('button[type=submit]');
  if (button) button.disabled = true;
  const name = encodeURIComponent(cl.sel || '');
  try {
    if (id === 'cl-build-form') {
      syncInputs();
      const b = store.cb;
      await api('/clusters/build', { method: 'POST', body: { name: b.name.trim(), region: b.region, version: b.version, hosts: hostBodies(), jump: b.jump.trim() || null, api_address: b.api.trim() || null } });
      toast('Building: this takes 15-30 minutes. Follow it on the cluster\'s page.');
      closeDrawer();
      Object.assign(cl, { sel: b.name.trim(), tab: 'overview', detail: null, log: null, versions: null, kinds: null, items: null });
      render(); loadCluster();
    } else if (id === 'cl-register-form') {
      await api('/clusters', { method: 'POST', body: { name: $('#cr-name').value.trim(), region: $('#cr-region').value, kubeconfig: $('#cr-config').value } });
      toast('Cluster registered.'); closeDrawer(); loadClusters(true);
    } else if (id === 'cl-add-form') {
      syncInputs();
      await api(`/clusters/${name}/add-hosts`, { method: 'POST', body: { hosts: hostBodies() } });
      toast('Adding: follow it in the log.'); closeDrawer(); loadCluster();
    } else if (id === 'cl-yaml-form') {
      const r = await api(`/clusters/${name}/apply`, { method: 'POST', body: { yaml: $('#cl-yaml-text').value, namespace: form.dataset.ns } });
      toast(`Applied: ${r.applied.join(', ')}`); closeDrawer(); cl.items = null; render();
    } else if (id === 'cl-apply-form') {
      const r = await api(`/clusters/${name}/apply`, { method: 'POST', body: { yaml: $('#cl-apply-text').value, namespace: $('#cl-apply-ns').value } });
      cl.applied = r.applied;
      $('#cl-apply-error').textContent = '';
      $('#cl-applied').innerHTML = `<strong>Applied:</strong><ul>${r.applied.map((x) => `<li class="mono">${esc(x)}</li>`).join('')}</ul>`;
    } else if (id === 'cl-console-form') {
      const command = $('#cl-console-cmd').value;
      $('#cl-console-out').textContent = 'Running...';
      const r = await api(`/clusters/${name}/console`, { method: 'POST', body: { command, host: $('#cl-console-host').value } });
      cl.out = `# ${command}    (on ${r.host}, exit ${r.exit}, ${r.seconds}s)\n${r.output}`;
      $('#cl-console-out').textContent = cl.out;
    }
  } catch (err) {
    const box = form.querySelector('.error');
    if (box) box.textContent = err.message;
    else if (id === 'cl-console-form') $('#cl-console-out').textContent = err.message;
    else toast(err.message, true);
  } finally { if (button) button.disabled = false; }
});
