// Sign-up of new customers, the e-mail confirmation link, and the Sign-up requests page where administrators
// approve (choosing tenant, quota, role, regions and services) or reject them. The server: backend/accounts.py.
const SERVICE_LABELS = { kvm: 'KVM virtual machines', k8s: 'VMs on Kubernetes' };
const hasService = (service) => !!state.me && (state.me.services || ['kvm', 'k8s']).includes(service);
const su = { list: null, settings: null, filter: 'waiting', count: 0 };

// ------------------------------------------------------------ public side ---
// Under the sign-in form: a way to sign up, when sign-up is switched on.
async function authExtras() {
  const box = $('#auth-alt');
  if (!box) return;
  try {
    const info = await api('/auth/signup-info');
    if (info.enabled && $('#auth-alt')) $('#auth-alt').innerHTML = 'New here? <button type="button" class="link" data-act="su-show">Create an account</button>';
  } catch (err) { /* sign-up is simply not offered */ }
}

async function showSignup() {
  let info = { verification: false, min_password: 10 };
  try { info = await api('/auth/signup-info'); } catch (err) { /* defaults */ }
  $('#auth').dataset.mode = 'signup';
  const field = (id, label, attrs = '', hint = '') => `<label class="field"><span>${label}</span><input id="${id}" ${attrs}>${hint ? `<div class="hint">${hint}</div>` : ''}</label>`;
  $('#auth').innerHTML = `<div class="auth-card panel su-card">
    <img class="auth-logo su-logo" src="logo.png" alt="${esc(state.title || 'VM Manager')}">
    <h1 class="auth-title">Create an account</h1>
    <form id="signup-form" novalidate>
      <p class="muted">After you sign up${info.verification ? ' and confirm your e-mail address' : ''}, an administrator reviews your request. You can use the portal once it is approved.</p>
      ${field('s-name', 'Full name', 'autocomplete="name" maxlength="80" required')}
      ${field('s-email', 'Work e-mail', 'type="email" autocomplete="email" maxlength="254" required')}
      <div class="row">${field('s-company', 'Company', 'autocomplete="organization" maxlength="80"')}${field('s-country', 'Country', 'autocomplete="country-name" maxlength="60"')}</div>
      ${field('s-phone', 'Phone (optional)', 'type="tel" autocomplete="tel" maxlength="25"')}
      ${field('s-user', 'User name', 'autocomplete="username" autocapitalize="none" spellcheck="false" maxlength="32" required', '3-32 lowercase letters, digits, dot, dash or underscore. You sign in with it.')}
      ${field('s-pass', 'Password', 'type="password" autocomplete="new-password" required', `At least ${info.min_password} characters.`)}
      ${field('s-pass2', 'Repeat password', 'type="password" autocomplete="new-password" required')}
      <label class="su-trap" aria-hidden="true">Website <input id="s-website" tabindex="-1" autocomplete="off"></label>
      <button class="primary" type="submit">Sign up</button>
      <span class="error" id="s-error" role="alert"></span>
    </form>
    <p class="auth-alt">Already have an account? <button type="button" class="link" data-act="su-login">Sign in</button></p>
  </div>`;
  $('#auth').hidden = false;
  $('#s-name').focus();
}

function signupDone(title, text) {
  $('#auth').dataset.mode = 'signup-done';
  $('#auth').innerHTML = `<div class="auth-card panel su-card">
    <img class="auth-logo su-logo" src="logo.png" alt="${esc(state.title || 'VM Manager')}">
    <h1 class="auth-title">${esc(title)}</h1>
    <p class="su-done">${text}</p>
    <button class="primary" type="button" data-act="su-login">Go to sign in</button></div>`;
  $('#auth').hidden = false;
}

