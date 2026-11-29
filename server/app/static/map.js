// Live map: loads current vessels, then follows updates over a WebSocket.
const vessels = new Map();
let isAdmin = false, map, popup, selected = null, timeoutMin = 60, clockSkew = 0, dirty = true, listDirty = true;

const COLOURS = {A: '#1f6feb', B: '#b3478f', sar: '#e2574c', old: '#7d8894'};
const NAV = ['Under way using engine', 'At anchor', 'Not under command', 'Restricted manoeuvrability',
  'Constrained by draught', 'Moored', 'Aground', 'Engaged in fishing', 'Under way sailing', '', '', '', '', '',
  'AIS-SART active', ''];

function shipType(t) {
  if (t == null) return '';
  if (t === 30) return 'Fishing'; if (t === 31 || t === 32) return 'Towing'; if (t === 33) return 'Dredging';
  if (t === 34) return 'Diving ops'; if (t === 35) return 'Military'; if (t === 36) return 'Sailing';
  if (t === 37) return 'Pleasure craft'; if (t >= 40 && t < 50) return 'High-speed craft';
  if (t === 50) return 'Pilot vessel'; if (t === 51) return 'Search and rescue'; if (t === 52) return 'Tug';
  if (t === 53) return 'Port tender'; if (t === 55) return 'Law enforcement'; if (t === 58) return 'Medical';
  if (t >= 60 && t < 70) return 'Passenger'; if (t >= 70 && t < 80) return 'Cargo';
  if (t >= 80 && t < 90) return 'Tanker'; if (t >= 20 && t < 30) return 'Wing in ground';
  return 'Other (' + t + ')';
}

const serverNow = () => Date.now() / 1000 + clockSkew;
const label = v => v.name || (v.kind === 'base' ? 'Base station' : v.kind === 'aton' ? 'Aid to navigation' : 'MMSI ' + v.mmsi);

function icon(draw, size = 28) {
  const c = document.createElement('canvas'); c.width = c.height = size;
  const g = c.getContext('2d'); draw(g, size);
  return {width: size, height: size, data: g.getImageData(0, 0, size, size).data};
}
function arrow(colour) {
  return icon((g, s) => {
    g.beginPath(); g.moveTo(s / 2, 2); g.lineTo(s - 7, s - 4); g.lineTo(s / 2, s - 9); g.lineTo(7, s - 4); g.closePath();
    g.fillStyle = colour; g.fill(); g.lineWidth = 1.5; g.strokeStyle = '#ffffff'; g.stroke();
  });
}
function dot(colour) {
  return icon((g, s) => {
    g.beginPath(); g.arc(s / 2, s / 2, 5.5, 0, 6.3); g.fillStyle = colour; g.fill();
    g.lineWidth = 1.5; g.strokeStyle = '#ffffff'; g.stroke();
  });
}
function square(colour, diamond) {
  return icon((g, s) => {
    g.translate(s / 2, s / 2); if (diamond) g.rotate(Math.PI / 4);
    g.fillStyle = colour; g.fillRect(-5, -5, 10, 10); g.lineWidth = 1.5; g.strokeStyle = '#ffffff'; g.strokeRect(-5, -5, 10, 10);
  });
}

function feature(v) {
  const age = serverNow() - (v.pos_time || v.last_seen || 0);
  let img, rot = 0;
  if (v.kind === 'base') img = 'base';
  else if (v.kind === 'aton') img = 'aton';
  else {
    const key = age > 600 ? 'old' : v.kind === 'sar' ? 'sar' : (v.ais_class === 'B' ? 'B' : 'A');
    const dir = v.cog != null ? v.cog : v.heading;
    const moving = (v.sog || 0) > 0.5 && dir != null;
    img = (moving ? 'arrow-' : 'dot-') + key;
    rot = moving ? dir : 0;
  }
  return {type: 'Feature', geometry: {type: 'Point', coordinates: [v.lon, v.lat]},
          properties: {mmsi: v.mmsi, img, rot, sel: v.mmsi === selected ? 1 : 0}};
}

function redraw() {
  const cutoff = serverNow() - timeoutMin * 60;
  for (const [mmsi, v] of vessels) if ((v.last_seen || 0) < cutoff) { vessels.delete(mmsi); listDirty = true; }
  const src = map.getSource('vessels');
  if (src) src.setData({type: 'FeatureCollection',
    features: [...vessels.values()].filter(v => v.lat != null && v.lon != null).map(feature)});
  dirty = false;
}

