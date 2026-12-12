// Network diagram (opened from the Nodes page): every node, the VLANs and shared networks that join nodes, and the instances on each node with
// one line per network interface. Drawn from what the portal already knows (nodes, instances, each node's networks
// and VLANs), so a node or instance that is added shows up at the next refresh without anything to redraw by hand.
const topo = { mode: 'map', zoom: 1, sig: '', pinned: null, hover: null, vlans: {}, loadedAt: 0, loading: false, links: {}, info: {} };

const TOPO_PALETTE = ['#019ff8', '#e07a00', '#7b4bd6', '#1d8102', '#c2185b', '#0f8b8d', '#a05a00', '#5c6bc0', '#6b7f12', '#d13212'];
const TOPO_LOCAL = '#8a96a0';
const TOPO = { colW: 340, gap: 46, left: 24, portalY: 18, portalH: 46, nodeY: 116, nodeH: 92, lane: 15, busGap: 26, keyRow: 18, vmGap: 10 };

// Networks and VLANs of every node shown, fetched again every minute while the page is open.
async function loadTopology() {
  if (topo.loading) return;
  topo.loading = true;
  try {
    await Promise.all(state.nodes.filter((n) => n.online).map(async (node) => {
      const [nets, vlans] = await Promise.all([
        api('/networks?node=' + encodeURIComponent(node.name)).catch(() => null),
        api('/node-vlans?node=' + encodeURIComponent(node.name)).catch(() => null)]);
      if (nets) state.networks[node.name] = nets;
      topo.vlans[node.name] = vlans || topo.vlans[node.name] || { vlans: [], netplan_files: null };
    }));
    topo.loadedAt = Date.now();
  } finally {
    topo.loading = false;
  }
  if (state.view === 'topology') render();
}

const topoShort = (text, max) => { text = String(text ?? ''); return text.length > max ? text.slice(0, Math.max(1, max - 1)) + '…' : text; };
const topoSegKey = (lane) => lane.vlan != null ? 'vlan:' + lane.vlan : lane.shared ? 'net:' + lane.name : null;
const topoOnLane = (nic, lane) => nic.network === lane.name || nic.network === lane.bridge;

// The lanes of one node: one per network an instance can be on (libvirt networks), plus VLANs that exist on the node
// (running, in netplan, or made in the portal) without being offered to instances, plus bridges instances use directly.
function topoLanes(node, vms) {
  const nets = node.online ? (state.networks[node.name] || []) : [];
  const vlanInfo = (topo.vlans[node.name] || {}).vlans || [];
  const lanes = nets.map((net) => {
    const host = vlanInfo.find((v) => (net.vlan != null && v.id === net.vlan) || (v.bridge && v.bridge === net.bridge));
    const vlan = net.vlan != null ? net.vlan : host ? host.id : null;
    return { name: net.name, bridge: net.bridge, vlan, mode: net.mode, active: net.active, subnet: net.subnet,
      uplink: net.uplink || (host && host.interface), trunk: net.trunk || (host && host.parent),
      shared: vlan != null || net.mode === 'bridge', sources: host ? host.sources : [], netplanFile: host && host.netplan_file, offered: true };
  });
  for (const v of vlanInfo) {
    if (v.id == null || lanes.some((l) => l.vlan === v.id)) continue;
    lanes.push({ name: v.interface, bridge: v.bridge, vlan: v.id, mode: 'host', active: v.up, uplink: v.interface, trunk: v.parent,
      shared: true, sources: v.sources, netplanFile: v.netplan_file, offered: false });
  }
  for (const vm of vms) {
    for (const nic of vm.nics) {
      if (nic.network && !lanes.some((l) => topoOnLane(nic, l))) {
        lanes.push({ name: nic.network, bridge: nic.network, vlan: null, mode: 'bridge', active: true, shared: true, sources: [], offered: true });
      }
    }
  }
  const rank = (l) => (l.vlan != null ? 0 : l.shared ? 1 : 2);
  return lanes.sort((a, b) => rank(a) - rank(b) || (a.vlan ?? 0) - (b.vlan ?? 0) || a.name.localeCompare(b.name));
}