async function submitSignup() {
  const v = (id) => $(id).value;
  if (v('#s-pass') !== v('#s-pass2')) { $('#s-error').textContent = 'The two passwords do not match.'; return; }
  const button = $('#signup-form button[type=submit]');
  button.disabled = true;
  try {
    const result = await api('/auth/signup', { method: 'POST', body: { name: v('#s-name'), email: v('#s-email'), company: v('#s-company'), country: v('#s-country'),
      phone: v('#s-phone'), username: v('#s-user'), password: v('#s-pass'), website: v('#s-website') } });
    if (result.status === 'unverified') signupDone('Check your e-mail', `We sent a link to <strong>${esc(v('#s-email'))}</strong>. Open it within 24 hours to confirm your address; then an administrator reviews your request.`);
    else signupDone('Thank you for signing up', 'Your request is waiting for approval by an administrator. You will get an e-mail when your account is ready, and can then sign in with the user name and password you chose.');
  } catch (err) {
    $('#s-error').textContent = err.message;
    button.disabled = false;
  }
}

// The link in the confirmation mail opens the portal at #verify=<token>.
async function checkVerifyLink() {
  const found = location.hash.match(/^#verify=([A-Za-z0-9_-]{20,100})$/);
  if (!found) return false;
  history.replaceState(null, '', location.pathname);      // the token is used once; keep it out of the address bar and history
  try {
    const result = await api('/auth/verify', { method: 'POST', body: { token: found[1] } });
    signupDone('E-mail address confirmed', `Thank you, ${esc(result.name)}. Your request is now waiting for approval by an administrator. You will get an e-mail when your account is ready.`);
  } catch (err) {
    signupDone('This link does not work', esc(err.message));
  }
  return true;
}

// ------------------------------------------------------------- admin side ---
async function loadSignups() {
  try { [su.list, su.settings] = await Promise.all([api('/signups'), api('/signups/settings')]); } catch (err) { su.list = su.list || []; }
  su.count = (su.list || []).filter((s) => s.status === 'pending').length;
  markSignupCount();
  if (state.view === 'signups') render();
}
async function loadSignupCount() {
  if (!can('access.manage')) return;
  try { su.list = await api('/signups'); } catch (err) { return; }
  su.count = su.list.filter((s) => s.status === 'pending').length;
  markSignupCount();
}
function markSignupCount() {
  const link = document.querySelector('a[data-view="signups"]');
  if (!link) return;
  let badge = link.querySelector('.nav-count');
  if (!su.count) { if (badge) badge.remove(); return; }
  if (!badge) { badge = document.createElement('span'); badge.className = 'nav-count'; link.append(badge); }
  badge.textContent = su.count;
  badge.title = `${su.count} waiting for approval`;
}

const SU_STATUS = { unverified: ['E-mail not confirmed', ''], pending: ['Waiting for approval', 'paused'], approved: ['Approved', 'done'], rejected: ['Rejected', 'failed'] };

function renderSignups() {
  $('#view-title').textContent = 'Sign-up requests';
  $('#view-actions').innerHTML = '<button data-act="su-settings">Sign-up settings</button>';
  const all = su.list;
  if (!all) { $('#view').innerHTML = '<div class="panel empty">Loading...</div>'; return; }
  const groups = { waiting: (s) => s.status === 'pending' || s.status === 'unverified', approved: (s) => s.status === 'approved', rejected: (s) => s.status === 'rejected', all: () => true };
  const shown = all.filter(groups[su.filter]);
  const n = (key) => all.filter(groups[key]).length;
  const settings = su.settings || {};
  const tabs = [['waiting', 'Waiting'], ['approved', 'Approved'], ['rejected', 'Rejected'], ['all', 'All']].map(([key, label]) =>
    `<button class="su-tab ${su.filter === key ? 'active' : ''}" data-act="su-filter" data-id="${key}">${label} <span class="muted">${n(key)}</span></button>`).join('');
  const row = (s) => {
    const [label, cls] = SU_STATUS[s.status] || [s.status, ''];
    return `<tr>
      <td><span class="name">${esc(s.name)}</span><br><span class="muted">${esc(s.company || '-')}${s.country ? ' · ' + esc(s.country) : ''}</span></td>
      <td>${esc(s.email)}${s.email_confirmed ? ' <span class="nt-tag" title="The e-mail address was confirmed through the link">confirmed</span>' : ''}<br><span class="muted">${esc(s.phone || '')}</span></td>
      <td class="mono">${esc(s.username)}</td>
      <td><span class="badge ${cls}">${label}</span>${s.status === 'approved' ? `<br><span class="muted">tenant ${esc(s.tenant)} · ${esc((s.services || []).map((x) => SERVICE_LABELS[x] || x).join(', '))}</span>`
        : s.status === 'rejected' && s.reason ? `<br><span class="muted">${esc(s.reason)}</span>` : ''}</td>
      <td class="nowrap">${esc(s.created)}${s.decided ? `<br><span class="muted">${s.status === 'approved' ? 'approved' : 'rejected'} ${esc(s.decided)} by ${esc(s.decided_by)}</span>` : ''}</td>
      <td class="actions">
        ${s.status === 'pending' || s.status === 'rejected' ? `<button class="small primary" data-act="su-approve" data-id="${esc(s.id)}">Approve</button>` : ''}
        ${s.status === 'pending' || s.status === 'unverified' ? `<button class="small" data-act="su-reject" data-id="${esc(s.id)}">Reject</button>` : ''}
        ${s.status !== 'pending' ? `<button class="small danger" data-act="su-delete" data-id="${esc(s.id)}" title="Remove this request from the list. An approved user's account stays.">Delete</button>` : ''}</td></tr>`;
  };
  $('#view').innerHTML = `
    <div class="panel su-state ${settings.enabled ? '' : 'off'}">
      <div><strong>Sign-up is ${settings.enabled ? 'on' : 'off'}.</strong>
        ${settings.enabled ? `Anyone who opens the portal can ask for an account. ${settings.verify_email && settings.mail_ready ? 'They confirm their e-mail address first.'
          : settings.mail_ready ? 'E-mail addresses are not confirmed.' : 'No mail server is set up under Alerts and notifications, so e-mail addresses are not confirmed and nobody is mailed.'}`
          : 'The sign-in page does not offer it.'}
        New requests have no access until you approve them.</div>
      <button class="small" data-act="su-settings">Change</button></div>
    <div class="su-tabs" role="tablist">${tabs}</div>
    <div class="panel table-wrap"><table>
      <thead><tr><th>Name and company</th><th>E-mail and phone</th><th>User name</th><th>Status</th><th>Asked</th><th></th></tr></thead>
      <tbody>${shown.map(row).join('') || `<tr><td colspan="6" class="muted">${su.filter === 'waiting' ? 'Nobody is waiting.' : 'None.'}</td></tr>`}</tbody></table></div>
    <p class="hint">On approval the person becomes a user of the tenant you choose (a new one with its own quota, or an existing one), with the role, regions and services you give. They sign in with the user name and password they chose.</p>`;
}

function showApprove(id) {
  const s = (su.list || []).find((x) => x.id === id);
  if (!s) return;
  const suggested = (s.company || s.username).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 30) || 'customer';
  const taken = (state.tenants || []).some((t) => t.name === suggested);
  store.ap = { tenantMode: 'new', tenant: taken ? '' : suggested, existing: (state.tenants || [])[0] ? state.tenants[0].name : '', description: s.company || s.name,
    instances: 5, vcpus: 16, memory_gb: 32, disk_gb: 500, role: 'member' };
  const roles = (state.roles || []).filter((r) => r.id !== 'superadmin');
  const regions = state.regions || [];
  const num = (key, label) => `<label class="field"><span>${label}</span><input type="number" min="0" data-bind="ap.${key}" value="${store.ap[key]}"></label>`;
  openDrawer(`Approve ${s.name}`, `<form id="approve-form" data-id="${esc(id)}">
    <dl class="kv su-who"><dt>Name</dt><dd>${esc(s.name)}</dd><dt>Company</dt><dd>${esc(s.company || '-')}</dd><dt>E-mail</dt><dd>${esc(s.email)}${s.email_confirmed ? ' (confirmed)' : ' (not confirmed)'}</dd>
      <dt>User name</dt><dd class="mono">${esc(s.username)}</dd>${s.country ? `<dt>Country</dt><dd>${esc(s.country)}</dd>` : ''}</dl>
    <h3>Services</h3>
    <div class="su-choices">${Object.entries(SERVICE_LABELS).map(([key, label]) => `<label class="su-choice"><input type="checkbox" data-ap-service value="${key}" ${key === 'kvm' ? 'checked' : ''}>
      <span><strong>${label}</strong><br><span class="muted">${key === 'kvm' ? 'Machines on the KVM nodes of the chosen regions.' : 'Machines on the Kubernetes clusters of the chosen regions (clusters are being added to the portal).'}</span></span></label>`).join('')}</div>
    <h3>Tenant</h3>
    <div class="su-choices">
      <label class="su-choice"><input type="radio" name="ap-mode" value="new" data-ap-mode checked><span><strong>A new tenant</strong> for this customer, with its own quota</span></label>
      <label class="su-choice"><input type="radio" name="ap-mode" value="existing" data-ap-mode ${(state.tenants || []).length ? '' : 'disabled'}><span><strong>An existing tenant</strong>, sharing its machines and quota</span></label></div>
    <div id="ap-new">
      <div class="row"><label class="field"><span>Tenant name</span><input data-bind="ap.tenant" value="${esc(store.ap.tenant)}" maxlength="30" autocomplete="off" spellcheck="false" placeholder="acme"></label>
        <label class="field"><span>Description</span><input data-bind="ap.description" value="${esc(store.ap.description)}" maxlength="120" autocomplete="off"></label></div>
      <p class="hint" style="margin-top:0">Quota of the new tenant (0 = no limit):</p>
      <div class="row su-quota">${num('instances', 'Instances')}${num('vcpus', 'vCPUs')}${num('memory_gb', 'Memory (GB)')}${num('disk_gb', 'Disk (GB)')}</div></div>
    <div id="ap-existing" hidden><label class="field"><span>Tenant</span><select data-bind="ap.existing">${(state.tenants || []).map((t) => `<option ${t.name === store.ap.existing ? 'selected' : ''}>${esc(t.name)}</option>`).join('')}</select></label></div>
    <h3>Role</h3>
    <label class="field"><select data-bind="ap.role" aria-label="Role">${roles.map((r) => `<option value="${esc(r.id)}" ${r.id === 'member' ? 'selected' : ''}>${esc(r.label)} - ${esc(r.description)}</option>`).join('')}</select></label>
    <h3>Regions</h3>
    <div class="su-regions">${regions.map((r) => `<label class="su-region"><input type="checkbox" data-ap-region value="${esc(r.name)}"> ${esc(r.name)}${r.place ? ` <span class="muted">${esc(r.place)}</span>` : ''}</label>`).join('') || '<p class="muted">No regions yet.</p>'}</div>
    <span class="error" id="ap-error" role="alert"></span>
    <div class="toolbar"><button class="primary" type="submit">Approve and create the account</button><button type="button" data-act="close">Cancel</button></div>
  </form>`);
}

