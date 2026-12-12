'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const gb = (mb) => (mb / 1024).toFixed(mb % 1024 ? 1 : 0);

const state = { view: 'dashboard', vms: [], nodes: [], jobs: [], images: [], networks: {}, users: [], openJobs: new Set(), loaded: false, user: null };
// Objects edited through inputs carrying data-bind="form.x.y" / "fw.x.y".
const store = { form: null, fw: null, act: null, pool: null, grp: null, reg: null, usr: null, ten: null, role: null, key: null, img: null, sto: null, net: null, script: null };

const INSTANCE_TYPES = [
  { id: 'kvm.micro', vcpus: 1, memory: 1 }, { id: 'kvm.small', vcpus: 1, memory: 2 },
  { id: 'kvm.medium', vcpus: 2, memory: 4 }, { id: 'kvm.large', vcpus: 2, memory: 8 },
  { id: 'kvm.xlarge', vcpus: 4, memory: 16 }, { id: 'kvm.2xlarge', vcpus: 8, memory: 32 },
];
const RULE_TYPES = {
  ssh: { label: 'SSH', protocol: 'tcp', port: 22 }, rdp: { label: 'RDP', protocol: 'tcp', port: 3389 },
  http: { label: 'HTTP', protocol: 'tcp', port: 80 }, https: { label: 'HTTPS', protocol: 'tcp', port: 443 },
  icmp: { label: 'Ping (ICMP)', protocol: 'icmp' }, tcp: { label: 'Custom TCP', protocol: 'tcp' },
  udp: { label: 'Custom UDP', protocol: 'udp' }, all: { label: 'All traffic', protocol: 'all' },
};
const defaultRules = (family) => [
  { type: family === 'windows' ? 'rdp' : 'ssh', port: '', source: '0.0.0.0/0' },
  { type: 'icmp', port: '', source: '0.0.0.0/0' },
];
const defaultOutRules = () => [{ type: 'all', port: '', source: '0.0.0.0/0' }];      // outbound: everything, anywhere

// What the signed-in user's role allows. The server enforces this; the page only hides what would be refused.
const can = (permission) => !!state.me && state.me.permissions.includes(permission);
const ACT_PERMS = {
  launch: 'instances.create', 'submit-launch': 'instances.create',
  start: 'instances.operate', shutdown: 'instances.operate', reboot: 'instances.operate', poweroff: 'instances.operate',
  console: 'instances.operate', creds: 'instances.operate', delete: 'instances.delete',
  'act-open': 'instances.modify', 'vol-remove': 'instances.modify', 'nic-remove': 'instances.modify',
  'fw-on': 'instances.modify', 'fw-save': 'instances.modify', 'fw-off': 'instances.modify',
  'pool-open': 'network.manage', 'pool-save': 'network.manage', 'pool-delete': 'network.manage',
  'group-open': 'network.manage', 'group-save': 'network.manage', 'group-delete': 'network.manage', 'launch-group-edit': 'network.manage',
  'image-delete': 'images.manage',
  'add-node': 'infra.manage', 'remove-node': 'infra.manage', 'region-open': 'infra.manage', 'region-delete': 'infra.manage', 'region-edit': 'infra.manage', 'rmap-region': 'infra.manage', 'rmap-save': 'infra.manage',
  'add-user': 'access.manage', 'edit-user': 'access.manage', 'delete-user': 'access.manage',
  'tenant-open': 'access.manage', 'tenant-delete': 'access.manage', 'tenant-move': 'access.manage',
  'role-open': 'access.manage', 'role-delete': 'access.manage', 'role-reset': 'access.manage',
  'image-open': 'images.manage', 'image-save': 'images.manage',
  'storage-open': 'infra.manage', 'storage-remove': 'infra.manage', 'storage-files': 'infra.manage', 'storage-use': 'images.manage',
  'net-open': 'infra.manage', 'net-remove': 'infra.manage',
  'script-open': 'instances.create', 'script-save': 'instances.create', 'script-delete': 'instances.create', 'startup-log': 'instances.operate',
  'key-open': 'instances.create', 'key-save': 'instances.create', 'key-delete': 'instances.create',
  'su-approve': 'access.manage', 'su-reject': 'access.manage', 'su-delete': 'access.manage', 'su-settings': 'access.manage',
};
function gate() {
  if (!state.me) return;
  document.querySelectorAll('[data-act]').forEach((el) => {
    const needed = el.dataset.act === 'act-open' && el.dataset.kind === 'image' ? 'images.manage' : ACT_PERMS[el.dataset.act];
    if (needed && !can(needed) && !el.hidden) el.hidden = true;
  });
  document.querySelectorAll('[data-perm]').forEach((el) => { const hide = !can(el.dataset.perm) || (el.dataset.service && !hasService(el.dataset.service)); if (el.hidden !== hide) el.hidden = hide; });
  document.querySelectorAll('[data-node-region]').forEach((el) => { if (!can('infra.manage') && !el.disabled) el.disabled = true; });
}
// Operating system marks, drawn here so the portal needs no image files. The mark is chosen from the
// name of the system or image; something unrecognised gets the plain Linux, custom-image or disc mark.
const OS_MARKS = {
  windows: ['Windows', '<path fill="#0078d4" d="M2 2h9.5v9.5H2zM12.5 2H22v9.5h-9.5zM2 12.5h9.5V22H2zM12.5 12.5H22V22h-9.5z"/>'],
  ubuntu: ['Ubuntu', '<circle cx="12" cy="12" r="11" fill="#e95420"/><circle cx="12" cy="12" r="4.7" fill="none" stroke="#fff" stroke-width="2.2"/><circle cx="4.9" cy="12" r="2.1" fill="#fff"/><circle cx="15.55" cy="5.85" r="2.1" fill="#fff"/><circle cx="15.55" cy="18.15" r="2.1" fill="#fff"/>'],
  alma: ['AlmaLinux', '<circle cx="12" cy="4.6" r="3.4" fill="#ffcb12"/><circle cx="19.1" cy="9.7" r="3.4" fill="#86da2f"/><circle cx="16.4" cy="18" r="3.4" fill="#24c2ff"/><circle cx="7.6" cy="18" r="3.4" fill="#0f4266"/><circle cx="4.9" cy="9.7" r="3.4" fill="#ff4649"/>'],
  centos: ['CentOS', '<g transform="rotate(45 12 12)"><rect x="4" y="4" width="7.5" height="7.5" fill="#9ccd2a"/><rect x="12.5" y="4" width="7.5" height="7.5" fill="#932279"/><rect x="4" y="12.5" width="7.5" height="7.5" fill="#262577"/><rect x="12.5" y="12.5" width="7.5" height="7.5" fill="#efa724"/></g>'],
  rocky: ['Rocky Linux', '<circle cx="12" cy="12" r="11" fill="#10b981"/><path fill="#fff" d="M4.5 17.5 10 9l3 4.2 2-2.7 4.5 7z"/>'],
  debian: ['Debian', '<circle cx="12" cy="12" r="11" fill="#fff" stroke="#a80030" stroke-width="1.6"/><path fill="none" stroke="#a80030" stroke-width="2.2" stroke-linecap="round" d="M15.5 7.2a6 6 0 1 0 1.9 6.6M12.2 14.6a2.7 2.7 0 1 1 2.3-4.2"/>'],
  fedora: ['Fedora', '<circle cx="12" cy="12" r="11" fill="#51a2da"/><path fill="none" stroke="#fff" stroke-width="2.4" stroke-linecap="round" d="M9.5 19v-6.5M7 12.5h6M9.5 12.5V8.7a3.2 3.2 0 0 1 6.2-1"/>'],
  redhat: ['Red Hat', '<circle cx="12" cy="12" r="11" fill="#ee0000"/><path fill="#fff" d="M7.2 13.8c.5-2.6 1.5-5.3 3.9-5.3 1.300 0 1.700.8 2.700.8.700 0 1.200-.3 1.800-.3 1.100 0 1.800 2 2.100 4.200 1.300.4 2.200 1 2.200 1.800 0 1.500-3.400 2.500-7.300 2.500-4.300 0-7.500-1.400-7.500-2.900 0-.400.700-.700 2.100-.800z"/>'],
  suse: ['SUSE', '<circle cx="12" cy="12" r="11" fill="#30ba78"/><circle cx="15.2" cy="10" r="2.6" fill="#fff"/><circle cx="15.6" cy="10" r="1.1" fill="#0c322c"/><path fill="none" stroke="#fff" stroke-width="2.2" stroke-linecap="round" d="M5.5 15.5c2.500-3 5-3.500 8-2"/>'],
  linux: ['Linux', '<rect x="1.5" y="3" width="21" height="18" rx="2.5" fill="#232f3e"/><path fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" d="m6 9 3.5 3L6 15M12 15.5h6"/>'],
  custom: ['Custom image', '<path fill="#687078" d="M12 1.800 21.500 6.500v11L12 22.200 2.500 17.500v-11z"/><path fill="none" stroke="#fff" stroke-width="1.600" stroke-linejoin="round" d="M2.900 6.700 12 11.300l9.100-4.600M12 11.300v10.500"/>'],
  iso: ['ISO installer', '<circle cx="12" cy="12" r="10.500" fill="#879596"/><circle cx="12" cy="12" r="3.400" fill="#fff"/><circle cx="12" cy="12" r="1.200" fill="#879596"/><path fill="none" stroke="#fff" stroke-width="1.400" stroke-linecap="round" d="M5.300 9.300a7.200 7.200 0 0 1 4-4"/>'],
};
function osKey(text, fallback) {
  const t = String(text || '').toLowerCase();
  const found = [['windows', /windows|win\d|win-|\bwin\b/], ['ubuntu', /ubuntu|jammy|noble|focal/], ['alma', /alma/], ['centos', /centos/], ['rocky', /rocky/], ['debian', /debian|bookworm|bullseye/],
    ['fedora', /fedora/], ['redhat', /red ?hat|rhel/], ['suse', /suse|sles/]].find(([, pattern]) => pattern.test(t));
  return found ? found[0] : fallback;
}
// Systems without a drawn mark get a round badge in their usual colour with their initials: [name, colour, letters].
const OS_BADGES = {
  oracle: ['Oracle Linux', '#c74634', 'OL'], amazon: ['Amazon Linux', '#b45f06', 'AL'], arch: ['Arch Linux', '#1279b0', 'A'], alpine: ['Alpine Linux', '#0d597f', 'Al'],
  gentoo: ['Gentoo', '#54487a', 'G'], kali: ['Kali Linux', '#23537f', 'K'], mint: ['Linux Mint', '#4f8a2b', 'LM'], manjaro: ['Manjaro', '#1f7a5c', 'M'],
  slackware: ['Slackware', '#3f5aa6', 'S'], nixos: ['NixOS', '#41669f', 'Nx'], void: ['Void Linux', '#3d6b55', 'V'], deepin: ['Deepin', '#0a67c2', 'D'],
  openeuler: ['openEuler', '#002fa7', 'oE'], photon: ['VMware Photon OS', '#1d6f8f', 'Ph'], flatcar: ['Flatcar Container Linux', '#09677f', 'F'], talos: ['Talos Linux', '#c2410c', 'T'],
  proxmox: ['Proxmox VE', '#b85c00', 'PX'], truenas: ['TrueNAS', '#0b6fa8', 'TN'], pfsense: ['pfSense', '#212d5a', 'pf'], opnsense: ['OPNsense', '#b5450f', 'OP'],
  vyos: ['VyOS', '#a8480c', 'Vy'], routeros: ['MikroTik RouterOS', '#3b3f45', 'RO'], openwrt: ['OpenWrt', '#00506e', 'OW'],
  freebsd: ['FreeBSD', '#ab2b28', 'FB'], openbsd: ['OpenBSD', '#8a6d00', 'OB'], netbsd: ['NetBSD', '#c2500b', 'NB'],
};
function osLogo(key, size = 20) {
  if (OS_BADGES[key]) {
    const [name, colour, letters] = OS_BADGES[key];
    return `<svg class="os-logo" viewBox="0 0 24 24" width="${size}" height="${size}" role="img" aria-label="${name}"><title>${name}</title><circle cx="12" cy="12" r="11" fill="${colour}"/>
      <text x="12" y="${letters.length > 1 ? 15.6 : 16.4}" text-anchor="middle" font-family="Arial, Helvetica, sans-serif" font-weight="700" font-size="${letters.length > 1 ? 9.5 : 12.5}" fill="#fff">${letters}</text></svg>`;
  }
  const [label, shape] = OS_MARKS[key] || OS_MARKS.linux;
  return `<svg class="os-logo" viewBox="0 0 24 24" width="${size}" height="${size}" role="img" aria-label="${label}"><title>${label}</title>${shape}</svg>`;
}
// An image: its own name first (a custom image called "centos9-web" gets the CentOS mark), then the system it is based on.
// An image that was given an operating system when it was added shows that system's mark.
const imageLogo = (i, size) => osLogo((i.os_icon && i.os_icon !== 'custom' && i.os_icon !== 'linux' ? i.os_icon : '') || osKey(i.custom ? i.label : '', '') || osKey(`${i.custom ? i.base_label : i.os} ${i.custom ? '' : i.label}`, '')
  || (i.os_icon === 'linux' ? 'linux' : i.kind === 'iso' ? 'iso' : i.custom ? 'custom' : i.family === 'windows' ? 'windows' : 'linux'), size);
const vmLogo = (vm, size) => osLogo(osKey(vm.os, vm.family === 'windows' ? 'windows' : 'linux'), size);
const osGroupLogo = (os, size) => osLogo(os === 'My images' ? 'custom' : os === 'ISO installers' ? 'iso' : osKey(os, 'linux'), size);

// Every password box gets an eye button that shows or hides what was typed.
const EYE = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="2" d="M1.5 12S5.5 4.5 12 4.5 22.5 12 22.5 12 18.5 19.5 12 19.5 1.5 12 1.5 12z"/><circle cx="12" cy="12" r="3.2" fill="none" stroke="currentColor" stroke-width="2"/></svg>';
function addEyes() {
  document.querySelectorAll('input[type=password]:not([data-eye])').forEach((input) => {
    const focused = document.activeElement === input;
    input.dataset.eye = '1';
    const wrap = document.createElement('span');
    wrap.className = 'pw-wrap';
    input.replaceWith(wrap);
    wrap.append(input);
    wrap.insertAdjacentHTML('beforeend', `<button type="button" class="eye" data-act="eye" aria-label="Show password" aria-pressed="false" title="Show or hide the password">${EYE}</button>`);
    if (focused) input.focus();
  });
}
new MutationObserver(addEyes).observe(document.documentElement, { childList: true, subtree: true });
new MutationObserver(gate).observe(document.documentElement, { childList: true, subtree: true });

async function api(path, options = {}) {
  if (options.body) {
    options.headers = { 'Content-Type': 'application/json' };
    options.body = JSON.stringify(options.body);
  }
  const res = await fetch('/api' + path, options);
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && !path.startsWith('/auth/')) { state.user = null; closeDrawer(); showAuth('login'); }
  if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
  return data;
}

function toast(message, bad = false) {
  const el = document.createElement('div');
  el.className = 'toast' + (bad ? ' bad' : '');
  el.textContent = message;
  $('#toasts').append(el);
  setTimeout(() => el.remove(), bad ? 8000 : 4000);
}

// --------------------------------------------------------- bound inputs ---
function setPath(path, value) {
  const keys = path.split('.');
  let target = store;
  for (const key of keys.slice(0, -1)) { target = target && target[key]; }
  if (target) target[keys[keys.length - 1]] = value;
}

function syncInputs() {
  document.querySelectorAll('[data-bind]').forEach((el) => {
    setPath(el.dataset.bind, el.type === 'checkbox' ? el.checked : el.type === 'number' ? Number(el.value) : el.value);
  });
  if (store.form && $('#launch-root')) store.form.gpus = [...document.querySelectorAll('[data-gpu]:checked')].map((el) => el.dataset.gpu);
  if (store.form && $('#launch-root') && document.querySelector('[data-script]')) store.form.scripts = [...document.querySelectorAll('[data-script]:checked')].map((el) => el.dataset.script);
}

// What a group's rules let in and out, in words: used wherever a group's rules are shown for reading.
function groupRulesTable(rules) {
  const ports = (r) => (r.protocol === 'icmp' ? 'ping' : !r.port_from ? 'all ports' : r.port_from === r.port_to ? String(r.port_from) : `${r.port_from}-${r.port_to}`);
  const table = (direction) => {
    const list = rules.filter((r) => (r.direction || 'in') === direction);
    const inbound = direction === 'in';
    return `<h4 class="fw-dir">${inbound ? 'Inbound rules' : 'Outbound rules'} <span class="muted">${inbound ? 'who may connect to the instance' : 'where the instance may connect to'}</span></h4>
      ${list.length ? `<div class="table-wrap bordered"><table><thead><tr><th>Type</th><th>Protocol</th><th>Port range</th><th>${inbound ? 'Source' : 'Destination'}</th></tr></thead><tbody>
      ${list.map((r) => `<tr><td>${esc(r.description || r.protocol.toUpperCase())}</td><td>${esc(r.protocol.toUpperCase())}</td><td>${esc(ports(r))}</td>
        <td class="mono">${r.source === '0.0.0.0/0' ? 'anywhere <span class="muted">(0.0.0.0/0)</span>' : esc(r.source)}</td></tr>`).join('')}</tbody></table></div>`
        : `<p class="muted">No ${inbound ? 'inbound' : 'outbound'} rules: all ${inbound ? 'inbound' : 'outbound'} traffic is blocked.</p>`}`;
  };
  return table('in') + table('out');
}

// The launch form: one firewall group, chosen from the list (its rules are shown, not changed here; an Edit button opens
// the group itself), or a new group made on the spot with its own inbound and outbound rules.
function launchGroupPicker(form) {
  const groups = state.groups || [];
  const manage = can('network.manage');
  if (form.group && form.group !== '__new__' && !groups.some((g) => g.name === form.group)) form.group = '';
  const picked = groups.find((g) => g.name === form.group);
  const newLabel = manage ? 'Create a new firewall group...' : 'Set rules for this instance only...';
  return `<label class="field"><span>Firewall group</span><select data-bind="form.group" data-redraw aria-label="Firewall group">
      <option value="" ${form.group ? '' : 'selected'}>${groups.length ? 'Choose a firewall group...' : 'No firewall groups exist yet'}</option>
      ${groups.map((g) => `<option value="${esc(g.name)}" ${g.name === form.group ? 'selected' : ''}>${esc(g.name)}${g.description ? ' - ' + esc(g.description) : ''}</option>`).join('')}
      <option value="__new__" ${form.group === '__new__' ? 'selected' : ''}>${newLabel}</option></select></label>
    ${picked ? `<div class="panel box" style="margin-bottom:10px">
        <div class="box-head"><div><strong>${esc(picked.name)}</strong> <span class="muted">${esc(picked.description || '')}</span></div>
          ${manage ? `<button class="small" data-act="launch-group-edit" data-name="${esc(picked.name)}">Edit</button>` : ''}</div>
        ${groupRulesTable(picked.rules || [])}</div>`
      : form.group === '__new__' ? `<div class="panel box" style="margin-bottom:10px">
        ${manage ? `<div class="row"><label class="field"><span>Group name</span><input data-bind="form.newGroup.name" value="${esc(form.newGroup.name)}" placeholder="web-servers" maxlength="30" autocomplete="off"></label>
          <label class="field"><span>Description</span><input data-bind="form.newGroup.description" value="${esc(form.newGroup.description)}" autocomplete="off"></label></div>
          <p class="hint" style="margin-top:0">The group is saved when the instance is launched, and can then be chosen for other instances too.</p>` : ''}
        <h4 class="fw-dir">Inbound rules <span class="muted">who may connect to the instance</span></h4><div id="form-rules">${rulesEditor('form', 'rules', form.rules)}</div>
        <h4 class="fw-dir">Outbound rules <span class="muted">where the instance may connect to</span></h4><div id="form-outRules">${rulesEditor('form', 'outRules', form.outRules)}</div></div>`
      : `<p class="hint">${groups.length ? 'Choose the firewall group for this instance' : 'There is no firewall group yet'}${manage || !groups.length ? `, or ${manage ? 'create a new one' : 'set rules for this instance only'}` : ''}.</p>`}`;
}

// ---------------------------------------------------------------- sign in ---
function showAuth(mode) {
  if (!$('#auth').hidden && $('#auth').dataset.mode === mode) return;
  const setup = mode === 'setup';
  $('#auth').dataset.mode = mode;
  $('#auth').innerHTML = `<div class="auth-card panel">
    <img class="auth-logo" src="logo.png" alt="${esc(state.title || 'VM Manager')}">
    ${state.title && state.title !== 'VM Manager' ? `<h1 class="auth-title">${esc(state.title)}</h1>` : ''}
    <form id="auth-form">
      ${setup ? '<p class="muted">Create the administrator account.</p>' : ''}
      <label class="field"><span>User name</span><input id="a-user" autocomplete="username" autocapitalize="none" spellcheck="false" required></label>
      <label class="field"><span>Password</span><input id="a-pass" type="password" autocomplete="${setup ? 'new-password' : 'current-password'}" required>
        ${setup ? '<div class="hint">At least 10 characters.</div>' : ''}</label>
      ${setup ? '<label class="field"><span>Repeat password</span><input id="a-pass2" type="password" autocomplete="new-password" required></label>' : ''}
      <button class="primary" type="submit">${setup ? 'Create account' : 'Sign in'}</button>
      <span class="error" id="a-error" role="alert"></span>
    </form>
    ${setup ? '' : '<p class="auth-alt" id="auth-alt"></p>'}
  </div>`;
  $('#auth').hidden = false;
  $('#a-user').focus();
  if (!setup) authExtras();      // "Create an account", when sign-up is on (signup.js)
}

function afterSignIn() {
  route();                      // the page in the address bar may be one this user's role cannot use
  refresh().then(() => {
    if (state.view === 'networks') loadNetworks();
    if (state.view === 'users') loadUsers();
    if (state.view === 'images') loadNodeImages();
    if (state.view === 'groups') loadGroups().then(render);
    if (state.view === 'launch') openLaunch();
  });
}

async function boot() {
  try {
    const status = await api('/auth/status');
    applyTitle(status.title);
    document.body.classList.toggle('own-logo', !!status.logo_custom);      // the built-in logo sits on a white tile; an uploaded one is shown as it is
    state.user = status.user;
    state.me = status.user ? status : null;
    if (await checkVerifyLink()) return;          // opened from the link in a sign-up confirmation mail (signup.js)
    if (status.setup_required) showAuth('setup');
    else if (!status.user) showAuth('login');
  } catch (err) { state.offline = true; }
  route();
  if (state.user) afterSignIn();
}

// ------------------------------------------------------------- refresh ---
async function refresh() {
  state.lastRefresh = Date.now();
  if (!state.user) return;
  try {
    const before = new Map(state.jobs.map((j) => [j.id, j.status]));
    [state.allVms, state.allNodes, state.jobs, state.regions, state.tenants] = await Promise.all([api('/vms'), api('/nodes'), api('/jobs'), api('/regions'), api('/tenants')]);
    applyRegion();
    for (const job of state.jobs) {
      if (before.get(job.id) === 'running' && job.status === 'done') toast(`${job.name} was created.`);
      if (before.get(job.id) === 'running' && job.status === 'failed') { toast(`Creating ${job.name} failed.`, true); state.openJobs.add(job.id); }
    }
    state.loaded = true;
    state.offline = false;
    loadSignupCount();                 // the number beside Sign-up requests
  } catch (err) {
    state.offline = true;
  }
  render();
}

// The region picked in the sidebar narrows every page to that region's nodes and instances.
function applyRegion() {
  if (state.region && !(state.regions || []).some((r) => r.name === state.region)) state.region = '';
  if (state.tenant && !(state.tenants || []).some((t) => t.name === state.tenant)) state.tenant = '';
  const inRegion = (item) => !state.region || item.region === state.region;
  state.regionNodes = (state.allNodes || []).filter(inRegion);                 // what the Node picker in the header offers
  if (state.node && !state.regionNodes.some((n) => n.name === state.node)) state.node = '';
  state.vms = (state.allVms || []).filter((vm) => inRegion(vm) && (!state.node || vm.node === state.node) && (!state.tenant || vm.tenant === state.tenant));
  state.nodes = state.regionNodes.filter((n) => !state.node || n.name === state.node);
}
async function loadStorage(nodeName) {
  state.storage = state.storage || {};
  try { state.storage[nodeName] = await api('/storage?node=' + encodeURIComponent(nodeName)); } catch (err) { state.storage[nodeName] = state.storage[nodeName] || []; }
  return state.storage[nodeName];
}
const regionOf = (nodeName) => ((state.allNodes || []).find((n) => n.name === nodeName) || {}).region || 'default';
const poolFor = (nodeName, network) => (state.pools || []).find((p) => p.region === regionOf(nodeName) && p.network === network);
async function loadPools() { try { state.pools = await api('/pools'); } catch (err) { state.pools = state.pools || []; } }
async function loadDirectories() { try { state.directories = await api('/directories'); } catch (err) { state.directories = state.directories || []; } }
async function loadGroups() { try { state.groups = await api('/firewall-groups'); } catch (err) { state.groups = state.groups || []; } }

async function loadNetworks() {
  await loadPools();
  for (const node of state.nodes.filter((n) => n.online)) {
    try { state.networks[node.name] = await api('/networks?node=' + encodeURIComponent(node.name)); } catch (err) { /* shown as empty */ }
  }
  if (state.view === 'networks') render();
}

async function loadUsers() {
  try { [state.users, state.roles] = await Promise.all([api('/users'), api('/roles')]); } catch (err) { state.users = []; }
  if (state.view === 'users') render();
}
async function loadKeys() { try { state.keys = await api('/keys'); } catch (err) { state.keys = state.keys || []; } }
async function loadRoles() {
  try { [state.roles, state.permissions] = await Promise.all([api('/roles'), api('/permissions')]); } catch (err) { toast(err.message, true); }
  if (state.view === 'roles') render();
}

// -------------------------------------------------------------- render ---
function render() {
  syncServiceMenu();                   // the menu shows the KVM or the Kubernetes items (clusters.js)
  document.querySelectorAll('.sidebar nav a').forEach((a) => a.classList.toggle('active', a.dataset.view === state.view || (state.view === 'launch' && a.dataset.view === 'instances') || (state.view === 'topology' && a.dataset.view === 'nodes')));
  const running = state.vms.filter((v) => v.state === 'running').length;
  $('#summary').innerHTML = state.offline
    ? '<span class="badge offline">Portal unreachable</span>'
    : currentService() === 'k8s' ? (cl.list ? `${cl.list.length} cluster${cl.list.length === 1 ? '' : 's'}<br>${cl.list.reduce((t, c) => t + (c.vms_running || 0), 0)} VMs running` : 'Kubernetes')
    : `${running} running / ${state.vms.length} instances<br>${state.nodes.filter((n) => n.online).length} of ${state.nodes.length} nodes online`;
  const account = state.user ? `<span><strong>${esc(state.user)}</strong><br>${esc(state.me ? state.me.role_label : '')}</span><button class="small" data-act="logout">Sign out</button>` : '';
  if ($('#account').dataset.html !== account) { $('#account').innerHTML = account; $('#account').dataset.html = account; }
  const picker = $('#region-select');
  const options = '<option value="">All regions</option>' + (state.regions || []).map((r) => `<option value="${esc(r.name)}">${esc(r.name)}</option>`).join('');
  if (picker.dataset.options !== options) { picker.innerHTML = options; picker.dataset.options = options; }
  picker.value = state.region || '';
  const nodePicker = $('#node-select');
  const nodeOptions = '<option value="">All nodes</option>' + (state.regionNodes || []).map((n) => `<option value="${esc(n.name)}">${esc(n.name)}${n.online ? '' : ' (offline)'}</option>`).join('');
  if (nodePicker.dataset.options !== nodeOptions) { nodePicker.innerHTML = nodeOptions; nodePicker.dataset.options = nodeOptions; }
  nodePicker.value = state.node || '';
  const tenantPicker = $('#tenant-select');
  const tenantOptions = '<option value="">All tenants</option>' + (state.tenants || []).map((t) => `<option value="${esc(t.name)}">${esc(t.name)}</option>`).join('');
  if (tenantPicker.dataset.options !== tenantOptions) { tenantPicker.innerHTML = tenantOptions; tenantPicker.dataset.options = tenantOptions; }
  tenantPicker.value = state.tenant || '';
  // Physical servers belong to a region only: on the Hardware pages the Node and Tenant pickers do not apply and are greyed out.
  const hardwarePage = state.view === 'hardware' || state.view === 'firmware';
  [nodePicker, tenantPicker].forEach((pick) => {
    if (pick.disabled !== hardwarePage) pick.disabled = hardwarePage;
    pick.closest('label').classList.toggle('off', hardwarePage);
    pick.closest('label').title = hardwarePage ? 'Not used on the Hardware pages: physical servers are grouped by region only.' : '';
  });
  renderJobs();
  const views = { dashboard: renderDashboard, instances: renderInstances, images: renderImages, nodes: renderNodes, topology: renderTopology, networks: renderNetworks,
    groups: renderGroups, directories: renderDirectories, hardware: renderHardware, firmware: renderFirmware, alerts: renderAlerts, archive: renderArchive, regions: renderRegions, tenants: renderTenants, users: renderUsers, signups: renderSignups, k8s: renderK8sDashboard, clusters: renderClusters, 'k8s-vms': renderK8sVms, 'k8s-images': renderK8sImages, roles: renderRoles, keys: renderKeys, scripts: renderScripts, storage: renderStorage, security: renderSecurity, portalkey: renderPortalKey, activity: renderActivity, branding: renderBranding, launch: renderLaunch };
  views[state.view]();
  if (!['launch', 'dashboard'].includes(state.view)) $('#view-actions').insertAdjacentHTML('afterbegin', '<button data-act="page-refresh" title="Fetch this page\'s data again">&#8635; Refresh</button>');
}