function topoLaneKind(l) {
  const from = [];
  if ((l.sources || []).includes('netplan')) from.push(`netplan ${l.netplanFile || ''}`.trim());
  if ((l.sources || []).includes('portal')) from.push('made in the portal');
  const origin = from.length ? ` · ${from.join(', ')}` : '';
  if (l.vlan != null) {
    return `VLAN ${l.vlan}${l.uplink ? ` · ${l.uplink}${l.trunk ? ' on ' + l.trunk : ''}` : ''}${origin}${l.offered ? '' : ' · not offered to instances'}${l.active ? '' : ' · down'}`;
  }
  if (l.shared) return `bridged / overlay network${l.bridge && l.bridge !== l.name ? ' · ' + l.bridge : ''}`;
  if (l.mode === 'nat') return `NAT, this node only${l.subnet ? ' · ' + l.subnet.replace('/255.255.255.0', '/24') : ''}`;
  return `${l.mode}, this node only${l.subnet ? ' · ' + l.subnet : ''}`;
}

// The path a packet takes from an instance's interface through this lane, in words.
function topoRoute(vm, nic, lane, model) {
  const steps = [`${vm.name} (${nic.mac})`, `network ${lane.name}`];
  if (lane.bridge && lane.bridge !== lane.name) steps.push(`bridge ${lane.bridge}`);
  const seg = model.segs.get(topoSegKey(lane));
  const others = seg ? seg.members.filter((m) => m !== vm.node) : [];
  if (lane.vlan != null) {
    if (lane.uplink) steps.push(`${lane.uplink} (tag ${lane.vlan})`);
    if (lane.trunk) steps.push(`trunk ${lane.trunk} on ${vm.node}`);
    steps.push(others.length ? `VLAN ${lane.vlan} to ${others.join(', ')}` : `VLAN ${lane.vlan} (no other node shown carries it)`);
  } else if (lane.shared) {
    steps.push(others.length ? `shared with ${others.join(', ')}` : 'not on another node shown');
  } else if (lane.mode === 'nat') {
    steps.push(`NAT through ${vm.node}'s own address`, 'outside networks');
  } else {
    steps.push(`only inside ${vm.node}`);
  }
  return steps.join(' → ');
}

function topoModel() {
  const cols = state.nodes.map((node) => {
    const vms = state.vms.filter((v) => v.node === node.name).sort((a, b) => a.name.localeCompare(b.name));
    return { node, vms, lanes: topoLanes(node, vms) };
  });
  const segs = new Map();
  cols.forEach((col) => col.lanes.forEach((lane) => {
    const key = topoSegKey(lane);
    if (!key) return;
    if (!segs.has(key)) segs.set(key, { key, vlan: lane.vlan, name: lane.name, members: [], lanes: [] });
    const seg = segs.get(key);
    if (!seg.members.includes(col.node.name)) seg.members.push(col.node.name);
    seg.lanes.push({ node: col.node.name, lane });
  }));
  const ordered = [...segs.values()].sort((a, b) => (a.vlan == null) - (b.vlan == null) || (a.vlan ?? 0) - (b.vlan ?? 0) || a.name.localeCompare(b.name));
  ordered.forEach((seg, i) => { seg.color = TOPO_PALETTE[i % TOPO_PALETTE.length]; seg.index = i; });
  return { cols, segs: new Map(ordered.map((s) => [s.key, s])), ordered };
}

function topoSignature() {
  return JSON.stringify([state.nodes.map((n) => [n.name, n.online, n.host, n.region, n.local]),
    state.nodes.map((n) => [state.networks[n.name], topo.vlans[n.name]]),
    state.vms.map((v) => [v.node, v.name, v.state, v.tenant, v.os, v.nics])]);
}