async function submitApprove(form) {
  syncInputs();
  const ap = store.ap;
  const mode = (document.querySelector('[data-ap-mode]:checked') || {}).value || 'new';
  const ticked = (attr) => [...document.querySelectorAll(`[${attr}]:checked`)].map((b) => b.value);
  const body = { new_tenant: mode === 'new', tenant: mode === 'new' ? ap.tenant.trim() : ap.existing, description: ap.description, role: ap.role,
    quota: { instances: +ap.instances || 0, vcpus: +ap.vcpus || 0, memory_gb: +ap.memory_gb || 0, disk_gb: +ap.disk_gb || 0 },
    services: ticked('data-ap-service'), regions: ticked('data-ap-region') };
  if (!body.services.length) { $('#ap-error').textContent = 'Choose at least one service.'; return; }
  if (!body.regions.length) { $('#ap-error').textContent = 'Choose at least one region.'; return; }
  try {
    const result = await api(`/signups/${encodeURIComponent(form.dataset.id)}/approve`, { method: 'POST', body });
    toast(result.mailed ? 'Approved. The customer was told by e-mail.' : 'Approved. No e-mail was sent (no mail server): tell the customer they can sign in.');
    closeDrawer();
    state.tenants = await api('/tenants').catch(() => state.tenants);
    loadSignups();
  } catch (err) { $('#ap-error').textContent = err.message; }
}