function renderDashboard() {
  $('#view-title').textContent = 'KVM dashboard';
  $('#view-actions').innerHTML = hasService('kvm') ? '<button class="primary" data-act="launch">Launch instance</button>' : '';
  if (!state.loaded) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; return; }
  if (!hasService('kvm')) {           // an account given only VMs on Kubernetes
    $('#view').innerHTML = `<div class="panel su-welcome"><h2>Welcome${state.me && state.me.user ? ', ' + esc(state.me.user) : ''}</h2>
      <p>Your account can use: <strong>${esc((state.me.services || []).map((x) => SERVICE_LABELS[x] || x).join(', ') || 'no service yet')}</strong>.</p>
      <p><a class="button primary" href="#k8s-vms">Open VMs on Kubernetes</a></p></div>`;
    return;
  }
  const online = state.nodes.filter((n) => n.online);
  const sum = (key) => online.reduce((total, n) => total + (n[key] || 0), 0);
  const running = state.vms.filter((v) => v.state === 'running').length;
  const gpus = online.flatMap((n) => n.gpus || []);
  const infra = can('infra.manage');          // capacity of the hardware is shown only to those who manage it
  // Resources: what exists in the region and tenant picked in the header. A count links to its page when the role may open it.
  const inRegion = (item) => !state.region || item.region === state.region;
  const count = (list) => (list ? list.length : '-');
  const resources = [
    ['Instances (running)', running, '#instances', true],
    ['Instances', state.vms.length, '#instances', true],
    ['Volumes', state.vms.reduce((total, vm) => total + vm.disks.filter((d) => d.device === 'disk').length, 0), '#instances', true],
    ['Key pairs', count(state.keys), '#keys', can('instances.create')],
    ['Firewall groups', count(state.groups), '#groups', can('instances.modify')],
    ['IP pools', state.pools ? state.pools.filter(inRegion).length : '-', '#networks', can('instances.create')],
    ['vCPUs', state.vms.reduce((total, vm) => total + vm.vcpus, 0), '#instances', true],
    ['Memory (GB)', gb(state.vms.reduce((total, vm) => total + vm.memory_mb, 0)), '#instances', true],
    ['Tenants', (state.tenants || []).length, '#tenants', can('access.manage')],
    ...(infra ? [['Nodes (online)', `${online.length} / ${state.nodes.length}`, '#nodes', true], ['Regions', (state.regions || []).length, '#regions', true],
      ['GPUs (available)', `${gpus.filter((g) => g.ready && !g.used_by).length} / ${gpus.length}`, '#nodes', true]] : []),
  ];
  const where = [state.region ? `region ${esc(state.region)}` : 'all regions', state.node ? `node ${esc(state.node)}` : 'all nodes', state.tenant ? `tenant ${esc(state.tenant)}` : 'all tenants'].join(', ');
  const offline = state.nodes.length - online.length;
  const scope = (list) => (!list || list.includes('*') ? 'All' : esc(list.join(', ') || 'None'));
  const byOs = {};
  state.vms.forEach((vm) => { byOs[vm.os] = (byOs[vm.os] || 0) + 1; });
  const machines = state.vms.map((vm) => `<tr class="clickable" data-act="detail" data-node="${esc(vm.node)}" data-name="${esc(vm.name)}">
      <td><span class="name">${esc(vm.name)}</span><br><span class="muted">${vmLogo(vm, 16)}${esc(vm.os)}</span></td>
      <td><span class="badge ${vm.state}">${vm.state}</span></td>
      <td class="mono">${esc(vm.nics.flatMap((n) => n.ips)[0] || '-')}</td>
      ${showTenant() ? `<td>${esc(vm.tenant)}</td>` : ''}
      ${state.region ? '' : `<td>${esc(vm.region)}</td>`}
      <td>${esc(vm.node)}</td></tr>`).join('');
  $('#view-actions').innerHTML = '';
  $('#view').innerHTML = `
    <div class="dash">
      <div>
        <div class="panel box">
          <div class="box-head"><h2>Resources</h2><button data-act="dash-refresh" aria-label="Refresh">&#8635; Refresh</button></div>
          <div class="box-body">
            <p style="margin-top:0">You are using the following resources in ${where}:</p>
            <div class="res-grid">${resources.map(([label, value, href, open]) => `<${open ? `a href="${href}"` : 'div'} class="res"><span>${label}</span><strong>${value}</strong></${open ? 'a' : 'div'}>`).join('')}</div>
          </div>
        </div>
        <div class="dash-pair">
          <div class="panel box">
            <div class="box-head"><div><h2>Launch instance</h2><span class="muted">To get started, launch an instance: a virtual server on one of your nodes.</span></div></div>
            <div class="box-body">
              <button class="primary" data-act="launch">Launch instance</button>
              <p class="hint" data-perm="instances.create">Note: your instance launches in ${state.region ? `region ${esc(state.region)}` : 'the region of the node you choose'}.</p>
              ${can('instances.create') ? '' : '<p class="muted" style="margin:0">Your role can look at instances but not launch them.</p>'}
            </div>
          </div>
          <div class="panel box">
            <div class="box-head"><h2>Service health</h2></div>
            <div class="box-body">
              <dl class="kv health">
                <dt>Showing</dt><dd>${state.region ? `Region ${esc(state.region)}` : 'All regions'}, ${state.node ? `node ${esc(state.node)}` : `all ${state.nodes.length} nodes`}</dd>
                <dt>Status</dt><dd>${state.offline ? '<span class="badge offline">The portal cannot be reached</span>'
                  : offline ? `<span class="badge offline">${offline} of ${state.nodes.length} nodes offline</span>`
                    : '<span class="badge online">This service is operating normally</span>'}</dd>
                <dt>Instances</dt><dd>${running} running, ${state.vms.length - running} stopped</dd>
              </dl>
            </div>
          </div>
        </div>
        <div class="panel box">
          <div class="box-head"><h2>Machines</h2><a href="#instances">View all</a></div>
          ${machines ? `<div class="table-wrap"><table><thead><tr><th>Name</th><th>State</th><th>Address</th>${showTenant() ? '<th>Tenant</th>' : ''}${state.region ? '' : '<th>Region</th>'}<th>Node</th></tr></thead><tbody>${machines}</tbody></table></div>`
                     : '<div class="box-body muted">No instances yet.</div>'}
        </div>
      </div>
      <div>
        <div class="panel box">
          <div class="box-head"><h2>Account attributes</h2></div>
          <div class="box-body">
            <dl class="kv health">
              <dt>User</dt><dd>${esc(state.user)}</dd>
              <dt>Role</dt><dd>${esc(state.me ? state.me.role_label : '')}</dd>
              <dt>Regions</dt><dd>${scope(state.me && state.me.regions)}</dd>
              <dt>Tenants</dt><dd>${scope(state.me && state.me.tenants)}</dd>
            </dl>
            <h3>Settings</h3>
            <ul class="links">
              <li><a href="#keys" data-perm="instances.create">Key pairs</a></li>
              <li><a href="#groups" data-perm="instances.modify">Firewall groups</a></li>
              <li><a href="#networks" data-perm="instances.create">Networks and IP pools</a></li>
              <li><a href="#users" data-perm="access.manage">Users and access</a></li>
              <li><button class="link" data-act="change-password">Change my password</button></li>
            </ul>
          </div>
        </div>
        ${quotaCards()}
        <div class="panel box">
          <div class="box-head"><h2>Operating systems</h2></div>
          <div class="box-body">${Object.entries(byOs).sort((a, b) => b[1] - a[1]).map(([os, n]) => meter(vmLogo({ os, family: '' }, 16) + esc(os), n, state.vms.length, 'instances', true)).join('') || '<span class="muted">No instances yet.</span>'}</div>
        </div>
        ${infra ? nodeCapacityCard(online, sum) : ''}
      </div>
    </div>`;
}

function renderJobs() {
  $('#jobs').innerHTML = state.jobs.map((job) => {
    const label = job.status === 'running' ? 'creating' : job.status;
    const open = state.openJobs.has(job.id);
    return `<div class="panel job">
      ${job.status === 'running' ? '<span class="spinner"></span>' : ''}
      <div class="grow"><span class="name">${esc(job.name)}</span> <span class="muted">${esc(job.image)} on ${esc(job.node)}, region ${esc(regionOf(job.node))}</span></div>
      <span class="badge ${label}">${label}</span>
      <button class="small" data-act="job-log" data-id="${job.id}">${open ? 'Hide log' : 'Show log'}</button>
      ${job.status !== 'running' ? `<button class="small" data-act="job-dismiss" data-id="${job.id}">Dismiss</button>` : ''}
      ${open ? `<pre>${esc(job.log.join('\n') || 'No output yet.')}</pre>` : ''}
    </div>`;
  }).join('');
}

// The Tenant column appears when the user can see more than one tenant and has not narrowed to one.
const showTenant = () => (state.tenants || []).length > 1 && !state.tenant;

function renderInstances() {
  $('#view-title').textContent = 'Instances';
  $('#view-actions').innerHTML = '<button class="primary" data-act="launch">Launch instance</button>';
  if (!state.loaded) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; return; }
  if (!state.vms.length) {
    $('#view').innerHTML = '<div class="panel empty">No instances yet.<br><button class="primary" data-act="launch">Launch your first instance</button></div>';
    return;
  }
  const chosen = selVm();
  const rows = state.vms.map((vm) => {
    const ips = vm.nics.flatMap((n) => n.ips);
    const id = `data-node="${esc(vm.node)}" data-name="${esc(vm.name)}"`;
    const on = vm.state === 'running';
    return `<tr class="clickable ${vm === chosen ? 'selected' : ''}" data-act="detail" ${id}>
      <td><span class="name">${esc(vm.name)}</span></td>
      <td><span class="badge ${vm.state}">${vm.state}</span></td>
      <td class="nowrap">${vmLogo(vm)}${esc(vm.os)}</td>
      ${showTenant() ? `<td>${esc(vm.tenant)}</td>` : ''}
      ${state.region ? '' : `<td>${esc(vm.region)}</td>`}
      <td>${esc(vm.node)}${vm.folder ? `<br><span class="muted mono">${esc(vm.folder)}</span>` : ''}</td>
      <td>${vm.vcpus} vCPU, ${gb(vm.memory_mb)} GB</td>
      <td class="mono">${ips.length ? esc(ips.join(', ')) : '<span class="muted">-</span>'}</td>
      <td class="nowrap">${made(vm)}</td>
      <td class="actions">
        <button class="small" data-act="console" ${id} ${on ? '' : 'disabled'}>Console</button>
        ${on ? `<button class="small" data-act="shutdown" ${id}>Stop</button>` : `<button class="small" data-act="start" ${id}>Start</button>`}
      </td>
    </tr>`;
  }).join('');
  // The list is redrawn on every refresh; the details panel under it is left alone while it is in use.
  if (!$('#inst-list')) $('#view').innerHTML = '<div class="panel table-wrap" id="inst-list"></div><div class="panel" id="detail" hidden></div>';
  $('#inst-list').innerHTML = `<table>
    <thead><tr><th>Name</th><th>Instance state</th><th>Operating system</th>${showTenant() ? '<th>Tenant</th>' : ''}${state.region ? '' : '<th>Region</th>'}<th>${can('infra.manage') ? 'Node and disk folder' : 'Node'}</th><th>Size</th><th>IP addresses</th><th>Created</th><th></th></tr></thead>
    <tbody>${rows}</tbody></table>`;
  $('#inst-list').classList.toggle('split', !!chosen);       // with details open, the list becomes a short scrolling strip above them
  syncDetail();
}

function meter(label, used, total, unit, share = false) {     // share: a proportion, where "full" is no warning
  const pct = total ? Math.min(100, Math.round((used / total) * 100)) : 0;
  return `<div class="meter"><div class="meter-label"><span>${label}</span><span class="muted">${used} of ${total} ${unit}</span></div>
    <div class="meter-track"><div class="meter-fill ${pct > 85 && !share ? 'high' : ''}" style="width:${pct}%"></div></div></div>`;
}

// Quotas: 0 means "no limit". QUOTAS lists the four limits a tenant can have.
const QUOTAS = [['instances', 'Instances', ''], ['vcpus', 'vCPUs', ''], ['memory_gb', 'Memory', 'GB'], ['disk_gb', 'Disk', 'GB']];
const hasQuota = (tenant) => QUOTAS.some(([key]) => tenant.quota && tenant.quota[key]);
const quotaCell = (tenant, key, unit) => {
  const used = tenant.usage ? tenant.usage[key] : 0, limit = tenant.quota ? tenant.quota[key] : 0;
  return limit ? `<span class="${used >= limit ? 'over' : ''}">${used} of ${limit}${unit ? ' ' + unit : ''}</span>` : `${used}${unit ? ' ' + unit : ''} <span class="muted">(no limit)</span>`;
};
// One tenant picked (or only one exists): its limits in full. "All tenants": one short table, fullest first.
function quotaCards() {
  const limited = (state.tenants || []).filter(hasQuota);
  const one = state.tenant ? limited.filter((t) => t.name === state.tenant) : limited.length === 1 ? limited : null;
  if (one) {
    return one.map((t) => `<div class="panel box">
      <div class="box-head"><h2>Quota of tenant ${esc(t.name)}</h2>${can('access.manage') ? '<a href="#tenants">Change</a>' : ''}</div>
      <div class="box-body">${QUOTAS.filter(([key]) => t.quota[key]).map(([key, label, unit]) => meter(label, t.usage[key], t.quota[key], unit)).join('')}</div>
    </div>`).join('');
  }
  if (!limited.length) return '';
  const fullest = (t) => Math.max(...QUOTAS.filter(([key]) => t.quota[key]).map(([key]) => t.usage[key] / t.quota[key]));
  const tight = (t) => QUOTAS.filter(([key]) => t.quota[key]).sort((a, b) => t.usage[b[0]] / t.quota[b[0]] - t.usage[a[0]] / t.quota[a[0]])[0];
  const rows = limited.slice().sort((a, b) => fullest(b) - fullest(a)).slice(0, 8);
  return `<div class="panel box">
    <div class="box-head"><div><h2>Tenant quotas</h2><span class="muted">All tenants: the ${rows.length < limited.length ? `${rows.length} fullest of ${limited.length}` : `${limited.length} with a quota`}. Pick a tenant in the header for its details.</span></div>${can('access.manage') ? '<a href="#tenants">All</a>' : ''}</div>
    <div class="box-body">${rows.map((t) => { const [key, label, unit] = tight(t); return meter(`${esc(t.name)} <span class="muted">${label.toLowerCase()}</span>`, t.usage[key], t.quota[key], unit); }).join('')}</div></div>`;
}

// One node picked: that node's capacity. "All nodes": the total, clearly named, and the busiest nodes one per line.
function nodeCapacityCard(online, sum) {
  const pct = (used, total) => (total ? Math.round((used / total) * 100) : 0);
  const offline = state.nodes.filter((n) => !n.online);
  const scope = state.node ? `Node ${esc(state.node)}` : `${state.region ? `Region ${esc(state.region)}` : 'All regions'}: ${online.length} node${online.length === 1 ? '' : 's'} together`;
  const busiest = online.slice().sort((a, b) => pct(b.mem_total_mb - b.mem_free_mb, b.mem_total_mb) - pct(a.mem_total_mb - a.mem_free_mb, a.mem_total_mb)).slice(0, 8);
  return `<div class="panel box">
    <div class="box-head"><div><h2>${state.node ? 'Node capacity' : 'Capacity of all nodes'}</h2><span class="muted">${scope}</span></div><a href="#nodes">Details</a></div>
    <div class="box-body">
      ${online.length ? meter(state.node ? 'vCPUs allocated' : 'vCPUs allocated (total)', sum('vcpus_allocated'), sum('cpus'), 'cores')
        + meter(state.node ? 'Memory in use' : 'Memory in use (total)', gb(sum('mem_total_mb') - sum('mem_free_mb')), gb(sum('mem_total_mb')), 'GB')
        + meter(state.node ? 'Storage in use' : 'Storage in use (total)', sum('disk_total_gb') - sum('disk_free_gb'), sum('disk_total_gb'), 'GB') : '<span class="muted">No node is online.</span>'}
      ${!state.node && online.length > 1 ? `<h3>${busiest.length < online.length ? `The ${busiest.length} busiest nodes` : 'Per node'}</h3>
        <div class="table-wrap bordered"><table><thead><tr><th>Node</th>${state.region ? '' : '<th>Region</th>'}<th>vCPU</th><th>Memory</th><th>Storage</th></tr></thead><tbody>
        ${busiest.map((n) => `<tr><td class="name">${esc(n.name)}</td>${state.region ? '' : `<td>${esc(n.region)}</td>`}<td>${pct(n.vcpus_allocated, n.cpus)}%</td>
          <td>${pct(n.mem_total_mb - n.mem_free_mb, n.mem_total_mb)}%</td><td>${pct(n.disk_total_gb - n.disk_free_gb, n.disk_total_gb)}%</td></tr>`).join('')}</tbody></table></div>
        <p class="hint">Pick a node in the header to see only that node.</p>` : ''}
      ${offline.length ? `<h3>Offline</h3>${offline.map((n) => `<span class="badge offline">${esc(n.name)}</span>`).join(' ')}` : ''}
    </div></div>`;
}

// "NAT (internet access)", "VLAN 10 on eno1", or the plain mode of a network.
const netKind = (net) => (net.mode === 'nat' ? 'NAT (internet access)'
  : net.mode === 'bridge' ? `VLAN${net.vlan ? ' ' + esc(net.vlan) : ''}${net.trunk ? ' on ' + esc(net.trunk) : net.vlan ? '' : ' (bridge)'}` : esc(net.mode));

// The physical server a node runs on, from the Hardware section: its health and power, and a way to link or unlink it.
function nodeHardware(n) {
  const list = hw.list || [];
  const server = list.find((s) => s.node === n.name);
  const free = list.filter((s) => !s.node || s.node === n.name);
  return `<div class="nd-sec"><div class="nd-sec-title">Physical server <span class="muted">the hardware this node runs on</span></div>
    ${server ? `<div class="nd-row"><div><button class="link" data-act="hw-goto" data-name="${esc(server.name)}"><strong>${esc(server.name)}</strong></button>
        <span class="muted">${esc([server.model, server.service_tag].filter(Boolean).join(' · '))}</span></div>
      <span>${server.online ? `${hwHealth(server.health)} ${hwPowerBadge(server.power)}` : '<span class="badge offline">controller not reachable</span>'}</span></div>` : ''}
    ${can('hardware.manage') ? `<select data-node-hardware="${esc(n.name)}" aria-label="Physical server of ${esc(n.name)}">
        <option value="">${server ? 'Unlink from this server' : 'Not linked: choose its server from Hardware'}</option>
        ${free.map((s) => `<option value="${esc(s.name)}" ${server && s.name === server.name ? 'selected' : ''}>${esc(s.name)} (${esc(s.model)})</option>`).join('')}</select>`
      : server ? '' : '<span class="muted">Not linked to a server in Hardware.</span>'}</div>`;
}

// A network of the node as a small chip: what kind it is, and its details on hover.
function nodeNetChip(net) {
  const kind = net.mode === 'nat' ? 'NAT' : net.vlan != null ? `VLAN ${net.vlan}` : net.mode === 'bridge' ? 'Bridge' : net.mode;
  const detail = net.mode === 'nat' ? `${net.name}: private network of this node with internet access through it${net.subnet ? ' (' + net.subnet.replace('/255.255.255.0', '/24') + ')' : ''}`
    : net.vlan != null ? `${net.name}: VLAN ${net.vlan}${net.uplink ? ' on ' + net.uplink : ''}${net.trunk ? ', trunk ' + net.trunk : ''}, bridge ${net.bridge}`
      : `${net.name}: ${net.mode}${net.bridge ? ', bridge ' + net.bridge : ''}`;
  return `<span class="chip ${net.mode === 'nat' ? 'nat' : 'vlan'} ${net.active ? '' : 'off'}" title="${esc(detail + (net.active ? '' : ' (inactive)'))}">
    <b>${esc(kind)}</b>${esc(net.name) !== esc(kind).toLowerCase().replace(' ', '') ? ` ${esc(net.name)}` : ''}</span>`;
}

function renderNodes() {
  $('#view-title').textContent = 'Nodes';
  $('#view-actions').innerHTML = '<button data-act="topo-open">View network diagram</button><button class="primary" data-act="add-node">Add node</button>';
  if (!state.nodes.length) {
    $('#view').innerHTML = '<div class="panel empty">No nodes yet. A node is a server with KVM that runs your instances.<br><button class="primary" data-act="add-node">Add your first node</button></div>';
    return;
  }
  const online = state.nodes.filter((n) => n.online);
  const sum = (key) => online.reduce((total, n) => total + (n[key] || 0), 0);
  const memUsed = online.reduce((t, n) => t + (n.mem_total_mb - n.mem_free_mb), 0);
  // networks of nodes not fetched yet (the page opened before the node list arrived, or a node was just added)
  if (!state.nodeNetsLoading && online.some((n) => !state.networks[n.name])) {
    state.nodeNetsLoading = true;
    Promise.all(online.filter((n) => !state.networks[n.name]).map((n) => api('/networks?node=' + encodeURIComponent(n.name))
      .then((nets) => { state.networks[n.name] = nets; }).catch(() => { state.networks[n.name] = []; })))
      .finally(() => { state.nodeNetsLoading = false; if (state.view === 'nodes') render(); });
  }
  const tiles = `<div class="tiles nd-tiles">
    <div class="panel tile"><span class="muted">Nodes online</span><strong>${online.length} <small class="muted">of ${state.nodes.length}</small></strong></div>
    <div class="panel tile"><span class="muted">Instances running</span><strong>${sum('vms_running')} <small class="muted">of ${sum('vms_total')}</small></strong></div>
    <div class="panel tile"><span class="muted">vCPUs given to running instances</span><strong>${sum('vcpus_allocated')} <small class="muted">of ${sum('cpus')} cores</small></strong></div>
    <div class="panel tile"><span class="muted">Memory in use on the nodes</span><strong>${gb(memUsed)} <small class="muted">of ${gb(sum('mem_total_mb'))} GB</small></strong></div>
  </div>`;
  state.nodeOpen = state.nodeOpen || new Set();
  // a usage cell of the table: the numbers, a thin bar, and what they mean on hover
  const use = (label, value, of, unit, words, warnAt = 85, extra = '') => {
    const pct = of ? Math.min(100, Math.round((value / of) * 100)) : 0;
    return `<td class="nt-use" data-label="${label}" title="${esc(words)}"><span class="nt-num"><b>${value}</b> / ${of} ${unit}${extra}</span>
      <div class="meter-track"><div class="meter-fill ${pct > warnAt ? 'high' : ''}" style="width:${pct}%"></div></div></td>`;
  };
  const row = (n) => {
    const open = state.nodeOpen.has(n.name);
    const nets = state.networks[n.name];
    const vlanCount = (nets || []).filter((x) => x.vlan != null).length;
    const id = `data-name="${esc(n.name)}"`;
    const memUsedGb = Number(gb(n.mem_total_mb - n.mem_free_mb)), memTotalGb = Number(gb(n.mem_total_mb));
    const cells = n.online ? `
      ${use('Instances', n.vms_running, n.vms_total, 'running', n.vms_total ? `${n.vms_running} of ${n.vms_total} instances are running` : 'No instances yet', 101)}
      ${use('vCPUs', n.vcpus_allocated, n.cpus, 'cores', n.vcpus_allocated > n.cpus
        ? `Running instances have ${n.vcpus_allocated} vCPUs on ${n.cpus} cores: more than the cores, so they share them`
        : `Running instances use ${n.vcpus_allocated} of the ${n.cpus} CPU cores`, 85, n.vcpus_allocated > n.cpus ? ' <span class="nt-tag warn">shared</span>' : '')}
      ${use('Memory', memUsedGb, memTotalGb, 'GB', `${memUsedGb} GB of ${memTotalGb} GB memory is in use; ${gb(n.mem_free_mb)} GB free`)}
      ${n.disk_total_gb ? use('Storage', n.disk_total_gb - n.disk_free_gb, n.disk_total_gb, 'GB', `${n.disk_free_gb} GB of ${n.disk_total_gb} GB is free in the default storage`).replace('<td class="nt-use"', '<td class="nt-use nt-opt"') : '<td class="nt-opt muted">-</td>'}
      <td class="nt-opt" data-label="Networks">${nets ? `<span class="nt-nets">${vlanCount} VLAN${vlanCount === 1 ? '' : 's'}</span><span class="muted"> of ${nets.length}</span>` : '<span class="muted">...</span>'}</td>`
      : `<td colspan="5" class="nt-down">${esc(n.error || 'The portal cannot reach this node.')}</td>`;
    return `<tr class="nt-row clickable ${open ? 'open' : ''} ${n.online ? '' : 'off'}" data-act="node-toggle" ${id}>
        <td class="nt-caret"><button class="nt-toggle" data-act="node-toggle" ${id} aria-expanded="${open}" aria-label="Details of ${esc(n.name)}"><span aria-hidden="true">›</span></button></td>
        <td class="nt-node"><span class="nt-name"><span class="nd-dot ${n.online ? 'on' : 'off'}"></span><strong>${esc(n.name)}</strong>${n.local ? '<span class="nt-tag">controller</span>' : ''}${n.online ? '' : '<span class="nt-tag bad">offline</span>'}</span>
          ${n.host ? `<span class="muted mono nt-host">${esc(n.host)}</span>` : ''}</td>
        <td class="nt-region">${esc(n.region)}</td>${cells}
</tr>
      <tr class="nt-detail" data-detail="${esc(n.name)}" ${open ? '' : 'hidden'}><td colspan="8">${nodeDetails(n)}</td></tr>`;
  };
  $('#view').innerHTML = tiles + `<p class="muted nt-hint">Click a node to see its instances, networks, GPUs and physical server.</p>
    <div class="panel table-wrap"><table class="nt">
    <thead><tr><th class="nt-caret"><span class="sr-only">Details</span></th><th>Node</th><th>Region</th><th>Instances</th><th>vCPUs</th><th>Memory</th><th class="nt-opt">Storage</th><th class="nt-opt">Networks</th></tr></thead>
    <tbody>${state.nodes.map(row).join('')}</tbody></table></div>`;
}

// What opens under a node's row: its facts, instances, networks, GPUs, physical server and actions.
function nodeDetails(n) {
  const vms = (state.allVms || []).filter((v) => v.node === n.name).sort((a, b) => (a.state === 'running' ? 0 : 1) - (b.state === 'running' ? 0 : 1) || a.name.localeCompare(b.name));
  const nets = state.networks[n.name];
  const vlanCount = (nets || []).filter((x) => x.vlan != null).length;
  const facts = `<div class="nd-facts">
      ${n.host ? `<span title="The portal manages this node over SSH at this address"><span class="muted">Address</span> <span class="mono">${esc(n.host)}</span></span>` : ''}
      <span><span class="muted">Region</span> ${esc(n.region)}</span>
      ${n.online ? `<span><span class="muted">Runs</span> ${esc(n.hypervisor)}</span>` : ''}
      ${n.online ? `<span><span class="muted">Memory</span> ${gb(n.mem_free_mb)} GB free of ${gb(n.mem_total_mb)} GB</span>` : ''}
      ${n.disk_total_gb ? `<span><span class="muted">Storage</span> ${n.disk_free_gb} GB free of ${n.disk_total_gb} GB</span>` : ''}
      ${n.created ? `<span><span class="muted">Added</span> ${esc(n.created)}${n.created_by ? ' by ' + esc(n.created_by) : ''}</span>` : ''}</div>`;
  if (!n.online) {
    return `<div class="nt-panel">${facts}
      <div class="nd-problem"><strong>The portal cannot reach this node.</strong><br>${esc(n.error || 'No answer.')}<br>
        <span class="muted">Check that the server is switched on and that SSH${n.host ? ' to ' + esc(n.host) : ''} works from the portal.</span></div>
      ${nodeFooter(n)}</div>`;
  }
  const vmChips = vms.map((v) => `<button class="chip vm ${v.state === 'running' ? 'run' : ''}" data-act="detail" data-node="${esc(v.node)}" data-name="${esc(v.name)}"
      title="${esc(`${v.name}: ${v.state}${v.nics.flatMap((x) => x.ips).length ? ', ' + v.nics.flatMap((x) => x.ips).join(', ') : ''}. Click to open.`)}"><span class="nd-dot ${v.state === 'running' ? 'on' : 'off'}"></span>${esc(v.name)}</button>`).join('');
  const gpus = (n.gpus || []).map((g) => `<span class="chip ${g.used_by ? '' : g.ready ? 'vlan' : 'off'}" title="${esc(g.address)}"><b>GPU</b> ${esc(g.name)} · ${g.used_by ? 'used by ' + esc(g.used_by) : g.ready ? 'available' : 'passthrough off'}</span>`).join('');
  return `<div class="nt-panel">${facts}
    <div class="nt-secs">
      <div class="nd-sec"><div class="nd-sec-title">Instances <span class="muted">${vms.length ? `${vms.length}; click one to open it` : ''}</span></div>
        <div class="chips">${vmChips || '<span class="muted">None yet. Launch one from Instances.</span>'}</div></div>
      <div class="nd-sec"><div class="nd-sec-title">Networks <span class="muted">${nets ? `${vlanCount} VLAN${vlanCount === 1 ? '' : 's'}, ${nets.length} in all; hover for details` : ''}</span></div>
        <div class="chips">${nets ? nets.map(nodeNetChip).join('') || '<span class="muted">No networks found.</span>' : '<span class="muted">Loading...</span>'}</div></div>
      ${gpus ? `<div class="nd-sec"><div class="nd-sec-title">GPUs</div><div class="chips">${gpus}</div></div>` : ''}
      ${can('hardware.view') ? nodeHardware(n) : ''}
    </div>
    ${nodeFooter(n)}</div>`;
}

// The bottom of a node card: its region, and what can be done with it.
function nodeFooter(n) {
  return `<div class="nd-foot">
    <label class="nd-region"><span class="muted">Region</span>
      <select data-node-region="${esc(n.name)}" aria-label="Region of ${esc(n.name)}">${(state.regions || []).map((r) => `<option ${r.name === n.region ? 'selected' : ''}>${esc(r.name)}</option>`).join('')}</select></label>
    <span class="nd-actions">
      <button class="small" data-act="topo-open" data-name="${esc(n.name)}" title="Show this node in the network diagram">Diagram</button>
      <button class="small" data-act="hw-node-history" data-name="${esc(n.name)}" title="Charts of this node's load over time">History</button>
      <button class="small" data-act="net-goto" title="Add VLANs and manage IP pools">Networks</button>
      ${n.local ? '' : `<button class="small danger" data-act="remove-node" data-name="${esc(n.name)}" title="Stop managing this node in the portal. Its instances keep running.">Remove</button>`}
    </span></div>`;
}

function renderNetworks() {
  $('#view-title').textContent = 'Networks and IP pools';
  $('#view-actions').innerHTML = '';
  const kind = (net) => `${netKind(net)}${net.mode === 'bridge' && net.uplink ? `<br><span class="muted mono">${esc(net.uplink)}</span>` : ''}`;
  const poolCell = (node, net) => {
    const pool = poolFor(node.name, net.name);
    const id = `data-node="${esc(node.name)}" data-name="${esc(net.name)}"`;
    if (net.dhcp) return '<span class="muted">Addresses are automatic</span>';
    if (!pool) return `<button class="small" data-act="pool-open" ${id}>Create IP pool</button>`;
    return `<span class="mono">${esc(pool.start)} - ${esc(pool.end)}</span><br><span class="muted">${pool.used} used, ${pool.total - pool.used} free</span>
      &nbsp;<button class="small" data-act="pool-open" ${id}>Manage</button>`;
  };
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">An IP pool is a range of addresses on a VLAN that the portal hands out to instances. A pool belongs to a region: every node of the region shares it.</p>`
    + state.nodes.filter((n) => n.online).map((node) => {
      const nets = state.networks[node.name] || [];
      return `<div class="node-head"><h3>${esc(node.name)} <span class="muted">(region ${esc(node.region)})</span></h3>
          <button class="small" data-act="net-open" data-node="${esc(node.name)}">Add VLAN</button></div><div class="panel table-wrap"><table>
        <thead><tr><th>Network</th>${regionHead()}<th>Type</th><th>Status</th><th>IP pool</th><th>Attached instances</th><th></th></tr></thead>
        <tbody>${nets.map((net) => {
          const attached = (state.allVms || []).filter((v) => v.node === node.name && v.nics.some((n) => n.network === net.name)).map((v) => v.name);
          return `<tr>
          <td><span class="name">${esc(net.name)}</span><br><span class="muted mono">${esc(net.subnet || net.bridge)}</span></td>${regionCells(node)}<td>${kind(net)}</td>
          <td><span class="badge ${net.active ? 'active' : ''}">${net.active ? 'active' : 'inactive'}</span></td>
          <td>${poolCell(node, net)}</td>
          <td>${esc(attached.join(', ') || '-')}</td>
          <td class="actions">${net.mode === 'bridge' ? `<button class="small danger" data-act="net-remove" data-node="${esc(node.name)}" data-name="${esc(net.name)}" ${attached.length ? 'disabled title="Instances are attached"' : ''}>Remove</button>` : ''}</td>
        </tr>`; }).join('') || '<tr><td colspan="8" class="muted">Loading...</td></tr>'}</tbody></table></div>`;
    }).join('');
}