function renderTopology() {
  if (topo.mode === 'map') { topo.sig = ''; return renderRegionMap(); }      // the world map of regions: regionmap.js
  $('#view-title').textContent = state.region ? `Network diagram: region ${state.region}` : 'Network diagram: all regions';
  $('#view-actions').innerHTML = `<button data-act="rmap-map" title="All regions on the world map">&larr; World map</button><button data-act="topo-back" title="Back to the Nodes page">Nodes</button><span class="topo-zoom"><button class="small" data-act="topo-zoom" data-id="out" title="Zoom out">&minus;</button>
    <span class="muted" id="topo-zoom-level">${Math.round(topo.zoom * 100)}%</span>
    <button class="small" data-act="topo-zoom" data-id="in" title="Zoom in">+</button>
    <button class="small" data-act="topo-zoom" data-id="fit" title="Fit the whole map in the window">Fit</button></span>`;
  const missing = state.nodes.some((n) => n.online && (!state.networks[n.name] || !topo.vlans[n.name]));
  if (!topo.loading && (missing || Date.now() - topo.loadedAt > 60000)) loadTopology();
  const sig = topoSignature();
  if ($('#topo-root') && sig === topo.sig) return;            // nothing changed: keep the drawing, the zoom and what is kept
  topo.sig = sig;
  const wrap = $('#topo-wrap');
  const scroll = wrap ? [wrap.scrollLeft, wrap.scrollTop] : null;
  if (!state.nodes.length) {
    $('#view').innerHTML = '<div class="panel empty">No nodes yet. Add one on the Nodes page and it appears here.</div>';
    return;
  }
  const model = topoModel();
  $('#view').innerHTML = `<div id="topo-root" class="topo">
      <div class="topo-wrap panel" id="topo-wrap">${topoSvg(model)}</div>
      <aside class="topo-info panel" id="topo-info"></aside>
    </div>
    ${topoLegend()}
    ${topoSummary(model)}`;
  topoApplyZoom();
  if (scroll) { $('#topo-wrap').scrollLeft = scroll[0]; $('#topo-wrap').scrollTop = scroll[1]; }
  if (topo.pinned && !topo.info[topo.pinned]) topo.pinned = null;
  topoFocus(topo.pinned);
}