function drawList() {
  listDirty = false;
  const q = document.getElementById('search').value.trim().toLowerCase();
  const rows = [...vessels.values()].filter(v => v.lat != null)
    .filter(v => !q || (v.name || '').toLowerCase().includes(q) || String(v.mmsi).includes(q) || (v.callsign || '').toLowerCase().includes(q))
    .sort((a, b) => label(a).localeCompare(label(b)));
  document.getElementById('total').textContent = vessels.size + ' on map';
  document.getElementById('list').innerHTML = rows.slice(0, 500).map(v => {
    const bits = [];
    if (v.kind === 'vessel' || v.kind === 'sar') { bits.push(v.sog != null ? v.sog.toFixed(1) + ' kn' : '– kn'); if (v.ship_type) bits.push(shipType(v.ship_type)); }
    bits.push(ago(serverNow() - (v.last_seen || 0)));
    return `<div class="v ${v.mmsi === selected ? 'sel' : ''}" data-mmsi="${v.mmsi}"><b>${esc(label(v))}</b><span>${esc(v.mmsi)} · ${esc(bits.join(' · '))}</span></div>`;
  }).join('') || '<div class="v"><span>Nothing heard yet.</span></div>';
}

function popupHtml(v) {
  const row = (k, val) => val == null || val === '' ? '' : `<dt>${k}</dt><dd>${esc(val)}</dd>`;
  const len = (v.to_bow || 0) + (v.to_stern || 0), beam = (v.to_port || 0) + (v.to_starboard || 0);
  const isCraft = v.kind === 'vessel' || v.kind === 'sar';
  return `<div class="pop"><h3>${esc(label(v))}</h3><dl>
    ${row('MMSI', v.mmsi)}${row('Callsign', v.callsign)}${row('IMO', v.imo)}
    ${row('Class', v.kind === 'sar' ? 'SAR aircraft' : v.ais_class)}${row('Type', shipType(v.ship_type))}
    ${isCraft ? row('Speed', v.sog != null ? v.sog.toFixed(1) + ' kn' : null) : ''}
    ${isCraft ? row('Course', v.cog != null ? v.cog.toFixed(0) + '°' : null) : ''}
    ${row('Heading', v.heading != null ? v.heading + '°' : null)}
    ${row('Status', v.nav_status != null ? NAV[v.nav_status] : null)}
    ${row('Destination', v.destination)}${row('Size', len ? len + ' m × ' + beam + ' m' : null)}
    ${row('Position', v.lat.toFixed(5) + ', ' + v.lon.toFixed(5))}
    ${row('Last heard', ago(serverNow() - (v.last_seen || 0)))}</dl>
    ${isCraft ? `<button data-track="${v.mmsi}">Show last 24 h track</button>` : ''}</div>`;
}

function select(mmsi, fly) {
  const v = vessels.get(mmsi); if (!v || v.lat == null) return;
  selected = mmsi; dirty = listDirty = true;
  if (popup) popup.remove();
  popup = new maplibregl.Popup({offset: 14, maxWidth: '320px'}).setLngLat([v.lon, v.lat]).setHTML(popupHtml(v)).addTo(map);
  popup.on('close', () => { if (selected === mmsi) { selected = null; dirty = listDirty = true; clearTrack(); } });
  if (fly) map.flyTo({center: [v.lon, v.lat], zoom: Math.max(map.getZoom(), 11)});
}

// ---- receiver LEDs ----
let nodeList = [], nodeNow = 0, nodeTip = null, nodeTipId = null;

async function loadNodes() {
  try {
    const d = await api('/api/nodes/map'); nodeList = d.nodes; nodeNow = d.now;
    drawNodes(); window.aisNodesLoaded = true;
  } catch (e) {}
}

function drawNodes() {
  map.getSource('nodes').setData({type: 'FeatureCollection', features: nodeList.map(n => ({type: 'Feature',
    geometry: {type: 'Point', coordinates: [n.lon, n.lat]}, properties: {id: n.id, online: n.online ? 1 : 0}}))});
}