function showPool(nodeName, network) {
  const region = regionOf(nodeName);
  const pool = poolFor(nodeName, network);
  store.pool = pool ? { ...pool } : { region, network, cidr: '', start: '', end: '', gateway: '', dns: '' };
  const field = (label, bind, hint) => `<label class="field"><span>${label}</span><input data-bind="pool.${bind}" value="${esc(store.pool[bind])}" placeholder="${hint}" autocomplete="off" spellcheck="false"></label>`;
  openDrawer(`IP pool for ${network} (${region})`, `
    <div class="row">${field('Subnet', 'cidr', '10.10.10.0/24')}</div>
    <div class="row">${field('First address', 'start', '10.10.10.20')}${field('Last address', 'end', '10.10.10.200')}</div>
    <div class="row">${field('Gateway (optional)', 'gateway', '10.10.10.1')}${field('DNS server (optional)', 'dns', '8.8.8.8')}</div>
    <p class="hint">The gateway is given only to instances that have no NAT interface, so it never competes with their internet route.</p>
    <span class="error" id="pool-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="pool-save">${pool ? 'Save pool' : 'Create pool'}</button>
      ${pool ? '<button class="danger" data-act="pool-delete">Delete pool</button>' : ''}</div>
    ${pool ? `<h3>Addresses in use (${pool.used} of ${pool.total}${pool.next ? ', next free ' + esc(pool.next) : ', none free'})</h3>
      <div class="panel table-wrap"><table><thead><tr><th>Address</th><th>Instance</th><th>Node</th><th>How</th></tr></thead><tbody>
      ${pool.addresses.map((a) => `<tr><td class="mono">${esc(a.ip)}</td><td>${esc(a.vm)}</td><td>${esc(a.node)}</td><td>${a.source === 'allocated' ? 'Given by the portal' : 'Seen on the instance'}</td></tr>`).join('')
        || '<tr><td colspan="4" class="muted">No address is in use.</td></tr>'}</tbody></table></div>` : ''}`);
}

function renderGroups() {
  $('#view-title').textContent = 'Firewall groups';
  $('#view-actions').innerHTML = '<button class="primary" data-act="group-open">Create firewall group</button>';
  const groups = state.groups;
  const describe = (rule) => (rule.protocol === 'icmp' ? 'Ping' : rule.protocol === 'all' ? 'All traffic'
    : `${rule.protocol.toUpperCase()} ${rule.port_from}${rule.port_to !== rule.port_from ? '-' + rule.port_to : ''}`) + (rule.source === '0.0.0.0/0' ? '' : ` from ${rule.source}`);
  const both = (rules, direction) => esc(rules.filter((r) => (r.direction || 'in') === direction).map(describe).join(', ') || 'Nothing')
    .replace(/ from /g, direction === 'out' ? ' to ' : ' from ');
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">A firewall group is a named set of inbound and outbound rules you can apply to many instances. Changing a group updates every instance that uses it immediately.</p>
    <div class="panel table-wrap"><table><thead><tr><th>Group</th><th>Allows inbound</th><th>Allows outbound</th><th>Applied to</th><th></th></tr></thead>
    <tbody>${!groups ? '<tr><td colspan="5" class="muted">Loading...</td></tr>' : groups.map((g) => `<tr>
      <td><span class="name">${esc(g.name)}</span><br><span class="muted">${esc(g.description)}</span></td>
      <td>${both(g.rules, 'in')}</td><td>${both(g.rules, 'out')}</td>
      <td>${esc(g.used_by.map((u) => { const node = u.split(' @ ')[1]; return `${u} (${regionOf(node)})`; }).join(', ') || '-')}</td>
      <td class="actions"><button class="small" data-act="group-open" data-name="${esc(g.name)}">Edit</button>
        <button class="small danger" data-act="group-delete" data-name="${esc(g.name)}">Delete</button></td>
    </tr>`).join('') || '<tr><td colspan="5" class="muted">No firewall groups yet.</td></tr>'}</tbody></table></div>`;
}

function showGroup(name) {
  const group = (state.groups || []).find((g) => g.name === name);
  store.grp = group ? { name: group.name, description: group.description, rules: rulesFromApi(group.rules, 'in'), outRules: rulesFromApi(group.rules, 'out'), isNew: false }
                    : { name: '', description: '', rules: defaultRules('linux'), outRules: defaultOutRules(), isNew: true };
  const users = group ? (group.used_by || []).length : 0;
  openDrawer(group ? `Firewall group ${name}` : 'Create firewall group', `
    <div class="row"><label class="field"><span>Name</span><input data-bind="grp.name" value="${esc(store.grp.name)}" placeholder="web-servers" maxlength="30" autocomplete="off" ${group ? 'disabled' : ''}></label>
      <label class="field"><span>Description</span><input data-bind="grp.description" value="${esc(store.grp.description)}" autocomplete="off"></label></div>
    ${users ? `<p class="hint">Saving changes the firewall of the ${users} instance${users === 1 ? '' : 's'} that use${users === 1 ? 's' : ''} this group at once.</p>` : ''}
    <h3>Inbound rules <span class="muted">who may connect to the instance</span></h3>
    <div id="grp-rules">${rulesEditor('grp', 'rules', store.grp.rules)}</div>
    <h3>Outbound rules <span class="muted">where the instance may connect to</span></h3>
    <div id="grp-outRules">${rulesEditor('grp', 'outRules', store.grp.outRules)}</div>
    <span class="error" id="grp-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="group-save">${group ? 'Save group' : 'Create group'}</button><button data-act="close">Cancel</button></div>`);
}

function renderDirectories() {
  $('#view-title').textContent = 'Active Directory';
  $('#view-actions').innerHTML = '<button class="primary" data-act="directory-open">Add a domain</button>';
  const dirs = state.directories;
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">An Active Directory domain you add here can be chosen when a Windows instance is launched. The instance then uses the domain's name servers, joins the domain while it is set up, and the users of the domain sign in. No local users are created on it.</p>
    <div class="panel table-wrap"><table><thead><tr><th>Name</th><th>Domain</th><th>Name servers</th><th>Join account</th><th>May sign in</th><th>Added</th><th></th></tr></thead>
    <tbody>${!dirs ? '<tr><td colspan="7" class="muted">Loading...</td></tr>' : dirs.map((d) => `<tr>
      <td><span class="name">${esc(d.name)}</span><br><span class="muted">${esc(d.description)}</span></td>
      <td>${esc(d.domain)}${d.ou ? `<br><span class="muted">${esc(d.ou)}</span>` : ''}</td>
      <td class="mono">${d.dns.map((ip, i) => `${esc(ip)} <span class="muted">${i ? 'backup' : 'primary'}</span>`).join('<br>')}</td>
      <td>${esc(d.join_user || '')}</td>
      <td class="wrap">${esc(d.login_groups.join(', ') || '-')}${d.admin_groups.length ? `<br><span class="muted">Administrators: ${esc(d.admin_groups.join(', '))}</span>` : ''}</td>
      <td class="nowrap">${made(d)}</td>
      <td class="actions"><button class="small" data-act="directory-check" data-name="${esc(d.name)}">Check</button>
        <button class="small" data-act="directory-open" data-name="${esc(d.name)}">Edit</button>
        <button class="small danger" data-act="directory-delete" data-name="${esc(d.name)}">Delete</button></td>
    </tr>`).join('') || '<tr><td colspan="7" class="muted">No domain yet. Add one to let Windows instances join it.</td></tr>'}</tbody></table></div>`;
}

function showDirectory(name) {
  const d = (state.directories || []).find((x) => x.name === name);
  store.dir = d ? { name: d.name, description: d.description, domain: d.domain, dns1: d.dns[0] || '', dns2: d.dns[1] || '', dns3: d.dns.slice(2).join(', '), user: d.join_user || '', password: '',
                    ou: d.ou || '', login: d.login_groups.join(', '), admins: d.admin_groups.join(', '), isNew: false }
    : { name: '', description: '', domain: '', dns1: '', dns2: '', dns3: '', user: '', password: '', ou: '', login: 'Domain Users', admins: '', isNew: true };
  const s = store.dir;
  const field = (label, bind, hint, extra = '') => `<label class="field"><span>${label}</span><input data-bind="dir.${bind}" value="${esc(s[bind])}" autocomplete="off" spellcheck="false" autocapitalize="none" ${extra}>${hint ? `<div class="hint">${hint}</div>` : ''}</label>`;
  openDrawer(d ? `Active Directory domain ${name}` : 'Add an Active Directory domain', `
    <div class="row">${field('Name in the portal', 'name', 'Lowercase letters, digits and dashes.', `placeholder="corp" maxlength="30" ${d ? 'disabled' : ''}`)}
      ${field('Description', 'description', '', 'placeholder="Head office domain"')}</div>
    ${field('Domain', 'domain', 'The full name of the domain.', 'placeholder="corp.example.com"')}
    <h3>Name servers</h3>
    <div class="row">${field('Primary name server', 'dns1', 'Usually a domain controller.', 'placeholder="10.10.10.5"')}
      ${field('Backup name server', 'dns2', 'Used when the primary one does not answer.', 'placeholder="10.10.10.6"')}</div>
    ${field('Further backups (optional)', 'dns3', 'Up to two more, separated by commas.', '')}
    <h3>Account that joins computers to the domain</h3>
    <div class="row">${field('Join account', 'user', 'A domain account, such as svc-join.', 'placeholder="svc-join"')}
      ${field('Password', 'password', d ? 'Leave empty to keep the saved password.' : '', 'type="password" autocomplete="new-password"')}</div>
    <p class="hint">Use an account made only for this, with the right to join computers and nothing else. The portal keeps its password in its own data folder, never shows it again, and hands it to an instance only while that instance is set up.</p>
    ${field('Organisational unit for new computers (optional)', 'ou', 'Empty: the domain puts them in its default place (Computers).', 'placeholder="OU=Servers,DC=corp,DC=example,DC=com"')}
    <h3>Who may sign in to the instances</h3>
    ${field('Domain groups that may sign in with Remote Desktop', 'login', 'Separate several with commas. Empty: administrators only.', 'placeholder="Domain Users"')}
    ${field('Domain groups that are administrators of the instance', 'admins', 'Domain Admins always are. Separate several with commas.', 'placeholder="Server Admins"')}
    <span class="error" id="dir-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="directory-save">${d ? 'Save' : 'Add domain'}</button><button data-act="close">Cancel</button></div>`);
}

async function showDirectoryCheck(name) {
  openDrawer(`Check ${name}`, '<p class="muted">Trying the name servers from every node...</p>');
  try {
    const results = await api(`/directories/${encodeURIComponent(name)}/check`, { method: 'POST' });
    openDrawer(`Check ${name}`, `<p class="muted" style="margin-top:0">Whether each node reaches what a domain join needs on the name servers. An instance on a VLAN uses that VLAN's route, so treat this as a first check.</p>
      <div class="panel table-wrap"><table><thead><tr><th>Node</th><th>Name server</th><th>Reachable</th></tr></thead><tbody>
      ${results.map((r) => (r.error ? `<tr><td>${esc(r.node)}</td><td colspan="2" class="muted">${esc(r.error)}</td></tr>`
        : r.servers.map((srv) => `<tr><td>${esc(r.node)}</td><td class="mono">${esc(srv.ip)}</td>
          <td>${srv.ports.map((p) => `<span class="badge ${p.open ? 'online' : 'offline'}">${esc(p.service)} ${p.port}: ${p.open ? 'yes' : 'no'}</span>`).join(' ')}</td></tr>`).join(''))).join('')
        || '<tr><td colspan="3" class="muted">There are no nodes.</td></tr>'}</tbody></table></div>
      <div class="toolbar"><button data-act="close">Close</button></div>`);
  } catch (err) { openDrawer(`Check ${name}`, `<p class="error">${esc(err.message)}</p><div class="toolbar"><button data-act="close">Close</button></div>`); }
}

function renderRegions() {
  $('#view-title').textContent = 'Regions';
  $('#view-actions').innerHTML = '<button data-act="regions-map">Show on the map</button><button class="primary" data-act="region-open">Create region</button>';
  const regions = state.regions || [];
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">A region groups the nodes of one site. Nodes in a region share its VLANs and IP pools. Move a node to another region on the Nodes page. A region with a location is drawn on the network map.</p>
    <div class="panel table-wrap"><table><thead><tr><th>Region</th><th>Location</th><th>Nodes</th><th>Instances</th><th>Created</th><th></th></tr></thead>
    <tbody>${regions.map((r) => `<tr>
      <td><span class="name">${esc(r.name)}</span><br><span class="muted">${esc(r.description)}</span></td>
      <td>${rmapPlaced(r) ? `${esc(r.place || 'On the map')}<br><span class="muted mono">${r.lat}, ${r.lon}</span>` : '<span class="muted">Not set</span>'}</td>
      <td>${esc(r.nodes.join(', ') || '-')}</td>
      <td>${(state.allVms || []).filter((v) => v.region === r.name).length}</td><td class="nowrap">${made(r)}</td>
      <td class="actions"><button class="small" data-act="region-view" data-name="${esc(r.name)}">View</button>
        <button class="small" data-act="region-edit" data-name="${esc(r.name)}">${rmapPlaced(r) ? 'Edit location' : 'Set location'}</button>
        ${r.name === 'default' ? '' : `<button class="small danger" data-act="region-delete" data-name="${esc(r.name)}" ${r.nodes.length ? 'disabled' : ''}>Delete</button>`}</td>
    </tr>`).join('')}</tbody></table></div>`;
}

async function loadNodeImages() {
  state.nodeImages = state.nodeImages || {};
  for (const node of state.nodes.filter((n) => n.online)) {
    try { state.nodeImages[node.name] = await api('/images?node=' + encodeURIComponent(node.name)); } catch (err) { /* shown as loading */ }
  }
  if (state.view === 'images') render();
}

// With "All regions" (or "All nodes") picked in the header, each row of a per-node table says where it belongs.
const regionHead = () => `${state.region ? '' : '<th>Region</th>'}${state.node ? '' : '<th>Node</th>'}`;
const regionCells = (node) => `${state.region ? '' : `<td>${esc(node.region)}</td>`}${state.node ? '' : `<td>${esc(node.name)}</td>`}`;
const imageType = (i) => (!i.custom ? 'built-in' : i.kind === 'iso' ? 'ISO installer' : i.external ? 'registered' : i.uploaded ? 'uploaded' : 'custom');
function renderImages() {
  $('#view-title').textContent = 'Images';
  $('#view-actions').innerHTML = '<button class="primary" data-act="image-open">Add image or ISO</button>';
  const perNode = state.nodeImages || {};
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">An image is what a new instance starts from. Add your own disk images and ISO installers from a web address, from your computer,
      or from a file that already lies in a storage. To turn an instance into an image, choose "Create image" in its panel.</p>`
    + state.nodes.filter((n) => n.online).map((node) => {
      const images = perNode[node.name];
      return `<h3>${esc(node.name)} <span class="muted">(region ${esc(node.region)})</span></h3><div class="panel table-wrap"><table>
        <thead><tr><th>Image</th>${regionHead()}<th>Type</th><th>Operating system</th><th>Storage</th><th>Path on the node</th><th>File size</th><th>Smallest disk</th><th>Created from</th><th>Created</th><th></th></tr></thead>
        <tbody>${images ? images.map((i) => `<tr>
          <td class="name">${imageLogo(i, 22)}${esc(i.label)}</td>${regionCells(node)}
          <td><span class="badge ${i.custom ? 'active' : ''}">${imageType(i)}</span></td>
          <td class="nowrap">${i.custom ? `${osLogo(i.os_icon || osKey(i.base_label, i.family === 'windows' ? 'windows' : 'linux'), 18)}${esc(i.os_label || i.base_label)}` : esc(i.os + ' ' + i.version)}</td>
          <td>${esc(i.storage || '-')}</td>
          <td class="mono wrap">${esc(i.path || '-')}${!i.custom && i.downloaded === false ? '<br><span class="muted">not downloaded yet; fetched at the first launch</span>' : ''}</td>
          <td>${Number(i.size_mb) ? `${Number(i.size_mb).toLocaleString()} MB` : '-'}</td>
          <td>${esc(i.min_disk_gb)} GB</td>
          <td class="wrap">${esc(i.source || '-')}</td><td class="nowrap">${i.custom ? made(i) : '<span class="muted">built-in</span>'}</td>
          <td class="actions">${i.custom ? `<button class="small danger" data-act="image-delete" data-node="${esc(node.name)}" data-name="${esc(i.label)}">Delete</button>` : ''}</td>
        </tr>`).join('') : '<tr><td colspan="12" class="muted">Loading...</td></tr>'}</tbody></table></div>`;
    }).join('');
}

// The "Add image or ISO" form. "preset" fills it for a file picked on the Storage page.
// A dropdown that shows a small mark in front of every name, which a plain <select> cannot do. It keeps its value in a
// hidden input that carries the same data-bind (and data-redraw) the <select> it replaces would: picking a name fires
// "change" on that input, so the rest of the page treats it like a select. items: [{ value, label, icon (HTML), group }].
function iconSelect(bind, items, chosen, attrs = '', label = '') {
  const current = items.find((i) => i.value === chosen) || items[0] || { value: '', label: '', icon: '' };
  const option = (i) => `<button type="button" role="option" aria-selected="${i.value === current.value}" class="isel-opt${i.value === current.value ? ' on' : ''}" data-act="isel-pick" data-value="${esc(i.value)}">${i.icon}<bdi>${esc(i.label)}</bdi></button>`;
  const groups = [...new Set(items.map((i) => i.group || ''))];
  return `<div class="isel"><input type="hidden" data-bind="${bind}" value="${esc(current.value)}" ${attrs}>
    <button type="button" class="isel-btn" data-act="isel-toggle" aria-haspopup="listbox" aria-expanded="false" aria-label="${esc(label)}: ${esc(current.label)}">${current.icon}<bdi>${esc(current.label)}</bdi><i class="isel-caret" aria-hidden="true"></i></button>
    <div class="isel-list" role="listbox" aria-label="${esc(label)}" hidden>${items.length > 12 ? '<input class="isel-filter" placeholder="Type to find a name..." aria-label="Find in the list" autocomplete="off" spellcheck="false">' : ''}
      ${groups.map((g) => `<div class="isel-set">${g ? `<div class="isel-group">${esc(g)}</div>` : ''}${items.filter((i) => (i.group || '') === g).map(option).join('')}</div>`).join('')}</div></div>`;
}
function closeIconSelects() {
  document.querySelectorAll('.isel-list:not([hidden])').forEach((list) => { list.hidden = true; list.parentElement.querySelector('.isel-btn').setAttribute('aria-expanded', 'false'); });
}
function iconSelectAction(act, el) {
  const box = el.closest('.isel'), list = box.querySelector('.isel-list');
  if (act === 'isel-toggle') {
    const open = list.hidden;
    closeIconSelects();
    if (open) { list.hidden = false; el.setAttribute('aria-expanded', 'true'); (list.querySelector('.isel-filter') || list.querySelector('.isel-opt.on') || list.querySelector('.isel-opt')).focus(); }
    return;
  }
  const input = box.querySelector('input[type="hidden"]');
  closeIconSelects();
  if (input.value !== el.dataset.value) { input.value = el.dataset.value; input.dispatchEvent(new Event('change', { bubbles: true })); } else box.querySelector('.isel-btn').focus();
}
document.addEventListener('click', (event) => { if (!event.target.closest || !event.target.closest('.isel')) closeIconSelects(); });
document.addEventListener('input', (event) => {      // typing in the list's own box narrows the names
  if (!event.target.classList || !event.target.classList.contains('isel-filter')) return;
  const words = event.target.value.trim().toLowerCase();
  event.target.closest('.isel-list').querySelectorAll('.isel-set').forEach((set) => {
    let shown = 0;
    set.querySelectorAll('.isel-opt').forEach((opt) => { opt.hidden = !!words && !opt.textContent.toLowerCase().includes(words); if (!opt.hidden) shown++; });
    set.hidden = !shown;
  });
});
document.addEventListener('keydown', (event) => {
  const list = document.querySelector('.isel-list:not([hidden])');
  if (!list) return;
  if (event.key === 'Escape') { event.stopImmediatePropagation(); const button = list.parentElement.querySelector('.isel-btn'); closeIconSelects(); button.focus(); return; }      // closes the list, not the form behind it
  if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
  event.preventDefault();
  const options = [...list.querySelectorAll('.isel-opt')].filter((opt) => !opt.hidden && !opt.closest('.isel-set').hidden);
  const at = options.indexOf(document.activeElement);
  const next = options[event.key === 'ArrowDown' ? Math.min(options.length - 1, at + 1) : Math.max(0, at - 1)];
  if (next) next.focus();
}, true);

// The operating systems an image can be marked as: "Custom image" first, then the others in their groups.
const osTypeItems = () => (state.osTypes || []).map((t) => ({ value: t.id, label: t.label, group: t.group, icon: osLogo(t.icon, 18) }));
async function showImageForm(preset = {}) {
  const node = preset.node || (state.nodes.find((n) => n.online) || {}).name;
  if (!node) { toast('No node is online.', true); return; }
  if (!state.images || !state.images.length) { try { state.images = await api('/images'); } catch (err) { state.images = []; } }
  if (!state.osTypes) { try { state.osTypes = await api('/os-types'); } catch (err) { state.osTypes = [{ id: 'custom', label: 'Custom image', group: '', icon: 'custom', family: 'linux' }]; } }
  await loadStorage(node);
  const places = ((state.storage || {})[node] || []).filter((p) => p.active && !p.hidden);      // never the hidden standard folder
  const home = places.find((p) => p.holds_downloads) || places.find((p) => p.default) || places[0] || { name: 'default' };
  store.img = { node, storage: preset.storage || home.name, name: '', kind: preset.kind || 'disk', os: 'custom', mode: preset.file ? 'file' : 'url', url: '', file: preset.file || '', busy: '' };
  drawImageForm();
}
function drawImageForm() {
  const img = store.img;
  const pools = (state.storage || {})[img.node] || [];
  const iso = img.kind === 'iso';
  const chosenOs = (state.osTypes || []).find((t) => t.id === img.os) || (state.osTypes || [])[0] || { id: 'custom', label: 'Custom image', icon: 'custom', family: 'linux' };
  openDrawer(img.file ? 'Use a file as an image' : 'Add image or ISO', `
    <div class="row">
      <label class="field"><span>Node</span><select data-bind="img.node" data-img-redraw="node" ${img.file ? 'disabled' : ''}>${state.nodes.filter((n) => n.online).map((n) => `<option ${n.name === img.node ? 'selected' : ''}>${esc(n.name)}</option>`).join('')}</select></label>
      <label class="field"><span>Storage</span><select data-bind="img.storage" ${img.file ? 'disabled' : ''}>${pools.filter((p) => p.active && (!p.hidden || p.name === img.storage)).map((p) => `<option value="${esc(p.name)}" ${p.name === img.storage ? 'selected' : ''}>${esc(p.name)} (${esc(p.path)}, ${p.free_gb} GB free)</option>`).join('')}</select></label>
    </div>
    <label class="field"><span>Image name</span><input data-bind="img.name" value="${esc(img.name)}" placeholder="debian-12" maxlength="30" autocomplete="off" spellcheck="false"><div class="hint">Lowercase letters, digits and dashes.</div></label>
    <div class="row">
      <label class="field"><span>Type</span><select data-bind="img.kind" data-img-redraw ${img.file ? 'disabled' : ''}>
        <option value="disk" ${iso ? '' : 'selected'}>Disk image (qcow2, img, raw)</option><option value="iso" ${iso ? 'selected' : ''}>ISO installer</option></select></label>
      <div class="field"><span>Operating system</span>${iconSelect('img.os', osTypeItems(), img.os, 'data-img-redraw', 'Operating system')}
        <div class="hint">${chosenOs.id === 'custom' ? 'Pick the system to show its mark on the Images and Launch pages.' : `Started as a ${chosenOs.family === 'windows' ? 'Windows' : 'Linux-style'} system.`}</div></div>
    </div>
    <p class="hint">${iso ? 'An instance launched from an ISO starts the installer: you install the system yourself in the console. Nothing is set up automatically.'
      : 'A disk image must be a ready system that configures itself on first start (a "cloud image" with cloud-init for Linux, a Sysprep image for Windows).'}</p>
    ${img.file ? `<p>File in storage: <code>${esc(img.file)}</code>. It stays where it is; the portal only remembers it as an image.</p>` : `
      <h3>Where the file comes from</h3>
      <div class="line-item"><label><input type="radio" name="img-mode" value="url" data-img-mode ${img.mode === 'url' ? 'checked' : ''}> A web address (the node downloads it)</label></div>
      <div class="line-item"><label><input type="radio" name="img-mode" value="upload" data-img-mode ${img.mode === 'upload' ? 'checked' : ''}> A file on my computer</label></div>
      ${img.mode === 'url' ? `<label class="field"><span>Web address</span><input data-bind="img.url" value="${esc(img.url)}" placeholder="https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-genericcloud-amd64.qcow2" autocomplete="off" spellcheck="false">
          <div class="hint">http or https. Compressed files (.xz, .gz, .zip) must be unpacked first.</div></label>`
        : '<label class="field"><span>File</span><input type="file" id="img-file" accept=".iso,.qcow2,.img,.raw"><div class="hint">Keep this page open until the upload has finished.</div></label>'}`}
    <div id="img-progress"></div>
    <span class="error" id="img-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="image-save">${img.file ? 'Use as image' : img.mode === 'url' ? 'Download and add' : 'Upload and add'}</button><button data-act="close">Cancel</button></div>`);
}
async function saveImage(button) {
  syncInputs();
  const img = store.img;
  const fail = (message) => { $('#img-error').textContent = message; button.disabled = false; };
  const spec = { name: img.name.trim(), kind: img.kind, os_type: img.os, storage: img.storage };
  $('#img-error').textContent = '';
  button.disabled = true;
  if (img.mode === 'upload' && !img.file) {
    const file = $('#img-file').files[0];
    if (!file) { fail('Choose a file.'); return; }
    const query = new URLSearchParams({ node: img.node, ...spec }).toString();
    const request = new XMLHttpRequest();                          // fetch cannot report upload progress
    request.open('POST', '/api/uploads/file?' + query);
    request.upload.onprogress = (event) => {
      const pct = event.total ? Math.round((event.loaded / event.total) * 100) : 0;
      if ($('#img-progress')) $('#img-progress').innerHTML = meter(pct < 100 ? 'Uploading' : 'Checking the file on the node', Math.round(event.loaded / 1048576), Math.round(event.total / 1048576), 'MB');
    };
    request.onload = () => {
      let detail = '';
      try { detail = JSON.parse(request.responseText).detail || ''; } catch (err) { /* not JSON */ }
      if (request.status === 200) { toast(`Image ${spec.name} added.`); closeDrawer(); loadNodeImages(); } else if ($('#img-error')) fail(detail || 'The upload failed.');
    };
    request.onerror = () => { if ($('#img-error')) fail('The upload was interrupted.'); };
    request.send(file);
    return;
  }
  try {
    await api('/uploads?node=' + encodeURIComponent(img.node), { method: 'POST', body: { ...spec, url: img.file ? null : img.url.trim(), file: img.file || null } });
    toast(img.file ? `Image ${spec.name} added.` : `Downloading ${spec.name}. Progress is shown at the top of the page.`);
    closeDrawer();
    refresh();
    loadNodeImages();
    if (state.view === 'storage') render();
  } catch (err) { fail(err.message); }
}

// ------------------------------------------------------------- storage ---
function renderStorage() {
  $('#view-title').textContent = 'Storage';
  $('#view-actions').innerHTML = '';
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">A storage is a folder on a node, usually a mounted disk or pool such as <code>/pool-nvme1</code>. Instance disks, images and ISOs live in storages; you choose the storage when you launch an instance.</p>`
    + state.nodes.filter((n) => n.online).map((node) => `<div class="node-head"><h3>${esc(node.name)} <span class="muted">(region ${esc(node.region)})</span></h3>
        <button class="small" data-act="storage-open" data-node="${esc(node.name)}">Add storage</button></div>
      <div class="panel table-wrap"><table><thead><tr><th>Storage</th>${regionHead()}<th>Folders on the node</th><th>Used for</th><th>Used</th><th>Status</th><th></th></tr></thead>
      <tbody>${(node.storage || []).map((s) => `<tr class="${s.hidden ? 'muted' : ''}">
        <td class="name">${esc(s.name)}</td>${regionCells(node)}
        <td><span class="mono">${esc(s.path)}</span> <span class="muted">instance disks</span>${s.images_path && !s.hidden ? `<br><span class="mono">${esc(s.images_path)}</span> <span class="muted">images and ISOs</span>` : ''}</td>
        <td>${s.hidden ? 'Not used for anything new' : [s.default ? 'New instances' : '', s.holds_downloads ? 'Downloaded images' : ''].filter(Boolean).join(', ') || 'When chosen'}</td>
        <td style="min-width:220px">${s.active ? meter('', s.total_gb - s.free_gb, s.total_gb, 'GB') : '-'}</td>
        <td><span class="badge ${s.active ? 'active' : ''}">${s.active ? 'active' : 'inactive'}</span></td>
        <td class="actions"><button class="small" data-act="storage-files" data-node="${esc(node.name)}" data-name="${esc(s.name)}" ${s.active ? '' : 'disabled'}>Browse images and ISOs</button>
          ${s.name === 'default' ? '' : `<button class="small danger" data-act="storage-remove" data-node="${esc(node.name)}" data-name="${esc(s.name)}">Remove</button>`}</td>
      </tr>`).join('') || '<tr><td colspan="7" class="muted">No storage found.</td></tr>'}</tbody></table></div>`).join('');
}
async function showStorageFiles(node, name) {
  openDrawer(`Files in ${name} on ${node}`, '<p class="muted">Looking for image and ISO files...</p>');
  let files;
  try { files = await api(`/storage/${encodeURIComponent(node)}/${encodeURIComponent(name)}/files`); } catch (err) { openDrawer(`Files in ${name} on ${node}`, `<p class="error">${esc(err.message)}</p>`); return; }
  openDrawer(`Files in ${name} on ${node}`, `<p class="muted">Disk images (.qcow2, .img, .raw) and ISO files found in this storage, up to two folders deep. "Use as image" makes a file available on the launch page without copying it.</p>
    <div class="table-wrap bordered"><table><thead><tr><th>File</th><th>Size</th><th>Used for</th><th></th></tr></thead><tbody>
    ${files.map((f) => `<tr><td class="mono wrap">${esc(f.file)}</td><td>${f.size_mb.toLocaleString()} MB</td>
      <td>${f.image ? `image ${esc(f.image)}` : f.used_by ? `${f.kind === 'iso' ? 'DVD' : 'disk'} of ${esc(f.used_by)}` : '<span class="muted">-</span>'}</td>
      <td class="actions">${f.image || (f.used_by && f.kind === 'disk') ? '' : `<button class="small" data-act="storage-use" data-node="${esc(node)}" data-name="${esc(name)}" data-id="${esc(f.file)}" data-kind="${f.kind}">Use as image</button>`}</td></tr>`).join('')
      || '<tr><td colspan="4" class="muted">No image or ISO files here.</td></tr>'}</tbody></table></div>`);
}