function topoSvg(model) {
  const T = TOPO;
  const links = {};
  const info = {};
  const link = (a, b) => { (links[a] = links[a] || new Set()).add(b); (links[b] = links[b] || new Set()).add(a); };
  const S = model.ordered.length;
  const busY = (seg) => T.nodeY + T.nodeH + 34 + seg.index * T.busGap;
  const keyTop = T.nodeY + T.nodeH + 34 + S * T.busGap + 8;
  const maxLanes = Math.max(1, ...model.cols.map((c) => c.lanes.length));
  const vmTop = keyTop + maxLanes * T.keyRow + 22;
  const colX = (i) => T.left + i * (T.colW + T.gap);
  const width = T.left * 2 + model.cols.length * T.colW + (model.cols.length - 1) * T.gap;
  const back = [];     // shared buses, drawn first so the lanes and joins sit on top
  const parts = [];
  let height = vmTop + 40;

  // The portal at the top, reaching every node over SSH.
  const px = width / 2 - 110;
  parts.push(`<g class="topo-el" data-id="portal"><rect x="${px}" y="${T.portalY}" width="220" height="${T.portalH}" rx="8" class="topo-portal"/>
    <text x="${width / 2}" y="${T.portalY + 20}" class="topo-title" text-anchor="middle">VM Manager portal</text>
    <text x="${width / 2}" y="${T.portalY + 36}" class="topo-sub" text-anchor="middle">manages the nodes over SSH</text></g>`);
  info.portal = { kind: 'portal' };

  model.cols.forEach((col, i) => {
    const x0 = colX(i);
    const n = col.node;
    const nodeId = 'node:' + n.name;
    info[nodeId] = { kind: 'node', col };
    link(nodeId, 'portal');
    link('mgmt:' + n.name, nodeId);
    link('mgmt:' + n.name, 'portal');
    info['mgmt:' + n.name] = { kind: 'node', col };
    parts.push(`<g class="topo-el" data-id="mgmt:${esc(n.name)}"><path d="M${width / 2} ${T.portalY + T.portalH} C ${width / 2} ${T.nodeY - 20}, ${x0 + T.colW / 2} ${T.portalY + T.portalH + 20}, ${x0 + T.colW / 2} ${T.nodeY}" class="topo-mgmt"/>
      <title>The portal reaches ${esc(n.name)} over SSH${n.host ? ' at ' + esc(n.host) : ''}</title></g>`);
    const running = col.vms.filter((v) => v.state === 'running').length;
    parts.push(`<g class="topo-el topo-node ${n.online ? '' : 'off'}" data-id="${esc(nodeId)}">
      <rect x="${x0}" y="${T.nodeY}" width="${T.colW}" height="${T.nodeH}" rx="8"/>
      <circle cx="${x0 + 16}" cy="${T.nodeY + 20}" r="5" class="${n.online ? 'dot-on' : 'dot-off'}"/>
      <text x="${x0 + 28}" y="${T.nodeY + 24}" class="topo-title">${esc(topoShort(n.name, 30))}</text>
      <text x="${x0 + 14}" y="${T.nodeY + 44}" class="topo-sub">${esc(topoShort([n.host ? 'SSH ' + n.host : n.local ? 'controller' : '', 'region ' + n.region].filter(Boolean).join(' · '), 50))}</text>
      <text x="${x0 + 14}" y="${T.nodeY + 62}" class="topo-sub">${n.online ? `${col.vms.length} instance${col.vms.length === 1 ? '' : 's'} · ${running} running` : esc(topoShort(n.error || 'offline', 48))}</text>
      <text x="${x0 + 14}" y="${T.nodeY + 80}" class="topo-sub">${n.online ? `${col.lanes.filter((l) => l.vlan != null).length} VLANs · ${col.lanes.length} networks` : ''}</text></g>`);

    // One lane per network of this node: from the node down past the shared buses to the last instance that uses it.
    const laneX = (k) => x0 + 14 + k * T.lane;
    const vmX = x0 + 14 + col.lanes.length * T.lane + 14;
    const vmW = x0 + T.colW - vmX;
    let y = vmTop;
    const laneEnd = col.lanes.map((lane, k) => keyTop + k * T.keyRow);
    const vmParts = [];
    col.vms.forEach((vm) => {
      const vmId = `vm:${vm.node}/${vm.name}`;
      const h = Math.max(48, 20 + vm.nics.length * 14);
      const ips = vm.nics.flatMap((nic) => nic.ips);
      info[vmId] = { kind: 'vm', vm, col };
      link(vmId, nodeId);
      const taps = vm.nics.map((nic, j) => {
        const k = col.lanes.findIndex((l) => topoOnLane(nic, l));
        if (k < 0) return '';
        const lane = col.lanes[k];
        const ty = y + 14 + j * 14;
        laneEnd[k] = Math.max(laneEnd[k], ty);
        const seg = model.segs.get(topoSegKey(lane));
        const laneId = `lane:${n.name}#${k}`;
        const nicId = `nic:${vm.node}/${vm.name}/${nic.mac}`;
        link(nicId, vmId); link(nicId, laneId); link(vmId, laneId);
        if (seg) { link(vmId, 'seg:' + seg.key); link(nicId, 'seg:' + seg.key); }
        info[nicId] = { kind: 'nic', vm, nic, col };
        const color = seg ? seg.color : TOPO_LOCAL;
        return `<g class="topo-el" data-id="${esc(nicId)}"><line x1="${laneX(k)}" y1="${ty}" x2="${vmX}" y2="${ty}" class="topo-tap" stroke="${color}"/>
          <circle cx="${laneX(k)}" cy="${ty}" r="3.5" fill="${color}"/>
          <title>${esc(topoRoute(vm, nic, lane, model))}${nic.ips.length ? '\nIP ' + esc(nic.ips.join(', ')) : ''}</title></g>`;
      }).join('');
      vmParts.push(`${taps}<g class="topo-el topo-vm ${vm.state === 'running' ? 'running' : 'stopped'}" data-id="${esc(vmId)}">
        <rect x="${vmX}" y="${y}" width="${vmW}" height="${h}" rx="6"/>
        <circle cx="${vmX + 12}" cy="${y + 16}" r="4" class="${vm.state === 'running' ? 'dot-on' : 'dot-off'}"/>
        <text x="${vmX + 22}" y="${y + 20}" class="topo-name">${esc(topoShort(vm.name, Math.floor((vmW - 30) / 7.2)))}</text>
        <text x="${vmX + 10}" y="${y + 37}" class="topo-sub">${esc(topoShort(ips.length ? ips.join(', ') : `${vm.state} · no address seen`, Math.floor((vmW - 16) / 6.2)))}</text>
        <title>${esc(vm.name)} on ${esc(vm.node)} · ${esc(vm.state)}\n${vm.nics.length} network interface${vm.nics.length === 1 ? '' : 's'}${ips.length ? '\nIP ' + esc(ips.join(', ')) : ''}</title></g>`);
      y += h + T.vmGap;
    });
    if (n.online && !col.vms.length) {
      vmParts.push(`<text x="${vmX}" y="${vmTop + 18}" class="topo-sub">No instances on this node.</text>`);
      y += 30;
    }
    height = Math.max(height, y + 20);

    col.lanes.forEach((lane, k) => {
      const seg = model.segs.get(topoSegKey(lane));
      const laneId = `lane:${n.name}#${k}`;
      info[laneId] = { kind: 'lane', lane, col, seg };
      link(laneId, nodeId);
      if (seg) link(laneId, 'seg:' + seg.key);
      const color = seg ? seg.color : TOPO_LOCAL;
      const keyY = keyTop + k * T.keyRow;
      const room = Math.floor((x0 + T.colW - vmX) / 5.9);
      const name = topoShort(lane.name, 16);
      parts.push(`<g class="topo-el" data-id="${esc(laneId)}">
        <line x1="${laneX(k)}" y1="${T.nodeY + T.nodeH}" x2="${laneX(k)}" y2="${laneEnd[k]}" class="topo-lane ${lane.active ? '' : 'down'}" stroke="${color}"/>
        ${seg ? `<circle cx="${laneX(k)}" cy="${busY(seg)}" r="4.5" fill="${color}" class="topo-join"/>` : ''}
        <line x1="${laneX(k)}" y1="${keyY}" x2="${vmX - 4}" y2="${keyY}" class="topo-keyline" stroke="${color}"/>
        <text x="${vmX}" y="${keyY + 4}" class="topo-key"><tspan class="topo-key-name">${esc(name)}</tspan> ${esc(topoShort(topoLaneKind(lane), room - name.length - 1))}</text>
        <title>${esc(lane.name)} on ${esc(n.name)}: ${esc(topoLaneKind(lane))}</title></g>`);
    });
    parts.push(...vmParts);
  });

  // Shared buses: a VLAN (or bridged network of the same name) across every node that carries it.
  model.ordered.forEach((seg) => {
    const xs = seg.lanes.map(({ node, lane }) => {
      const i = model.cols.findIndex((c) => c.node.name === node);
      return colX(i) + 14 + model.cols[i].lanes.indexOf(lane) * T.lane;
    });
    const lone = seg.members.length < 2;
    const x1 = Math.min(...xs) - 10;
    const x2 = Math.max(...xs) + (lone ? 90 : 10);
    const yb = busY(seg);
    const segId = 'seg:' + seg.key;
    info[segId] = { kind: 'seg', seg };
    seg.members.forEach((m) => link(segId, 'node:' + m));
    const label = `${seg.vlan != null ? 'VLAN ' + seg.vlan : seg.name}${lone ? ' · only on ' + seg.members[0] : ' · ' + seg.members.length + ' nodes'}`;
    // the label sits just right of the first node's lanes, where nothing else is drawn at this height
    const first = model.cols.findIndex((c) => c.node.name === seg.members[0]);
    const lx = colX(first) + 14 + model.cols[first].lanes.length * T.lane + 10;
    back.push(`<g class="topo-el" data-id="${esc(segId)}"><line x1="${x1}" y1="${yb}" x2="${Math.max(x2, lx + label.length * 6.3 + 14)}" y2="${yb}" class="topo-bus ${lone ? 'lone' : ''}" stroke="${seg.color}"/>
      <rect x="${lx - 4}" y="${yb - 17}" width="${label.length * 6.3 + 10}" height="14" rx="3" class="topo-buslabel-bg"/>
      <text x="${lx + 1}" y="${yb - 6}" class="topo-buslabel" fill="${seg.color}">${esc(label)}</text>
      <title>${esc(label)}${seg.members.length > 1 ? ': ' + esc(seg.members.join(', ')) : ''}</title></g>`);
  });

  topo.links = Object.fromEntries(Object.entries(links).map(([k, v]) => [k, [...v]]));
  topo.info = info;
  topo.size = [width, height];
  return `<svg id="topo-svg" viewBox="0 0 ${width} ${height}" width="${width}" height="${height}" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Network diagram of the nodes, VLANs and instances">${back.join('')}${parts.join('')}</svg>`;
}

