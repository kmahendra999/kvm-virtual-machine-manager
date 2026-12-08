// Region map: every region drawn where it is on a world map, with how many nodes and instances it has. A click shows the
// region's details; from there its network diagram opens. Regions get their place when they are created (the portal
// suggests one from the name) or later on the Regions page. The world outline is in world.js; nothing is fetched from
// outside the portal.
const rmap = { vb: null, sel: null, sig: '', drag: null, moved: false, fitted: '' };

// Places the Create region form can suggest: [name, country, latitude, longitude, other names].
const REGION_PLACES = [
  ['Mumbai', 'India', 19.076, 72.8777, 'bombay'], ['Navi Mumbai', 'India', 19.033, 73.0297], ['Pune', 'India', 18.5204, 73.8567],
  ['New Delhi', 'India', 28.6139, 77.209, 'delhi,delhi ncr'], ['Noida', 'India', 28.5355, 77.391], ['Gurugram', 'India', 28.4595, 77.0266, 'gurgaon'],
  ['Chennai', 'India', 13.0827, 80.2707, 'madras'], ['Bengaluru', 'India', 12.9716, 77.5946, 'bangalore'], ['Hyderabad', 'India', 17.385, 78.4867],
  ['Kolkata', 'India', 22.5726, 88.3639, 'calcutta'], ['Ahmedabad', 'India', 23.0225, 72.5714], ['Jaipur', 'India', 26.9124, 75.7873],
  ['Lucknow', 'India', 26.8467, 80.9462], ['Kochi', 'India', 9.9312, 76.2673, 'cochin'], ['Coimbatore', 'India', 11.0168, 76.9558],
  ['Nagpur', 'India', 21.1458, 79.0882], ['Indore', 'India', 22.7196, 75.8577], ['Bhopal', 'India', 23.2599, 77.4126],
  ['Chandigarh', 'India', 30.7333, 76.7794], ['Bhubaneswar', 'India', 20.2961, 85.8245], ['Patna', 'India', 25.5941, 85.1376],
  ['Guwahati', 'India', 26.1445, 91.7362], ['Visakhapatnam', 'India', 17.6868, 83.2185, 'vizag'], ['Thiruvananthapuram', 'India', 8.5241, 76.9366, 'trivandrum'],
  ['Surat', 'India', 21.1702, 72.8311], ['Vadodara', 'India', 22.3072, 73.1812, 'baroda'], ['Panaji', 'India', 15.4909, 73.8278, 'goa'],
  ['Mangaluru', 'India', 12.9141, 74.856, 'mangalore'], ['Mysuru', 'India', 12.2958, 76.6394, 'mysore'], ['Raipur', 'India', 21.2514, 81.6296],
  ['Ranchi', 'India', 23.3441, 85.3096], ['Dehradun', 'India', 30.3165, 78.0322], ['Srinagar', 'India', 34.0837, 74.7973],
  ['Amritsar', 'India', 31.634, 74.8723], ['Kanpur', 'India', 26.4499, 80.3319], ['Varanasi', 'India', 25.3176, 82.9739],
  ['Madurai', 'India', 9.9252, 78.1198], ['Vijayawada', 'India', 16.5062, 80.648], ['Nashik', 'India', 19.9975, 73.7898],
  ['Colombo', 'Sri Lanka', 6.9271, 79.8612], ['Dhaka', 'Bangladesh', 23.8103, 90.4125], ['Karachi', 'Pakistan', 24.8607, 67.0011],
  ['Kathmandu', 'Nepal', 27.7172, 85.324], ['Dubai', 'United Arab Emirates', 25.2048, 55.2708, 'uae'], ['Abu Dhabi', 'United Arab Emirates', 24.4539, 54.3773],
  ['Doha', 'Qatar', 25.2854, 51.531], ['Riyadh', 'Saudi Arabia', 24.7136, 46.6753], ['Jeddah', 'Saudi Arabia', 21.4858, 39.1925],
  ['Muscat', 'Oman', 23.588, 58.3829], ['Manama', 'Bahrain', 26.2285, 50.586, 'bahrain'], ['Kuwait City', 'Kuwait', 29.3759, 47.9774, 'kuwait'],
  ['Tel Aviv', 'Israel', 32.0853, 34.7818], ['Istanbul', 'Turkey', 41.0082, 28.9784], ['Tehran', 'Iran', 35.6892, 51.389],
  ['Singapore', 'Singapore', 1.3521, 103.8198], ['Kuala Lumpur', 'Malaysia', 3.139, 101.6869], ['Jakarta', 'Indonesia', -6.2088, 106.8456],
  ['Bangkok', 'Thailand', 13.7563, 100.5018], ['Ho Chi Minh City', 'Vietnam', 10.8231, 106.6297, 'saigon'], ['Hanoi', 'Vietnam', 21.0278, 105.8342],
  ['Manila', 'Philippines', 14.5995, 120.9842], ['Hong Kong', 'China', 22.3193, 114.1694], ['Shanghai', 'China', 31.2304, 121.4737],
  ['Beijing', 'China', 39.9042, 116.4074], ['Shenzhen', 'China', 22.5431, 114.0579], ['Guangzhou', 'China', 23.1291, 113.2644],
  ['Taipei', 'Taiwan', 25.033, 121.5654], ['Seoul', 'South Korea', 37.5665, 126.978], ['Tokyo', 'Japan', 35.6762, 139.6503],
  ['Osaka', 'Japan', 34.6937, 135.5023], ['Sydney', 'Australia', -33.8688, 151.2093], ['Melbourne', 'Australia', -37.8136, 144.9631],
  ['Perth', 'Australia', -31.9505, 115.8605], ['Brisbane', 'Australia', -27.4698, 153.0251], ['Auckland', 'New Zealand', -36.8485, 174.7633],
  ['London', 'United Kingdom', 51.5074, -0.1278, 'uk'], ['Manchester', 'United Kingdom', 53.4808, -2.2426], ['Dublin', 'Ireland', 53.3498, -6.2603],
  ['Amsterdam', 'Netherlands', 52.3676, 4.9041], ['Frankfurt', 'Germany', 50.1109, 8.6821], ['Berlin', 'Germany', 52.52, 13.405],
  ['Munich', 'Germany', 48.1351, 11.582], ['Paris', 'France', 48.8566, 2.3522], ['Marseille', 'France', 43.2965, 5.3698],
  ['Madrid', 'Spain', 40.4168, -3.7038], ['Barcelona', 'Spain', 41.3874, 2.1686], ['Lisbon', 'Portugal', 38.7223, -9.1393],
  ['Milan', 'Italy', 45.4642, 9.19], ['Rome', 'Italy', 41.9028, 12.4964], ['Zurich', 'Switzerland', 47.3769, 8.5417],
  ['Geneva', 'Switzerland', 46.2044, 6.1432], ['Vienna', 'Austria', 48.2082, 16.3738], ['Brussels', 'Belgium', 50.8503, 4.3517],
  ['Luxembourg', 'Luxembourg', 49.6116, 6.1319], ['Copenhagen', 'Denmark', 55.6761, 12.5683], ['Stockholm', 'Sweden', 59.3293, 18.0686],
  ['Oslo', 'Norway', 59.9139, 10.7522], ['Helsinki', 'Finland', 60.1699, 24.9384], ['Warsaw', 'Poland', 52.2297, 21.0122],
  ['Prague', 'Czechia', 50.0755, 14.4378], ['Budapest', 'Hungary', 47.4979, 19.0402], ['Bucharest', 'Romania', 44.4268, 26.1025],
  ['Athens', 'Greece', 37.9838, 23.7275], ['Sofia', 'Bulgaria', 42.6977, 23.3219], ['Moscow', 'Russia', 55.7558, 37.6173],
  ['Johannesburg', 'South Africa', -26.2041, 28.0473], ['Cape Town', 'South Africa', -33.9249, 18.4241], ['Lagos', 'Nigeria', 6.5244, 3.3792],
  ['Nairobi', 'Kenya', -1.2921, 36.8219], ['Mombasa', 'Kenya', -4.0435, 39.6682], ['Cairo', 'Egypt', 30.0444, 31.2357],
  ['Casablanca', 'Morocco', 33.5731, -7.5898], ['Accra', 'Ghana', 5.6037, -0.187], ['Djibouti', 'Djibouti', 11.5721, 43.1456],
  ['New York', 'United States', 40.7128, -74.006, 'nyc'], ['Ashburn', 'United States', 39.0438, -77.4874, 'virginia'], ['Washington', 'United States', 38.9072, -77.0369],
  ['Boston', 'United States', 42.3601, -71.0589], ['Chicago', 'United States', 41.8781, -87.6298], ['Dallas', 'United States', 32.7767, -96.797],
  ['Houston', 'United States', 29.7604, -95.3698], ['Atlanta', 'United States', 33.749, -84.388], ['Miami', 'United States', 25.7617, -80.1918],
  ['Denver', 'United States', 39.7392, -104.9903], ['Phoenix', 'United States', 33.4484, -112.074], ['Los Angeles', 'United States', 34.0522, -118.2437],
  ['San Francisco', 'United States', 37.7749, -122.4194], ['San Jose', 'United States', 37.3382, -121.8863, 'silicon valley'], ['Seattle', 'United States', 47.6062, -122.3321],
  ['Toronto', 'Canada', 43.6532, -79.3832], ['Montreal', 'Canada', 45.5017, -73.5673], ['Vancouver', 'Canada', 49.2827, -123.1207],
  ['Mexico City', 'Mexico', 19.4326, -99.1332], ['São Paulo', 'Brazil', -23.5505, -46.6333], ['Rio de Janeiro', 'Brazil', -22.9068, -43.1729],
  ['Buenos Aires', 'Argentina', -34.6037, -58.3816], ['Santiago', 'Chile', -33.4489, -70.6693], ['Bogotá', 'Colombia', 4.711, -74.0721],
  ['Lima', 'Peru', -12.0464, -77.0428],
].map(([name, country, lat, lon, also]) => ({ name, country, lat, lon, label: `${name}, ${country}`, keys: [name, ...(also ? also.split(',') : [])].map(rmapNorm) }));