// ------------------------------------------------------ VLANs on a node ---
async function showNetworkForm(node) {
  let host = { trunks: [], bridges: [] };
  try { host = await api('/host-interfaces?node=' + encodeURIComponent(node)); } catch (err) { toast(err.message, true); }
  const taken = new Set((state.networks[node] || []).map((n) => n.bridge));
  store.net = { node, mode: 'vlan', vlan: '', parent: (host.trunks.find((t) => t.up) || host.trunks[0] || {}).name || '', name: '', bridge: '', host: { trunks: host.trunks, bridges: host.bridges.filter((b) => !taken.has(b)) } };
  drawNetworkForm();
}
function drawNetworkForm() {
  const net = store.net;
  openDrawer(`Add VLAN on ${net.node}`, `
    <div class="line-item"><label><input type="radio" name="net-mode" value="vlan" data-net-mode ${net.mode === 'vlan' ? 'checked' : ''}> Create a VLAN on a network interface of the node</label></div>
    <div class="line-item"><label><input type="radio" name="net-mode" value="bridge" data-net-mode ${net.mode === 'bridge' ? 'checked' : ''}> Use a bridge that already exists on the node</label></div>
    ${net.mode === 'vlan' ? `<div class="row">
        <label class="field"><span>VLAN number</span><input type="number" min="1" max="4094" data-bind="net.vlan" value="${esc(net.vlan)}" placeholder="100"><div class="hint">1 to 4094. The network is named vlan&lt;number&gt;.</div></label>
        <label class="field"><span>Interface that carries it (trunk)</span><select data-bind="net.parent">${net.host.trunks.map((t) => `<option value="${esc(t.name)}" ${t.name === net.parent ? 'selected' : ''}>${esc(t.name)}${t.up ? '' : ' (down)'}</option>`).join('')}</select>
          <div class="hint">The switch port behind it must pass this VLAN tagged.</div></label>
      </div>`
    : `<div class="row">
        <label class="field"><span>Network name</span><input data-bind="net.name" value="${esc(net.name)}" placeholder="storage-net" maxlength="40" autocomplete="off"></label>
        <label class="field"><span>Bridge</span><select data-bind="net.bridge">${net.host.bridges.map((b) => `<option ${b === net.bridge ? 'selected' : ''}>${esc(b)}</option>`).join('') || '<option value="">No free bridge on this node</option>'}</select></label>
      </div>`}
    <p class="hint">Use the same VLAN number on every node of a region so their instances can reach each other. Afterwards, create an IP pool for it on this page.</p>
    <span class="error" id="net-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="net-save">Add VLAN</button><button data-act="close">Cancel</button></div>`);
}

function renderUsers() {
  $('#view-title').textContent = 'Users and access';
  $('#view-actions').innerHTML = '<button data-act="change-password">Change my password</button><button class="primary" data-act="add-user">Add user</button>';
  const users = state.users || [];
  const scope = (list) => (list.includes('*') ? 'All' : esc(list.join(', ') || 'None'));
  $('#view').innerHTML = `<div class="panel table-wrap"><table>
    <thead><tr><th>User name</th><th>Role</th><th>Services</th><th>Regions</th><th>Tenants</th><th>Created</th><th></th></tr></thead>
    <tbody>${users.map((u) => `<tr>
      <td><span class="name">${esc(u.username)}</span>${u.current ? ' <span class="muted">(you)</span>' : ''}${u.customer ? ' <span class="nt-tag" title="Signed up and was approved">customer</span>' : ''}</td>
      <td>${esc(u.role_label)}</td><td>${esc((u.services || []).map((x) => SERVICE_LABELS[x] || x).join(', ') || 'None')}</td><td>${scope(u.regions)}</td><td>${scope(u.tenants)}</td><td class="nowrap">${made(u)}</td>
      <td class="actions"><button class="small" data-act="edit-user" data-name="${esc(u.username)}">Edit access</button>
        ${u.current ? '' : `<button class="small danger" data-act="delete-user" data-name="${esc(u.username)}">Delete</button>`}</td>
    </tr>`).join('') || '<tr><td colspan="7" class="muted">Loading...</td></tr>'}</tbody></table></div>
    <p class="hint">A user only sees and reaches instances in the regions and tenants they are given. What each role allows is on the <a href="#roles">Roles</a> page, where you can also create your own roles.</p>`;
}

// "2026-11-29 10:15 by alice", for any item that remembers who created it and when.
const made = (item) => (item && item.created ? `${esc(item.created)}${item.created_by ? `<br><span class="muted">by ${esc(item.created_by)}</span>` : ''}`
  : item && item.adopted ? `<span class="muted">made outside the portal</span><br>taken over ${esc(item.adopted)}${item.adopted_by ? ` <span class="muted">by ${esc(item.adopted_by)}</span>` : ''}`
  : '<span class="muted">not recorded</span>');

// ------------------------------------------------------- administration ---
async function loadBranding() {
  try { state.branding = await api('/admin/logo'); } catch (err) { state.branding = { error: err.message }; }
  if (state.view === 'branding') render();
}
// The portal's name: on the browser tab, in the header and on the sign-in page.
function applyTitle(title) {
  state.title = title || 'VM Manager';
  document.title = state.title;
  const brand = document.querySelector('.brand span');
  if (brand) brand.textContent = state.title;
  document.querySelectorAll('.auth-title').forEach((h) => { h.textContent = state.title; });
  document.querySelectorAll('img.auth-logo').forEach((img) => { img.alt = state.title; });
}
// Every place the logo is shown fetches it again (the address stays logo.png).
function reloadLogos() {
  const fresh = 'logo.png?v=' + Date.now();
  document.body.classList.toggle('own-logo', !!(state.branding && state.branding.custom));
  document.querySelectorAll('img.logo, img.auth-logo, #logo-preview').forEach((img) => { img.src = fresh; });
  const icon = document.querySelector('link[rel=icon]');
  if (icon) icon.href = fresh;
}
function renderBranding() {
  $('#view-title').textContent = 'Logo and title';
  $('#view-actions').innerHTML = '';
  const info = state.branding;
  if (!info) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; return; }
  if (info.error) { $('#view').innerHTML = `<div class="panel empty"><span class="error">${esc(info.error)}</span></div>`; return; }
  if ($('#logo-file') && $('#logo-file').files.length) return;        // a file is chosen: do not redraw it away
  if (document.activeElement && document.activeElement.id === 'portal-title') return;      // the title is being typed
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">The logo and the title appear on the sign-in page, in the header of every page and on the browser tab.</p>
    <div class="panel box" style="max-width:720px;margin-bottom:20px"><div class="box-head"><h2>Title</h2><span class="muted">${info.title_custom ? 'Your own' : 'The one that came with the portal'}</span></div>
      <div class="box-body">
        <label class="field"><span>Title of the portal</span><input id="portal-title" value="${esc(info.title)}" maxlength="${esc(info.title_max)}" placeholder="${esc(info.title_default)}" autocomplete="off">
          <div class="hint">Up to ${esc(info.title_max)} characters, for example your company or service name. It is also written under the alert messages the portal sends.</div></label>
        <span class="error" id="title-error" role="alert"></span>
        <div class="toolbar"><button class="primary" data-act="title-save">Save the title</button>
          ${info.title_custom ? '<button data-act="title-reset">Restore the original title</button>' : ''}</div>
      </div></div>
    <div class="panel box" style="max-width:720px"><div class="box-head"><h2>Current logo</h2><span class="muted">${info.custom ? `Your own, changed ${esc(info.changed)}, ${info.size_kb} KB` : 'The one that came with the portal'}</span></div>
      <div class="box-body">
        <div class="logo-stage"><div class="logo-on-dark"><img id="logo-preview" src="logo.png?v=${Date.now()}" alt="Current logo"></div>
          <div class="logo-on-light"><img src="logo.png?v=${Date.now()}" alt=""></div></div>
        <p class="hint">Shown as it looks in the dark header (left) and on the white sign-in card (right).</p>
        <label class="field" style="margin-top:16px"><span>New logo</span><input type="file" id="logo-file" accept=".png,.jpg,.jpeg,.webp,.gif,image/png,image/jpeg,image/webp,image/gif">
          <div class="hint">PNG, JPEG, WebP or GIF, 2 MB at most. A PNG with a transparent background looks best; any shape works, wide logos included.</div></label>
        <span class="error" id="logo-error" role="alert"></span>
        <div class="toolbar"><button class="primary" data-act="logo-upload">Use this logo</button>
          ${info.custom ? '<button data-act="logo-reset">Restore the original logo</button>' : ''}</div>
      </div></div>`;
}

async function loadActivity() {
  try { state.activity = await api('/admin/activity?limit=1000'); } catch (err) { state.activity = { error: err.message }; }
  if (state.view === 'activity') render();
}
function renderActivity() {
  $('#view-title').textContent = 'Activity log';
  $('#view-actions').innerHTML = '';
  const log = state.activity;
  if (!log) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; return; }
  if (log.error) { $('#view').innerHTML = `<div class="panel empty"><span class="error">${esc(log.error)}</span></div>`; return; }
  const find = (state.activityFind || '').toLowerCase();
  const rows = log.filter((e) => !find || `${e.time} ${e.user} ${e.action} ${e.target}`.toLowerCase().includes(find));
  const typing = document.activeElement && document.activeElement.id === 'activity-find';
  if (!$('#activity-find')) $('#view').innerHTML = `<p class="muted" style="margin-top:0">Everything that was created, changed or deleted through the portal, and every sign-in, newest first (the last 1,000 entries).</p>
    <label class="field" style="max-width:420px"><span>Find</span><input id="activity-find" placeholder="a user, an instance, an action..." autocomplete="off" value="${esc(state.activityFind || '')}"></label>
    <div class="panel table-wrap" id="activity-table"></div>`;
  $('#activity-table').innerHTML = `<table><thead><tr><th>When</th><th>Who</th><th>What</th><th>Item</th><th>Result</th></tr></thead>
    <tbody>${rows.map((e) => `<tr><td class="nowrap mono">${esc(e.time)}</td><td class="name">${esc(e.user)}</td><td>${esc(e.action)}</td><td>${esc(e.target || '-')}</td>
      <td><span class="badge ${e.ok ? 'active' : 'failed'}">${e.ok ? 'done' : 'refused or failed'}</span></td></tr>`).join('') || '<tr><td colspan="5" class="muted">Nothing found.</td></tr>'}</tbody></table>`;
  if (typing) $('#activity-find').focus();
}

async function loadSecurity() {
  try { state.security = await api('/admin/security'); } catch (err) { state.security = { error: err.message }; }
  if (state.view === 'security') render();
  clearTimeout(state.securityTimer);
  if (state.security.running && state.view === 'security') state.securityTimer = setTimeout(loadSecurity, 3000);     // follow a running check
}
const SEVERITY_LABEL = { high: 'High', medium: 'Medium', low: 'Low', info: 'Information' };
function renderSecurity() {
  $('#view-title').textContent = 'Security check';
  const data = state.security;
  const running = data && data.running;
  $('#view-actions').innerHTML = `<button class="primary" data-act="security-scan" ${running ? 'disabled' : ''}>${running ? 'Checking...' : 'Run check now'}</button>`;
  if (!data) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; return; }
  if (data.error) { $('#view').innerHTML = `<div class="panel empty"><span class="error">${esc(data.error)}</span></div>`; return; }
  const report = data.report;
  const intro = `<p class="muted" style="margin-top:0">Looks at every node and every running instance for common weaknesses: waiting security updates, missing firewalls, open administration ports, weak SSH or Remote Desktop settings, and more. It only reads; nothing is changed.</p>`;
  if (!report) { $('#view').innerHTML = `${intro}<div class="panel empty">No check has been run yet.<br><button class="primary" data-act="security-scan" ${running ? 'disabled' : ''}>Run check now</button></div>`; return; }
  const shown = state.securityFilter || 'problems';
  const count = (s) => report.findings.filter((f) => f.severity === s).length;
  const list = report.findings.filter((f) => (shown === 'all' ? true : shown === 'problems' ? f.severity !== 'info' : f.severity === shown));
  const when = (t) => new Date(t * 1000).toLocaleString();
  $('#view').innerHTML = `${intro}
    <div class="tiles">${['high', 'medium', 'low'].map((s) => `<div class="panel tile sev-${s}"><span class="muted">${SEVERITY_LABEL[s]}</span><strong>${count(s)}</strong><span class="muted">finding${count(s) === 1 ? '' : 's'}</span></div>`).join('')}
      <div class="panel tile"><span class="muted">Checked</span><strong>${report.nodes} / ${report.instances}</strong><span class="muted">nodes / running instances${report.skipped ? `, ${report.skipped} stopped skipped` : ''}</span></div></div>
    <p class="muted">${running ? `<span class="spinner" style="display:inline-block;vertical-align:-3px"></span> Check running since ${when(report.started)}; results so far are shown.`
      : `Last check: ${when(report.started)} by ${esc(report.by || '?')}, took ${Math.round(report.finished - report.started)} seconds.`}</p>
    <div class="toolbar" style="margin-top:0">${[['problems', 'Problems'], ['high', 'High'], ['medium', 'Medium'], ['low', 'Low'], ['all', 'Everything']].map(([key, label]) => `<button class="small ${shown === key ? 'chosen' : ''}" data-act="security-filter" data-id="${key}">${label}</button>`).join('')}</div>
    <div class="panel table-wrap"><table><thead><tr><th>Severity</th><th>Where</th><th>Finding</th><th>What to do</th></tr></thead>
    <tbody>${list.map((f) => `<tr>
      <td><span class="sev sev-${f.severity}">${SEVERITY_LABEL[f.severity]}</span></td>
      <td class="nowrap"><span class="name">${esc(f.target)}</span><br><span class="muted">${f.kind === 'node' ? 'node' : `instance on ${esc(f.node)}`}</span></td>
      <td><strong>${esc(f.title)}</strong><br><span class="muted">${esc(f.detail)}</span></td>
      <td>${esc(f.fix || '-')}</td></tr>`).join('') || `<tr><td colspan="4" class="muted">${shown === 'all' ? 'Nothing was found.' : 'Nothing in this group.'}</td></tr>`}</tbody></table></div>`;
}
async function loadPortalKey() {
  try { state.portalKey = await api('/admin/ssh-key'); } catch (err) { state.portalKey = { error: err.message }; }
  if (state.view === 'portalkey') render();
}
function renderPortalKey() {
  $('#view-title').textContent = 'Portal SSH key';
  $('#view-actions').innerHTML = '';
  const key = state.portalKey;
  if (!key) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; return; }
  if (key.error || !key.exists) { $('#view').innerHTML = `<div class="panel empty"><span class="error">${esc(key.error || 'The portal has no SSH key yet. Re-run the portal installer on the controller.')}</span></div>`; return; }
  const last = state.rotation;
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">This is the one key the portal signs in to the other nodes with. Rotating it creates a new key, installs it on every node, proves it works there, and only then removes the old one. If any node cannot be reached, nothing is changed.</p>
    <div class="panel box"><div class="box-head"><h2>Current key</h2><button class="primary" data-act="key-rotate">Rotate key on all nodes</button></div>
      <div class="box-body"><dl class="kv">
        <dt>Fingerprint</dt><dd class="mono">${esc(key.fingerprint)}</dd>
        <dt>Type</dt><dd>${esc(key.type)}</dd>
        <dt>In use since</dt><dd>${esc(key.created)}</dd>
        <dt>Nodes using it</dt><dd>${key.nodes.length ? esc(key.nodes.join(', ')) : 'None yet: the portal only manages the node it runs on, which needs no key.'}</dd>
      </dl>
      <h3>Public key</h3><textarea readonly rows="2" class="mono">${esc(key.public)}</textarea></div></div>
    ${last ? `<div class="panel box"><div class="box-head"><h2>Last rotation</h2></div><div class="box-body">
        <p style="margin-top:0">New fingerprint <span class="mono">${esc(last.fingerprint)}</span>. The old key was set aside on the controller as <code>${esc(last.old_key_kept_as)}</code> and is no longer accepted by the nodes below.</p>
        ${last.nodes.length ? `<div class="table-wrap bordered"><table><thead><tr><th>Node</th><th>New key</th><th>Old key</th></tr></thead><tbody>${last.nodes.map((n) => `<tr><td class="name">${esc(n.node)}</td>
          <td><span class="badge active">installed and working</span></td><td><span class="badge ${n.old_key_removed ? 'active' : 'failed'}">${n.old_key_removed ? 'removed' : 'still present: remove by hand'}</span></td></tr>`).join('')}</tbody></table></div>`
          : '<p class="muted" style="margin:0">There were no other nodes to update.</p>'}</div></div>` : ''}
    <p class="hint">This is not the key you use to sign in to nodes yourself, and not the key pairs of instances: both are untouched.</p>`;
}

// ------------------------------------------------------ startup scripts ---
async function loadScripts() { try { state.scripts = await api('/scripts'); } catch (err) { state.scripts = state.scripts || []; } }
function renderScripts() {
  $('#view-title').textContent = 'Startup scripts';
  $('#view-actions').innerHTML = '<button class="primary" data-act="script-open">Create script</button>';
  const scripts = state.scripts;
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">A startup script runs once inside a new instance at the end of its first start, for example to install a monitoring or security agent and register it. Pick saved scripts on the launch page.
      Linux scripts run as root (bash, unless the first line names another interpreter); Windows scripts run as administrator in PowerShell.</p>
    ${!scripts ? '<div class="panel empty">Loading...</div>' : !scripts.length ? '<div class="panel empty">No startup scripts yet.<br><button class="primary" data-act="script-open">Create script</button></div>'
    : `<div class="panel table-wrap"><table><thead><tr><th>Name</th><th>For</th><th>Description</th><th>Size</th><th>Offered to</th><th>Owner</th><th>Created</th><th></th></tr></thead>
      <tbody>${scripts.map((s) => `<tr><td class="name">${esc(s.name)}</td><td>${s.family === 'windows' ? 'Windows' : 'Linux'}</td><td>${esc(s.description || '-')}</td>
        <td>${s.content.split('\n').length - 1} lines</td><td>${s.shared ? 'Everyone' : 'Owner only'}</td><td>${esc(s.owner)}</td><td>${esc(s.created)}</td>
        <td class="actions"><button class="small" data-act="script-open" data-name="${esc(s.name)}">${s.editable ? 'Edit' : 'View'}</button>
          ${s.editable ? `<button class="small danger" data-act="script-delete" data-name="${esc(s.name)}">Delete</button>` : ''}</td></tr>`).join('')}</tbody></table></div>`}
    <p class="hint">Scripts often contain registration keys. A script offered to everyone can be read by every user who may launch instances. What a script printed is kept inside the instance and shown under "Startup script" in its details.</p>`;
}
// The script form. From the launch page, "pick" ticks the new script there.
function showScriptForm(name, family, pick) {
  const script = (state.scripts || []).find((s) => s.name === name);
  store.script = { editing: !!script, readonly: !!script && !script.editable, name: name || '', family: script ? script.family : family || 'linux',
    description: script ? script.description : '', content: script ? script.content : '', shared: script ? script.shared : false, pick: !!pick };
  const s = store.script;
  const lock = s.readonly ? 'disabled' : '';
  openDrawer(script ? `Startup script ${name}` : 'Create startup script', `
    <div class="row">
      ${script ? '' : '<label class="field"><span>Name</span><input data-bind="script.name" placeholder="install-edr-agent" maxlength="40" autocomplete="off" spellcheck="false"></label>'}
      <label class="field"><span>Runs on</span><select data-bind="script.family" ${lock || (pick ? 'disabled' : '')}><option value="linux" ${s.family === 'linux' ? 'selected' : ''}>Linux (bash, as root)</option><option value="windows" ${s.family === 'windows' ? 'selected' : ''}>Windows (PowerShell, as administrator)</option></select></label>
    </div>
    <label class="field"><span>Description</span><input data-bind="script.description" value="${esc(s.description)}" placeholder="Installs the monitoring agent and registers it" maxlength="160" autocomplete="off" ${lock}></label>
    <label class="field"><span>Script</span><textarea data-bind="script.content" class="mono code" rows="16" spellcheck="false" ${lock} placeholder="${s.family === 'windows'
      ? 'Invoke-WebRequest https://example.com/agent.msi -OutFile C:\\agent.msi&#10;Start-Process msiexec -ArgumentList \'/i C:\\agent.msi /qn KEY=abc123\' -Wait'
      : '#!/bin/bash&#10;curl -fsSL https://example.com/agent/install.sh | bash -s -- --key abc123&#10;systemctl enable --now agent'}">${esc(s.content)}</textarea>
      <div class="hint">Runs once, without anyone signed in, so it must not ask questions. Up to 64 KB; let it download larger installers.</div></label>
    <div class="line-item"><label><input type="checkbox" data-bind="script.shared" ${s.shared ? 'checked' : ''} ${lock}> Offer this script to every user who can launch instances</label></div>
    <span class="error" id="script-error" role="alert"></span>
    <div class="toolbar">${s.readonly ? '' : `<button class="primary" data-act="script-save">${script ? 'Save script' : 'Create script'}</button>`}<button data-act="close">${s.readonly ? 'Close' : 'Cancel'}</button></div>`);
}
async function saveScript() {
  syncInputs();
  const s = store.script;
  const body = { name: s.name.trim(), family: s.family, description: s.description, content: s.content, shared: s.shared };
  try {
    if (s.editing) await api('/scripts/' + encodeURIComponent(s.name), { method: 'PUT', body });
    else await api('/scripts', { method: 'POST', body });
  } catch (err) { $('#script-error').textContent = err.message; return; }
  await loadScripts();
  toast(s.editing ? 'Script saved.' : 'Script created.');
  closeDrawer();
  if (s.pick && store.form) { if (!store.form.scripts.includes(body.name)) store.form.scripts.push(body.name); if ($('#launch-root')) drawLaunch(); }
  if (state.view === 'scripts') render();
}
async function showStartupLog(node, name) {
  openDrawer(`Startup script of ${name}`, '<p class="muted">Asking the instance...</p>');
  let text;
  try { text = (await api(`/vms/${encodeURIComponent(node)}/${encodeURIComponent(name)}/startup-log`)).log; } catch (err) { text = err.message; }
  openDrawer(`Startup script of ${name}`, `<p class="muted">What the startup script printed inside the instance (the last 400 lines). The final line gives its exit code; 0 means it finished without an error.</p>
    <pre class="log">${esc(text || 'No output.')}</pre>
    <div class="toolbar"><button data-act="startup-log" data-node="${esc(node)}" data-name="${esc(name)}">Read again</button><button data-act="close">Close</button></div>`);
}

function renderKeys() {
  $('#view-title').textContent = 'Key pairs';
  $('#view-actions').innerHTML = '<button class="primary" data-act="key-open">Create key pair</button>';
  const keys = state.keys;
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">A key pair lets you sign in to Linux instances over SSH without a password. Pick one when you launch an instance; the portal keeps only the public half.</p>
    ${!keys ? '<div class="panel empty">Loading...</div>' : !keys.length ? '<div class="panel empty">No key pairs yet.<br><button class="primary" data-act="key-open">Create key pair</button></div>'
    : `<div class="panel table-wrap"><table><thead><tr><th>Name</th><th>Type</th><th>Fingerprint</th><th>Owner</th><th>Created</th><th></th></tr></thead>
      <tbody>${keys.map((k) => `<tr><td class="name">${esc(k.name)}</td><td>${esc(k.type)}</td><td class="mono">${esc(k.fingerprint)}</td><td>${esc(k.owner)}</td><td>${esc(k.created)}</td>
        <td class="actions"><button class="small danger" data-act="key-delete" data-name="${esc(k.name)}">Delete</button></td></tr>`).join('')}</tbody></table></div>`}
    <p class="hint">Deleting a key pair here does not remove it from instances that already use it. You see your own key pairs; a super administrator sees everyone's.</p>`;
}

// The key pair form. From the launch page, "target" is the form field that should get the new key.
function showKeyForm(target) {
  store.key = { name: '', mode: 'create', public: '', target: target || '' };
  drawKeyForm();
}
function drawKeyForm() {
  const key = store.key;
  openDrawer('Create key pair', `<label class="field"><span>Name</span><input data-bind="key.name" value="${esc(key.name)}" placeholder="my-laptop" maxlength="40" autocomplete="off" spellcheck="false"><div class="hint">Letters, digits, dash, underscore or dot.</div></label>
    <div class="line-item"><label><input type="radio" name="key-mode" value="create" data-key-mode ${key.mode === 'create' ? 'checked' : ''}> Create a new key pair <span class="muted">(you download the private key once)</span></label></div>
    <div class="line-item"><label><input type="radio" name="key-mode" value="upload" data-key-mode ${key.mode === 'upload' ? 'checked' : ''}> Upload a public key I already have</label></div>
    ${key.mode === 'upload' ? `<label class="field"><span>Public key</span><textarea data-bind="key.public" rows="4" spellcheck="false" placeholder="ssh-ed25519 AAAA... you@example.com">${esc(key.public)}</textarea>
      <div class="hint">The contents of your .pub file, for example id_ed25519.pub.</div></label>` : ''}
    <span class="error" id="key-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="key-save">${key.mode === 'upload' ? 'Save key pair' : 'Create key pair'}</button><button data-act="close">Cancel</button></div>`);
}
function downloadText(filename, text) {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob([text], { type: 'application/x-pem-file' }));
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
async function saveKey() {
  syncInputs();
  const key = store.key;
  if (key.mode === 'upload' && !key.public.trim()) { $('#key-error').textContent = 'Paste your public key.'; return; }
  let made;
  try { made = await api('/keys', { method: 'POST', body: { name: key.name.trim(), public_key: key.mode === 'upload' ? key.public : null } }); } catch (err) { $('#key-error').textContent = err.message; return; }
  await loadKeys();
  if (key.target && store.form) { setPath(key.target, made.name); if ($('#launch-root')) drawLaunch(); }      // select it in the launch form
  if (state.view === 'keys') render();
  if (!made.private_key) { toast(`Key pair ${made.name} saved.`); closeDrawer(); return; }
  store.keyFile = { name: made.name + '.pem', text: made.private_key };
  downloadText(store.keyFile.name, store.keyFile.text);
  openDrawer(`Key pair ${made.name} created`, `<p>The private key was downloaded as <strong>${esc(store.keyFile.name)}</strong>. Keep it safe: the portal does not store it and cannot show it again.</p>
    <p class="hint">Sign in with: <code>ssh -i ${esc(store.keyFile.name)} user@address</code></p>
    <div class="toolbar"><button data-act="key-download">Download again</button><button class="primary" data-act="close">Done</button></div>`);
}

function renderRoles() {
  $('#view-title').textContent = 'Roles';
  $('#view-actions').innerHTML = '<button class="primary" data-act="role-open">Create role</button>';
  const text = Object.fromEntries((state.permissions || []).map((p) => [p.id, p.description]));
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">A role is a set of permissions. Give a role to a user on the Users and access page. Every role except Super administrator can be edited; a changed built-in role can be reset to its original permissions.</p>
    <div class="panel table-wrap"><table><thead><tr><th>Role</th><th>Allows</th><th>Users</th><th></th></tr></thead>
    <tbody>${(state.roles || []).map((r) => `<tr>
      <td><span class="name">${esc(r.label)}</span> ${r.builtin ? `<span class="muted">(built-in${r.changed ? ', changed' : ''})</span>` : ''}<br><span class="muted">${esc(r.description)}</span></td>
      <td><ul class="perm-list">${r.permissions.map((p) => `<li>${esc(text[p] || p)}</li>`).join('')}</ul></td>
      <td>${r.users}</td>
      <td class="actions">${r.editable ? `<button class="small" data-act="role-open" data-id="${esc(r.id)}">Edit</button>` : '<span class="muted">Cannot be changed</span>'}
        ${r.builtin ? (r.changed ? `<button class="small" data-act="role-reset" data-id="${esc(r.id)}" data-name="${esc(r.label)}">Reset</button>` : '')
          : `<button class="small danger" data-act="role-delete" data-id="${esc(r.id)}" data-name="${esc(r.label)}">Delete</button>`}</td>
    </tr>`).join('') || '<tr><td colspan="4" class="muted">Loading...</td></tr>'}</tbody></table></div>
    <p class="hint">Changing a role takes effect at once for everyone who holds it. Managing users, tenants and roles stays with super administrators and cannot be put in a custom role.</p>`;
}

function showRole(id) {
  const role = (state.roles || []).find((r) => r.id === id);
  store.role = { id: id || '', label: role ? role.label : '', description: role ? role.description : '' };
  const chosen = role ? role.permissions : ['instances.view'];
  openDrawer(role ? `Role ${role.label}` : 'Create role', `<label class="field"><span>Name</span><input data-bind="role.label" value="${esc(store.role.label)}" maxlength="40" placeholder="Support engineer" autocomplete="off"></label>
    <label class="field"><span>Description</span><input data-bind="role.description" value="${esc(store.role.description)}" maxlength="160" placeholder="Can restart machines and change addresses" autocomplete="off"></label>
    <h3>This role can</h3>
    ${(state.permissions || []).filter((p) => p.custom).map((p) => `<div class="line-item"><label><input type="checkbox" data-role-perm value="${esc(p.id)}" ${chosen.includes(p.id) ? 'checked' : ''} ${p.id === 'instances.view' ? 'disabled' : ''}> ${esc(p.description)}</label></div>`).join('')}
    <p class="hint">Every role can see instances. A user with this role still reaches only the regions and tenants they are given.</p>
    <span class="error" id="role-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="role-save">${role ? 'Save role' : 'Create role'}</button><button data-act="close">Cancel</button></div>`);
}