function topoLegend() {
  return `<div class="topo-legend muted">
    <span><svg width="34" height="10"><line x1="0" y1="5" x2="34" y2="5" stroke="#019ff8" stroke-width="4"/></svg> VLAN or shared network across nodes</span>
    <span><svg width="34" height="10"><line x1="0" y1="5" x2="34" y2="5" stroke="${TOPO_LOCAL}" stroke-width="2"/></svg> network of one node only (NAT, isolated)</span>
    <span><svg width="34" height="10"><line x1="0" y1="5" x2="34" y2="5" stroke="#8a96a0" stroke-width="1.5" stroke-dasharray="4 3"/></svg> portal to node (SSH)</span>
    <span>Each instance has one line per network interface. Hover anything to see its route and addresses; click to keep it. Ctrl + wheel zooms.</span></div>`;
}

const topoSegVms = (seg) => state.vms.filter((v) => seg.lanes.some(({ node, lane }) => v.node === node && v.nics.some((nic) => topoOnLane(nic, lane))));

// The same map in words: which nodes each VLAN joins, and which nodes share no VLAN with another.
function topoSummary(model) {
  const rows = model.ordered.map((seg) => `<tr><td><span class="topo-swatch" style="background:${seg.color}"></span>${seg.vlan != null ? 'VLAN ' + esc(seg.vlan) : esc(seg.name)}</td>
      <td>${esc([...new Set(seg.lanes.map((l) => l.lane.name))].join(', '))}</td>
      <td>${esc(seg.members.join(', '))}${seg.members.length < 2 ? ' <span class="muted">(only this node)</span>' : ''}</td>
      <td class="wrap">${esc(topoSegVms(seg).map((v) => v.name).join(', ') || '-')}</td></tr>`).join('');
  const joined = new Set(model.ordered.filter((s) => s.members.length > 1).flatMap((s) => s.members));
  const alone = state.nodes.filter((n) => !joined.has(n.name)).map((n) => n.name);
  return `<h3>Connections</h3><div class="panel table-wrap"><table>
      <thead><tr><th>VLAN / network</th><th>Name on the nodes</th><th>Nodes</th><th>Instances on it</th></tr></thead>
      <tbody>${rows || '<tr><td colspan="4" class="muted">No VLAN or shared network found on the nodes yet.</td></tr>'}</tbody></table></div>
    ${alone.length ? `<p class="muted">Not joined to another node by any VLAN: ${esc(alone.join(', '))}.</p>` : ''}`;
}