// A receiver just delivered packets: blink its LED, and turn it green if it was red.
const flashing = new Map();       // node id -> time the flash ends
function drawFlashes() {
  const src = map.getSource('node-flash'); if (!src) return;
  src.setData({type: 'FeatureCollection', features: nodeList.filter(n => flashing.has(n.id)).map(n => ({type: 'Feature',
    geometry: {type: 'Point', coordinates: [n.lon, n.lat]}, properties: {id: n.id}}))});
}
function nodeActivity(m) {
  const n = nodeList.find(x => x.id === m.id); if (!n) return;
  n.last_seen = serverNow(); nodeNow = serverNow();
  n.msgs_24h += m.n; n.msg_total = Number(n.msg_total) + m.n;
  if (!n.online && n.enabled) { n.online = true; drawNodes(); }
  if (nodeTipId === n.id && nodeTip) nodeTip.setHTML(nodeHtml(n));
  const until = Date.now() + 160;
  flashing.set(n.id, until); drawFlashes();
  setTimeout(() => { if (flashing.get(n.id) === until) { flashing.delete(n.id); drawFlashes(); } }, 170);
}

function nodeHtml(n) {
  const row = (k, v) => `<dt>${k}</dt><dd>${esc(v)}</dd>`;
  const share = n.msgs_24h ? Math.round(100 * n.firsts_24h / n.msgs_24h) + '%' : '–';
  const state = n.online ? 'Online' : !n.enabled ? 'Disabled' : n.last_seen == null ? 'Never connected' : 'Offline';
  return `<div class="pop"><h3><span class="led ${n.online ? 'on' : 'off'}"></span>${esc(n.name)}</h3><dl>
    ${row('Status', state)}${row('Last heard', ago(n.last_seen == null ? null : nodeNow - n.last_seen))}
    ${row('Type', n.kind === 'udp' ? 'Dedicated receiver' : 'RTL-SDR node')}
    ${n.owner_name ? row('Owner', n.owner_name) : ''}
    ${row('Packets, 24 h', n.msgs_24h.toLocaleString())}${row('First to report', share)}
    ${row('Best range, 24 h', n.range_24h > 0 ? n.range_24h.toFixed(1) + ' km' : '–')}
    ${row('Packets in all', Number(n.msg_total).toLocaleString())}</dl></div>`;
}

function showNode(id) {
  if (nodeTipId === id) return;
  const n = nodeList.find(x => x.id === id); if (!n) return;
  hideNode(); nodeTipId = id; map.getCanvas().style.cursor = 'help';
  nodeTip = new maplibregl.Popup({offset: 14, closeButton: false, closeOnClick: true, maxWidth: '300px', className: 'nodetip'})
    .setLngLat([n.lon, n.lat]).setHTML(nodeHtml(n)).addTo(map);
}

function hideNode() {
  if (nodeTip) nodeTip.remove();
  nodeTip = null; nodeTipId = null; map.getCanvas().style.cursor = '';
}

function clearTrack() { const s = map.getSource('track'); if (s) s.setData({type: 'FeatureCollection', features: []}); }

async function showTrack(mmsi) {
  const t = await api(`/api/vessels/${mmsi}/track?hours=24`);
  map.getSource('track').setData({type: 'Feature', geometry: {type: 'LineString', coordinates: t.points.map(p => [p[2], p[1]])}});
}

function apply(u) {
  const v = vessels.get(u.mmsi) || {mmsi: u.mmsi, kind: 'vessel'};
  if (!vessels.has(u.mmsi)) listDirty = true;
  if (u.name && u.name !== v.name) listDirty = true;
  Object.assign(v, u, {last_seen: Math.max(v.last_seen || 0, u.last_seen || 0)});
  vessels.set(u.mmsi, v); dirty = true;
  if (u.mmsi === selected && popup && v.lat != null) popup.setLngLat([v.lon, v.lat]);
}