function showTenantForm(name) {
  const tenant = (state.tenants || []).find((t) => t.name === name);
  store.ten = { editing: !!tenant, name: name || '', description: tenant ? tenant.description : '', ...(tenant ? tenant.quota : { instances: 0, vcpus: 0, memory_gb: 0, disk_gb: 0 }) };
  openDrawer(tenant ? `Tenant ${name}` : 'Create tenant', `${tenant ? '' : '<label class="field"><span>Name</span><input data-bind="ten.name" placeholder="acme" maxlength="30" autocomplete="off"><div class="hint">Lowercase letters, digits and dashes.</div></label>'}
    <label class="field"><span>Description</span><input data-bind="ten.description" value="${esc(store.ten.description)}" placeholder="Acme Ltd" autocomplete="off"></label>
    <h3>Quota</h3>
    <p class="hint" style="margin-top:0">The most this tenant may hold in total. 0 means no limit.</p>
    ${QUOTAS.map(([key, label, unit]) => `<div class="line-item"><label>${label}${unit ? ` (${unit})` : ''}</label><input type="number" min="0" step="1" data-bind="ten.${key}" value="${store.ten[key]}" aria-label="${label} limit">
      <span class="muted">${tenant ? `${tenant.usage[key]} in use` : ''}</span></div>`).join('')}
    <span class="error" id="ten-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="tenant-save">${tenant ? 'Save tenant' : 'Create tenant'}</button><button data-act="close">Cancel</button></div>`);
}

function renderTenants() {
  $('#view-title').textContent = 'Tenants';
  $('#view-actions').innerHTML = '<button class="primary" data-act="tenant-open">Create tenant</button>';
  $('#view').innerHTML = `<p class="muted" style="margin-top:0">A tenant is a customer or team that owns instances. Give a user access to a tenant on the Users and access page; they then see only that tenant's instances.</p>
    <div class="panel table-wrap"><table><thead><tr><th>Tenant</th>${QUOTAS.map(([, label]) => `<th>${label}</th>`).join('')}<th>Users with access</th><th>Created</th><th></th></tr></thead>
    <tbody>${(state.tenants || []).map((t) => `<tr>
      <td><span class="name">${esc(t.name)}</span><br><span class="muted">${esc(t.description)}</span></td>
      ${QUOTAS.map(([key, , unit]) => `<td>${quotaCell(t, key, unit)}</td>`).join('')}<td>${esc((t.users || []).join(', ') || '-')}</td><td class="nowrap">${made(t)}</td>
      <td class="actions"><button class="small" data-act="tenant-open" data-name="${esc(t.name)}">Edit quota</button>${t.name === 'default' ? '' :`<button class="small danger" data-act="tenant-delete" data-name="${esc(t.name)}">Delete</button>`}</td>
    </tr>`).join('')}</tbody></table></div>
    <p class="hint">Super administrators and users given "All" tenants are not listed per tenant. Instances created before tenants existed belong to "default"; move one from its details panel.</p>`;
}

function showUserAccess(name) {
  const user = (state.users || []).find((u) => u.username === name);
  const add = !user;
  store.usr = { username: '', password: '', role: user ? user.role : 'viewer' };
  const picker = (kind, items, chosen) => `<div class="line-item"><label><input type="checkbox" data-scope="${kind}" value="*" ${chosen.includes('*') ? 'checked' : ''}> <strong>All ${kind}</strong> (including ones added later)</label></div>`
    + items.map((i) => `<div class="line-item"><label><input type="checkbox" data-scope="${kind}" value="${esc(i.name)}" ${chosen.includes(i.name) ? 'checked' : ''}> ${esc(i.name)}</label></div>`).join('');
  openDrawer(add ? 'Add user' : `Access of ${name}`, `<form id="access-form" data-name="${esc(name || '')}">
    ${add ? '<label class="field"><span>User name</span><input data-bind="usr.username" autocomplete="off" autocapitalize="none" spellcheck="false" required><div class="hint">3-32 lowercase letters, digits, dot, dash or underscore.</div></label>' : ''}
    <label class="field"><span>${add ? 'Password' : 'New password (leave empty to keep the current one)'}</span><input data-bind="usr.password" type="password" autocomplete="new-password" ${add ? 'required' : ''}><div class="hint">At least 10 characters.</div></label>
    <label class="field"><span>Role</span><select data-bind="usr.role" id="usr-role">${(state.roles || []).map((r) => `<option value="${r.id}" ${r.id === store.usr.role ? 'selected' : ''}>${esc(r.label)} - ${esc(r.description)}</option>`).join('')}</select></label>
    <div id="usr-scope">
      <h3>Services this user can use</h3>${Object.entries(SERVICE_LABELS).map(([key, label]) => `<div class="line-item"><label><input type="checkbox" data-scope="services" value="${key}" ${!user || (user.services || []).includes(key) ? 'checked' : ''}> ${label}</label></div>`).join('')}
      <h3>Regions this user can reach</h3>${picker('regions', state.regions || [], user ? user.regions : [])}
      <h3>Tenants this user can reach</h3>${picker('tenants', state.tenants || [], user ? user.tenants : [])}
    </div>
    <p class="hint" id="usr-super" hidden>A super administrator always has every region and tenant.</p>
    <span class="error" id="usr-error" role="alert"></span>
    <div class="toolbar"><button class="primary" type="submit">${add ? 'Add user' : 'Save access'}</button><button type="button" data-act="close">Cancel</button></div>
  </form>`);
  syncUserScope();
}

function syncUserScope() {
  if (!$('#usr-role')) return;
  const all = $('#usr-role').value === 'superadmin';
  $('#usr-scope').hidden = all;
  $('#usr-super').hidden = !all;
}

// ------------------------------------------------------- firewall rules ---
// key 'rules' holds the inbound rules, 'outRules' the outbound ones; extra: they are added to a firewall group's rules.
function rulesEditor(root, key, rules, extra = false) {
  const inbound = key === 'rules';
  const word = inbound ? 'inbound' : 'outbound';
  const options = (selected) => Object.entries(RULE_TYPES).map(([id, t]) => `<option value="${id}" ${id === selected ? 'selected' : ''}>${t.label}</option>`).join('');
  return `<div class="rule-row rule-head"><span>Type</span><span>Port range</span><span>${inbound ? 'Source' : 'Destination'}</span><span></span></div>`
    + (rules.map((rule, i) => {
      const type = RULE_TYPES[rule.type];
      const custom = rule.type === 'tcp' || rule.type === 'udp';
      const label = `${inbound ? 'Inbound' : 'Outbound'} rule ${i + 1}`;
      return `<div class="rule-row">
        <select data-bind="${root}.${key}.${i}.type" data-rule-type="${root}:${key}" aria-label="${label} type">${options(rule.type)}</select>
        ${custom ? `<input data-bind="${root}.${key}.${i}.port" value="${esc(rule.port)}" placeholder="8080 or 8000-8100" aria-label="${label} port range">`
                 : `<input value="${type.port || 'All'}" disabled aria-label="${label} port range">`}
        <input data-bind="${root}.${key}.${i}.source" value="${esc(rule.source)}" placeholder="0.0.0.0/0" aria-label="${label} ${inbound ? 'source' : 'destination'}">
        <button class="small" data-act="remove-rule" data-root="${root}" data-key="${key}" data-id="${i}">Remove</button>
      </div>`;
    }).join('') || `<p class="hint">${extra ? `No extra ${word} rules.` : `No ${word} rules: all ${word} traffic is blocked.`}</p>`)
    + `<button class="small" data-act="add-rule" data-root="${root}" data-key="${key}">Add ${word} rule</button>
       <p class="hint">${inbound ? 'Source is who may connect: 0.0.0.0/0 means anyone, 10.10.10.0/24 means that network only.'
                                 : 'Destination is where the instance may connect to: 0.0.0.0/0 means anywhere, 10.10.10.0/24 means that network only.'}
         Replies to an allowed connection always pass.</p>`;
}

function redrawRules(root, key) {
  const el = $(`#${root}-${key}`);
  if (el) el.innerHTML = rulesEditor(root, key, store[root][key], root === 'fw' && !!store.fw.group);
  if (root === 'form') drawSummary();
}

function rulesToApi(rules, direction = 'in') {
  return rules.map((rule, i) => {
    const type = RULE_TYPES[rule.type];
    const out = { direction, protocol: type.protocol, source: (rule.source || '').trim() || '0.0.0.0/0', description: type.label };
    if (type.protocol === 'tcp' || type.protocol === 'udp') {
      const match = /^\s*(\d+)\s*(?:-\s*(\d+))?\s*$/.exec(String(type.port || rule.port));
      if (!match) throw new Error(`${direction === 'in' ? 'Inbound' : 'Outbound'} firewall rule ${i + 1}: enter a port (8080) or a range (8000-8100).`);
      out.port_from = Number(match[1]);
      out.port_to = Number(match[2] || match[1]);
    }
    return out;
  });
}

function rulesFromApi(rules, direction = 'in') {
  return rules.filter((rule) => (rule.direction || 'in') === direction).map((rule) => {
    const single = rule.port_from && rule.port_from === rule.port_to;
    const known = Object.entries(RULE_TYPES).find(([, t]) => t.port && single && t.protocol === rule.protocol && t.port === rule.port_from);
    const port = rule.port_from ? (single ? String(rule.port_from) : `${rule.port_from}-${rule.port_to}`) : '';
    return { type: known ? known[0] : rule.protocol, port, source: rule.source };
  });
}

// ---------------------------------------------------------- launch page ---
const activeNets = () => (state.networks[store.form.node] || []).filter((n) => n.active);
const formImage = () => state.images.find((i) => i.id === store.form.image);
const formSize = () => INSTANCE_TYPES.find((t) => t.id === store.form.type) || { id: 'custom', vcpus: store.form.vcpus, memory: store.form.memory };

async function loadLaunchNets() {
  const form = store.form;
  try { state.networks[form.node] = await api('/networks?node=' + encodeURIComponent(form.node)); } catch (err) { state.networks[form.node] = state.networks[form.node] || []; }
  const pools = await loadStorage(form.node);
  // The storage this node was set up to use for new instances; otherwise the first usable one.
  const usable = pools.filter((p) => p.active && !p.hidden);
  form.storage = (usable.find((p) => p.default) || usable.find((p) => p.name === 'default') || usable[0] || { name: 'default' }).name;
  const nets = activeNets();
  const first = nets.find((n) => n.name === 'default') || nets[0];
  form.nics = first ? [newNic(first.name)] : [];
}

// An interface on a network with an IP pool takes its address from the pool unless told otherwise.
const newNic = (network) => ({ network, ip: '', mode: poolFor(store.form.node, network) ? 'auto' : 'manual' });

async function openLaunch() {
  if (!state.user) return;
  try {
    if (!state.loaded) await refresh();
    const online = state.nodes.filter((n) => n.online);
    if (!online.length) { toast('No node is online.', true); location.hash = '#instances'; return; }
    state.images = await api('/images?node=' + encodeURIComponent(online[0].name));
    await Promise.all([loadPools(), loadGroups(), loadKeys(), loadScripts(), loadDirectories()]);
    const image = state.images[0];
    store.form = {
      name: '', node: online[0].name, os: image.os, image: image.id, type: 'kvm.medium', vcpus: 2, memory: 4, disk: 20,
      data: [], nics: [], gpus: [], keyName: '', pwlogin: false, users: [], storage: 'default', scripts: [], script: '', cleanDiscs: true,
      firewall: true, group: '', newGroup: { name: '', description: '' }, madeGroup: '', rules: defaultRules(image.family), outRules: defaultOutRules(), directory: '',
      tenant: state.tenant || ((state.tenants || []).find((t) => t.name === 'default') || (state.tenants || [])[0] || { name: 'default' }).name,
    };
    await loadLaunchNets();
    if (state.view === 'launch') drawLaunch();
  } catch (err) { toast(err.message, true); }
}

function renderLaunch() {
  $('#view-title').textContent = 'Launch an instance';
  $('#view-actions').innerHTML = '';
  if (!store.form) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; return; }
  if (!$('#launch-root')) drawLaunch();     // keep what the user is typing across background refreshes
}

function applyImage(imageId) {
  const form = store.form;
  const before = formImage();
  form.image = imageId;
  const image = formImage();
  form.os = image.os;
  if (!before || before.family !== image.family) form.rules = defaultRules(image.family);
  if (formSize().memory * 1024 < image.min_memory_mb) form.type = 'kvm.large';
  form.disk = Math.max(form.disk, image.min_disk_gb, image.family === 'windows' ? 60 : 0);
}

function section(number, title, hint, body) {
  return `<section class="panel step"><h2><span class="step-no">${number}</span>${title}</h2>${hint ? `<p class="muted">${hint}</p>` : ''}${body}</section>`;
}

// A dropdown of saved key pairs. Its last entry opens the key pair form; the new key is then selected here.
function keyPicker(bind, value, label) {
  return `<select data-bind="${bind}" data-keypick aria-label="${esc(label)}"><option value="">No key</option>
    ${(state.keys || []).map((k) => `<option value="${esc(k.name)}" ${k.name === value ? 'selected' : ''}>${esc(k.name)}</option>`).join('')}
    <option value="__new__">Create or upload a key pair...</option></select>`;
}

// The Active Directory domain chosen on the launch form; only a Windows instance the portal sets up can join one.
function launchDirectory() {
  const image = formImage();
  if (!image || image.family !== 'windows' || image.kind === 'iso') return null;
  return (state.directories || []).find((d) => d.name === store.form.directory) || null;
}

function drawLaunch() {
  const form = store.form;
  const image = formImage();
  const linux = image.family === 'linux';
  const iso = image.kind === 'iso';
  const node = state.nodes.find((n) => n.name === form.node);
  const nets = activeNets();
  const osNames = [...new Set(state.images.map((i) => i.os))];
  const custom = form.type === 'custom';
  const dirs = state.directories || [];
  const dir = launchDirectory();

  const nics = form.nics.map((nic, i) => {
    const net = nets.find((n) => n.name === nic.network);
    const pool = poolFor(form.node, nic.network);
    const manual = `<input type="text" data-bind="form.nics.${i}.ip" value="${esc(nic.ip)}" placeholder="IP, e.g. 10.10.10.21/24" aria-label="IP address of interface ${i + 1}">`;
    const address = !net || net.dhcp ? '<span class="muted nic-auto">Automatic address</span>'
      : !pool ? manual
        : `<select class="mode" data-bind="form.nics.${i}.mode" data-redraw aria-label="How interface ${i + 1} gets its address">
            <option value="auto" ${nic.mode === 'auto' ? 'selected' : ''}>From IP pool${pool.next ? ` (next ${esc(pool.next)})` : ' (pool is full)'}</option>
            <option value="manual" ${nic.mode === 'manual' ? 'selected' : ''}>Enter manually</option></select>${nic.mode === 'manual' ? manual : ''}`;
    return `<div class="line-item nic">
      <label for="f-nic-${i}">Interface ${i + 1}</label>
      <select id="f-nic-${i}" data-bind="form.nics.${i}.network" data-redraw="nic">${nets.map((n) => `<option value="${esc(n.name)}" ${n.name === nic.network ? 'selected' : ''}>${esc(n.name)} (${n.dhcp ? 'NAT, internet' : 'VLAN'})</option>`).join('')}</select>
      ${address}
      <button class="small" data-act="remove-nic" data-id="${i}" ${form.nics.length > 1 ? '' : 'disabled'}>Remove</button>
    </div>`;
  }).join('') || '<p class="hint">This node has no active networks.</p>';

  const gpus = ((node && node.gpus) || []).map((g) => {
    const why = g.used_by ? `in use by ${g.used_by}` : g.ready ? 'available' : 'passthrough not enabled on this node';
    return `<div class="line-item"><label>
      <input type="checkbox" data-gpu="${esc(g.address)}" ${form.gpus.includes(g.address) ? 'checked' : ''} ${g.used_by || !g.ready ? 'disabled' : ''}>
      <span><strong>${esc(g.name)}</strong> <span class="muted">${esc(g.address)}, ${esc(why)}</span></span></label></div>`;
  }).join('') || `<p class="hint">${esc(form.node)} has no GPUs.</p>`;

  $('#view').innerHTML = `<div class="launch" id="launch-root">
    <div class="launch-main">
      ${section(1, 'Name and node', '', `<div class="row">
        <label class="field"><span>Name</span><input data-bind="form.name" value="${esc(form.name)}" placeholder="web-01" maxlength="30" autocomplete="off" id="f-name">
          <div class="hint">Lowercase letters, digits and dashes.</div></label>
        <label class="field"><span>Node</span><select data-bind="form.node" id="f-node">${state.nodes.filter((n) => n.online).map((n) => `<option ${n.name === form.node ? 'selected' : ''}>${esc(n.name)}</option>`).join('')}</select>
          <div class="hint">The server this instance runs on.</div></label>
        ${(state.tenants || []).length > 1 ? `<label class="field"><span>Tenant</span><select data-bind="form.tenant">${state.tenants.map((t) => `<option ${t.name === form.tenant ? 'selected' : ''}>${esc(t.name)}</option>`).join('')}</select>
          <div class="hint">Who the instance belongs to.</div></label>` : ''}
      </div>`)}

      ${section(2, 'Operating system image', '', `<div class="choices">${osNames.map((os) => `<button type="button" class="choice ${os === form.os ? 'selected' : ''}" data-act="pick-os" data-id="${esc(os)}">
          <strong>${osGroupLogo(os, 22)}${esc(os)}</strong><small>${state.images.filter((i) => i.os === os).map((i) => esc(i.version)).join(', ')}</small></button>`).join('')}</div>
        <div class="row" style="margin-top:12px">
          <div class="field"><span>Version</span>${iconSelect('form.image', state.images.filter((i) => i.os === form.os).map((i) => ({ value: i.id, icon: imageLogo(i, 18),
              label: i.label + (i.custom && i.os_label ? ` (${i.os_label})` : '') })), form.image, 'data-redraw="image"', 'Version')}
            <div class="hint">${esc(image.note)}.${linux ? '' : ' Evaluation media: you activate it with your own licence.'}</div></div>
        </div>`)}

      ${section(3, 'Instance type', '', `<div class="row">
        <label class="field"><span>Type</span><select data-bind="form.type" data-redraw>
          ${INSTANCE_TYPES.map((t) => `<option value="${t.id}" ${t.id === form.type ? 'selected' : ''}>${t.id} - ${t.vcpus} vCPU, ${t.memory} GB memory</option>`).join('')}
          <option value="custom" ${custom ? 'selected' : ''}>Custom size</option></select></label>
        ${custom ? `<label class="field"><span>vCPUs</span><input type="number" min="1" max="64" data-bind="form.vcpus" value="${form.vcpus}"></label>
          <label class="field"><span>Memory (GB)</span><input type="number" min="1" max="256" data-bind="form.memory" value="${form.memory}"></label>` : ''}
      </div>`)}

      ${iso ? section(4, 'Login', '', '<p class="muted" style="margin:0">This instance starts the installer from the ISO. Open its console after launch and install the system; you choose the accounts and passwords there. Automatic users, keys and address setup do not apply.</p>')
      : section(4, 'Login', `The administrator account <code>${esc(image.login)}</code> is created with a generated password, shown under Login details after launch.`, `
        ${linux ? `<div class="row"><label class="field"><span>Key pair for ${esc(image.login)}</span>${keyPicker('form.keyName', form.keyName, `Key pair for ${image.login}`)}
            <div class="hint">Sign in with the private key of this pair. Optional.</div></label><div></div></div>
          <div class="line-item"><label><input type="checkbox" data-bind="form.pwlogin" ${form.pwlogin ? 'checked' : ''}> Allow SSH sign-in with a password (off = keys only)</label></div>` : ''}
        ${linux ? '' : `<div class="row"><label class="field"><span>Who signs in</span><select data-bind="form.directory" data-redraw aria-label="Who signs in">
            <option value="">Local accounts on this instance</option>
            ${dirs.map((d) => `<option value="${esc(d.name)}" ${d.name === form.directory ? 'selected' : ''}>Active Directory: ${esc(d.domain)} (${esc(d.name)})</option>`).join('')}</select>
            <div class="hint">${dirs.length ? 'With Active Directory the instance joins the domain while it is set up, and the users of the domain sign in.'
              : `No Active Directory domain is set up yet. ${can('infra.manage') ? 'Add one on the <a href="#directories">Active Directory</a> page.' : can('directories.join') ? 'An administrator adds one on the Active Directory page.' : 'Your role does not include joining instances to a domain.'}`}</div></label><div></div></div>`}
        ${dir ? `<div class="panel box" style="margin-bottom:10px"><div class="box-body"><dl class="kv health">
            <dt>Domain</dt><dd>${esc(dir.domain)}</dd>
            <dt>Name servers</dt><dd class="mono">${esc(dir.dns.join(', '))}</dd>
            <dt>May sign in</dt><dd>${esc(dir.login_groups.join(', ') || 'Only administrators')} <span class="muted">(Remote Desktop)</span></dd>
            <dt>Admins</dt><dd>${esc(['Domain Admins', ...dir.admin_groups].join(', '))}</dd></dl></div></div>
          <p class="hint">No local users are created. The instance uses the name servers above, so its network must reach them. The name becomes the computer name in the domain: at most 15 characters.
            The local <code>${esc(image.login)}</code> account stays for emergencies; its password is under Login details.</p>` : `
        <h3>Additional users</h3>
        ${form.users.length ? `<div class="user-row user-head ${linux ? '' : 'no-key'}"><span>User name</span><span>Password</span>${linux ? '<span>Key pair</span>' : ''}<span>${linux ? 'Sudo' : 'Admin'}</span><span></span></div>` : '<p class="hint" style="margin-top:0">None. The instance gets only the administrator account above.</p>'}
        ${form.users.map((u, i) => `<div class="user-row ${linux ? '' : 'no-key'}">
            <input data-bind="form.users.${i}.username" value="${esc(u.username)}" placeholder="alice" autocomplete="off" autocapitalize="none" spellcheck="false" aria-label="Name of user ${i + 1}">
            <input type="password" data-bind="form.users.${i}.password" value="${esc(u.password)}" placeholder="${linux ? 'Optional with a key' : '8-64 characters'}" autocomplete="new-password" aria-label="Password of user ${i + 1}">
            ${linux ? keyPicker(`form.users.${i}.key`, u.key, `Key pair of user ${i + 1}`) : ''}
            <label class="tick" title="${linux ? 'May use sudo' : 'Member of the Administrators group'}"><input type="checkbox" data-bind="form.users.${i}.admin" ${u.admin ? 'checked' : ''} aria-label="${linux ? 'Sudo' : 'Administrator'} for user ${i + 1}"></label>
            <button class="small" data-act="remove-user" data-id="${i}">Remove</button>
          </div>`).join('')}
        <button class="small" data-act="add-user-row" ${form.users.length >= 10 ? 'disabled' : ''}>Add user</button>
        <p class="hint">Passwords: 8-64 characters, no spaces.${linux ? ' A user needs a password, a key pair, or both.' : ''}</p>`}`)}

      ${iso ? '' : section(5, 'Startup script', `Optional. Runs once inside the instance at the end of its first start, as ${linux ? 'root' : 'administrator'}: use it to install and register agents or other software.`, `
        ${(state.scripts || []).filter((s) => s.family === image.family).map((s) => `<div class="line-item"><label><input type="checkbox" data-script="${esc(s.name)}" ${form.scripts.includes(s.name) ? 'checked' : ''}>
            <span><strong>${esc(s.name)}</strong>${s.description ? ` <span class="muted">${esc(s.description)}</span>` : ''}</span></label></div>`).join('')
          || `<p class="hint" style="margin-top:0">No saved ${linux ? 'Linux' : 'Windows'} scripts yet.</p>`}
        <button class="small" data-act="script-new">Create a saved script</button>
        <label class="field" style="margin-top:12px"><span>Commands for this instance only (${linux ? 'bash' : 'PowerShell'})</span>
          <textarea data-bind="form.script" class="mono code" rows="5" spellcheck="false" placeholder="${linux ? 'apt-get install -y nginx' : 'Install-WindowsFeature Web-Server'}">${esc(form.script)}</textarea>
          <div class="hint">Saved scripts run first, in the order listed, then these commands. The output is kept in the instance; see "Startup script" in its details.</div></label>`)}

      ${section(iso ? 5 : 6, 'Network settings', '', `<h3>Network interfaces</h3>${nics}
        <button class="small" data-act="add-nic">Add network interface</button>
        <h3>Firewall (security group)</h3>
        <div class="line-item"><label><input type="checkbox" data-bind="form.firewall" data-redraw ${form.firewall ? 'checked' : ''}> Protect this instance with a firewall</label></div>
        ${form.firewall ? launchGroupPicker(form) : '<p class="hint">Off: all inbound and outbound traffic reaches the instance.</p>'}`)}

      ${section(iso ? 6 : 7, 'Configure storage', '', `<div class="row"><label class="field"><span>Storage</span><select data-bind="form.storage">${((state.storage || {})[form.node] || [{ name: 'default', path: '', free_gb: 0, active: true }]).filter((p) => p.active && !p.hidden).map((p) => `<option value="${esc(p.name)}" ${p.name === form.storage ? 'selected' : ''}>${esc(p.name)}${p.path ? ` (${esc(p.path)}, ${p.free_gb} GB free)` : ''}</option>`).join('')}</select>
          <div class="hint">Where on ${esc(form.node)} the disks of this instance are kept.</div></label><div></div></div>
        <div class="line-item"><label>Root volume</label>
          <input type="number" min="5" max="2000" data-bind="form.disk" value="${form.disk}" aria-label="Root volume size in GB"><span class="muted">GB</span><span class="spacer"></span></div>
        ${form.data.map((d, i) => `<div class="line-item"><label>Data volume ${i + 1}</label>
          <input type="number" min="1" max="2000" data-bind="form.data.${i}.size" value="${d.size}" aria-label="Size of data volume ${i + 1} in GB"><span class="muted">GB</span>
          <button class="small" data-act="remove-disk" data-id="${i}">Remove</button></div>`).join('')}
        <button class="small" data-act="add-disk" ${form.data.length >= 4 ? 'disabled' : ''}>Add new volume</button>
        <p class="hint">Data volumes are formatted and ${linux ? 'mounted under /data' : 'given the drive letters D:, E: and so on'} automatically.</p>
        ${dir ? '<p class="hint">The setup discs are removed when Windows has finished setting up (one restart). That restart also completes joining the domain.</p>'
          : !linux && !iso ? `<div class="line-item"><label><input type="checkbox" data-bind="form.cleanDiscs" ${form.cleanDiscs ? 'checked' : ''}> Remove the setup discs when Windows has finished setting up (restarts it once, so only its own drives remain)</label></div>` : ''}`)}

      ${section(iso ? 7 : 8, 'Advanced: GPU', 'Pass a physical GPU of the node through to this instance.', gpus)}
    </div>
    <aside class="panel launch-summary"><div id="f-summary"></div></aside>
  </div>`;
  drawSummary();
}

function drawSummary() {
  const form = store.form;
  if (!form || !$('#f-summary')) return;
  const image = formImage();
  const size = formSize();
  const volumes = form.data.map((d) => `${d.size} GB`).join(' + ');
  $('#f-summary').innerHTML = `<h2>Summary</h2>
    <dl class="kv summary">
      <dt>Name</dt><dd>${esc(form.name) || '<span class="muted">not set</span>'}</dd>
      <dt>Image</dt><dd>${imageLogo(image, 18)}${esc(image.label)}${image.custom && image.os_label ? `<br><span class="muted">${esc(image.os_label)}</span>` : ''}</dd>
      <dt>Type</dt><dd>${esc(size.id)}<br><span class="muted">${size.vcpus} vCPU, ${size.memory} GB</span></dd>
      <dt>Storage</dt><dd>${form.disk} GB root${volumes ? ' + ' + volumes : ''}</dd>
      <dt>Network</dt><dd>${esc(form.nics.map((n) => n.network).join(', ') || 'none')}</dd>
      <dt>Firewall</dt><dd>${!form.firewall ? 'off' : form.group === '__new__'
        ? `${can('network.manage') ? `New group ${esc(form.newGroup.name.trim()) || '<span class="muted">(no name yet)</span>'}<br>` : ''}<span class="muted">${form.rules.length} inbound, ${form.outRules.length} outbound rule${form.outRules.length === 1 ? '' : 's'}</span>`
        : form.group ? `Group ${esc(form.group)}` : '<span class="muted">no group chosen</span>'}</dd>
      <dt>Users</dt><dd>${launchDirectory() ? `Active Directory<br><span class="muted">${esc(launchDirectory().domain)}</span>` : esc([image.login, ...form.users.map((u) => u.username.trim()).filter(Boolean)].join(', '))}</dd>
      <dt>GPU</dt><dd>${form.gpus.length || 'none'}</dd>
      <dt>Node</dt><dd>${esc(form.node)}</dd>
      ${(state.tenants || []).length > 1 ? `<dt>Tenant</dt><dd>${esc(form.tenant)}</dd>` : ''}
    </dl>
    <span class="error" id="f-error" role="alert"></span>
    <button class="primary" data-act="submit-launch">Launch instance</button>
    <button data-act="cancel-launch">Cancel</button>`;
}

async function submitLaunch(button) {
  syncInputs();
  const form = store.form;
  const image = formImage();
  const linux = image.family === 'linux';
  const iso = image.kind === 'iso';
  const size = formSize();
  const fail = (message) => { $('#f-error').textContent = message; };
  const dhcp = new Set(activeNets().filter((n) => n.dhcp).map((n) => n.name));
  let firewall = null;
  let groups = [];
  let newGroup = null;
  if (form.firewall) {
    if (!form.group) { fail('Choose a firewall group, or create a new one.'); return; }
    try {
      const rules = form.group === '__new__' ? [...rulesToApi(form.rules, 'in'), ...rulesToApi(form.outRules, 'out')] : [];
      if (form.group !== '__new__') { firewall = []; groups = [form.group]; }
      else if (!can('network.manage')) firewall = rules;             // rules for this instance only
      else {
        const name = form.newGroup.name.trim();
        if (!/^[a-z0-9][a-z0-9-]{0,29}$/.test(name)) throw new Error('Firewall group name: lowercase letters, digits and \'-\', at most 30 characters.');
        if (name !== form.madeGroup && (state.groups || []).some((g) => g.name === name)) throw new Error(`A firewall group named "${name}" already exists: choose it from the list, or pick another name.`);
        newGroup = { name, body: { description: form.newGroup.description, rules } };
        firewall = []; groups = [name];
      }
    } catch (err) { fail(err.message); return; }
  }
  if (!form.nics.length) { fail('Add at least one network interface.'); return; }
  const body = {
    node: form.node, tenant: form.tenant, name: form.name.trim(), image: form.image, vcpus: size.vcpus, memory_mb: Math.round(size.memory * 1024),
    disk_gb: form.disk, data_disks: form.data.map((d) => d.size), gpus: form.gpus, firewall, firewall_groups: groups,
    networks: form.nics.map((nic) => {
      if (dhcp.has(nic.network)) return { network: nic.network };
      if (nic.mode === 'auto' && poolFor(form.node, nic.network)) return { network: nic.network, auto: true };
      return { network: nic.network, ip: nic.ip.trim() || null };
    }),
    storage: form.storage || null, remove_setup_discs: form.cleanDiscs,
    scripts: iso ? [] : form.scripts.filter((name) => (state.scripts || []).some((s) => s.name === name && s.family === image.family)),
    startup_script: iso ? null : form.script.trim() || null,
    key_name: linux && !iso ? form.keyName || null : null, ssh_password_login: linux && !iso && form.pwlogin,
    directory: launchDirectory() ? form.directory : null,
    extra_users: iso || launchDirectory() ? [] : form.users.filter((u) => u.username.trim() || u.password || u.key).map((u) => ({ username: u.username.trim(), password: u.password || null,
      key_name: linux ? u.key || null : null, admin: u.admin })),
  };
  button.disabled = true;
  try {
    if (newGroup) {               // saved first, so the instance can use it; a retry after a failed launch saves it again
      await api('/firewall-groups/' + encodeURIComponent(newGroup.name), { method: 'PUT', body: newGroup.body });
      form.madeGroup = newGroup.name;
      await loadGroups();
    }
    await api('/vms', { method: 'POST', body });
    store.form = null;
    toast(`Creating ${body.name}...`);
    location.hash = '#instances';
    refresh();
  } catch (err) {
    fail(err.message);
    button.disabled = false;
  }
}