function showReject(id) {
  const s = (su.list || []).find((x) => x.id === id);
  if (!s) return;
  openDrawer(`Reject ${s.name}`, `<form id="reject-form" data-id="${esc(id)}">
    <p>${esc(s.name)} (${esc(s.email)}) gets no account.${s.email_confirmed ? ' They are told by e-mail, with the reason if you give one.' : ''}</p>
    <label class="field"><span>Reason (optional)</span><input id="rj-reason" maxlength="300" autocomplete="off"></label>
    <span class="error" id="rj-error" role="alert"></span>
    <div class="toolbar"><button class="danger" type="submit">Reject</button><button type="button" data-act="close">Cancel</button></div></form>`);
}

function showSignupSettings() {
  const s = su.settings || { enabled: true, verify_email: true, public_url: '' };
  openDrawer('Sign-up settings', `<form id="su-settings-form">
    <label class="su-choice"><input type="checkbox" id="ss-enabled" ${s.enabled ? 'checked' : ''}><span><strong>Allow sign-up</strong><br><span class="muted">The sign-in page offers "Create an account". New accounts have no access until approved here.</span></span></label>
    <label class="su-choice"><input type="checkbox" id="ss-verify" ${s.verify_email ? 'checked' : ''}><span><strong>Confirm e-mail addresses</strong><br><span class="muted">${s.mail_ready ? 'People open a link sent to their address before their request reaches you.'
      : 'Needs an e-mail channel under Alerts and notifications; none is set up, so this has no effect yet.'}</span></span></label>
    <label class="field"><span>Public address of the portal (optional)</span><input id="ss-url" value="${esc(s.public_url || '')}" placeholder="https://portal.example.com" autocomplete="off" spellcheck="false">
      <div class="hint">Used in the links of the e-mails. Empty: the address the person signed up through.</div></label>
    <p class="hint">To be told when someone waits for approval, switch on the rule "Someone signs up and waits for approval" under <a href="#alerts">Alerts and notifications</a>.</p>
    <span class="error" id="ss-error" role="alert"></span>
    <div class="toolbar"><button class="primary" type="submit">Save</button><button type="button" data-act="close">Cancel</button></div></form>`);
}