// Base layer choice and the seamark overlay. Each browser remembers its own choice.
function layerSwitcher(cfg, hasCharts, hasAerial) {
  const remember = (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} };
  const recall = k => { try { return localStorage.getItem(k); } catch (e) { return null; } };
  const options = [['osm', 'Street map']];
  if (hasCharts) options.push(['charts', 'Nautical charts']);
  if (hasAerial) options.push(['aerial', 'Aerial imagery']);
  let base = recall('ais.base') || cfg.default_layer;
  if (!options.some(o => o[0] === base)) base = 'osm';
  let marks = recall('ais.seamarks') === '1';
  let leds = recall('ais.nodes') !== '0';

  const show = (id, on) => { if (map.getLayer(id)) map.setLayoutProperty(id, 'visibility', on ? 'visible' : 'none'); };
  const applyLayers = () => {
    show('osm', base !== 'aerial');          // charts sit on top of the street map, which fills the gaps between charts
    show('aerial', base === 'aerial');
    show('charts', base === 'charts');
    show('seamarks', marks);
    ['nodes-glow', 'nodes-led', 'nodes-shine', 'nodes-flash-glow', 'nodes-flash', 'nodes-flash-shine'].forEach(id => show(id, leds));
    if (!leds) hideNode();
  };

  const box = document.createElement('div');
  box.id = 'layers';
  box.innerHTML = options.map(([id, name]) =>
      `<label><input type="radio" name="base" value="${id}" ${id === base ? 'checked' : ''}> ${name}</label>`).join('') +
    `<hr><label><input type="checkbox" id="marks" ${marks ? 'checked' : ''}> Seamarks</label>` +
    `<label><input type="checkbox" id="leds" ${leds ? 'checked' : ''}> Receivers</label>` +
    (hasCharts || !isAdmin ? '' : '<div class="hint">Add nautical charts in <a href="/settings">Settings</a></div>');
  document.getElementById('map').appendChild(box);
  box.addEventListener('change', e => {
    if (e.target.name === 'base') { base = e.target.value; remember('ais.base', base); }
    if (e.target.id === 'marks') { marks = e.target.checked; remember('ais.seamarks', marks ? '1' : '0'); }
    if (e.target.id === 'leds') { leds = e.target.checked; remember('ais.nodes', leds ? '1' : '0'); }
    applyLayers();
  });
  applyLayers();
}

function connect() {
  const el = document.getElementById('link');
  const ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws');
  ws.onopen = () => { el.innerHTML = '<span class="dot ok"></span>live'; };
  ws.onmessage = e => {
    const data = JSON.parse(e.data);
    (Array.isArray(data) ? data : [data]).forEach(m => {
      if (m.type === 'vessel') apply(m.vessel); else if (m.type === 'node') nodeActivity(m);
    });
  };
  ws.onclose = () => { el.innerHTML = '<span class="dot bad"></span>reconnecting'; setTimeout(connect, 3000); };
}