// -------------------------------------------------------------- drawers ---
function openDrawer(title, bodyHtml, footHtml = '') {
  $('#overlay').innerHTML = `<div class="drawer" role="dialog" aria-label="${esc(title)}">
    <div class="drawer-head"><h2>${esc(title)}</h2><button data-act="close">Close</button></div>
    <div class="drawer-body">${bodyHtml}</div>
    ${footHtml ? `<div class="drawer-foot">${footHtml}</div>` : ''}</div>`;
  if ($('#overlay').hidden) drawerTouched = false;      // a form that redraws itself keeps what was noted about it
  $('#overlay').hidden = false;
}
function closeDrawer() { $('#overlay').hidden = true; $('#overlay').innerHTML = ''; drawerTouched = false; }

// A side form with something typed in it closes only through its own buttons (Close, Cancel, Save), never by a click
// beside it or the Escape key: such a click also happens when coming back from another tab or window, and when a
// text selection ends outside the form. An untouched form still closes that way.
let drawerTouched = false;
let overlayPressed = false;       // the mouse button went down on the dimmed area itself, not inside the form
function dismissDrawer() {
  if (!drawerTouched) { closeDrawer(); return; }
  const drawer = $('#overlay .drawer');
  if (drawer) { drawer.classList.remove('nudge'); drawer.offsetWidth; drawer.classList.add('nudge'); }      // restart the short shake
  toast('This form has unsaved entries. Use its Close or Cancel button to discard them.');
}
['input', 'change'].forEach((kind) => document.addEventListener(kind, (event) => { if (event.target.closest && event.target.closest('#overlay')) drawerTouched = true; }, true));
document.addEventListener('mousedown', (event) => { overlayPressed = event.target.id === 'overlay'; }, true);

function gpuName(nodeName, address) {
  const node = state.nodes.find((n) => n.name === nodeName);
  const gpu = ((node && node.gpus) || []).find((g) => g.address === address);
  return gpu ? `${gpu.name} (${address})` : address;
}

// Instance details: a tabbed panel under the instance list. state.sel says which instance and which tab.
const selVm = () => (state.sel ? state.vms.find((v) => v.node === state.sel.node && v.name === state.sel.name) : null);
const DETAIL_TABS = [['details', 'Details'], ['users', 'Users'], ['security', 'Security'], ['networking', 'Networking'], ['storage', 'Storage']];

// The accounts inside the selected instance, asked from its guest agent once per visit of the Users tab.
async function loadGuestUsers() {
  const sel = state.sel;
  if (!sel) return;
  sel.users = { loading: true };
  drawGuestUsers();
  try { sel.users = await api(`/vms/${encodeURIComponent(sel.node)}/${encodeURIComponent(sel.name)}/users`); } catch (err) { sel.users = { error: err.message }; }
  if (state.sel === sel) drawGuestUsers();
}
function drawGuestUsers() {
  const box = $('#users-block');
  const data = state.sel && state.sel.users;
  if (!box || !data) return;
  if (data.loading) { box.innerHTML = '<p class="muted">Asking the instance for its users...</p>'; return; }
  if (data.error) { box.innerHTML = `<p class="error">${esc(data.error)}</p><button class="small" data-act="users-reload">Try again</button>`; return; }
  const windows = data.family === 'windows';
  const admins = data.users.filter((u) => u.admin);
  const usable = admins.filter((u) => u.enabled && u.password !== 'locked');
  const blocked = admins.filter((u) => !usable.includes(u));
  const summary = `${data.users.length} user${data.users.length === 1 ? '' : 's'}. `
    + (usable.length ? `${windows ? 'Administrator' : 'Sudo'} rights: ${usable.map((u) => esc(u.name)).join(', ')}.` : `No usable account has ${windows ? 'administrator' : 'sudo'} rights.`)
    + (blocked.length ? ` Not usable right now: ${blocked.map((u) => `${esc(u.name)} (${u.enabled ? 'password locked' : 'disabled'})`).join(', ')}.` : '');
  const status = (u) => {
    const marks = [`<span class="badge ${u.enabled ? 'active' : 'offline'}">${u.enabled ? 'enabled' : 'disabled'}</span>`];
    if (!windows) marks.push(`<span class="muted">${u.password === 'set' ? 'password set' : u.password === 'locked' ? 'password locked' : 'no password'}${u.keys ? `, ${u.keys} SSH key${u.keys === 1 ? '' : 's'}` : ''}</span>`);
    return marks.join('<br>');
  };
  box.innerHTML = `<p style="margin-top:0">${summary}</p>
    <div class="table-wrap bordered"><table><thead><tr><th>User</th><th>Rights</th><th>Status</th><th>Groups</th><th></th></tr></thead><tbody>
    ${data.users.map((u) => `<tr>
      <td><span class="name">${esc(u.name)}</span>${u.builtin ? ' <span class="muted">(built-in)</span>' : ''}${u.note ? `<br><span class="muted">${esc(u.note)}</span>` : ''}</td>
      <td>${u.admin ? `<strong>${windows ? 'Administrator' : u.builtin ? 'Root' : 'Sudo (administrator)'}</strong>` : `${windows ? 'Standard user' : 'Normal user'}`}</td>
      <td>${status(u)}</td>
      <td class="wrap">${u.groups.length} <span class="muted">${esc(u.groups.join(', '))}</span></td>
      <td class="actions"><button class="small" data-act="act-open" data-kind="reset" data-id="${esc(u.name)}">Reset password</button></td>
    </tr>`).join('') || '<tr><td colspan="5" class="muted">No users found.</td></tr>'}</tbody></table></div>
    <div class="toolbar"><button class="small" data-act="act-open" data-kind="user">Add a user</button><button class="small" data-act="users-reload">Refresh list</button></div>
    <p class="hint">${windows ? 'Local accounts of this Windows instance.' : 'Root and the accounts people sign in with (system service accounts are left out).'} A reset takes effect at once.</p>`;
}

function showDetail(node, name) {
  state.sel = { node, name, tab: 'details', creds: '' };
  store.act = null;
  store.fw = null;
  if (state.view !== 'instances') { location.hash = '#instances'; return; }      // the instances page draws the panel
  render();
  drawDetail();
  const row = $('#inst-list tr.selected');
  if (row) row.scrollIntoView({ block: 'nearest' });
}

// Called after every refresh: keeps the panel in step without disturbing a form the user is filling in.
function syncDetail() {
  const box = $('#detail');
  if (!box) return;
  const vm = selVm();
  const busy = store.act || (state.sel && state.sel.tab === 'security') || box.contains(document.activeElement);
  if (!vm || box.dataset.key !== `${vm.node}/${vm.name}` || !busy) drawDetail();
}

function drawDetail() {
  const box = $('#detail');
  if (!box) return;
  const vm = selVm();
  if (!vm) { box.hidden = true; box.innerHTML = ''; box.dataset.key = ''; state.sel = null; return; }
  const { tab } = state.sel;
  const id = `data-node="${esc(vm.node)}" data-name="${esc(vm.name)}"`;
  const on = vm.state === 'running';
  const ips = vm.nics.flatMap((n) => n.ips);
  const discs = vm.disks.filter((d) => d.device === 'cdrom' && !(d.file || '').endsWith('-seed.iso'));
  const item = (label, value) => `<div class="fact"><span class="muted">${label}</span><div>${value}</div></div>`;
  const bodies = {
    details: () => `<h3 class="first">Instance summary</h3><div class="facts">
      ${item('Instance name', esc(vm.name))}
      ${item('IP addresses', ips.length ? `<span class="mono">${esc(ips.join(', '))}</span>` : '-')}
      ${item('Instance state', `<span class="badge ${vm.state}">${vm.state}</span>`)}
      ${item('Operating system', vmLogo(vm) + esc(vm.os))}
      ${item('Instance type', `${vm.vcpus} vCPU, ${gb(vm.memory_mb)} GB memory &nbsp;<button class="link" data-act="act-open" data-kind="size">Change</button>`)}
      ${item('Node', esc(vm.node))}
      ${vm.folder ? item('Disk folder on the node', `<span class="mono">${esc(vm.folder)}</span>`) : ''}
      ${item('Region', esc(vm.region))}
      ${item('Tenant', can('access.manage') && (state.tenants || []).length > 1
        ? `<select data-vm-tenant="${esc(vm.name)}" data-node="${esc(vm.node)}" aria-label="Tenant of ${esc(vm.name)}" style="width:auto">${state.tenants.map((t) => `<option ${t.name === vm.tenant ? 'selected' : ''}>${esc(t.name)}</option>`).join('')}</select>`
        : esc(vm.tenant))}
      ${item('GPU', esc((vm.gpus || []).map((a) => gpuName(vm.node, a)).join(', ') || 'None'))}
      ${item('Volumes', `${vm.disks.filter((d) => d.device === 'disk').length}, ${vm.disks.filter((d) => d.device === 'disk').reduce((t, d) => t + (d.size_gb || 0), 0)} GB in total`)}
      ${item('Network interfaces', esc(vm.nics.map((n) => n.network).join(', ') || 'None'))}
      ${item('Firewall', vm.firewall ? 'On' : 'Off')}
      ${item('Login', `<span id="creds">${state.sel.creds || `<button class="link" data-act="creds" ${id}>Show login details</button>`}</span>`)}
      ${vm.directory ? item('Sign-in', `Active Directory: ${esc(vm.directory)} <span class="badge ${vm.directory_state === 'joined' ? 'online' : vm.directory_state === 'failed' ? 'offline' : ''}">${vm.directory_state === 'joined' ? 'joined' : vm.directory_state === 'failed' ? 'join failed' : 'joining'}</span>`) : ''}
      ${item('Users', on ? 'Listed below' : 'Shown when the instance is running')}
      ${item('Created', made(vm))}
      ${item('Starts with the node', vm.autostart ? 'Yes' : 'No')}
      ${item('Startup script', `<button class="link" data-act="startup-log" ${id} ${on ? '' : 'disabled'}>View its output</button>`)}
    </div>${on ? '<h3>Users and their rights</h3><div id="users-block"></div>' : '<p class="hint">Start the instance to see its users, reset passwords or change addresses.</p>'}`,
    users: () => `<h3 class="first">Users inside this instance</h3>${on ? '<div id="users-block"></div>' : '<p class="muted">Start the instance to see its users and reset passwords.</p>'}`,
    security: () => '<h3 class="first">Firewall (security group)</h3><div id="fw-block"><p class="muted">Loading...</p></div>',
    networking: () => `<h3 class="first">Network interfaces</h3>
      <div class="table-wrap bordered"><table><thead><tr><th>Network</th><th>IP address</th><th>MAC address</th><th></th></tr></thead><tbody>
        ${vm.nics.map((n) => `<tr><td>${esc(n.network)}</td><td class="mono">${esc(n.ips.join(', ') || '-')}</td><td class="mono">${esc(n.mac)}</td>
          <td class="actions"><button class="small" data-act="act-open" data-kind="ip" data-id="${esc(n.mac)}" ${on ? '' : 'disabled'}>Change IP</button>
            <button class="small danger" data-act="nic-remove" data-id="${esc(n.mac)}" ${vm.nics.length > 1 ? '' : 'disabled'}>Remove</button></td></tr>`).join('')}
      </tbody></table></div>
      <div class="toolbar"><button class="small" data-act="act-open" data-kind="nic">Add network interface</button></div>
      <p class="hint">Addresses on VLAN networks appear once the guest agent is running inside the instance.${on ? '' : ' Start the instance to change addresses.'}</p>`,
    storage: () => `<h3 class="first">Volumes</h3>
      <div class="table-wrap bordered"><table><thead><tr><th>Device</th><th>Role</th><th>Size</th>${vm.folder ? '<th>File on the node</th>' : ''}<th></th></tr></thead><tbody>
        ${vm.disks.filter((d) => d.device === 'disk').map((d, i) => `<tr><td class="mono">${esc(d.dev)}</td><td>${i === 0 ? 'Root volume' : 'Data volume ' + i}</td>
          <td>${d.size_gb ?? '-'} GB</td>${vm.folder ? `<td class="mono wrap">${esc(d.path || '-')}</td>` : ''}<td class="actions">${i === 0 ? '' : `<button class="small danger" data-act="vol-remove" data-id="${esc(d.dev)}">Remove</button>`}</td></tr>`).join('')}
      </tbody></table></div>
      <div class="toolbar"><button class="small" data-act="act-open" data-kind="volume">Add volume</button>
        ${discs.length ? '<button class="small" data-act="act-open" data-kind="media">Remove setup discs</button>' : ''}</div>
      ${discs.length ? `<p class="hint">Setup discs still attached: ${discs.map((d) => esc(d.file || 'empty drive')).join(', ')}. Removing them leaves only the instance's own drives.</p>` : ''}`,
  };
  box.hidden = false;
  box.dataset.key = `${vm.node}/${vm.name}`;
  box.innerHTML = `<div class="detail-head"><h2>Instance: ${esc(vm.name)}</h2>
      <div class="toolbar">
        <button data-act="console" ${id} ${on ? '' : 'disabled'}>Connect</button>
        <button data-act="start" ${id} ${on ? 'disabled' : ''}>Start</button>
        <button data-act="shutdown" ${id} ${on ? '' : 'disabled'}>Stop</button>
        <button data-act="reboot" ${id} ${on ? '' : 'disabled'}>Reboot</button>
        <button data-act="poweroff" ${id} ${on ? '' : 'disabled'}>Force stop</button>
        <button data-act="act-open" data-kind="image">Create image</button>
        ${can('infra.manage') && (state.allNodes || []).length > 1 ? '<button data-act="act-open" data-kind="move">Move to another node</button>' : ''}
        <button class="danger" data-act="delete" ${id}>Terminate</button>
        <button data-act="detail-close" aria-label="Close instance details">&#10005;</button>
      </div></div>
    <div class="tabs" role="tablist">${DETAIL_TABS.map(([key, label]) => `<button role="tab" aria-selected="${key === tab}" class="tab ${key === tab ? 'active' : ''}" data-act="detail-tab" data-id="${key}">${label}</button>`).join('')}</div>
    <div class="detail-body"><div id="act-panel"></div>${bodies[tab]()}</div>`;
  drawAction();
  if ((tab === 'users' || tab === 'details') && on) { if (state.sel.users) drawGuestUsers(); else loadGuestUsers(); }
  if (tab === 'security') {
    if (store.fw && store.fw.node === vm.node && store.fw.name === vm.name) drawFirewall(); else loadFirewall(vm);
  }
}

// One small form at a time above the instance details: change IP, add interface, add volume, resize, user.
async function openAction(kind, vm, id) {
  const act = { kind, node: vm.node, name: vm.name, family: vm.family, auto: false };
  if (kind === 'ip' || kind === 'nic') await loadPools();
  if (kind === 'ip') {
    const nic = vm.nics.find((n) => n.mac === id);
    const pool = poolFor(vm.node, nic.network);
    Object.assign(act, { mac: id, network: nic.network, gateway: '', dns: '', mode: 'manual',
      ip: nic.ips[0] ? `${nic.ips[0]}/${pool ? pool.cidr.split('/')[1] : '24'}` : '' });
  } else if (kind === 'nic') {
    if (!state.networks[vm.node]) { try { state.networks[vm.node] = await api('/networks?node=' + encodeURIComponent(vm.node)); } catch (err) { state.networks[vm.node] = []; } }
    const nets = state.networks[vm.node].filter((n) => n.active);
    Object.assign(act, { network: (nets.find((n) => !n.dhcp) || nets[0] || {}).name || '', ip: '', gateway: '' });
    act.mode = addressDefault(act);
  } else if (kind === 'volume') {
    act.size = 10;
  } else if (kind === 'size') {
    Object.assign(act, { vcpus: vm.vcpus, memory: Number(gb(vm.memory_mb)), running: vm.state === 'running' });
  } else if (kind === 'move') {
    const others = (state.allNodes || []).filter((n) => n.online && n.name !== vm.node);
    Object.assign(act, { target: (others[0] || {}).name || '', start: true, running: vm.state === 'running', others: others.map((n) => ({ name: n.name, region: n.region })) });
  } else if (kind === 'media') {
    Object.assign(act, { restart: vm.state === 'running', running: vm.state === 'running' });
  } else if (kind === 'reset') {
    const user = ((state.sel && state.sel.users && state.sel.users.users) || []).find((u) => u.name === id) || { enabled: true, password: 'set' };
    Object.assign(act, { username: id, password: '', off: !user.enabled || user.password === 'locked', enable: !user.enabled || user.password === 'locked' });
  } else if (kind === 'user') {
    Object.assign(act, { username: '', password: '', key: '', admin: false });
  } else if (kind === 'image') {
    Object.assign(act, { image: '', running: vm.state === 'running' });
  }
  store.act = act;
  drawAction();
}

// How an interface gets its address in the Add interface and Change IP forms, and what the network's IP pool offers,
// so the person sees the range and the next free address before typing anything.
const ipToInt = (ip) => ip.split('.').reduce((n, part) => n * 256 + Number(part), 0);
const intToIp = (n) => [24, 16, 8, 0].map((s) => Math.floor(n / 2 ** s) % 256).join('.');
const maskBits = (mask) => String(mask).includes('.') ? ipToInt(mask).toString(2).replace(/0/g, '').length : Number(mask);
function addressNet(act) {
  const net = (state.networks[act.node] || []).find((n) => n.name === act.network) || null;
  const pool = poolFor(act.node, act.network) || null;
  let subnet = null;           // {base, bits, example, gateway} from the pool, or from a NAT network's own addressing
  if (pool) {
    const bits = Number(pool.cidr.split('/')[1]);
    subnet = { base: pool.cidr.split('/')[0], bits, example: pool.next || pool.start, gateway: pool.gateway };
  } else if (net && net.subnet) {
    const [address, mask] = net.subnet.split('/');
    const bits = maskBits(mask);
    const base = intToIp(ipToInt(address) - (ipToInt(address) % 2 ** (32 - bits)));
    subnet = { base, bits, example: intToIp(ipToInt(base) + 50), gateway: address };
  }
  return { net, pool, subnet };
}
function addressDefault(act) {
  const { net, pool } = addressNet(act);
  if (net && net.dhcp) return 'dhcp';
  return pool && pool.next ? 'auto' : 'manual';
}
function addressFields(act, field) {
  const { net, pool, subnet } = addressNet(act);
  const adding = act.kind === 'nic';
  const modes = [];
  if (adding && net && net.dhcp) modes.push(['dhcp', 'Automatic from the network (DHCP)']);
  if (pool) modes.push(['auto', pool.next ? `Next free address from the IP pool: ${pool.next}` : 'Next free address from the IP pool (the pool is full)']);
  modes.push(['manual', 'Enter the address myself']);
  if (adding) modes.push(['none', 'No address for now']);
  if (!modes.some(([value]) => value === act.mode)) act.mode = modes[0][0];
  const info = pool
    ? `<strong>IP pool ${esc(pool.cidr)}</strong>: addresses ${esc(pool.start)} – ${esc(pool.end)}, ${pool.used} of ${pool.total} in use, ${pool.next ? 'next free <strong class="mono">' + esc(pool.next) + '</strong>' : '<strong>none free</strong>'}${pool.gateway ? `, gateway ${esc(pool.gateway)}` : ''}${pool.dns ? `, DNS ${esc(pool.dns)}` : ''}.`
    : net && net.dhcp ? `${esc(act.network)} hands out addresses itself (DHCP)${subnet ? ` in ${esc(subnet.base)}/${subnet.bits}` : ''}.`
      : `${esc(act.network)} has no IP pool, so the portal does not know its free addresses. Enter one that fits the VLAN's subnet, or create a pool under <a href="#networks">Networks and IP pools</a>.`;
  const example = subnet ? `${subnet.example}/${subnet.bits}` : '10.10.20.21/24';
  const range = pool ? ` (range ${pool.start} – ${pool.end})` : '';
  const manual = act.mode === 'manual' ? `<div class="row">
      ${field('IP address / prefix', 'ip', act.ip, `placeholder="${esc(example + range)}" title="${esc('For example ' + example + range)}"`)}
      ${field('Gateway (optional)', 'gateway', act.gateway, `placeholder="${esc(subnet && subnet.gateway ? subnet.gateway : '10.10.20.1')}"`)}
      ${act.kind === 'ip' ? field('DNS server (optional)', 'dns', act.dns, `placeholder="${esc(pool && pool.dns ? pool.dns : '8.8.8.8')}"`) : '<span></span>'}</div>` : '';
  return `<div class="row"><label class="field"><span>Address</span><select data-bind="act.mode" data-act-redraw="mode">${modes.map(([value, label]) =>
      `<option value="${value}" ${value === act.mode ? 'selected' : ''}>${esc(label)}</option>`).join('')}</select></label><span></span></div>
    <p class="hint addr-info">${info}</p>${manual}`;
}
// The typed address, with the pool's prefix added when only the address was typed; checked against the pool before sending.
function addressTyped(act) {
  const { pool, subnet } = addressNet(act);
  let typed = (act.ip || '').trim();
  if (!typed) throw new Error('Enter the IP address, for example ' + (subnet ? `${subnet.example}/${subnet.bits}` : '10.10.20.21/24') + '.');
  if (/^\d{1,3}(\.\d{1,3}){3}$/.test(typed) && subnet) typed += '/' + subnet.bits;
  if (!/^\d{1,3}(\.\d{1,3}){3}\/\d{1,2}$/.test(typed)) throw new Error('The IP address must look like 10.10.20.21/24.');
  const [address, bits] = typed.split('/');
  if (subnet && pool) {
    const size = 2 ** (32 - subnet.bits);
    if (Math.floor(ipToInt(address) / size) !== Math.floor(ipToInt(subnet.base) / size)) throw new Error(`${address} is not in this network's subnet ${pool.cidr}.`);
    if (Number(bits) !== subnet.bits) throw new Error(`This network's prefix is /${subnet.bits}, as in ${address}/${subnet.bits}.`);
    const holder = (pool.addresses || []).find((a) => a.ip === address && a.vm !== act.name);
    if (holder) throw new Error(`${address} is already used by ${holder.vm}. The next free address is ${pool.next || 'not available (the pool is full)'}.`);
  }
  return typed;
}

function drawAction() {
  const act = store.act;
  const panel = $('#act-panel');
  if (!panel) return;
  if (!act) { panel.innerHTML = ''; return; }
  const field = (label, bind, value, extra = '') => `<label class="field"><span>${label}</span><input data-bind="act.${bind}" value="${esc(value)}" autocomplete="off" spellcheck="false" ${extra}></label>`;
  const forms = {
    ip: () => [`Change IP address on ${esc(act.network)}`, `${addressFields(act, field)}
      <p class="hint">Applied inside the running instance at once and kept after a reboot. Changing the address you are connected through will drop that connection.</p>`, 'Apply'],
    nic: () => [`Add network interface`, `<div class="row"><label class="field"><span>Network</span><select data-bind="act.network" data-act-redraw="network">${(state.networks[act.node] || []).filter((n) => n.active)
        .map((n) => `<option value="${esc(n.name)}" ${n.name === act.network ? 'selected' : ''}>${esc(n.name)} (${n.dhcp ? 'NAT, internet' : n.vlan != null ? 'VLAN ' + n.vlan : 'bridged'})</option>`).join('')}</select></label><span></span></div>
      ${addressFields(act, field)}
      <p class="hint">The interface is attached without a restart${act.mode === 'none' ? '' : '; on a running instance the address is set inside it at once'}.</p>`, 'Add interface'],
    volume: () => [`Add volume`, `<div class="row">${field('Size (GB)', 'size', act.size, 'type="number" min="1" max="2000"')}<span></span><span></span></div>
      <p class="hint">Attached without a restart, then formatted and ${act.family === 'windows' ? 'given a drive letter' : 'mounted under /data'} automatically.</p>`, 'Add volume'],
    size: () => [`Change instance size`, `<div class="row">${field('vCPUs', 'vcpus', act.vcpus, 'type="number" min="1" max="64"')}${field('Memory (GB)', 'memory', act.memory, 'type="number" min="1" max="256" step="0.5"')}<span></span></div>
      <p class="hint">${act.running ? 'The new size applies after the instance is stopped and started again.' : 'The new size applies at the next start.'}</p>`, 'Save size'],
    move: () => [`Move ${esc(act.name)} to another node`, `<div class="row"><label class="field"><span>Target node</span><select data-bind="act.target">${act.others.map((n) => `<option value="${esc(n.name)}" ${n.name === act.target ? 'selected' : ''}>${esc(n.name)} (region ${esc(n.region)})</option>`).join('') || '<option value="">No other node is online</option>'}</select></label><span></span></div>
      ${act.running ? `<div class="line-item"><label><input type="checkbox" data-bind="act.start" ${act.start ? 'checked' : ''}> Start it again on the new node when the move is done</label></div>` : ''}
      <p class="hint">${act.running ? 'The instance is shut down for the move' : 'The instance is stopped, so it is moved as it is'}: its disks are copied to the target node, it is registered there with the same name, addresses, firewall and login details, and only then removed from ${esc(act.node)}. If anything fails, it stays where it is. Progress is shown at the top of the page; large disks take a while.</p>`, 'Move instance'],
    media: () => ['Remove setup discs', `<p style="margin-top:0">Takes the installer, driver and answer-file discs out of this instance so only its own drives remain. Do this only after the operating system is fully installed.</p>
      ${act.running ? `<div class="line-item"><label><input type="checkbox" data-bind="act.restart" ${act.restart ? 'checked' : ''}> Restart the instance now so the empty drives disappear (it shuts down and starts again)</label></div>` : ''}`, 'Remove discs'],
    reset: () => [`Reset the password of ${esc(act.username)}`, `<div class="row">${field('New password', 'password', act.password, 'type="password" autocomplete="new-password"')}<span></span></div>
      ${act.off ? `<div class="line-item"><label><input type="checkbox" data-bind="act.enable" ${act.enable ? 'checked' : ''}> Also enable this account (it is disabled or locked now)</label></div>` : ''}
      <p class="hint">8-64 characters, no spaces.${act.family === 'windows' ? ' Windows also wants three of: lowercase letter, capital letter, digit, symbol.' : ''} The old password stops working at once.</p>`, 'Reset password'],
    user: () => [`Add a user or reset a password`, `<div class="row">${field('User name', 'username', act.username, 'placeholder="alice"')}
        ${field(act.family === 'windows' ? 'Password' : 'Password (optional with a key)', 'password', act.password, 'type="password" autocomplete="new-password"')}</div>
      ${act.family === 'windows' ? '' : `<label class="field"><span>SSH public key (optional)</span><textarea data-bind="act.key" spellcheck="false" placeholder="ssh-ed25519 AAAA...">${esc(act.key)}</textarea></label>`}
      <div class="line-item"><label><input type="checkbox" data-bind="act.admin" ${act.admin ? 'checked' : ''}> Administrator rights</label></div>
      <p class="hint">${act.family === 'windows' ? 'Password: 8-64 characters with three of: lowercase letter, capital letter, digit, symbol. If the user already exists, only the password is updated.'
        : 'Password: 8-64 characters, no spaces. If the user already exists, only the password and key are updated.'}</p>`, 'Save user'],
    image: () => [`Create image from ${esc(act.name)}`, `<div class="row">${field('Image name', 'image', act.image, 'placeholder="web-server-v1" maxlength="30"')}<span></span></div>
      <p class="hint">${act.running
        ? `The instance is <strong>restarted twice</strong> while the image is made${act.family === 'windows' ? ' (with Windows Sysprep, which takes several minutes)' : ''}, so it is unreachable for a few minutes.
           Afterwards it runs again exactly as it was. Installed software, files and users are kept in the image; the image gets no machine identity of its own.`
        : 'The instance is stopped, so its disk is captured as it is.'}
        New instances launched from the image get their own name, addresses and passwords.</p>`, 'Create image'],
  };
  const [title, body, button] = forms[act.kind]();
  panel.innerHTML = `<div class="panel act"><h2>${title}</h2>${body}
    <span class="error" id="act-error" role="alert"></span>
    <div class="toolbar"><button class="primary" data-act="act-save">${button}</button><button data-act="act-cancel">Cancel</button></div></div>`;
  panel.scrollIntoView({ block: 'nearest' });
  const first = panel.querySelector('input, select');
  if (first) first.focus();
}

async function saveAction(button) {
  syncInputs();
  const act = store.act;
  const base = `/vms/${encodeURIComponent(act.node)}/${encodeURIComponent(act.name)}`;
  const calls = {
    ip: () => api(base + '/ip', { method: 'POST', body: { mac: act.mac, auto: act.mode === 'auto', ip: act.mode === 'manual' ? addressTyped(act) : null,
      gateway: act.mode === 'manual' ? act.gateway.trim() || null : null, dns: act.mode === 'manual' ? act.dns.trim() || null : null } }),
    nic: () => api(base + '/interfaces', { method: 'POST', body: { network: act.network, auto: act.mode === 'auto', ip: act.mode === 'manual' ? addressTyped(act) : null,
      gateway: act.mode === 'manual' ? act.gateway.trim() || null : null } }),
    volume: () => api(base + '/volumes', { method: 'POST', body: { size_gb: Number(act.size) } }),
    size: () => api(base + '/size', { method: 'PUT', body: { vcpus: Number(act.vcpus), memory_mb: Math.round(Number(act.memory) * 1024) } }),
    move: () => api(base + '/migrate', { method: 'POST', body: { target: act.target, start: !!act.start } }),
    media: () => api(base + '/media', { method: 'POST', body: { restart: !!act.restart } }),
    reset: () => api(`${base}/users/${encodeURIComponent(act.username)}/password`, { method: 'POST', body: { password: act.password, enable: !!act.enable } }),
    user: () => api(base + '/users', { method: 'POST', body: { username: act.username.trim(), password: act.password || null, ssh_key: (act.key || '').trim() || null, admin: act.admin } }),
    image: () => api(base + '/image', { method: 'POST', body: { name: act.image.trim() } }),
  };
  button.disabled = true;
  button.textContent = 'Working...';
  try {
    const result = await calls[act.kind]();
    if (act.kind === 'move') { toast(`Moving ${act.name} to ${act.target}. Progress is shown at the top of the page.`); store.act = null; state.sel = null; refresh(); return; }
    if (act.kind === 'image') { toast(`Creating image ${act.image.trim()}... Progress is shown at the top of the page.`); store.act = null; drawAction(); refresh(); return; }
    const messages = { ip: `IP address changed${result.ip ? ' to ' + result.ip : ''}.`, size: result.restart_required ? 'Size saved. Stop and start the instance to apply it.' : 'Size saved.' };
    toast(messages[act.kind] || result.result || 'Done.');
    if ((act.kind === 'reset' || act.kind === 'user') && state.sel) state.sel.users = null;      // ask the instance again
    await reopenDetail(act.node, act.name);
  } catch (err) {
    if ($('#act-error')) $('#act-error').textContent = err.message;
    button.disabled = false;
    drawActionButton(button, act.kind);
  }
}

