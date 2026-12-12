// One console page for both kinds of screen: VNC (noVNC) and SPICE (spice-html5).
// The portal says which kind the instance has; the viewer for it is loaded only then.
const params = new URLSearchParams(location.search);
const node = params.get('node'), name = params.get('name');
const cluster = params.get('cluster'), ns = params.get('ns');      // a VM on Kubernetes
const status = document.getElementById('status');
const screen = document.getElementById('screen');
const unlock = document.getElementById('unlock'), passwordBox = document.getElementById('screen-password');
document.getElementById('title').textContent = name + ' @ ' + (cluster || node);
document.title = name + ' - console';
const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
const base = `/api/vms/${encodeURIComponent(node)}/${encodeURIComponent(name)}`;
const url = cluster
  ? `${scheme}://${location.host}/api/k8s/console/${encodeURIComponent(cluster)}/${encodeURIComponent(ns)}/${encodeURIComponent(name)}`
  : `${scheme}://${location.host}/api/console/${encodeURIComponent(node)}/${encodeURIComponent(name)}`;
const lost = 'Disconnected (is the instance running, and are you still signed in to the portal?)';

let viewer = null;      // { disconnect(), ctrlAltDel() }

async function connectVnc() {
  const { default: RFB } = await import('/novnc/core/rfb.js');
  const rfb = new RFB(screen, url);
  rfb.scaleViewport = true;
  rfb.addEventListener('connect', () => { status.textContent = 'Connected'; rfb.focus(); });
  rfb.addEventListener('disconnect', () => { status.textContent = lost; });
  return { disconnect: () => rfb.disconnect(), ctrlAltDel: () => rfb.sendCtrlAltDel() };
}

async function connectSpice(needsPassword) {
  const spice = await import('/spice/src/main.js');
  screen.classList.add('spice');
  let conn = null;
  const ask = (text) => { status.textContent = text; unlock.hidden = false; passwordBox.value = ''; passwordBox.focus(); };
  const open = (password) => {
    unlock.hidden = true;
    status.textContent = 'Connecting...';
    screen.innerHTML = '';
    conn = new spice.SpiceMainConn({
      uri: url, screen_id: 'screen', message_id: 'spice-messages', password,
      onsuccess: () => { status.textContent = 'Connected'; },
      onerror: (error) => {
        try { conn.stop(); } catch (e) { /* already closed */ }
        if (error && error.message === 'Permission denied.') ask('That password was not accepted. Try again:');
        else status.textContent = lost;
      },
    });
  };
  unlock.onsubmit = (event) => { event.preventDefault(); open(passwordBox.value); };
  if (needsPassword) ask('This screen is protected by a password:'); else open('');
  return { disconnect: () => { unlock.hidden = true; try { conn && conn.stop(); } catch (e) { /* already closed */ } screen.innerHTML = ''; }, ctrlAltDel: () => conn && spice.sendCtrlAltDel(conn) };
}

async function connect() {
  if (viewer) viewer.disconnect();
  viewer = null;
  status.textContent = 'Connecting...';
  let kind;
  if (cluster) {         // KubeVirt gives VNC
    try { viewer = await connectVnc(); } catch (err) { status.textContent = 'The viewer could not be loaded.'; }
    return;
  }
  try {
    const res = await fetch(`/api${base.slice(4)}/console-kind`);
    const data = await res.json();
    if (!res.ok) { status.textContent = data.detail || 'The console cannot be opened.'; return; }
    if (!data.running) { status.textContent = 'The instance is not running. Start it, then press Reconnect.'; return; }
    kind = data;
  } catch (err) { status.textContent = 'The portal cannot be reached.'; return; }
  try {
    viewer = kind.kind === 'spice' ? await connectSpice(kind.password) : await connectVnc();
  } catch (err) { status.textContent = 'The viewer for this kind of screen could not be loaded.'; }
}
document.getElementById('cad').onclick = () => viewer && viewer.ctrlAltDel();
document.getElementById('reconnect').onclick = connect;
connect();