// Hover or click: light up an item and everything it is connected to, and describe it in the side panel.
function topoFocus(id) {
  const root = $('#topo-root');
  if (!root) return;
  topo.hover = id;
  const lit = new Set(id ? [id, ...(topo.links[id] || [])] : []);
  if (id && (id.startsWith('vm:') || id.startsWith('nic:'))) {      // an instance lights its lines, their lanes and the VLANs they reach
    const vmId = id.startsWith('vm:') ? id : (topo.links[id] || []).find((x) => x.startsWith('vm:'));
    (topo.links[vmId] || []).forEach((x) => { if (x.startsWith('nic:') || x.startsWith('lane:') || x.startsWith('seg:') || x.startsWith('node:')) lit.add(x); });
    lit.add(vmId);
  }
  if (id && (id.startsWith('seg:') || id.startsWith('lane:'))) {     // a VLAN lights every node, lane and instance on it
    [...lit].filter((x) => x.startsWith('lane:') || x.startsWith('seg:')).forEach((x) => (topo.links[x] || []).forEach((y) => { if (!y.startsWith('node:') || id.startsWith('seg:')) lit.add(y); }));
  }
  root.classList.toggle('focus', !!id);
  root.querySelectorAll('.topo-el').forEach((el) => el.classList.toggle('lit', lit.has(el.dataset.id)));
  $('#topo-info').innerHTML = id ? topoInfo(id) : `<h3>Details</h3><p class="muted">Hover a node, a VLAN line, an instance or one of its lines to see its route and addresses. Click to keep it here; click it again or an empty spot to let go.</p>`;
}