(async () => {
  const st = await startPage('/map'); if (!st) return; isAdmin = st.is_admin;
  const first = await api('/api/vessels');
  timeoutMin = first.timeout_min; clockSkew = first.now - Date.now() / 1000;
  first.vessels.forEach(v => vessels.set(v.mmsi, v));

  const cfg = first.map, hasCharts = cfg.charts.length > 0, hasAerial = cfg.aerial.length > 0;
  const sources = {osm: {type: 'raster', tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'], tileSize: 256, maxzoom: 19,
                         attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'},
    seamarks: {type: 'raster', tiles: ['https://tiles.openseamap.org/seamark/{z}/{x}/{y}.png'], tileSize: 256, maxzoom: 18,
               attribution: 'Seamarks © <a href="https://www.openseamap.org">OpenSeaMap</a> contributors'}};
  const rasters = [{id: 'osm', type: 'raster', source: 'osm'}];
  if (hasAerial) {
    sources.aerial = {type: 'raster', tiles: cfg.aerial, tileSize: 256, maxzoom: 20,
      attribution: 'Imagery © <a href="https://www.linz.govt.nz/linz-copyright">LINZ</a> CC BY 4.0'};
    rasters.push({id: 'aerial', type: 'raster', source: 'aerial', layout: {visibility: 'none'}});
  }
  if (hasCharts) {
    sources.charts = {type: 'raster', tiles: cfg.charts, tileSize: 256, maxzoom: 18,
      attribution: 'Charts sourced from <a href="https://data.linz.govt.nz">LINZ Data Service</a>, CC BY 4.0. <b>Not for navigation.</b>'};
    rasters.push({id: 'charts', type: 'raster', source: 'charts', layout: {visibility: 'none'}});
  }
  rasters.push({id: 'seamarks', type: 'raster', source: 'seamarks', layout: {visibility: 'none'}});

  map = new maplibregl.Map({
    container: 'map', center: [first.map.lon, first.map.lat], zoom: first.map.zoom,
    style: {version: 8, sources, layers: [{id: 'sea', type: 'background', paint: {'background-color': '#aad3df'}}, ...rasters]},
  });
  map.addControl(new maplibregl.NavigationControl(), 'top-right');
  map.addControl(new maplibregl.ScaleControl({unit: 'nautical'}), 'bottom-left');
  window.aisMap = map;

  map.on('load', () => {
    for (const [k, c] of Object.entries(COLOURS)) { map.addImage('arrow-' + k, arrow(c)); map.addImage('dot-' + k, dot(c)); }
    map.addImage('base', square('#2c9c5a', false)); map.addImage('aton', square('#e0a03a', true));
    map.addSource('track', {type: 'geojson', data: {type: 'FeatureCollection', features: []}});
    map.addLayer({id: 'track', type: 'line', source: 'track', paint: {'line-color': '#e2574c', 'line-width': 2.5, 'line-opacity': 0.85}});
    // Receivers as LEDs: a soft glow, a dark bezel and a bright core. Green = online, red = offline.
    map.addSource('nodes', {type: 'geojson', data: {type: 'FeatureCollection', features: []}});
    const ledColour = ['case', ['==', ['get', 'online'], 1], '#35e07a', '#ff4d3d'];
    map.addLayer({id: 'nodes-glow', type: 'circle', source: 'nodes',
      paint: {'circle-radius': 15, 'circle-color': ledColour, 'circle-blur': 1, 'circle-opacity': 0.55}});
    map.addLayer({id: 'nodes-led', type: 'circle', source: 'nodes',
      paint: {'circle-radius': 6.5, 'circle-color': ledColour, 'circle-stroke-color': '#10202c', 'circle-stroke-width': 2.5}});
    map.addLayer({id: 'nodes-shine', type: 'circle', source: 'nodes',
      paint: {'circle-radius': 2, 'circle-color': '#ffffff', 'circle-opacity': 0.55, 'circle-translate': [-1.8, -1.8]}});
    // Drawn over an LED for a moment each time that receiver delivers packets.
    map.addSource('node-flash', {type: 'geojson', data: {type: 'FeatureCollection', features: []}});
    map.addLayer({id: 'nodes-flash-glow', type: 'circle', source: 'node-flash',
      paint: {'circle-radius': 26, 'circle-color': '#ff9a1f', 'circle-blur': 1, 'circle-opacity': 0.9}});
    map.addLayer({id: 'nodes-flash', type: 'circle', source: 'node-flash',
      paint: {'circle-radius': 7.5, 'circle-color': '#ff9a1f', 'circle-stroke-color': '#10202c', 'circle-stroke-width': 2.5}});
    map.addLayer({id: 'nodes-flash-shine', type: 'circle', source: 'node-flash',
      paint: {'circle-radius': 2.2, 'circle-color': '#fff3d6', 'circle-opacity': 0.85, 'circle-translate': [-1.8, -1.8]}});
    map.addSource('vessels', {type: 'geojson', data: {type: 'FeatureCollection', features: []}});
    map.addLayer({id: 'halo', type: 'circle', source: 'vessels', filter: ['==', ['get', 'sel'], 1],
      paint: {'circle-radius': 17, 'circle-color': 'rgba(0,0,0,0)', 'circle-stroke-color': '#e2574c', 'circle-stroke-width': 2.5}});
    map.addLayer({id: 'vessels', type: 'symbol', source: 'vessels',
      layout: {'icon-image': ['get', 'img'], 'icon-rotate': ['get', 'rot'], 'icon-rotation-alignment': 'map',
               'icon-allow-overlap': true, 'icon-ignore-placement': true}});
    map.on('click', 'vessels', e => select(e.features[0].properties.mmsi, false));
    map.on('mouseenter', 'vessels', () => map.getCanvas().style.cursor = 'pointer');
    map.on('mouseleave', 'vessels', () => map.getCanvas().style.cursor = '');
    map.on('mousemove', 'nodes-led', e => showNode(e.features[0].properties.id));
    map.on('mouseleave', 'nodes-led', hideNode);
    map.on('click', 'nodes-led', e => showNode(e.features[0].properties.id));     // touch screens
    loadNodes(); setInterval(loadNodes, 30000);
    layerSwitcher(cfg, hasCharts, hasAerial);
    redraw(); drawList(); window.aisReady = true;
    const want = Number(new URLSearchParams(location.search).get('mmsi'));
    if (want && vessels.has(want)) select(want, true);
    setInterval(() => { if (dirty) redraw(); }, 1000);
    setInterval(() => { redraw(); drawList(); }, 15000);
    setInterval(() => { if (listDirty) drawList(); }, 3000);
  });

  document.getElementById('search').oninput = drawList;
  document.getElementById('list').onclick = e => { const r = e.target.closest('[data-mmsi]'); if (r) select(Number(r.dataset.mmsi), true); };
  document.addEventListener('click', e => { const b = e.target.closest('[data-track]'); if (b) showTrack(Number(b.dataset.track)).catch(() => {}); });
  connect();
})();