function drawActionButton(button, kind) {
  button.textContent = { ip: 'Apply', nic: 'Add interface', volume: 'Add volume', size: 'Save size', user: 'Save user', reset: 'Reset password', media: 'Remove discs', move: 'Move instance', image: 'Create image' }[kind];
}

async function reopenDetail(node, name) {
  store.act = null;
  await refresh();
  if (state.sel && state.sel.node === node && state.sel.name === name) drawDetail();
}

async function loadFirewall(vm) {
  try {
    const [fw] = await Promise.all([api(`/vms/${encodeURIComponent(vm.node)}/${encodeURIComponent(vm.name)}/firewall`), loadGroups()]);
    store.fw = { node: vm.node, name: vm.name, family: vm.family, enabled: fw.enabled, rules: rulesFromApi(fw.rules, 'in'), outRules: rulesFromApi(fw.rules, 'out'), group: (fw.groups || [])[0] || '' };
    drawFirewall();
  } catch (err) { if ($('#fw-block')) $('#fw-block').innerHTML = `<p class="error">${esc(err.message)}</p>`; }
}

function drawFirewall() {
  const fw = store.fw;
  if (!fw || !$('#fw-block')) return;
  const groups = state.groups || [];
  const picked = groups.find((g) => g.name === fw.group);
  $('#fw-block').innerHTML = fw.enabled
    ? `<label class="field"><span>Firewall group</span><select data-bind="fw.group" data-fwgroup aria-label="Firewall group">
         <option value="" ${fw.group ? '' : 'selected'}>No group</option>
         ${groups.map((g) => `<option value="${esc(g.name)}" ${g.name === fw.group ? 'selected' : ''}>${esc(g.name)}${g.description ? ' - ' + esc(g.description) : ''}</option>`).join('')}</select></label>
       ${picked ? `<div class="panel box" style="margin-bottom:10px">${groupRulesTable(picked.rules || [])}</div>` : ''}
       <p class="hint">${picked ? 'Rules for this instance only, added to those of the group' : 'Rules for this instance'}</p>
       <h4 class="fw-dir">Inbound rules <span class="muted">who may connect to the instance</span></h4><div id="fw-rules">${rulesEditor('fw', 'rules', fw.rules, !!picked)}</div>
       <h4 class="fw-dir">Outbound rules <span class="muted">where the instance may connect to</span></h4><div id="fw-outRules">${rulesEditor('fw', 'outRules', fw.outRules, !!picked)}</div>
       <div class="toolbar"><button class="primary" data-act="fw-save">Save rules</button><button class="danger" data-act="fw-off">Turn firewall off</button></div>
       <span class="error" id="fw-error" role="alert"></span>`
    : `<p class="muted">Off: all inbound and outbound traffic reaches this instance.</p><button data-act="fw-on">Set up firewall</button>`;
}

function showUserForm(mode) {
  const add = mode === 'add';
  openDrawer(add ? 'Add user' : 'Change my password', `<form id="user-form" data-mode="${mode}">
    ${add ? '<label class="field"><span>User name</span><input id="u-name" autocomplete="off" autocapitalize="none" spellcheck="false" required><div class="hint">3-32 lowercase letters, digits, dot, dash or underscore.</div></label>'
          : '<label class="field"><span>Current password</span><input id="u-current" type="password" autocomplete="current-password" required></label>'}
    <label class="field"><span>${add ? 'Password' : 'New password'}</span><input id="u-pass" type="password" autocomplete="new-password" required><div class="hint">At least 10 characters.</div></label>
    <label class="field"><span>Repeat password</span><input id="u-pass2" type="password" autocomplete="new-password" required></label>
    <span class="error" id="u-error" role="alert"></span>
    <div class="toolbar"><button class="primary" type="submit">${add ? 'Add user' : 'Change password'}</button><button type="button" data-act="close">Cancel</button></div>
  </form>`);
  $(add ? '#u-name' : '#u-current').focus();
}

// Adding a node, in steps: 1 connect to the server, 2 see what is on it and name it, 3 choose tenants for its instances.
async function showAddNode() {
  store.nw = { step: 1, host: '', user: 'kvmadmin', pass: '', name: '', region: state.region || 'default', newRegion: '', tenant: state.tenant || 'default', newTenant: '', found: null, key: null, error: '', done: null,
    useDefault: true, disks: [], defStorage: 'default', imgStorage: 'default', hardware: '' };       // disks: the server's own storage disks, each { name, path, vms, images }
  try { store.nw.key = (await api('/pubkey')).key; } catch (err) { /* optional */ }
  if (can('hardware.view')) await loadHardware();      // so the wizard can offer the physical servers to link the node to
  drawAddNode();
}
function nodeTable(title, rows, head, cells, empty) {
  return `<h3>${title} <span class="muted">(${rows.length})</span></h3>${rows.length ? `<div class="table-wrap bordered"><table><thead><tr>${head.map((h) => `<th>${h}</th>`).join('')}</tr></thead>
    <tbody>${rows.slice(0, 40).map((r) => `<tr>${cells(r).map((c) => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>${rows.length > 40 ? `<p class="hint">and ${rows.length - 40} more.</p>` : ''}`
    : `<p class="muted">${empty}</p>`}`;
}
function drawAddNode() {
  const nw = store.nw, f = nw.found;
  const steps = ['Connect to the server', 'What is on it', 'Storage', 'Tenants for its instances'];
  const last = f && f.instances.length ? 4 : 3;       // a server without instances has no tenants step
  const head = nw.done ? '' : `<p class="muted" style="margin-top:0">Step ${nw.step} of ${nw.step === 1 ? 4 : last}: <strong>${steps[nw.step - 1]}</strong></p>`;
  const error = `<span class="error" id="nw-error" role="alert">${esc(nw.error)}</span>`;
  if (nw.done) {
    const names = Object.keys(nw.done.assigned || {});
    openDrawer('Node added', `<p><strong>${esc(nw.done.name)}</strong> is now managed by the portal, in region <strong>${esc(nw.done.region)}</strong>.</p>
      ${names.length ? `<h3>Instances taken over <span class="muted">(${names.length})</span></h3><div class="table-wrap bordered"><table><thead><tr><th>Instance</th><th>Tenant</th></tr></thead>
        <tbody>${names.map((n) => `<tr><td class="name">${esc(n)}</td><td>${esc(nw.done.assigned[n])}</td></tr>`).join('')}</tbody></table></div>` : '<p class="muted">It had no instances to take over.</p>'}
      ${(nw.done.not_assigned || []).length ? `<p class="error">Not assigned: ${esc(nw.done.not_assigned.join('; '))}</p>` : ''}
      <p class="hint">Its instances are on the Instances page. Nothing on the server was changed: they keep running as before and can still be managed with virsh.</p>`,
      '<a href="#instances" data-act="close">Open Instances</a><button class="primary" data-act="close">Done</button>');
    return;
  }
  if (nw.step === 1) {
    openDrawer('Add node', `${head}
      <p class="muted">A node is a Linux server running KVM and libvirt. The portal manages it over SSH. Instances already on it are taken over, not changed.</p>
      <label class="field"><span>Host name or IP address</span><input data-bind="nw.host" value="${esc(nw.host)}" placeholder="192.168.250.12" autocomplete="off" spellcheck="false"></label>
      <label class="field"><span>User on that server</span><input data-bind="nw.user" value="${esc(nw.user)}" autocomplete="off" spellcheck="false"><div class="hint">Must be in the "libvirt" group and able to use sudo without a password.</div></label>
      <label class="field"><span>Password of that user (optional)</span><input data-bind="nw.pass" type="password" autocomplete="new-password">
        <div class="hint">Used once to sign in and authorise the portal's key on the server, then forgotten: the portal never stores it.</div></label>
      <details><summary>Or authorise the key yourself (for servers that accept no passwords)</summary>
        ${nw.key ? `<p>Add this line to <code>~/.ssh/authorized_keys</code> of that user on the server, then continue without a password:</p><textarea readonly rows="3" class="mono">${esc(nw.key)}</textarea>`
        : '<p class="error">The portal has no SSH key yet.</p>'}</details>`,
      `${error}<button data-act="close">Cancel</button><button class="primary" data-act="nw-inspect">Connect and look</button>`);
    return;
  }
  const blocking = f.problems.filter((p) => p.level === 'error');
  if (nw.step === 2) {
    const regions = state.regions || [];
    openDrawer('Add node', `${head}
      <div class="panel box"><strong>${esc(f.hostname || f.host)}</strong> <span class="muted">${esc(f.host)}</span><br>
        ${f.cpus ? `${f.cpus} CPU cores, ${f.memory_gb} GB of memory<br>` : ''}<span class="muted">${esc([f.os, f.hypervisor].filter(Boolean).join(' - '))}</span></div>
      ${f.problems.map((p) => `<p class="${p.level === 'error' ? 'error' : 'hint'}"><strong>${p.level === 'error' ? 'Must be fixed first:' : 'Note:'}</strong> ${esc(p.text)}</p>`).join('')}
      <div class="row"><label class="field"><span>Name of the node in the portal</span><input data-bind="nw.name" value="${esc(nw.name)}" placeholder="kvm-node3" maxlength="30" autocomplete="off" spellcheck="false">
          <div class="hint">Lower-case letters, digits and dashes.</div></label>
        <label class="field"><span>Region</span><select data-bind="nw.region">${regions.map((r) => `<option ${r.name === nw.region ? 'selected' : ''}>${esc(r.name)}</option>`).join('')}</select></label></div>
      <label class="field"><span>Or put it in a new region (optional)</span><input data-bind="nw.newRegion" value="${esc(nw.newRegion)}" placeholder="name of the new region" maxlength="30" autocomplete="off" spellcheck="false"></label>
      ${can('hardware.manage') ? `<label class="field"><span>Physical server this node runs on (optional)</span><select data-bind="nw.hardware">
          <option value="">Not linked to a server in Hardware</option>
          ${(hw.list || []).filter((s) => !s.node).map((s) => `<option value="${esc(s.name)}" ${s.name === nw.hardware ? 'selected' : ''}>${esc(s.name)} (${esc([s.model, s.service_tag].filter(Boolean).join(', '))})</option>`).join('')}</select>
        <div class="hint">${(hw.list || []).some((s) => !s.node) ? 'Pick the server from Hardware to link them: the node then shows that server\'s health and power, and the server shows this node.' : 'No free server in Hardware. Add the server under Hardware, Servers first, or link it later on the Nodes page.'}</div></label>` : ''}
      ${nodeTable('Instances found', f.instances, ['Name', 'State', 'Size', 'System', 'Disks', 'Networks'],
        (i) => [`<span class="name">${esc(i.name)}</span>`, `<span class="badge ${i.state === 'running' ? 'running' : ''}">${esc(i.state)}</span>`, `${i.vcpus} vCPU, ${gb(i.memory_mb)} GB`, esc(i.os),
          `${i.disks} (${i.disk_gb} GB)<br><span class="muted mono">${esc(i.folder)}</span>`, esc(i.networks.join(', ') || 'none')], 'No instances on this server.')}
      ${nodeTable('Networks found', f.networks, ['Name', 'Kind', 'Subnet', 'State'], (n) => [esc(n.name), esc(n.kind), `<span class="mono">${esc(n.subnet || n.bridge)}</span>`, n.active ? 'active' : 'inactive'], 'No libvirt networks.')}
      ${nodeTable('Storage found', f.storage, ['Name', 'Folder', 'Free'], (s) => [esc(s.name), `<span class="mono">${esc(s.path)}</span>`, `${s.free_gb} of ${s.total_gb} GB`], 'No storage folders.')}
      ${nodeTable('Image files and installer discs found', f.images, ['File', 'Kind', 'Size'], (i) => [`<span class="mono">${esc(i.path)}</span>`, esc(i.kind), `${i.size_gb} GB`], 'No image files that are not in use.')}
      <p class="hint">Files in the storage folders that no instance uses. You can make them launchable later on the Images page.
        If you stop here, the portal's key stays authorised on the server; remove it from <code>~/.ssh/authorized_keys</code> there if you do not add the node.</p>`,
      `${error}<button data-act="nw-back">Back</button><button class="primary" data-act="nw-next" ${blocking.length ? 'disabled' : ''}>Next: storage</button>`);
    return;
  }
  if (nw.step === 3) {
    const std = f.standard_folder || { path: '/var/lib/libvirt/images', on: '', total_gb: 0, free_gb: 0 };
    const used = new Set(nw.disks.map((d) => d.path));
    const pick = (group, value, current, label) => `<label class="line-item" style="display:inline-flex;margin-right:14px"><input type="radio" name="${group}" value="${esc(value)}" ${current === value ? 'checked' : ''}> ${label}</label>`;
    const roles = (value) => `<div>${pick('nw-def', value, nw.defStorage, 'New instances go here')}${pick('nw-img', value, nw.imgStorage, 'Downloaded images and installers go here')}</div>`;
    openDrawer('Add node', `${head}
      <p class="muted">Choose where this server keeps instance disks, and where it keeps images and installer discs. Use its big data disks for this, so the system disk does not fill up.</p>
      ${nodeTable('Disks mounted on the server', f.disks || [], ['Mounted at', 'Size', 'Free', 'Type', ''],
        (d) => [`<span class="mono">${esc(d.mount)}</span>`, `${d.total_gb} GB`, `${d.free_gb} GB`, esc(d.type),
          d.mount === '/' || used.has(d.mount) ? '' : `<button class="small" data-act="nw-disk-add" data-id="${esc(d.mount)}">Use as storage</button>`], 'No mounted disks were found.')}
      <h3>The standard folder</h3>
      <div class="panel box"><label class="line-item"><input type="checkbox" data-bind="nw.useDefault" ${nw.useDefault ? 'checked' : ''}> Use the standard folder <span class="mono">${esc(std.path)}</span></label>
        <p class="hint">It lies on the disk mounted at ${esc(std.on || '/')}: ${std.free_gb} of ${std.total_gb} GB free. Untick it when the server has its own storage disks and the system disk should stay free.</p>
        ${roles('default')}</div>
      <h3>The server's own storage disks <span class="muted">(${nw.disks.length})</span></h3>
      ${nw.disks.map((d, i) => `<div class="panel box" style="margin-bottom:10px">
        <div class="row"><label class="field"><span>Storage ${i + 1}: name</span><input data-bind="nw.disks.${i}.name" value="${esc(d.name)}" placeholder="pool1" maxlength="40" autocomplete="off" spellcheck="false"></label>
          <label class="field"><span>Path of the disk on the server</span><input data-bind="nw.disks.${i}.path" value="${esc(d.path)}" placeholder="/pool1" autocomplete="off" spellcheck="false"></label></div>
        <div class="row"><label class="field"><span>Folder for instance disks</span><input data-bind="nw.disks.${i}.vms" value="${esc(d.vms)}" placeholder="${esc((d.path || '/pool1') + '/VMs')}" autocomplete="off" spellcheck="false"></label>
          <label class="field"><span>Folder for images and installer discs (ISO)</span><input data-bind="nw.disks.${i}.images" value="${esc(d.images)}" placeholder="${esc((d.path || '/pool1') + '/ISO')}" autocomplete="off" spellcheck="false"></label></div>
        <p class="hint">Leave the two folders empty to use the ones shown in grey. They are created if they do not exist; the disk itself must already be mounted.</p>
        ${roles(String(i))}
        <div class="toolbar"><button class="small danger" data-act="nw-disk-remove" data-id="${i}">Remove this storage</button></div></div>`).join('') || '<p class="muted">None added. Add one for each data disk you want the portal to use.</p>'}
      <div class="toolbar"><button data-act="nw-disk-add" data-id="">Add a storage</button></div>
      <p class="hint">More storages can be added later on the Storage page. Instances already on the server keep their disks where they are.</p>`,
      `${error}<button data-act="nw-back">Back</button><button class="primary" data-act="${f.instances.length ? 'nw-next' : 'nw-add'}">${f.instances.length ? 'Next: tenants' : 'Add node'}</button>`);
    return;
  }
  const tenants = (state.tenants || []).map((t) => t.name);
  openDrawer('Add node', `${head}
    <p class="muted">Every instance belongs to one tenant: it decides who may see and manage it, and whose quota it counts against. You can move an instance to another tenant later.</p>
    <label class="field"><span>Put the instances found into tenant</span><select data-bind="nw.tenant">${tenants.map((t) => `<option ${t === nw.tenant ? 'selected' : ''}>${esc(t)}</option>`).join('')}</select></label>
    ${can('access.manage') ? `<label class="field"><span>Or into a new tenant (optional)</span><input data-bind="nw.newTenant" value="${esc(nw.newTenant)}" placeholder="name of the new tenant" maxlength="30" autocomplete="off" spellcheck="false"></label>` : ''}
    <h3>Different tenant for single instances <span class="muted">(optional)</span></h3>
    <div class="table-wrap bordered"><table><thead><tr><th>Instance</th><th>State</th><th>Size</th><th>Tenant</th></tr></thead><tbody>
      ${f.instances.map((i) => `<tr><td class="name">${esc(i.name)}</td><td>${esc(i.state)}</td><td>${i.vcpus} vCPU, ${gb(i.memory_mb)} GB</td>
        <td><select data-nw-tenant="${esc(i.name)}" aria-label="Tenant of ${esc(i.name)}"><option value="">${i.tenant ? `keep: ${esc(i.tenant)}` : 'as chosen above'}</option>
          ${tenants.map((t) => `<option value="${esc(t)}">${esc(t)}</option>`).join('')}</select></td></tr>`).join('')}</tbody></table></div>
    <p class="hint">Taking instances over is not refused by a tenant's quota, but they count towards it from then on.</p>`,
    `${error}<button data-act="nw-back">Back</button><button class="primary" data-act="nw-add">Add node</button>`);
}
async function addNodeStep(act, button) {
  const nw = store.nw;
  syncInputs();
  nw.error = '';
  const per = {};
  document.querySelectorAll('[data-nw-tenant]').forEach((s) => { if (s.value) per[s.dataset.nwTenant] = s.value; });
  if (Object.keys(per).length || nw.step === 4) nw.per = per;
  const chosen = (group, current) => { const el = document.querySelector(`input[name="${group}"]:checked`); return el ? el.value : current; };
  if (nw.step === 3) { nw.defStorage = chosen('nw-def', nw.defStorage); nw.imgStorage = chosen('nw-img', nw.imgStorage); }
  if (act === 'nw-back') { nw.step -= 1; drawAddNode(); return; }
  if (act === 'nw-disk-add') {
    const mount = button.dataset.id || '';
    const name = (mount.split('/').filter(Boolean).pop() || '').replace(/[^A-Za-z0-9_.-]/g, '-');
    nw.disks.push({ name: nw.disks.some((d) => d.name === name) ? '' : name, path: mount, vms: '', images: '' });
    if (!nw.useDefault && nw.disks.length === 1) { nw.defStorage = '0'; nw.imgStorage = '0'; }
    drawAddNode(); return;
  }
  if (act === 'nw-disk-remove') {
    const index = Number(button.dataset.id);
    nw.disks.splice(index, 1);
    const shift = (value) => (value === 'default' ? value : Number(value) === index ? 'default' : Number(value) > index ? String(Number(value) - 1) : value);
    nw.defStorage = shift(nw.defStorage); nw.imgStorage = shift(nw.imgStorage);
    drawAddNode(); return;
  }
  // The storage choices as the portal's interface wants them; throws with a plain reason when something is missing.
  const storagePlan = () => {
    const disks = nw.disks.map((d) => ({ name: d.name.trim(), path: d.path.trim().replace(/\/+$/, ''), disk_path: d.vms.trim() || null, image_path: d.images.trim() || null }));
    if (!nw.useDefault && !disks.length) throw new Error('Choose at least one storage: the standard folder, or one of the server\'s own disks.');
    disks.forEach((d, i) => {
      if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$/.test(d.name) || d.name === 'default') throw new Error(`Storage ${i + 1}: give it a name of letters, digits, dashes, underscores or dots (not "default").`);
      if (!d.path.startsWith('/')) throw new Error(`Storage ${d.name}: give the path of the disk on the server, for example /storage/pool1.`);
    });
    if (new Set(disks.map((d) => d.name)).size !== disks.length) throw new Error('Give each storage its own name.');
    const nameOf = (value) => (value === 'default' ? (nw.useDefault ? 'default' : null) : (disks[Number(value)] || {}).name || null);
    const fallback = nw.useDefault ? 'default' : disks[0].name;
    return { use_default: nw.useDefault, storages: disks, default_storage: nameOf(nw.defStorage) || fallback, image_storage: nameOf(nw.imgStorage) || fallback };
  };
  button.disabled = true;
  try {
    if (act === 'nw-inspect') {
      if (!nw.host.trim() || !nw.user.trim()) throw new Error('Give the address of the server and the user name.');
      button.textContent = 'Connecting...';
      nw.found = await api('/nodes/inspect', { method: 'POST', body: { host: nw.host.trim(), user: nw.user.trim(), password: nw.pass || null } });
      nw.pass = '';                                    // not needed again: the key is authorised now
      if (!nw.name) nw.name = nw.found.suggested_name || '';
      nw.step = 2;
    } else if (act === 'nw-next') {
      if (!/^[a-z0-9][a-z0-9-]{0,29}$/.test(nw.name.trim())) throw new Error('Give the node a name: lower-case letters, digits and dashes.');
      if (nw.step === 3) storagePlan();                // complain here, on the page where it can be fixed
      nw.step += 1;
    } else if (act === 'nw-add') {
      const storage = storagePlan();
      if (!/^[a-z0-9][a-z0-9-]{0,29}$/.test(nw.name.trim())) throw new Error('Give the node a name: lower-case letters, digits and dashes.');
      let region = nw.region;
      if (nw.newRegion.trim()) {
        region = nw.newRegion.trim();
        if (!(state.regions || []).some((r) => r.name === region)) await api('/regions', { method: 'POST', body: { name: region, description: '' } });
      }
      let tenant = nw.tenant;
      if (nw.newTenant.trim() && nw.found.instances.length) {
        tenant = nw.newTenant.trim();
        if (!(state.tenants || []).some((t) => t.name === tenant)) await api('/tenants', { method: 'POST', body: { name: tenant, description: `Instances taken over with node ${nw.name.trim()}` } });
      }
      button.textContent = 'Adding...';
      const made = await api('/nodes', { method: 'POST', body: { name: nw.name.trim(), host: nw.found.host, user: nw.found.user, region,
        default_tenant: nw.found.instances.length ? tenant : null, tenants: nw.per || {}, ...storage } });
      nw.done = made;
      if (nw.hardware) {      // link the node to the physical server that was picked
        try { await api('/hardware/' + encodeURIComponent(nw.hardware), { method: 'PUT', body: { node: made.name } }); await loadHardware(); }
        catch (err) { toast(`The node was added, but linking it to ${nw.hardware} failed: ${err.message}`, true); }
      }
      toast(`Node ${made.name} added.`);
      refresh();
    }
  } catch (err) { nw.error = err.message; }
  drawAddNode();
}

// --------------------------------------------------------------- events ---
// Terminating asks first, and lets the disks stay on the node. For an instance the portal did not make, keeping is the suggestion.
function showTerminate(node, name) {
  const vm = (state.allVms || []).find((v) => v.node === node && v.name === name) || {};
  const disks = (vm.disks || []).filter((d) => d.device === 'disk' && d.path);
  const own = !!vm.created;
  openDrawer(`Terminate ${name}`, `<p>The instance <strong>${esc(name)}</strong> on ${esc(node)} is removed. This cannot be undone.</p>
    ${disks.length ? `<h3>Its disks <span class="muted">(${disks.length})</span></h3>
      <div class="table-wrap bordered"><table><thead><tr><th>Disk</th><th>Size</th><th>File on the node</th></tr></thead><tbody>
        ${disks.map((d) => `<tr><td>${esc(d.dev)}</td><td>${d.size_gb === null ? '-' : d.size_gb + ' GB'}</td><td class="mono">${esc(d.path)}</td></tr>`).join('')}</tbody></table></div>
      <div class="line-item"><label><input type="checkbox" id="term-disks" ${own ? 'checked' : ''}> Delete these disks too</label></div>
      <p class="hint">${own ? 'Untick to keep the disk files on the node: the data stays, and the files keep using space until you remove them yourself.'
        : 'This instance was not made by the portal, so its disks are kept unless you tick this. Kept disks stay on the node as files.'}
        Disks shared with another instance are never deleted.</p>` : '<p class="muted">It has no disks of its own.</p>'}`,
    `<button data-act="close">Cancel</button><button class="primary danger" data-act="delete-confirm" data-node="${esc(node)}" data-name="${esc(name)}">Terminate</button>`);
}
async function vmAction(node, name, action, keepDisks = false) {
  if (action === 'poweroff' && !confirm(`Force "${name}" off? Unsaved data inside it may be lost.`)) return;
  try {
    const out = await api(`/vms/${encodeURIComponent(node)}/${encodeURIComponent(name)}/action`, { method: 'POST', body: { action, keep_disks: keepDisks } });
    const done = { start: 'Starting', shutdown: 'Stopping', reboot: 'Rebooting', poweroff: 'Powered off', delete: 'Terminated' }[action];
    toast(action === 'delete' && (out.kept || []).length ? `Terminated ${name}. Kept on ${node}: ${out.kept.join(', ')}` : `${done} ${name}.`);
    if (action === 'delete' && state.sel && state.sel.name === name) { state.sel = null; store.act = null; store.fw = null; }
    refresh();
  } catch (err) { toast(err.message, true); }
}

const fwPath = () => `/vms/${encodeURIComponent(store.fw.node)}/${encodeURIComponent(store.fw.name)}/firewall`;