function topoInfo(id) {
  const it = topo.info[id];
  if (!it) return '';
  const pin = topo.pinned === id ? '<span class="nt-tag" title="Kept here. Click it again, or an empty spot, to let go.">kept</span>' : '';
  const head = (title, tags = '') => `<div class="topo-head"><h3>${title}</h3>${tags}${pin}</div>`;
  // an instance as a row: its state, name and addresses; a click opens it
  const vmRow = (v, sub) => `<li><button class="topo-vmrow" data-act="detail" data-node="${esc(v.node)}" data-name="${esc(v.name)}" title="Open ${esc(v.name)}">
      <span class="nd-dot ${v.state === 'running' ? 'on' : 'off'}"></span><span class="grow"><strong>${esc(v.name)}</strong>${sub ? `<span class="muted mono">${esc(sub)}</span>` : ''}</span>
      <span class="muted">${esc(v.state)}</span></button></li>`;
  const vmList = (vms, sub) => vms.length ? `<ul class="topo-vms">${vms.map((v) => vmRow(v, sub(v))).join('')}</ul>` : '<p class="muted">None.</p>';
  const ipsOf = (v) => v.nics.flatMap((n) => n.ips).join(', ');
  const model = topoModel();
  if (it.kind === 'vm' || it.kind === 'nic') {
    const vm = it.vm;
    const nicRows = vm.nics.map((nic) => {
      const lane = it.col.lanes.find((l) => topoOnLane(nic, l));
      return `<div class="topo-nic ${it.kind === 'nic' && it.nic.mac === nic.mac ? 'sel' : ''}"><strong>${esc(nic.network || '?')}</strong><span class="muted">${lane ? esc(topoLaneKind(lane)) : ''}</span>
        <span class="mono">${esc(nic.ips.join(', ') || 'no address seen')}</span> <span class="muted mono">${esc(nic.mac)}</span>
        <span class="muted">Route: ${lane ? esc(topoRoute(vm, nic, lane, model)) : '-'}</span></div>`;
    }).join('');
    return `${head(esc(vm.name), `<span class="badge ${vm.state === 'running' ? 'running' : ''}">${esc(vm.state)}</span>`)}
      <div class="topo-facts"><span><span class="muted">Node</span> ${esc(vm.node)}</span>${vm.tenant ? `<span><span class="muted">Tenant</span> ${esc(vm.tenant)}</span>` : ''}
        ${vm.os ? `<span><span class="muted">System</span> ${esc(vm.os)}</span>` : ''}<span><span class="muted">Size</span> ${vm.vcpus} vCPU · ${gb(vm.memory_mb)} GB</span></div>
      <h4>${vm.nics.length} network interface${vm.nics.length === 1 ? '' : 's'}</h4>${nicRows || '<p class="muted">None.</p>'}
      <div class="toolbar"><button class="small" data-act="detail" data-node="${esc(vm.node)}" data-name="${esc(vm.name)}">Open instance</button></div>`;
  }
  if (it.kind === 'node') {
    const { node, vms, lanes } = it.col;
    const found = topo.vlans[node.name] || {};
    return `${head(esc(node.name), `<span class="badge ${node.online ? 'online' : 'offline'}">${node.online ? 'online' : 'offline'}</span>`)}
      <div class="topo-facts"><span><span class="muted">Region</span> ${esc(node.region)}</span>
        ${node.host ? `<span title="The portal reaches it over SSH at this address"><span class="muted">SSH</span> <span class="mono">${esc(node.host)}</span></span>` : node.local ? '<span>The controller node</span>' : ''}</div>
      <h4>Networks and VLANs <span class="muted">${lanes.length}</span></h4>${lanes.map((l) => `<div class="topo-nic"><strong>${esc(l.name)}</strong><span class="muted">${esc(topoLaneKind(l))}</span></div>`).join('') || '<p class="muted">None found.</p>'}
      ${found.netplan_files != null ? `<p class="muted topo-note">${found.netplan_files} netplan file${found.netplan_files === 1 ? '' : 's'} read on the node.</p>` : ''}
      <h4>Instances <span class="muted">${vms.length}; click one to open it</span></h4>${vmList(vms, ipsOf)}
      <div class="toolbar"><button class="small" data-act="topo-node-page" data-name="${esc(node.name)}">Show on the Nodes page</button></div>`;
  }
  if (it.kind === 'seg' || (it.kind === 'lane' && it.seg)) {
    const seg = it.seg;
    return `${head(seg.vlan != null ? 'VLAN ' + esc(seg.vlan) : esc(seg.name))}
      <p class="muted">${seg.members.length > 1 ? `Joins ${seg.members.length} nodes: ${esc(seg.members.join(', '))}.` : `Only on ${esc(seg.members[0])}: no other node shown carries it.`}</p>
      <h4>On the nodes</h4>${seg.lanes.map(({ node, lane }) => `<div class="topo-nic"><strong>${esc(node)}: ${esc(lane.name)}</strong><span class="muted">${esc(topoLaneKind(lane))}</span></div>`).join('')}
      <h4>Instances on it</h4>${vmList(topoSegVms(seg), (v) => {
        const ips = v.nics.filter((nic) => seg.lanes.some(({ node, lane }) => node === v.node && topoOnLane(nic, lane))).flatMap((nic) => nic.ips);
        return `on ${v.node}${ips.length ? ' · ' + ips.join(', ') : ''}`;
      })}`;
  }
  if (it.kind === 'lane') {
    const vms = it.col.vms.filter((v) => v.nics.some((nic) => topoOnLane(nic, it.lane)));
    return `${head(esc(it.lane.name))}<p class="muted">${esc(topoLaneKind(it.lane))} on ${esc(it.col.node.name)}</p>
      <h4>Instances on it</h4>${vmList(vms, (v) => v.nics.filter((nic) => topoOnLane(nic, it.lane)).flatMap((nic) => nic.ips).join(', '))}`;
  }
  return `${head('VM Manager portal')}<p class="muted">Reaches ${state.nodes.length} node${state.nodes.length === 1 ? '' : 's'} over SSH.</p>`;
}