async function signupAction(act, el) {
  if (act === 'su-show') return showSignup();
  if (act === 'su-login') { history.replaceState(null, '', location.pathname); $('#auth').dataset.mode = ''; return showAuth('login'); }
  if (act === 'su-filter') { su.filter = el.dataset.id; return render(); }
  if (act === 'su-approve') return showApprove(el.dataset.id);
  if (act === 'su-reject') return showReject(el.dataset.id);
  if (act === 'su-settings') return showSignupSettings();
  if (act === 'su-delete') {
    const s = (su.list || []).find((x) => x.id === el.dataset.id);
    if (!s || !confirm(`Remove the sign-up request of ${s.name} from the list?${s.status === 'approved' ? ' Their account stays.' : ''}`)) return;
    try { await api('/signups/' + encodeURIComponent(s.id), { method: 'DELETE' }); toast('Request removed.'); loadSignups(); } catch (err) { toast(err.message, true); }
  }
}

document.addEventListener('submit', async (event) => {
  const form = event.target;
  if (form.id === 'signup-form') { event.preventDefault(); submitSignup(); }
  else if (form.id === 'approve-form') { event.preventDefault(); submitApprove(form); }
  else if (form.id === 'reject-form') {
    event.preventDefault();
    try {
      const result = await api(`/signups/${encodeURIComponent(form.dataset.id)}/reject`, { method: 'POST', body: { reason: $('#rj-reason').value } });
      toast(result.mailed ? 'Rejected. The person was told by e-mail.' : 'Rejected.');
      closeDrawer();
      loadSignups();
    } catch (err) { $('#rj-error').textContent = err.message; }
  } else if (form.id === 'su-settings-form') {
    event.preventDefault();
    try {
      await api('/signups/settings', { method: 'PUT', body: { enabled: $('#ss-enabled').checked, verify_email: $('#ss-verify').checked, public_url: $('#ss-url').value } });
      toast('Sign-up settings saved.');
      closeDrawer();
      loadSignups();
    } catch (err) { $('#ss-error').textContent = err.message; }
  }
});
document.addEventListener('change', (event) => {
  if (event.target.matches('[data-ap-mode]')) {
    const existing = event.target.value === 'existing';
    $('#ap-new').hidden = existing;
    $('#ap-existing').hidden = !existing;
  }
});