document.addEventListener('click', async (event) => {
  if (event.target.id === 'overlay') { if (overlayPressed) dismissDrawer(); return; }
  const el = event.target.closest('[data-act]');
  if (!el) return;
  const { act, node, name, id, root } = el.dataset;
  if (el.tagName === 'BUTTON') event.stopPropagation();
  if (act === 'isel-toggle' || act === 'isel-pick') { iconSelectAction(act, el); return; }
  if (act.startsWith('hw-') || act.startsWith('fw-')) { hwAction(act, el); return; }      // the Hardware section has its own file, hardware.js
  if (act.startsWith('al-') || act.startsWith('ar-')) { alAction(act, el); return; }
  if (act.startsWith('topo-')) { topoAction(act, el); return; }
  if (act.startsWith('rmap-')) { rmapAction(act, el); return; }
  if (act.startsWith('su-')) { signupAction(act, el); return; }
  if (act.startsWith('kv-')) { k8sVmAction(act, el); return; }      // VMs on Kubernetes: k8svms.js
  if (act.startsWith('cl-')) { clusterAction(act, el); return; }      // Kubernetes clusters: clusters.js      // sign-up and Sign-up requests: signup.js      // the world map of regions: regionmap.js      // the network map: topology.js      // alerts, notifications and the archive: monitoring.js
  const form = store.form;
  switch (act) {
    case 'close': closeDrawer(); break;
    case 'logout':
      await api('/auth/logout', { method: 'POST' }).catch(() => {});
      Object.assign(state, { user: null, vms: [], nodes: [], jobs: [], loaded: false });
      store.form = null;
      render();
      showAuth('login');
      break;
    case 'launch': location.hash = '#launch'; break;
    case 'cancel-launch': store.form = null; location.hash = '#instances'; break;
    case 'detail': showDetail(node, name); break;
    case 'console': window.open(`console.html?node=${encodeURIComponent(node)}&name=${encodeURIComponent(name)}`, `console-${node}-${name}`, 'width=1060,height=800'); break;
    case 'start': case 'shutdown': case 'reboot': case 'poweroff': vmAction(node, name, act); break;
    case 'delete': showTerminate(node, name); break;
    case 'delete-confirm': { const keep = $('#term-disks') ? !$('#term-disks').checked : false; closeDrawer(); vmAction(node, name, 'delete', keep); break; }
    case 'creds':
      try {
        const creds = await api(`/vms/${encodeURIComponent(node)}/${encodeURIComponent(name)}/credentials`);
        if (state.sel) state.sel.creds = `User <code>${esc(creds.user)}</code>, password <code>${esc(creds.password)}</code>`;
      } catch (err) { if (state.sel) state.sel.creds = 'Not available (this instance was not created by the portal).'; }
      if ($('#creds') && state.sel) $('#creds').innerHTML = state.sel.creds;
      break;
    case 'detail-tab': if (state.sel) { state.sel.tab = id; store.act = null; drawDetail(); } break;
    case 'users-reload': loadGuestUsers(); break;
    case 'detail-close': state.sel = null; store.act = null; store.fw = null; render(); break;
    case 'pick-os': syncInputs(); applyImage(state.images.find((i) => i.os === id).id); drawLaunch(); break;
    case 'add-disk': syncInputs(); if (form.data.length < 4) form.data.push({ size: 10 }); drawLaunch(); break;
    case 'remove-disk': syncInputs(); form.data.splice(Number(id), 1); drawLaunch(); break;
    case 'add-nic': {
      syncInputs();
      const nets = activeNets();
      const unused = nets.find((n) => !form.nics.some((nic) => nic.network === n.name)) || nets[0];
      if (unused && form.nics.length < 8) form.nics.push(newNic(unused.name));
      drawLaunch(); break;
    }
    case 'remove-nic': syncInputs(); form.nics.splice(Number(id), 1); drawLaunch(); break;
    case 'add-rule': syncInputs(); store[root][el.dataset.key].push({ type: 'tcp', port: '', source: '0.0.0.0/0' }); redrawRules(root, el.dataset.key); break;
    case 'remove-rule': syncInputs(); store[root][el.dataset.key].splice(Number(id), 1); redrawRules(root, el.dataset.key); break;
    case 'submit-launch': submitLaunch(el); break;
    case 'act-open': {
      const vm = selVm();
      if (vm) openAction(el.dataset.kind, vm, id);
      break;
    }
    case 'act-cancel': store.act = null; drawAction(); break;
    case 'act-save': saveAction(el); break;
    case 'vol-remove': case 'nic-remove': {
      const vm = selVm();
      const volume = act === 'vol-remove';
      if (!vm || !confirm(volume ? `Remove volume ${id} from "${vm.name}" and delete its data? This cannot be undone.` : `Remove this network interface from "${vm.name}"?`)) break;
      try {
        await api(`/vms/${encodeURIComponent(vm.node)}/${encodeURIComponent(vm.name)}/${volume ? 'volumes' : 'interfaces'}/${encodeURIComponent(id)}`, { method: 'DELETE' });
        toast(volume ? 'Volume removed.' : 'Interface removed.');
        await reopenDetail(vm.node, vm.name);
      } catch (err) { toast(err.message, true); }
      break;
    }
    case 'fw-on': store.fw.enabled = true; store.fw.rules = defaultRules(store.fw.family); store.fw.outRules = defaultOutRules(); drawFirewall(); break;
    case 'fw-save':
      syncInputs();
      try {
        await api(fwPath(), { method: 'PUT', body: { rules: [...rulesToApi(store.fw.rules, 'in'), ...rulesToApi(store.fw.outRules, 'out')], groups: store.fw.group ? [store.fw.group] : [] } });
        toast('Firewall rules saved.');
        refresh();
      } catch (err) { $('#fw-error').textContent = err.message; }
      break;
    case 'fw-off':
      if (!confirm(`Turn the firewall off for "${store.fw.name}"? All inbound and outbound traffic will pass.`)) break;
      try { await api(fwPath(), { method: 'DELETE' }); store.fw.enabled = false; store.fw.rules = []; drawFirewall(); toast('Firewall turned off.'); refresh(); } catch (err) { toast(err.message, true); }
      break;
    case 'add-node': showAddNode(); break;
    case 'node-toggle': {
      const open = !state.nodeOpen.has(name);
      if (open) state.nodeOpen.add(name); else state.nodeOpen.delete(name);
      const sel = `[data-name="${CSS.escape(name)}"]`;
      document.querySelector(`tr.nt-row${sel}`)?.classList.toggle('open', open);
      document.querySelector(`tr.nt-row${sel} .nt-toggle`)?.setAttribute('aria-expanded', open);
      const detail = document.querySelector(`tr.nt-detail[data-detail="${CSS.escape(name)}"]`);
      if (detail) detail.hidden = !open;
      break;
    }
    case 'net-goto': location.hash = '#networks'; break;
    case 'nw-inspect': case 'nw-back': case 'nw-next': case 'nw-add': case 'nw-disk-add': case 'nw-disk-remove': await addNodeStep(act, el); break;
    case 'remove-node':
      if (!confirm(`Remove node "${name}" from the portal? Its instances keep running.`)) break;
      try { await api('/nodes/' + encodeURIComponent(name), { method: 'DELETE' }); refresh(); } catch (err) { toast(err.message, true); }
      break;
    case 'pool-open': await loadPools(); showPool(node, name); break;
    case 'pool-save': {
      syncInputs();
      const p = store.pool;
      try {
        await api(`/pools/${encodeURIComponent(p.region)}/${encodeURIComponent(p.network)}`, { method: 'PUT',
          body: { cidr: p.cidr.trim(), start: p.start.trim(), end: p.end.trim(), gateway: p.gateway.trim() || null, dns: p.dns.trim() || null } });
        toast('IP pool saved.'); closeDrawer(); loadNetworks();
      } catch (err) { $('#pool-error').textContent = err.message; }
      break;
    }
    case 'pool-delete':
      if (!confirm(`Delete the IP pool of ${store.pool.network}? Instances keep their addresses, but the portal stops tracking them.`)) break;
      try { await api(`/pools/${encodeURIComponent(store.pool.region)}/${encodeURIComponent(store.pool.network)}`, { method: 'DELETE' }); toast('IP pool deleted.'); closeDrawer(); loadNetworks(); } catch (err) { toast(err.message, true); }
      break;
    case 'group-open': store.grpTarget = null; await loadGroups(); showGroup(name); break;
    case 'group-save': {
      syncInputs();
      const g = store.grp;
      try {
        await api('/firewall-groups/' + encodeURIComponent(g.name.trim()), { method: 'PUT', body: { description: g.description, rules: [...rulesToApi(g.rules, 'in'), ...rulesToApi(g.outRules, 'out')] } });
        toast('Firewall group saved.'); closeDrawer(); await loadGroups();
        if (store.grpTarget === 'launch' && store.form && $('#launch-root')) {         // edited from the launch form: back there, still chosen
          store.form.group = g.name.trim();
          store.grpTarget = null;
          drawLaunch();
        } else render();
      } catch (err) { $('#grp-error').textContent = err.message; }
      break;
    }
    case 'directory-open': await loadDirectories(); showDirectory(name); break;
    case 'directory-check': showDirectoryCheck(name); break;
    case 'directory-save': {
      syncInputs();
      const d = store.dir;
      const list = (text) => text.split(',').map((x) => x.trim()).filter(Boolean);
      try {
        await api('/directories/' + encodeURIComponent(d.name.trim()), { method: 'PUT', body: { description: d.description, domain: d.domain.trim(),
          dns: [d.dns1, d.dns2, ...list(d.dns3)].map((x) => x.trim()).filter(Boolean), join_user: d.user.trim(), join_password: d.password || null,
          ou: d.ou.trim(), login_groups: list(d.login), admin_groups: list(d.admins) } });
        toast('Active Directory domain saved.'); closeDrawer(); await loadDirectories(); render();
      } catch (err) { $('#dir-error').textContent = err.message; }
      break;
    }
    case 'directory-delete':
      if (!confirm(`Delete the Active Directory domain "${name}" from the portal? Instances that already joined stay in the domain; new instances can no longer choose it.`)) break;
      try { await api('/directories/' + encodeURIComponent(name), { method: 'DELETE' }); toast('Active Directory domain deleted.'); await loadDirectories(); render(); } catch (err) { toast(err.message, true); }
      break;
    case 'launch-group-edit': syncInputs(); store.grpTarget = 'launch'; await loadGroups(); showGroup(name); break;
    case 'group-delete':
      if (!confirm(`Delete firewall group "${name}"?`)) break;
      try { await api('/firewall-groups/' + encodeURIComponent(name), { method: 'DELETE' }); toast('Firewall group deleted.'); await loadGroups(); render(); } catch (err) { toast(err.message, true); }
      break;
    case 'region-open': rmapEditRegion(null); break;      // regionmap.js: the form with the place on the map
    case 'region-edit': rmapEditRegion(name); break;
    case 'region-delete':
      if (!confirm(`Delete region "${name}" and its IP pools?`)) break;
      try { await api('/regions/' + encodeURIComponent(name), { method: 'DELETE' }); toast('Region deleted.'); refresh(); } catch (err) { toast(err.message, true); }
      break;
    case 'region-view': state.region = name; applyRegion(); location.hash = '#dashboard'; render(); break;
    case 'regions-map': state.region = ''; state.node = ''; applyRegion(); topo.mode = 'map'; location.hash = '#topology'; break;
    case 'image-delete':
      if (!confirm(`Delete image "${name}" from ${node}? This cannot be undone.`)) break;
      try { await api(`/images/${encodeURIComponent(node)}/${encodeURIComponent(name)}`, { method: 'DELETE' }); toast('Image deleted.'); loadNodeImages(); } catch (err) { toast(err.message, true); }
      break;
    case 'add-user': await loadUsers(); showUserAccess(null); break;
    case 'edit-user': await loadUsers(); showUserAccess(name); break;
    case 'tenant-open': showTenantForm(name); break;
    case 'tenant-save': {
      syncInputs();
      const ten = store.ten;
      const body = { name: ten.name.trim(), description: ten.description, quota: Object.fromEntries(QUOTAS.map(([key]) => [key, Math.max(0, Math.round(ten[key] || 0))])) };
      try {
        if (ten.editing) await api('/tenants/' + encodeURIComponent(ten.name), { method: 'PUT', body });
        else await api('/tenants', { method: 'POST', body });
        toast(ten.editing ? 'Tenant saved.' : 'Tenant created.'); closeDrawer(); refresh();
      } catch (err) { $('#ten-error').textContent = err.message; }
      break;
    }
    case 'add-user-row': syncInputs(); form.users.push({ username: '', password: '', key: '', admin: false }); drawLaunch(); break;
    case 'remove-user': syncInputs(); form.users.splice(Number(id), 1); drawLaunch(); break;
    case 'image-open': showImageForm(); break;
    case 'image-save': saveImage(el); break;
    case 'storage-open':
      store.sto = { node, name: '', path: '', folders: true, forInstances: false, forImages: false };
      openDrawer(`Add storage on ${node}`, `<label class="field"><span>Storage name</span><input data-bind="sto.name" placeholder="pool2" maxlength="40" autocomplete="off" spellcheck="false"></label>
        <label class="field"><span>Folder on the node</span><input data-bind="sto.path" placeholder="/pool2" autocomplete="off" spellcheck="false"><div class="hint">The folder must already exist on ${esc(node)}: usually the place a data disk is mounted. Files already in it are not changed.</div></label>
        <label class="line-item"><input type="checkbox" data-bind="sto.folders" checked> <span>Keep instance disks in its <code>VMs</code> folder and images and ISOs in its <code>ISO</code> folder (created if missing)</span></label>
        <label class="line-item"><input type="checkbox" data-bind="sto.forInstances"> New instances on ${esc(node)} go to this storage</label>
        <label class="line-item"><input type="checkbox" data-bind="sto.forImages"> Downloaded images and installer ISOs of ${esc(node)} go to this storage</label>
        <span class="error" id="sto-error" role="alert"></span>
        <div class="toolbar"><button class="primary" data-act="storage-save">Add storage</button><button data-act="close">Cancel</button></div>`);
      break;
    case 'storage-save':
      syncInputs();
      try { await api('/storage/' + encodeURIComponent(store.sto.node), { method: 'POST', body: { name: store.sto.name.trim(), path: store.sto.path.trim(), folders: !!store.sto.folders, for_instances: !!store.sto.forInstances, for_images: !!store.sto.forImages } }); toast('Storage added.'); closeDrawer(); refresh(); } catch (err) { $('#sto-error').textContent = err.message; }
      break;
    case 'storage-remove':
      if (!confirm(`Stop using "${name}" on ${node} as a storage? The files in its folder are not deleted.`)) break;
      try { await api(`/storage/${encodeURIComponent(node)}/${encodeURIComponent(name)}`, { method: 'DELETE' }); toast('Storage removed.'); refresh(); } catch (err) { toast(err.message, true); }
      break;
    case 'storage-files': showStorageFiles(node, name); break;
    case 'storage-use': showImageForm({ node, storage: name, file: id, kind: el.dataset.kind }); break;
    case 'net-open': showNetworkForm(node); break;
    case 'net-save': {
      syncInputs();
      const net = store.net;
      const body = net.mode === 'vlan' ? { vlan: Number(net.vlan), parent: net.parent } : { name: net.name.trim(), bridge: net.bridge };
      el.disabled = true;
      try { await api('/networks/' + encodeURIComponent(net.node), { method: 'POST', body }); toast('VLAN added.'); closeDrawer(); loadNetworks(); } catch (err) { $('#net-error').textContent = err.message; el.disabled = false; }
      break;
    }
    case 'net-remove':
      if (!confirm(`Remove network "${name}" from ${node}?`)) break;
      try { await api(`/networks/${encodeURIComponent(node)}/${encodeURIComponent(name)}`, { method: 'DELETE' }); toast('Network removed.'); loadNetworks(); } catch (err) { toast(err.message, true); }
      break;
    case 'page-refresh': await refreshPage(el); break;
    case 'security-scan':
      el.disabled = true;
      try { await api('/admin/security/scan', { method: 'POST' }); toast('Security check started.'); } catch (err) { toast(err.message, true); }
      await loadSecurity();
      break;
    case 'security-filter': state.securityFilter = id; render(); break;
    case 'logo-upload': {
      const file = $('#logo-file').files[0];
      if (!file) { $('#logo-error').textContent = 'Choose a picture first.'; break; }
      if (file.size > 2 * 1024 * 1024) { $('#logo-error').textContent = 'The picture is too large (2 MB at most).'; break; }
      el.disabled = true;
      const sent = await fetch('/api/admin/logo', { method: 'POST', body: file, headers: { 'Content-Type': 'application/octet-stream' } });
      if (!sent.ok) { let detail = 'The logo could not be saved.'; try { detail = (await sent.json()).detail || detail; } catch (err) { /* not JSON */ } $('#logo-error').textContent = detail; el.disabled = false; break; }
      $('#logo-file').value = '';
      toast('Logo changed.');
      await loadBranding();
      reloadLogos();
      break;
    }
    case 'title-save':
    case 'title-reset': {
      const title = act === 'title-reset' ? '' : $('#portal-title').value.trim();
      if (act === 'title-save' && !title) { $('#title-error').textContent = 'Give a title, or restore the original one.'; break; }
      try {
        const done = await api('/admin/title', { method: 'PUT', body: { title } });
        document.activeElement.blur(); applyTitle(done.title); toast(act === 'title-reset' ? 'Original title restored.' : 'Title changed.'); await loadBranding();
      } catch (err) { $('#title-error').textContent = err.message; }
      break;
    }
    case 'logo-reset':
      if (!confirm('Go back to the logo that came with the portal? Your uploaded logo is deleted.')) break;
      try { await api('/admin/logo', { method: 'DELETE' }); toast('Original logo restored.'); } catch (err) { toast(err.message, true); }
      await loadBranding();
      reloadLogos();
      break;
    case 'key-rotate':
      if (!confirm('Create a new portal key and install it on every node? The old key stops working on the nodes once the new one is proven.')) break;
      el.disabled = true; el.textContent = 'Rotating...';
      try { state.rotation = await api('/admin/ssh-key/rotate', { method: 'POST' }); toast('The portal key was rotated.'); } catch (err) { toast(err.message, true); }
      await loadPortalKey();
      break;
    case 'script-open': if (!state.scripts) await loadScripts(); showScriptForm(name); break;
    case 'script-new': syncInputs(); showScriptForm('', formImage().family, true); break;
    case 'script-save': await saveScript(); break;
    case 'script-delete':
      if (!confirm(`Delete startup script "${name}"? Instances that already ran it are not affected.`)) break;
      try { await api('/scripts/' + encodeURIComponent(name), { method: 'DELETE' }); toast('Script deleted.'); await loadScripts(); render(); } catch (err) { toast(err.message, true); }
      break;
    case 'startup-log': showStartupLog(node, name); break;
    case 'eye': {
      const box = el.parentElement.querySelector('input');
      const show = box.type === 'password';
      box.type = show ? 'text' : 'password';
      el.classList.toggle('on', show);
      el.setAttribute('aria-pressed', String(show));
      el.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
      break;
    }
    case 'dash-refresh': await Promise.all([refresh(), loadKeys(), loadGroups(), loadPools()]); render(); toast('Refreshed.'); break;
    case 'key-open': showKeyForm(''); break;
    case 'key-save': await saveKey(); break;
    case 'key-download': if (store.keyFile) downloadText(store.keyFile.name, store.keyFile.text); break;
    case 'key-delete':
      if (!confirm(`Delete key pair "${name}"? Instances that already use it keep working.`)) break;
      try { await api('/keys/' + encodeURIComponent(name), { method: 'DELETE' }); toast('Key pair deleted.'); await loadKeys(); render(); } catch (err) { toast(err.message, true); }
      break;
    case 'role-open': if (!state.permissions) await loadRoles(); showRole(id); break;
    case 'role-save': {
      syncInputs();
      const body = { label: store.role.label, description: store.role.description, permissions: [...document.querySelectorAll('[data-role-perm]:checked')].map((box) => box.value) };
      try {
        if (store.role.id) await api('/roles/' + encodeURIComponent(store.role.id), { method: 'PUT', body });
        else await api('/roles', { method: 'POST', body });
        toast(store.role.id ? 'Role saved.' : 'Role created.'); closeDrawer(); loadRoles();
      } catch (err) { $('#role-error').textContent = err.message; }
      break;
    }
    case 'role-reset':
      if (!confirm(`Reset role "${name}" to its original name and permissions?`)) break;
      try { await api('/roles/' + encodeURIComponent(id), { method: 'DELETE' }); toast('Role reset.'); loadRoles(); } catch (err) { toast(err.message, true); }
      break;
    case 'role-delete':
      if (!confirm(`Delete role "${name}"?`)) break;
      try { await api('/roles/' + encodeURIComponent(id), { method: 'DELETE' }); toast('Role deleted.'); loadRoles(); } catch (err) { toast(err.message, true); }
      break;
    case 'tenant-delete':
      if (!confirm(`Delete tenant "${name}"?`)) break;
      try { await api('/tenants/' + encodeURIComponent(name), { method: 'DELETE' }); toast('Tenant deleted.'); refresh(); } catch (err) { toast(err.message, true); }
      break;
    case 'change-password': showUserForm('password'); break;
    case 'delete-user':
      if (!confirm(`Delete user "${name}"? They will be signed out immediately.`)) break;
      try { await api('/users/' + encodeURIComponent(name), { method: 'DELETE' }); toast('User deleted.'); loadUsers(); } catch (err) { toast(err.message, true); }
      break;
    case 'job-log': state.openJobs.has(id) ? state.openJobs.delete(id) : state.openJobs.add(id); renderJobs(); break;
    case 'job-dismiss': await api('/jobs/' + id, { method: 'DELETE' }).catch(() => {}); refresh(); break;
    default: break;
  }
});

document.addEventListener('change', async (event) => {
  const el = event.target;
  if (el.dataset.alKind !== undefined) { syncInputs(); drawAlChannel(); return; }
  if (el.dataset.actRedraw !== undefined && store.act) {      // the Add interface / Change IP forms: show what the chosen network offers
    syncInputs();
    if (el.dataset.actRedraw === 'network') { store.act.mode = addressDefault(store.act); store.act.ip = ''; store.act.gateway = ''; }
    drawAction();
    return;
  }
  if (el.dataset.hwPower !== undefined) { hwPower(el); return; }
  if (el.dataset.hwSpan !== undefined) { hw.span = el.value; el.blur(); loadHwTab(); return; }
  if (el.dataset.nodeHardware) {      // on the Nodes page: link the node to a physical server, or unlink it
    const nodeName = el.dataset.nodeHardware, before = (hw.list || []).find((s) => s.node === nodeName);
    try {
      if (before && before.name !== el.value) await api('/hardware/' + encodeURIComponent(before.name), { method: 'PUT', body: { node: '' } });
      if (el.value) await api('/hardware/' + encodeURIComponent(el.value), { method: 'PUT', body: { node: nodeName } });
      toast(el.value ? `${nodeName} is linked to ${el.value}.` : `${nodeName} is no longer linked to a server.`);
    } catch (err) { toast(err.message, true); }
    await loadHardware(); render();
    return;
  }
  if (el.dataset.hwRedraw !== undefined || el.dataset.hwDrive !== undefined) { hwVolumeRedraw(); return; }
  if (el.id === 'region-select' || el.id === 'node-select') {
    if (el.id === 'region-select') state.region = el.value; else state.node = el.value;
    applyRegion();
    if (state.view === 'launch') {      // keep what was typed on the launch form while its node is still in the chosen scope
      if (store.form && $('#launch-root')) syncInputs();
      if (!store.form || !state.nodes.some((n) => n.name === store.form.node && n.online)) { store.form = null; openLaunch(); }
    }
    render();                      // show the narrowed view at once from what is already loaded ...
    await refresh();                // ... then fetch everything fresh for the new scope
    loadView();
    return;
  }
  if (el.id === 'tenant-select') {
    state.tenant = el.value;
    applyRegion();
    if (store.form) store.form.tenant = el.value || store.form.tenant;
    render();
    await refresh();
    loadView();
    return;
  }
  if (el.id === 'usr-role') { syncUserScope(); return; }
  if (el.dataset.imgMode !== undefined) { syncInputs(); store.img.mode = el.value; drawImageForm(); return; }
  if (el.dataset.imgRedraw !== undefined) { syncInputs(); if (el.dataset.imgRedraw === 'node') { await loadStorage(store.img.node); store.img.storage = 'default'; } drawImageForm(); return; }
  if (el.dataset.netMode !== undefined) { syncInputs(); store.net.mode = el.value; drawNetworkForm(); return; }
  if (el.dataset.keyMode !== undefined) { syncInputs(); store.key.mode = el.value; drawKeyForm(); return; }
  if (el.dataset.fwgroup !== undefined && store.fw) { syncInputs(); drawFirewall(); return; }      // another group on an instance's Security tab
  if (el.dataset.keypick !== undefined && el.value === '__new__') {      // keep everything typed so far, then ask for the new key
    el.value = '';
    syncInputs();
    showKeyForm(el.dataset.bind);
    return;
  }
  if (el.dataset.scope && el.value === '*' && el.checked) {      // "All" replaces the individual ticks
    document.querySelectorAll(`[data-scope="${el.dataset.scope}"]`).forEach((box) => { if (box !== el) box.checked = false; });
    return;
  }
  if (el.dataset.scope && el.checked) { const all = $(`[data-scope="${el.dataset.scope}"][value="*"]`); if (all) all.checked = false; return; }
  if (el.dataset.vmTenant) {
    try { await api(`/vms/${encodeURIComponent(el.dataset.node)}/${encodeURIComponent(el.dataset.vmTenant)}/tenant`, { method: 'PUT', body: { tenant: el.value } }); toast(`${el.dataset.vmTenant} now belongs to ${el.value}.`); } catch (err) { toast(err.message, true); }
    refresh();
    return;
  }
  if (el.dataset.nodeRegion) {
    try { await api(`/nodes/${encodeURIComponent(el.dataset.nodeRegion)}/region`, { method: 'PUT', body: { region: el.value } }); toast(`${el.dataset.nodeRegion} moved to region ${el.value}.`); } catch (err) { toast(err.message, true); }
    refresh();
    return;
  }
  if (el.dataset.ruleType) { syncInputs(); redrawRules(...el.dataset.ruleType.split(':')); return; }
  if (!store.form || !$('#launch-root') || !el.closest('#launch-root')) return;
  if (el.id === 'f-node') {
    syncInputs();
    store.form.gpus = [];
    store.form.node = el.value;
    await loadLaunchNets();
    try { state.images = await api('/images?node=' + encodeURIComponent(store.form.node)); } catch (err) { /* keep the previous list */ }
    if (!formImage()) { store.form.image = state.images[0].id; applyImage(state.images[0].id); }   // custom images belong to one node
    drawLaunch();
  } else if (el.dataset.redraw === 'nic') {
    syncInputs();
    const index = Number(el.dataset.bind.split('.')[2]);
    store.form.nics[index] = newNic(el.value);
    drawLaunch();
  } else if (el.dataset.redraw === 'image') {
    const picked = el.value;
    syncInputs();
    applyImage(picked);
    drawLaunch();
  } else if (el.dataset.redraw !== undefined) {
    syncInputs();
    drawLaunch();
  } else if (el.dataset.gpu) {
    syncInputs();
    drawSummary();
  }
});

document.addEventListener('input', (event) => {
  if (event.target.id === 'activity-find') { state.activityFind = event.target.value; renderActivity(); return; }
  if (store.form && event.target.closest('#launch-root') && event.target.dataset.bind) { syncInputs(); drawSummaryKeepError(); }
});

function drawSummaryKeepError() {
  const message = $('#f-error') ? $('#f-error').textContent : '';
  drawSummary();
  if ($('#f-error')) $('#f-error').textContent = message;
}

document.addEventListener('submit', async (event) => {
  if (event.target.id === 'auth-form') {
    event.preventDefault();
    const setup = $('#auth').dataset.mode === 'setup';
    if (setup && $('#a-pass').value !== $('#a-pass2').value) { $('#a-error').textContent = 'The two passwords do not match.'; return; }
    try {
      const result = await api(setup ? '/auth/setup' : '/auth/login', { method: 'POST', body: { username: $('#a-user').value, password: $('#a-pass').value } });
      state.user = result.user;
      state.me = result;
      $('#auth').hidden = true;
      $('#auth').innerHTML = '';
      afterSignIn();
    } catch (err) { $('#a-error').textContent = err.message; }
  } else if (event.target.id === 'access-form') {
    event.preventDefault();
    syncInputs();
    const name = event.target.dataset.name;
    const ticked = (kind) => [...document.querySelectorAll(`[data-scope="${kind}"]:checked`)].map((box) => box.value);
    const body = { username: store.usr.username, password: store.usr.password || null, role: store.usr.role, regions: ticked('regions'), tenants: ticked('tenants'), services: ticked('services') };
    try {
      if (name) await api('/users/' + encodeURIComponent(name), { method: 'PUT', body });
      else await api('/users', { method: 'POST', body });
      toast(name ? 'Access saved.' : 'User added.');
      closeDrawer();
      loadUsers();
    } catch (err) { $('#usr-error').textContent = err.message; }
  } else if (event.target.id === 'user-form') {
    event.preventDefault();
    if ($('#u-pass').value !== $('#u-pass2').value) { $('#u-error').textContent = 'The two passwords do not match.'; return; }
    try {
      if (event.target.dataset.mode === 'add') {
        await api('/users', { method: 'POST', body: { username: $('#u-name').value, password: $('#u-pass').value } });
        toast('User added.');
      } else {
        await api('/auth/password', { method: 'POST', body: { current: $('#u-current').value, new: $('#u-pass').value } });
        toast('Password changed.');
      }
      closeDrawer();
      loadUsers();
    } catch (err) { $('#u-error').textContent = err.message; }
  }
});

document.addEventListener('keydown', (event) => { if (event.key === 'Escape' && !$('#overlay').hidden) dismissDrawer(); });

function route() {
  if (store.form && $('#launch-root')) syncInputs();      // leaving the launch page: remember what was typed, it is there again on return
  const view = location.hash.slice(1);
  state.view = ['dashboard', 'instances', 'images', 'nodes', 'topology', 'networks', 'groups', 'directories', 'hardware', 'firmware', 'alerts', 'archive', 'regions', 'tenants', 'users', 'signups', 'roles', 'keys', 'scripts', 'storage', 'security', 'portalkey', 'activity', 'branding', 'launch', 'k8s', 'clusters', 'k8s-vms', 'k8s-images'].includes(view) ? view : (state.me && currentService() === 'k8s' ? 'k8s' : 'dashboard');
  const needs = { images: 'instances.create', networks: 'instances.create', groups: 'instances.modify', directories: 'infra.manage', hardware: 'hardware.view', firmware: 'hardware.view', alerts: 'monitoring.manage', archive: 'monitoring.manage', nodes: 'infra.manage', topology: 'infra.manage', regions: 'infra.manage',
    tenants: 'access.manage', users: 'access.manage', signups: 'access.manage', roles: 'access.manage', clusters: 'infra.manage', 'k8s-vms': 'instances.view', 'k8s-images': 'images.manage', keys: 'instances.create', scripts: 'instances.create', storage: 'infra.manage', security: 'access.manage', portalkey: 'access.manage', activity: 'access.manage', branding: 'access.manage', launch: 'instances.create' }[state.view];
  if (state.me && needs && !can(needs)) state.view = 'dashboard';        // pages this role cannot use
  const kvmOnly = ['instances', 'images', 'networks', 'directories', 'nodes', 'storage', 'scripts', 'launch'];
  if (state.me && (kvmOnly.includes(state.view) || state.view === 'dashboard') && !hasService('kvm')) state.view = 'k8s';      // an account without KVM
  if (state.me && K8S_VIEWS.includes(state.view) && !hasService('k8s')) state.view = 'dashboard';
  render();
  loadView();
  if (state.view === 'launch' && !store.form) openLaunch();
}

// Fetches what the page in view shows beyond instances and nodes. Runs when a page opens and when the region, node or tenant is switched.
function loadView() {
  if (!state.user) return Promise.resolve();
  const view = state.view;
  const again = () => { if (state.view === view) render(); };
  if (view === 'groups') return loadGroups().then(again);
  if (view === 'directories') return loadDirectories().then(again);
  if (view === 'hardware') return loadHardware().then(again);
  if (view === 'firmware') return loadFirmware().then(again);
  if (view === 'alerts') { al.dirty = false; return loadAlerts().then(again); }
  if (view === 'archive') { ar.dirty = false; return loadArchive().then(again); }
  if (view === 'images') return loadNodeImages();
  if (view === 'networks') return loadNetworks();
  if (view === 'topology') { topo.sig = ''; rmap.sig = ''; return loadTopology(); }
  if (view === 'nodes') return Promise.all([loadNetworks(), can('hardware.view') ? loadHardware() : null]).then(again);
  if (view === 'users') return loadUsers();
  if (view === 'signups') return Promise.all([loadSignups(), state.roles ? null : loadRoles()]);
  if (view === 'k8s-vms' || view === 'k8s-images') return loadK8sVms();
  if (view === 'k8s' || view === 'clusters') return cl.sel && view === 'clusters' ? loadCluster() : loadClusters();
  if (view === 'dashboard') return Promise.all([loadKeys(), loadGroups(), loadPools()]).then(again);
  if (view === 'roles') return loadRoles();
  if (view === 'keys') return loadKeys().then(again);
  if (view === 'scripts') return loadScripts().then(again);
  if (view === 'activity') return loadActivity();
  if (view === 'branding') return loadBranding();
  if (view === 'security') return loadSecurity();
  if (view === 'portalkey') return loadPortalKey();
  return Promise.resolve();
}

// The Refresh button at the top of a page: everything the page shows is fetched again.
async function refreshPage(button) {
  button.disabled = true;
  try { await api('/vms?fresh=1'); } catch (err) { /* the refresh below reports it */ }      // ask the nodes now instead of reusing the last answer
  await refresh();
  await loadView();
  if (state.view === 'instances' && state.sel) { state.sel.users = null; state.sel.creds = ''; store.fw = null; if (!store.act) drawDetail(); }
  toast(state.offline ? 'The portal cannot be reached.' : 'Refreshed.', state.offline);
}
window.addEventListener('hashchange', route);

// On a phone the menu is hidden at the left; the three-line button shows and hides it.
function setMenu(open) {
  document.body.classList.toggle('menu-open', open);
  $('#menu-toggle').setAttribute('aria-expanded', String(open));
}
$('#menu-toggle').addEventListener('click', () => setMenu(!document.body.classList.contains('menu-open')));
$('#menu-backdrop').addEventListener('click', () => setMenu(false));
$('#sidebar').addEventListener('click', (event) => { if (event.target.closest('a')) setMenu(false); });
document.addEventListener('keydown', (event) => { if (event.key === 'Escape') setMenu(false); });
window.addEventListener('resize', () => { if (window.innerWidth > 900) setMenu(false); });

boot();
// Background refresh, kept light: nothing while the tab is hidden, every 15 seconds when idle, every 5 while something is being created or moved.
setInterval(() => {
  if (document.hidden || !state.user) return;
  const busy = (state.jobs || []).some((j) => j.status === 'running');
  if (Date.now() - (state.lastRefresh || 0) >= (busy ? 5000 : 15000)) refresh();
}, 5000);
document.addEventListener('visibilitychange', () => { if (!document.hidden && state.user && Date.now() - (state.lastRefresh || 0) > 5000) refresh(); });