function topoApplyZoom() {
  const svg = $('#topo-svg');
  if (!svg || !topo.size) return;
  svg.setAttribute('width', Math.round(topo.size[0] * topo.zoom));
  svg.setAttribute('height', Math.round(topo.size[1] * topo.zoom));
  if ($('#topo-zoom-level')) $('#topo-zoom-level').textContent = Math.round(topo.zoom * 100) + '%';
}

function topoAction(act, el) {
  if (act === 'topo-open') {      // a node's Diagram button, or a region already picked in the header: its diagram; otherwise the world map
    topo.mode = el.dataset.name || state.region ? 'diagram' : 'map';
    if (el.dataset.name) topo.pinned = 'node:' + el.dataset.name;
    location.hash = '#topology';
    return;
  }
  if (act === 'topo-back') { location.hash = '#nodes'; return; }
  if (act === 'topo-node-page') {      // the node's row on the Nodes page, opened
    state.nodeOpen = state.nodeOpen || new Set();
    state.nodeOpen.add(el.dataset.name);
    location.hash = '#nodes';
    return;
  }
  if (act !== 'topo-zoom') return;
  const step = el.dataset.id;
  if (step === 'fit') {
    const wrap = $('#topo-wrap');
    topo.zoom = wrap && topo.size ? Math.max(0.3, Math.min(1.5, (wrap.clientWidth - 24) / topo.size[0])) : 1;
  } else {
    topo.zoom = Math.max(0.3, Math.min(3, topo.zoom * (step === 'in' ? 1.25 : 0.8)));
  }
  topoApplyZoom();
}

document.addEventListener('mouseover', (event) => {
  if (state.view !== 'topology' || topo.pinned || !event.target.closest) return;
  const el = event.target.closest('#topo-svg .topo-el');
  const id = el ? el.dataset.id : null;
  if (id !== topo.hover && (el || event.target.closest('#topo-wrap'))) topoFocus(id);
});
document.addEventListener('click', (event) => {
  if (state.view !== 'topology' || !event.target.closest || !event.target.closest('#topo-wrap')) return;
  const el = event.target.closest('#topo-svg .topo-el');
  topo.pinned = el && topo.pinned !== el.dataset.id ? el.dataset.id : null;
  topoFocus(topo.pinned || (el ? el.dataset.id : null));
});
document.addEventListener('wheel', (event) => {      // Ctrl + wheel zooms the map instead of the page
  if (state.view !== 'topology' || !event.ctrlKey || !event.target.closest || !event.target.closest('#topo-wrap')) return;
  event.preventDefault();
  topo.zoom = Math.max(0.3, Math.min(3, topo.zoom * (event.deltaY < 0 ? 1.1 : 0.9)));
  topoApplyZoom();
}, { passive: false });