function rmapNorm(text) { return String(text || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim(); }

// Places whose name starts with (or contains) what was typed, best first.
function rmapFind(query, max = 6) {
  const q = rmapNorm(query);
  if (q.length < 2) return [];
  const score = (p) => Math.min(...p.keys.map((k) => (k === q ? 0 : k.startsWith(q) ? 1 : k.includes(q) ? 2 : rmapNorm(p.country).startsWith(q) ? 3 : 9)));
  return REGION_PLACES.map((p) => [score(p), p]).filter(([s]) => s < 9).sort((a, b) => a[0] - b[0] || a[1].name.localeCompare(b[1].name)).slice(0, max).map(([, p]) => p);
}

// The place a region name points to: "mumbai", "mumbai-dc2", "navi-mumbai" → that city; "blr-1" → none.
function rmapGuess(text) {
  const words = rmapNorm(String(text).replace(/[0-9]+/g, ' ')).split(' ').filter(Boolean);
  for (let n = Math.min(3, words.length); n >= 1; n--) {     // longest run of words first: "navi mumbai" before "mumbai"
    for (let i = 0; i + n <= words.length; i++) {
      const phrase = words.slice(i, i + n).join(' ');
      if (phrase.length < 3) continue;
      const hit = REGION_PLACES.find((p) => p.keys.includes(phrase));
      if (hit) return hit;
    }
  }
  return null;
}

// --------------------------------------------------------------- projection (the same as world.js was made with) ---
const RMAP_W = WORLD_MAP.width, RMAP_H = WORLD_MAP.height;
const rmapMiller = (lat) => 1.25 * Math.log(Math.tan(Math.PI / 4 + 0.4 * lat * Math.PI / 180));
const RMAP_Y0 = rmapMiller(WORLD_MAP.latMax), RMAP_Y1 = rmapMiller(WORLD_MAP.latMin);
function rmapXY(lat, lon) {
  const y = (RMAP_Y0 - rmapMiller(Math.max(-80, Math.min(WORLD_MAP.latMax, lat)))) / (RMAP_Y0 - RMAP_Y1) * RMAP_H;
  return [(lon + 180) / 360 * RMAP_W, y];
}
function rmapLatLon(x, y) {
  const m = RMAP_Y0 - y / RMAP_H * (RMAP_Y0 - RMAP_Y1);
  const lat = 2.5 * (Math.atan(Math.exp(0.8 * m)) - Math.PI / 4) * 180 / Math.PI;
  const clamp = (v, lim) => Math.max(-lim, Math.min(lim, Math.round(v * 10000) / 10000));
  return [clamp(lat, 89), clamp((x / RMAP_W) * 360 - 180, 180)];
}
const rmapPlaced = (r) => typeof r.lat === 'number' && typeof r.lon === 'number';

// ------------------------------------------------------------------------------------------- what a region holds ---
function rmapStats(region) {
  const nodes = (state.allNodes || []).filter((n) => n.region === region.name);
  const online = nodes.filter((n) => n.online);
  const vms = (state.allVms || []).filter((v) => v.region === region.name);
  const vlans = new Set();
  for (const n of online) topoLanes(n, vms.filter((v) => v.node === n.name)).forEach((l) => { if (l.vlan != null) vlans.add(l.vlan); });
  const sum = (key) => online.reduce((t, n) => t + (n[key] || 0), 0);
  return { nodes, online, vms, running: vms.filter((v) => v.state === 'running').length, vlans: [...vlans].sort((a, b) => a - b),
    cores: sum('cpus'), vcpus: sum('vcpus_allocated'), memTotal: sum('mem_total_mb'), memUsed: online.reduce((t, n) => t + (n.mem_total_mb - n.mem_free_mb), 0) };
}
// green: every node online; amber: some offline; red: all offline; grey: no nodes yet
const rmapHealth = (s) => (!s.nodes.length ? 'none' : s.online.length === s.nodes.length ? 'ok' : s.online.length ? 'warn' : 'down');
const RMAP_HEALTH_WORDS = { ok: 'All nodes online', warn: 'Some nodes offline', down: 'All nodes offline', none: 'No nodes yet' };
const rmapPlural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

// ------------------------------------------------------------------------------------------------------ drawing ---
function rmapWorld() {
  return `<rect class="rmap-sea" x="-2000" y="-2000" width="${RMAP_W + 4000}" height="${RMAP_H + 4000}"/>
    <g transform="scale(0.1)"><path class="rmap-land" d="${WORLD_MAP.land}" vector-effect="non-scaling-stroke"/><path class="rmap-border" d="${WORLD_MAP.borders}" vector-effect="non-scaling-stroke"/></g>`;
}

function rmapSignature() {
  return JSON.stringify([rmap.sel, state.regions, (state.allNodes || []).map((n) => [n.name, n.region, n.online, n.cpus, n.vcpus_allocated, n.mem_free_mb]),
    (state.allVms || []).map((v) => [v.name, v.node, v.state]), Object.keys(topo.vlans).map((k) => [k, topo.vlans[k], state.networks[k]])]);
}

function renderRegionMap() {
  $('#view-title').textContent = 'Network map';
  $('#view-actions').innerHTML = `<button data-act="topo-back" title="Back to the Nodes page">&larr; Nodes</button>
    <span class="topo-zoom"><button class="small" data-act="rmap-zoom" data-id="out" title="Zoom out">&minus;</button>
    <button class="small" data-act="rmap-zoom" data-id="in" title="Zoom in">+</button>
    <button class="small" data-act="rmap-zoom" data-id="fit" title="Show every region">Fit</button>
    <button class="small" data-act="rmap-zoom" data-id="world" title="Show the whole world">World</button></span>
    <button data-act="rmap-region" title="Create a region and put it on the map">Add region</button>`;
  const missing = state.nodes.some((n) => n.online && (!state.networks[n.name] || !topo.vlans[n.name]));
  if (!topo.loading && (missing || Date.now() - topo.loadedAt > 60000)) loadTopology();
  const sig = rmapSignature();
  if ($('#rmap-root') && sig === rmap.sig) return;
  rmap.sig = sig;
  const regions = state.regions || [];
  if (rmap.sel && !regions.some((r) => r.name === rmap.sel)) rmap.sel = null;
  const placed = regions.filter(rmapPlaced);
  const stats = new Map(regions.map((r) => [r.name, rmapStats(r)]));
  // Regions that carry the same VLAN number are joined by a dashed line: a VLAN that spans regions.
  const links = [];
  placed.forEach((a, i) => placed.slice(i + 1).forEach((b) => {
    const shared = stats.get(a.name).vlans.filter((v) => stats.get(b.name).vlans.includes(v));
    if (shared.length) links.push({ a, b, shared });
  }));
  const linkSvg = links.map(({ a, b, shared }) => {
    const [x1, y1] = rmapXY(a.lat, a.lon), [x2, y2] = rmapXY(b.lat, b.lon);
    const mx = (x1 + x2) / 2, my = (y1 + y2) / 2 - Math.hypot(x2 - x1, y2 - y1) * 0.18;
    return `<path class="rmap-link" d="M${x1} ${y1}Q${mx} ${my} ${x2} ${y2}" vector-effect="non-scaling-stroke"><title>VLAN ${shared.join(', ')} in both ${esc(a.name)} and ${esc(b.name)}</title></path>`;
  }).join('');
  const markers = placed.map((r) => {
    const s = stats.get(r.name), [x, y] = rmapXY(r.lat, r.lon), health = rmapHealth(s);
    return `<g class="rmap-pin ${health}${rmap.sel === r.name ? ' sel' : ''}" data-region="${esc(r.name)}" data-x="${x}" data-y="${y}" tabindex="0" role="button"
        aria-label="Region ${esc(r.name)}: ${rmapPlural(s.nodes.length, 'node')}, ${rmapPlural(s.vms.length, 'instance')}">
      <title>${esc(r.name)}${r.place ? ' (' + esc(r.place) + ')' : ''}: ${RMAP_HEALTH_WORDS[health]}. Click for details, double-click for its network diagram.</title>
      <circle class="rmap-halo" r="22"/><circle class="rmap-dot" r="15"/><text class="rmap-count" y="5">${s.nodes.length}</text>
      <text class="rmap-name" x="22" y="-2">${esc(r.name)}</text>
      <text class="rmap-sub" x="22" y="13">${rmapPlural(s.nodes.length, 'node')} · ${rmapPlural(s.vms.length, 'VM')}</text></g>`;
  }).join('');
  $('#view').innerHTML = `<div id="rmap-root" class="rmap">
      <div class="rmap-wrap panel" id="rmap-wrap">
        <svg id="rmap-svg" class="rmap-svg" viewBox="0 0 ${RMAP_W} ${RMAP_H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="World map of the regions">
          ${rmapWorld()}<g id="rmap-links">${linkSvg}</g><g id="rmap-pins">${markers}</g></svg>
        <div class="rmap-key"><span><i class="ok"></i>All nodes online</span><span><i class="warn"></i>Some offline</span><span><i class="down"></i>All offline</span><span><i class="none"></i>No nodes</span>
          ${links.length ? '<span><i class="link"></i>Same VLAN in both regions</span>' : ''}<span class="muted">Number in a circle = nodes · drag to move · wheel to zoom</span></div>
      </div>
      <aside class="rmap-info panel" id="rmap-info">${rmapInfo(regions, stats)}</aside>
    </div>`;
  const placedKey = placed.map((r) => `${r.name}@${r.lat},${r.lon}`).join(' ');
  if (!rmap.vb || rmap.fitted !== placedKey) { rmapFit(placed); rmap.fitted = placedKey; }      // fitted again when a region is placed or moved
  rmapApply();
}

// The side panel: the chosen region in detail, or every region in a list.
function rmapInfo(regions, stats) {
  const region = regions.find((r) => r.name === rmap.sel);
  if (!region) {
    return `<h3>Regions</h3><p class="muted">Click a region on the map, or in this list, to see what is in it.</p>
      <ul class="rmap-list">${regions.map((r) => {
        const s = stats.get(r.name), health = rmapHealth(s);
        return `<li><button class="rmap-row" data-act="rmap-select" data-name="${esc(r.name)}"><i class="rmap-dotkey ${health}"></i>
          <span class="grow"><strong>${esc(r.name)}</strong><br><span class="muted">${r.place ? esc(r.place) : rmapPlaced(r) ? `${r.lat}, ${r.lon}` : 'Not on the map yet'}</span></span>
          <span class="rmap-row-n">${rmapPlural(s.nodes.length, 'node')}<br><span class="muted">${rmapPlural(s.vms.length, 'instance')}</span></span></button></li>`;
      }).join('')}</ul>
      ${regions.some((r) => !rmapPlaced(r)) ? '<p class="hint">A region without a location is not drawn on the map. Click it in the list, then <em>Set location</em>.</p>' : ''}`;
  }
  const s = stats.get(region.name), health = rmapHealth(s);
  const pct = (a, b) => (b ? Math.round(a / b * 100) : 0);
  return `<button class="small" data-act="rmap-select" data-name="">&larr; All regions</button>
    <h3 class="rmap-title"><i class="rmap-dotkey ${health}"></i>${esc(region.name)}</h3>
    <p class="muted">${esc([region.place, region.description].filter(Boolean).join(' · ') || 'No description')}${rmapPlaced(region) ? `<br><span class="mono">${region.lat}, ${region.lon}</span>` : '<br>Not on the map yet.'}</p>
    <p><span class="badge ${health === 'ok' ? 'online' : health === 'none' ? '' : 'offline'}">${RMAP_HEALTH_WORDS[health]}</span></p>
    <div class="rmap-facts">
      <div><strong>${s.online.length}<small> / ${s.nodes.length}</small></strong><span>nodes online</span></div>
      <div><strong>${s.running}<small> / ${s.vms.length}</small></strong><span>instances running</span></div>
      <div><strong>${s.vcpus}<small> / ${s.cores}</small></strong><span>vCPUs given / CPU cores</span></div>
      <div><strong>${(s.memUsed / 1024).toFixed(1)}<small> / ${(s.memTotal / 1024).toFixed(1)} GB</small></strong><span>memory in use (${pct(s.memUsed, s.memTotal)}%)</span></div>
    </div>
    <h4>Nodes</h4>
    ${s.nodes.length ? `<ul class="rmap-nodes">${s.nodes.map((n) => `<li><i class="rmap-dotkey ${n.online ? 'ok' : 'down'}"></i><strong>${esc(n.name)}</strong>
      <span class="muted">${n.online ? rmapPlural(s.vms.filter((v) => v.node === n.name).length, 'instance') : 'offline'}</span></li>`).join('')}</ul>`
      : '<p class="muted">No nodes yet. Add one on the Nodes page and choose this region.</p>'}
    <h4>VLANs</h4><p>${s.vlans.length ? s.vlans.map((v) => `<span class="chip">VLAN ${v}</span>`).join(' ') : '<span class="muted">None seen on its nodes.</span>'}</p>
    <div class="toolbar rmap-actions">
      <button class="primary" data-act="rmap-open" data-name="${esc(region.name)}" ${s.nodes.length ? '' : 'disabled title="This region has no nodes yet"'}>Open network diagram</button>
      <button data-act="rmap-region" data-name="${esc(region.name)}">${rmapPlaced(region) ? 'Edit location' : 'Set location'}</button>
    </div>`;
}

// Zoom: the view box of the map. Markers keep their size on screen at every zoom.
function rmapScale() {
  const svg = $('#rmap-svg');
  if (!svg || !rmap.vb || !svg.clientWidth) return 1;
  return Math.max(rmap.vb[2] / svg.clientWidth, rmap.vb[3] / svg.clientHeight);
}
function rmapApply() {
  const svg = $('#rmap-svg');
  if (!svg || !rmap.vb) return;
  svg.setAttribute('viewBox', rmap.vb.map((v) => Math.round(v * 100) / 100).join(' '));
  const k = rmapScale();
  const pins = [...svg.querySelectorAll('.rmap-pin')];
  pins.forEach((g) => g.setAttribute('transform', `translate(${g.dataset.x} ${g.dataset.y}) scale(${k})`));
  // Labels of regions close together: each goes right, left, below or above its circle, wherever it covers nothing; else only the tooltip.
  const taken = pins.map((g) => { const x = g.dataset.x / k, y = g.dataset.y / k; return [x - 16, y - 16, x + 16, y + 16]; });
  const hit = (a) => taken.some((b) => a[0] < b[2] && b[0] < a[2] && a[1] < b[3] && b[1] < a[3]);
  pins.sort((a, b) => (a.classList.contains('sel') ? -1 : 0) - (b.classList.contains('sel') ? -1 : 0)).forEach((g) => {
    const x = g.dataset.x / k, y = g.dataset.y / k, name = g.querySelector('.rmap-name'), sub = g.querySelector('.rmap-sub');
    name.style.display = sub.style.display = '';      // measured while shown
    const w = Math.max(name.getComputedTextLength(), sub.getComputedTextLength()) + 4;
    const spots = [[22, -2, 'start'], [-22, -2, 'end'], [0, 34, 'middle'], [0, -34, 'middle']];
    const box = ([dx, dy, anchor]) => { const left = anchor === 'start' ? x + dx : anchor === 'end' ? x + dx - w : x - w / 2; return [left, y + dy - 14, left + w, y + dy + 17]; };
    const spot = spots.find((p) => !hit(box(p)));
    [name, sub].forEach((t, i) => { t.style.display = spot ? '' : 'none'; if (spot) { t.setAttribute('x', spot[0]); t.setAttribute('y', spot[1] + i * 15); t.setAttribute('text-anchor', spot[2]); } });
    if (spot) taken.push(box(spot));
  });
}
function rmapFit(placed) {
  if (!placed.length) { rmap.vb = [0, 0, RMAP_W, RMAP_H]; return; }
  const pts = placed.map((r) => rmapXY(r.lat, r.lon));
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  let w = Math.max(70, (Math.max(...xs) - Math.min(...xs)) * 1.5 + 60), h = Math.max(40, (Math.max(...ys) - Math.min(...ys)) * 1.5 + 40);
  const svg = $('#rmap-svg'), ratio = svg && svg.clientHeight ? svg.clientWidth / svg.clientHeight : 2;
  if (w / h < ratio) w = h * ratio; else h = w / ratio;
  if (w > RMAP_W) { h *= RMAP_W / w; w = RMAP_W; }
  const cx = (Math.max(...xs) + Math.min(...xs)) / 2 + w * 0.06, cy = (Math.max(...ys) + Math.min(...ys)) / 2;      // a little room right of the pins for their labels
  rmap.vb = [cx - w / 2, cy - h / 2, w, h];
}
function rmapZoomAt(factor, mx, my) {
  const [x, y, w, h] = rmap.vb;
  const f = Math.max(18, Math.min(RMAP_W * 1.2, w * factor)) / w;
  if (mx == null) { mx = x + w / 2; my = y + h / 2; }
  rmap.vb = [mx - (mx - x) * f, my - (my - y) * f, w * f, h * f];
  rmapApply();
}
// Screen point → map units, allowing for the margin that "meet" leaves around the map.
function rmapPoint(svg, clientX, clientY, vb) {
  const box = svg.getBoundingClientRect(), k = Math.max(vb[2] / box.width, vb[3] / box.height);
  return [vb[0] + (clientX - box.left - (box.width - vb[2] / k) / 2) * k, vb[1] + (clientY - box.top - (box.height - vb[3] / k) / 2) * k];
}

function rmapShowRegion(name) {
  state.region = name; state.node = '';
  applyRegion();
  topo.mode = 'diagram'; topo.sig = ''; topo.pinned = null;
  render();
  loadTopology();
}
function rmapShowMap() {
  state.region = ''; state.node = '';
  applyRegion();
  topo.mode = 'map'; rmap.sig = '';
  render();
  loadTopology();
}

// ------------------------------------------------------------------------ create a region, or change its place ---
function rmapEditRegion(name) {
  const region = name ? (state.regions || []).find((r) => r.name === name) : null;
  store.reg = region
    ? { edit: true, name: region.name, description: region.description || '', place: region.place || '', lat: rmapPlaced(region) ? String(region.lat) : '', lon: rmapPlaced(region) ? String(region.lon) : '', auto: false }
    : { edit: false, name: '', description: '', place: '', lat: '', lon: '', auto: true };
  openDrawer(region ? `Region ${region.name}` : 'Create region', `
    ${region ? `<p class="muted">The name of a region cannot be changed. Set where it is so that it shows on the network map.</p>`
      : `<label class="field"><span>Name</span><input id="reg-name" data-bind="reg.name" placeholder="mumbai" maxlength="30" autocomplete="off" spellcheck="false">
        <div class="hint">Lowercase letters, digits and dashes. Name it after its city (for example <em>mumbai</em> or <em>chennai-2</em>) and its place on the map is filled in for you.</div></label>`}
    <label class="field"><span>Description</span><input id="reg-desc" data-bind="reg.description" value="${esc(store.reg.description)}" placeholder="Mumbai data centre" maxlength="120" autocomplete="off"></label>
    <h4 class="rmap-form-h">Where is it?</h4>
    <div id="reg-suggest" class="rmap-suggest" role="status"></div>
    <label class="field"><span>Find a city</span><input id="reg-find" placeholder="Type a city, for example Pune or Singapore" autocomplete="off" spellcheck="false"></label>
    <div id="reg-matches" class="rmap-matches"></div>
    <div class="row"><label class="field"><span>Latitude</span><input id="reg-lat" data-bind="reg.lat" value="${esc(store.reg.lat)}" placeholder="19.076" inputmode="decimal" autocomplete="off"></label>
      <label class="field"><span>Longitude</span><input id="reg-lon" data-bind="reg.lon" value="${esc(store.reg.lon)}" placeholder="72.8777" inputmode="decimal" autocomplete="off"></label></div>
    <label class="field"><span>Place name</span><input id="reg-place" data-bind="reg.place" value="${esc(store.reg.place)}" placeholder="Mumbai, India" maxlength="80" autocomplete="off"></label>
    <div class="rmap-mini panel"><svg id="reg-mini" viewBox="0 0 ${RMAP_W} ${RMAP_H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="Click to place the region">${rmapWorld()}<g id="reg-mini-pin"></g></svg></div>
    <p class="hint">Click the small map to put the region exactly where it is. Leave latitude and longitude empty to keep the region off the map.</p>
    <span class="error" id="reg-error" role="alert"></span>`,
    `<button class="primary" data-act="rmap-save">${region ? 'Save' : 'Create region'}</button><button data-act="close">Cancel</button>`);
  rmapMiniDraw();
}

// The small map in the form: zoomed to the chosen point, or the whole world when there is none.
function rmapMiniDraw() {
  const svg = $('#reg-mini'), reg = store.reg;
  if (!svg || !reg) return;
  const lat = parseFloat(reg.lat), lon = parseFloat(reg.lon);
  const ok = Number.isFinite(lat) && Number.isFinite(lon) && Math.abs(lat) <= 90 && Math.abs(lon) <= 180;
  let vb = [0, 0, RMAP_W, RMAP_H], pin = '';
  if (ok) {
    const [x, y] = rmapXY(lat, lon);
    vb = [x - 50, y - 25, 100, 50];
    pin = `<g transform="translate(${x} ${y}) scale(${vb[2] / 360})"><circle class="rmap-halo" r="16"/><circle class="rmap-dot" r="9"/></g>`;
  }
  svg.setAttribute('viewBox', vb.join(' '));
  svg.dataset.vb = vb.join(' ');
  $('#reg-mini-pin').innerHTML = pin;
}

function rmapSuggestFromName() {
  const reg = store.reg, box = $('#reg-suggest');
  if (!reg || !box || !reg.auto) return;
  const hit = rmapGuess(reg.name + ' ' + reg.description);
  if (hit) {
    rmapSetPlace(hit, false);
    box.innerHTML = `Suggested from the name: <strong>${esc(hit.label)}</strong> (${hit.lat}, ${hit.lon}). If the region is somewhere else, find its city below or click the small map.`;
  } else {
    box.textContent = reg.name.length >= 3 ? 'No city found in the name. Find the city below, or click the small map.' : '';
  }
}

function rmapSetPlace(place, manual) {
  const reg = store.reg;
  Object.assign(reg, { lat: String(place.lat), lon: String(place.lon), place: place.label != null ? place.label : reg.place });
  if (manual) reg.auto = false;
  if ($('#reg-lat')) $('#reg-lat').value = reg.lat;
  if ($('#reg-lon')) $('#reg-lon').value = reg.lon;
  if ($('#reg-place')) $('#reg-place').value = reg.place;
  rmapMiniDraw();
}

async function rmapAction(act, el) {
  const name = el.dataset.name;
  if (act === 'rmap-select') { rmap.sel = name || null; render(); return; }
  if (act === 'rmap-open') { rmapShowRegion(name); return; }
  if (act === 'rmap-map') { rmapShowMap(); return; }
  if (act === 'rmap-region') { rmapEditRegion(name || null); return; }
  if (act === 'rmap-pick') {
    const place = REGION_PLACES[Number(el.dataset.id)];
    if (!place) return;
    rmapSetPlace(place, true);
    $('#reg-matches').innerHTML = ''; $('#reg-find').value = '';
    $('#reg-suggest').innerHTML = `Placed at <strong>${esc(place.label)}</strong> (${place.lat}, ${place.lon}).`;
    return;
  }
  if (act === 'rmap-zoom') {
    if (!rmap.vb) return;
    const step = el.dataset.id;
    if (step === 'fit') { rmapFit((state.regions || []).filter(rmapPlaced)); rmapApply(); }
    else if (step === 'world') { rmap.vb = [0, 0, RMAP_W, RMAP_H]; rmapApply(); }
    else rmapZoomAt(step === 'in' ? 0.7 : 1.4);
    return;
  }
  if (act === 'rmap-save') {
    syncInputs();
    const reg = store.reg;
    const lat = reg.lat.trim() === '' ? null : Number(reg.lat), lon = reg.lon.trim() === '' ? null : Number(reg.lon);
    if ((lat === null) !== (lon === null) || (lat !== null && (!Number.isFinite(lat) || !Number.isFinite(lon)))) {
      $('#reg-error').textContent = 'Give both the latitude and the longitude as numbers, or leave both empty.';
      return;
    }
    const body = { description: reg.description, place: lat === null ? '' : reg.place, lat, lon };
    try {
      if (reg.edit) await api('/regions/' + encodeURIComponent(reg.name), { method: 'PUT', body });
      else await api('/regions', { method: 'POST', body: { name: reg.name.trim(), ...body } });
      toast(reg.edit ? `Region ${reg.name} saved.` : `Region ${reg.name.trim()} created${lat === null ? '' : ' and placed on the map'}.`);
      closeDrawer();
      if (state.view === 'topology') rmap.sel = reg.name.trim();
      refresh();
    } catch (err) { $('#reg-error').textContent = err.message; }
  }
}

document.addEventListener('input', (event) => {
  const el = event.target;
  if (!store.reg || !el.id || !el.id.startsWith('reg-')) return;
  if (el.id === 'reg-name' || el.id === 'reg-desc') { store.reg.name = $('#reg-name') ? $('#reg-name').value : store.reg.name; store.reg.description = $('#reg-desc').value; rmapSuggestFromName(); return; }
  if (el.id === 'reg-find') {
    $('#reg-matches').innerHTML = rmapFind(el.value).map((p) => `<button class="small" data-act="rmap-pick" data-id="${REGION_PLACES.indexOf(p)}">${esc(p.label)}</button>`).join('')
      || (el.value.trim().length >= 2 ? '<span class="muted">Not in the list. Type the latitude and longitude, or click the small map.</span>' : '');
    return;
  }
  if (el.id === 'reg-lat' || el.id === 'reg-lon') { store.reg.lat = $('#reg-lat').value; store.reg.lon = $('#reg-lon').value; store.reg.auto = false; rmapMiniDraw(); return; }
  if (el.id === 'reg-place') { store.reg.place = el.value; store.reg.auto = false; }
});

// Map interaction: drag to move, wheel to zoom, click a region for its details, click the small map to place a region.
document.addEventListener('pointerdown', (event) => {
  const svg = event.target.closest && event.target.closest('#rmap-svg');
  if (!svg || event.button !== 0 || !rmap.vb) return;
  rmap.drag = { x: event.clientX, y: event.clientY, vb: rmap.vb.slice() };
  rmap.moved = false;
});
document.addEventListener('pointermove', (event) => {
  if (!rmap.drag) return;
  const dx = event.clientX - rmap.drag.x, dy = event.clientY - rmap.drag.y;
  if (!rmap.moved && Math.hypot(dx, dy) < 4) return;
  rmap.moved = true;
  const k = rmapScale();
  rmap.vb = [rmap.drag.vb[0] - dx * k, rmap.drag.vb[1] - dy * k, rmap.drag.vb[2], rmap.drag.vb[3]];
  rmapApply();
  if ($('#rmap-svg')) $('#rmap-svg').classList.add('dragging');
});
document.addEventListener('pointerup', () => {
  if (!rmap.drag) return;
  rmap.drag = null;
  if ($('#rmap-svg')) $('#rmap-svg').classList.remove('dragging');
});
document.addEventListener('click', (event) => {
  if (!event.target.closest) return;
  const mini = event.target.closest('#reg-mini');
  if (mini && store.reg) {
    const [x, y] = rmapPoint(mini, event.clientX, event.clientY, mini.dataset.vb.split(' ').map(Number));
    const [lat, lon] = rmapLatLon(x, y);
    rmapSetPlace({ lat, lon, label: '' }, true);
    $('#reg-suggest').textContent = `Placed at ${lat}, ${lon}. Click again to move it; give the place a name below.`;
    return;
  }
  if (!event.target.closest('#rmap-svg')) return;
  if (rmap.moved) { rmap.moved = false; return; }
  const pin = event.target.closest('.rmap-pin');
  rmap.sel = pin ? pin.dataset.region : null;
  render();
});
document.addEventListener('dblclick', (event) => {      // double-click a region: straight to its network diagram
  const pin = event.target.closest && event.target.closest('#rmap-svg .rmap-pin');
  if (pin && (state.allNodes || []).some((n) => n.region === pin.dataset.region)) rmapShowRegion(pin.dataset.region);
});
document.addEventListener('keydown', (event) => {
  const pin = event.target.closest && event.target.closest('#rmap-svg .rmap-pin');
  if (pin && (event.key === 'Enter' || event.key === ' ')) { event.preventDefault(); rmap.sel = pin.dataset.region; render(); }
});
document.addEventListener('wheel', (event) => {
  const svg = event.target.closest && event.target.closest('#rmap-svg');
  if (!svg || !rmap.vb) return;
  event.preventDefault();
  const [mx, my] = rmapPoint(svg, event.clientX, event.clientY, rmap.vb);
  rmapZoomAt(event.deltaY < 0 ? 0.85 : 1.18, mx, my);
}, { passive: false });
window.addEventListener('resize', () => { if ($('#rmap-svg')) rmapApply(); });
