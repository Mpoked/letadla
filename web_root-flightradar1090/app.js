/* ================= flightradar1090 – aplikace =================
   Zdroj dat: backend server.py (port 8081) -> dump1090.exe    */
(function () {
'use strict';

/* ---------------- nastaveni (localStorage) ---------------- */
var VYCHOZI = {
  heatmap: false, heatmapRange: 'all',
  historyMap: true, trails: true,
  milSound: true, milNotif: true, returnNotif: true, proxNotif: true,
  overheadNotif: true,
  darkUi: true, darkMap: true
};
var S = (function () {
  try {
    return Object.assign({}, VYCHOZI,
      JSON.parse(localStorage.getItem('fr1090-settings') || '{}'));
  } catch (e) { return Object.assign({}, VYCHOZI); }
})();
function ulozNastaveni() {
  localStorage.setItem('fr1090-settings', JSON.stringify(S));
}

/* ---------------- stav ---------------- */
var map, tileLight, tileDark, heatLayer = null;
var historyLayer, trailLayer, selLayer;
var prijimacMarker = null, dosahKruhy = [];
var markers = {};        // icao -> L.marker
var liveData = {};       // icao -> letadlo z /api/live
var liveStamp = 0;       // ms, kdy prisel posledni live snapshot
var selected = null;     // vybrane icao
var selectedLive = false;
var lastEventId = -1;
var currentRange = 'today';
var routeCache = {};     // callsign -> route odpoved
var fotoCache = {};      // icao -> {src, link, credit} | null
var posledniDetail = null;
var cfg = { lat: 0, lon: 0 };  // realna poloha dorazi z /api/config pred initMapa()
var VYCHOZI_ZOOM = 9;

var $ = function (id) { return document.getElementById(id); };

/* barvy mapovych prvku z CSS promennych (theme v style.css) */
var BARVY = {};
function nactiBarvy() {
  var cs = getComputedStyle(document.body);
  function v(n, zaloha) { return (cs.getPropertyValue(n) || '').trim() || zaloha; }
  BARVY = {
    normal: v('--ac-normal', '#00FF41'),
    mil: v('--ac-mil', '#FF0000'),
    sel: v('--ac-sel', '#FFFFFF'),
    trail: v('--trail', '#008F11'),
    trailOld: v('--trail-old', '#003B00'),
    ring: v('--ring-col', '#003B00')
  };
}
nactiBarvy();

/* ---------------- format ---------------- */
function nf(x, dec) {
  if (x === null || x === undefined || isNaN(x)) return '–';
  return Number(x).toLocaleString('cs-CZ',
    { maximumFractionDigits: dec || 0, minimumFractionDigits: dec || 0 });
}
function fmtRychlost(kt, plne) {
  if (kt === null || kt === undefined) return '–';
  var kmh = kt * 1.852, ms = kt * 0.514444;
  var s = nf(kmh) + ' km/h';
  if (!plne) return s;
  s += ' <small>· ' + nf(kt) + ' kt · ' + nf(ms) + ' m/s';
  if (kmh > 800) s += ' · M ' + nf(ms / 340.29, 2);
  return s + '</small>';
}
function fmtVyska(ft, plne) {
  if (ft === null || ft === undefined) return '–';
  if (ft === 'ground') return 'na zemi';
  var m = ft * 0.3048;
  var s = nf(m) + ' m';
  if (!plne) return s;
  return s + ' <small>· ' + nf(ft) + ' ft</small>';
}
function fmtVert(fpm) {
  if (fpm === null || fpm === undefined) return '–';
  var ms = fpm * 0.00508;
  var zn = ms > 0.1 ? '↑ ' : (ms < -0.1 ? '↓ ' : '');
  return zn + nf(ms, 1) + ' m/s <small>· ' + nf(fpm) + ' ft/min</small>';
}
function fmtVzdalenost(km) {
  if (km === null || km === undefined) return '–';
  return nf(km, 1) + ' km <small>· ' + nf(km / 1.852, 1) + ' NM</small>';
}
function fmtDoba(sek) {
  if (!sek || sek < 0) return '0 s';
  if (sek < 60) return Math.round(sek) + ' s';
  if (sek < 3600) return Math.round(sek / 60) + ' min';
  var h = Math.floor(sek / 3600), m = Math.round((sek % 3600) / 60);
  return h + ' h ' + m + ' min';
}
function fmtCas(ts) {
  if (!ts) return '–';
  var d = new Date(ts * 1000);
  return d.toLocaleString('cs-CZ');
}
function predCasem(ts) {
  if (!ts) return '';
  var s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return 'před ' + Math.round(s) + ' s';
  if (s < 3600) return 'před ' + Math.round(s / 60) + ' min';
  if (s < 86400) return 'před ' + nf(s / 3600, 1) + ' h';
  return 'před ' + Math.round(s / 86400) + ' d';
}
/* vlajka jako obrazek (emoji vlajky na Windows nefunguji) + ISO zkratka */
/* svetova strana z kurzu ve stupnich: S, SV, V, JV, J, JZ, Z, SZ */
function smerovka(deg) {
  if (deg === null || deg === undefined || isNaN(deg)) return '';
  var smery = ['S', 'SV', 'V', 'JV', 'J', 'JZ', 'Z', 'SZ'];
  return smery[Math.round(((deg % 360) + 360) % 360 / 45) % 8];
}

function vlajka(iso, sIso) {
  if (!iso || iso.length !== 2) return '<span class="isotxt">✈</span>';
  var kod = iso.toUpperCase();
  var img = '<img class="flg" src="flags/' + kod + '.svg" alt="' + kod +
    '" onerror="this.remove()">';
  return sIso ? img + '<span class="isotxt">' + kod + '</span>' : img;
}
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
  });
}
function jmenoLetadla(a) {
  return (a.flight || '').trim() || a.reg || a.hex;
}

/* ---------------- zvuk (WebAudio ping) ---------------- */
var audioCtx = null;
function ping() {
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
    [[1200, 0, 0.18], [1600, 0.22, 0.3]].forEach(function (t) {
      var o = audioCtx.createOscillator(), g = audioCtx.createGain();
      o.frequency.value = t[0]; o.type = 'sine';
      g.gain.setValueAtTime(0.0001, audioCtx.currentTime + t[1]);
      g.gain.exponentialRampToValueAtTime(0.3, audioCtx.currentTime + t[1] + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, audioCtx.currentTime + t[1] + t[2]);
      o.connect(g); g.connect(audioCtx.destination);
      o.start(audioCtx.currentTime + t[1]);
      o.stop(audioCtx.currentTime + t[1] + t[2] + 0.05);
    });
  } catch (e) { /* zvuk neni k dispozici */ }
}
document.addEventListener('click', function () {
  if (audioCtx && audioCtx.state === 'suspended') audioCtx.resume();
}, { once: false });

/* ---------------- API ---------------- */
function api(cesta) {
  return fetch(cesta).then(function (r) {
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return r.json();
  });
}

/* ---------------- ikony letadel ---------------- */
var CESTA_LETADLO = 'M21 16v-2l-8-5V3.5c0-.83-.67-1.5-1.5-1.5S10 2.67 10 ' +
  '3.5V9l-8 5v2l8-2.5V19l-2 1.5V22l3.5-1 3.5 1v-1.5L13 19v-5.5l8 2.5z';

function svgLetadlo(a, vybrane) {
  var mil = !!a.military;
  var fill = mil ? BARVY.mil : BARVY.normal;
  var stroke = vybrane ? BARVY.sel : (S.darkMap ? '#000000' : '#ffffff');
  var desc = a.type_desc || '';
  var wtc = a.wtc || '';
  var track = (a.track === null || a.track === undefined) ? 0 : a.track;
  var velikost = wtc === 'H' ? 40 : (wtc === 'L' ? 26 : 32);

  var vnitrek;
  if (desc.charAt(0) === 'H') {
    // vrtulnik: trup + ocas + rotor
    vnitrek =
      '<ellipse cx="12" cy="11" rx="3" ry="4.6" fill="' + fill + '" stroke="' + stroke + '" stroke-width="1"/>' +
      '<rect x="11.35" y="14" width="1.3" height="7.4" rx=".6" fill="' + fill + '"/>' +
      '<rect x="9" y="20.4" width="6" height="1.2" rx=".6" fill="' + fill + '"/>' +
      '<path d="M5 4l14 14M19 4L5 18" stroke="' + fill + '" stroke-width="1.5" stroke-linecap="round"/>';
  } else if (desc.charAt(0) === 'G') {
    // kluzak: dlouha uzka kridla
    vnitrek =
      '<path d="M12 2.4c-.5 0-.9.5-.9 1.1V9L1.5 10.6v1.5l9.6-.5v5.6l-2.6 1.2v1.4l3.5-.6 3.5.6v-1.4l-2.6-1.2v-5.6l9.6.5v-1.5L12.9 9V3.5c0-.6-.4-1.1-.9-1.1z" fill="' + fill + '" stroke="' + stroke + '" stroke-width=".7"/>';
  } else {
    vnitrek = '<path d="' + CESTA_LETADLO + '" fill="' + fill + '" stroke="' + stroke + '" stroke-width=".8"/>';
  }
  return '<div class="rot" style="transform:rotate(' + track + 'deg)">' +
    '<svg width="' + velikost + '" height="' + velikost + '" viewBox="0 0 24 24">' + vnitrek + '</svg></div>';
}

function svgTecka(a, vybrane) {
  var fill = a.military ? BARVY.mil : BARVY.normal;
  var stroke = vybrane ? BARVY.sel : 'rgba(0,0,0,.55)';
  return '<div class="rot"><svg width="14" height="14" viewBox="0 0 14 14">' +
    '<circle cx="7" cy="7" r="4.2" fill="' + fill + '" stroke="' + stroke + '" stroke-width="1.4"/></svg></div>';
}

function ikona(a, vybrane) {
  var html = a.single ? svgTecka(a, vybrane) : svgLetadlo(a, vybrane);
  var velikost = a.single ? 14 : (a.wtc === 'H' ? 40 : (a.wtc === 'L' ? 26 : 32));
  return L.divIcon({
    className: 'acicon' + (vybrane ? ' sel' : ''),
    html: html, iconSize: [velikost, velikost],
    iconAnchor: [velikost / 2, velikost / 2]
  });
}

/* ---------------- mapa ---------------- */
function initMapa() {
  map = L.map('map', { center: [cfg.lat, cfg.lon], zoom: VYCHOZI_ZOOM, zoomControl: false });
  L.control.zoom({ position: 'bottomright' }).addTo(map);

  tileLight = L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',
    { attribution: '© OpenStreetMap', maxZoom: 18 });
  tileDark = L.tileLayer('https://basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png',
    { attribution: '© OpenStreetMap © CARTO', maxZoom: 18 });
  (S.darkMap ? tileDark : tileLight).addTo(map);

  historyLayer = L.layerGroup();
  trailLayer = L.layerGroup().addTo(map);
  selLayer = L.layerGroup().addTo(map);
  if (S.historyMap) historyLayer.addTo(map);

  // prijimac + kruhy dosahu
  prijimacMarker = L.circleMarker([cfg.lat, cfg.lon], {
    radius: 5, color: BARVY.trail, fillColor: BARVY.normal, fillOpacity: 1, weight: 2
  }).addTo(map).bindTooltip('Přijímač', { className: 'actt' });
  [50, 100, 150, 200].forEach(function (km) {
    dosahKruhy.push(L.circle([cfg.lat, cfg.lon], {
      radius: km * 1000, color: BARVY.ring, weight: 1, opacity: 0.5, fill: false, interactive: false
    }).addTo(map));
  });
}

function prepniMapu() {
  if (S.darkMap) {
    map.removeLayer(tileLight); tileDark.addTo(map);
  } else {
    map.removeLayer(tileDark); tileLight.addTo(map);
  }
}

/* ---------------- zive markery + dead reckoning ---------------- */
function aktualizujMarkery() {
  var ted = Date.now();
  Object.keys(liveData).forEach(function (hex) {
    var a = liveData[hex];
    if (a.lat === null || a.lat === undefined) return;
    var m = markers[hex];
    var vybrane = hex === selected;
    if (!m) {
      m = L.marker([a.lat, a.lon], { icon: ikona(a, vybrane) });
      m.on('click', function () { vyberLetadlo(hex); });
      m.bindTooltip(function () {
        var x = liveData[hex] || a;
        return esc(jmenoLetadla(x)) + (x.type ? ' · ' + esc(x.type) : '');
      }, { className: 'actt', direction: 'top' });
      m.addTo(map);
      m._ch = { single: a.single, mil: a.military, sel: vybrane, desc: a.type_desc, wtc: a.wtc };
      markers[hex] = m;
    } else {
      m.setLatLng([a.lat, a.lon]);
      var ch = m._ch;
      if (ch.single !== a.single || ch.mil !== a.military || ch.sel !== vybrane ||
          ch.desc !== a.type_desc) {
        m.setIcon(ikona(a, vybrane));
        m._ch = { single: a.single, mil: a.military, sel: vybrane, desc: a.type_desc, wtc: a.wtc };
      } else {
        var el = m.getElement();
        if (el) {
          var rot = el.querySelector('.rot');
          if (rot && !a.single) rot.style.transform = 'rotate(' + (a.track || 0) + 'deg)';
        }
      }
    }
    m._dr = { lat: a.lat, lon: a.lon, speed: a.speed, track: a.track, t: ted };
  });
  // odstranit markery letadel mimo dosah
  Object.keys(markers).forEach(function (hex) {
    if (!liveData[hex]) {
      map.removeLayer(markers[hex]);
      delete markers[hex];
    }
  });
  $('live-count').textContent = Object.keys(liveData).length;
}

/* dead reckoning: mezi aktualizacemi posouvat letadla po kurzu */
setInterval(function () {
  var ted = Date.now();
  if (ted - liveStamp > 15000) return;   // data neprichazeji -> nepocitat
  Object.keys(markers).forEach(function (hex) {
    var m = markers[hex], d = m._dr;
    if (!d || !d.speed || d.speed < 30 || d.track === null || d.track === undefined) return;
    var dt = (ted - d.t) / 1000;
    if (dt <= 0 || dt > 20) return;
    var kmS = d.speed * 1.852 / 3600;
    var rad = d.track * Math.PI / 180;
    var lat = d.lat + (kmS * dt * Math.cos(rad)) / 111.32;
    var lon = d.lon + (kmS * dt * Math.sin(rad)) / (111.32 * Math.cos(d.lat * Math.PI / 180));
    m.setLatLng([lat, lon]);
  });
}, 400);

/* ---------------- vyber letadla + detail ---------------- */
function vyberLetadlo(hex) {
  var predchozi = selected;
  selected = hex;
  if (predchozi && markers[predchozi]) {
    var pa = liveData[predchozi];
    if (pa) { markers[predchozi].setIcon(ikona(pa, false)); markers[predchozi]._ch.sel = false; }
  }
  if (markers[hex] && liveData[hex]) {
    markers[hex].setIcon(ikona(liveData[hex], true));
    markers[hex]._ch.sel = true;
  }
  selLayer.clearLayers();
  $('detail-close').classList.remove('hidden');
  nactiDetail(hex);
  nactiTrajektorii(hex);
  nactiFoto(hex);
  oznacVSeznamech();
}

function zrusVyber() {
  var predchozi = selected;
  selected = null;
  posledniDetail = null;
  if (predchozi && markers[predchozi] && liveData[predchozi]) {
    markers[predchozi].setIcon(ikona(liveData[predchozi], false));
    markers[predchozi]._ch.sel = false;
  }
  selLayer.clearLayers();
  trailLayer.clearLayers();
  $('detail-close').classList.add('hidden');
  $('detail').innerHTML = '<div class="empty">Klikni na letadlo na mapě<br>nebo v seznamu</div>';
  oznacVSeznamech();
}

function nactiDetail(hex) {
  api('/api/detail?icao=' + encodeURIComponent(hex)).then(function (d) {
    if (!d.ok) { $('detail').innerHTML = '<div class="empty">Letadlo nenalezeno</div>'; return; }
    selectedLive = !!d.live;
    vykresliDetail(d);
    // poloha na mape: zivy marker uz existuje; jinak ukazat posledni polohu
    if (!d.live && d.lat !== null && d.lat !== undefined) {
      selLayer.clearLayers();
      L.circleMarker([d.lat, d.lon], {
        radius: 9, color: BARVY.normal, weight: 2, fillColor: BARVY.trailOld, fillOpacity: 0.8
      }).addTo(selLayer).bindTooltip('Poslední poloha · ' + esc(jmenoLetadla(d)), { className: 'actt' });
      map.panTo([d.lat, d.lon]);
    } else if (d.live && d.lat) {
      map.panTo([d.lat, d.lon]);
    }
    // trasa letu (adsbdb)
    var cs = (d.flight || '').trim();
    if (cs) nactiTrasu(cs);
  }).catch(function () {});
}

function vykresliDetail(d) {
  posledniDetail = d;
  var zeme = d.country
    ? vlajka(d.iso) + ' ' + esc(d.country) + '<span class="isotxt">(' + esc(d.iso) + ')</span>'
    : '–';
  var h = '<div class="dhead">' +
    '<span class="flag">' + vlajka(d.iso, true) + '</span>' +
    '<span class="cs">' + esc(jmenoLetadla(d)) + '</span>' +
    '<span class="livetag' + (d.live ? '' : ' off') + '">' + (d.live ? 'ŽIVĚ' : 'OFFLINE') + '</span>' +
    '</div>';
  if (d.type_name) h += '<div class="typename">' + esc(d.type_name) + '</div>';
  // vysouvaci foto letadla (planespotters.net)
  var f = fotoCache[(d.hex || '').toUpperCase()];
  h += '<div class="photo-wrap' + (f ? ' open' : '') + '">' + (f
    ? '<a href="' + esc(f.link) + '" target="_blank" rel="noopener">' +
      '<img src="' + esc(f.src) + '" alt="foto letadla"></a>' +
      '<div class="credit">© ' + esc(f.credit) +
      ' · <a href="' + esc(f.link) + '" target="_blank" rel="noopener">planespotters.net</a></div>'
    : '') + '</div>';
  h += '<div id="detail-route" class="route hidden"></div>';
  h += '<table>';
  function radek(k, v) { h += '<tr><td>' + k + '</td><td>' + v + '</td></tr>'; }
  radek('ICAO hex', esc(d.hex));
  radek('Volací znak', esc((d.flight || '').trim() || '–'));
  radek('Registrace', esc(d.reg || '–'));
  radek('Typ', esc(d.type || '–') + (d.type_desc ? ' <small>(' + esc(d.type_desc) + ')</small>' : ''));
  radek('Výrobce', esc(d.manufacturer || '–'));
  radek('Aerolinka', esc(d.airline || '–'));
  radek('Země', zeme);
  if (d.military) radek('Vojenské', '⚠ ANO <small>(' + esc(d.mil_reason) + ')</small>');
  radek('Squawk', esc(d.squawk || '–'));
  radek('Výška', '<span class="multi">' + fmtVyska(d.alt, true) + '</span>');
  radek('Rychlost', '<span class="multi">' + fmtRychlost(d.speed, true) + '</span>');
  radek('Stoupání', '<span class="multi">' + fmtVert(d.vert) + '</span>');
  radek('Kurz', d.track !== null && d.track !== undefined
    ? nf(d.track) + '° <small>(' + smerovka(d.track) + ')</small>' : '–');
  radek('Poloha', (d.lat !== null && d.lat !== undefined) ?
    nf(d.lat, 4) + ', ' + nf(d.lon, 4) : '–');
  radek('Vzdálenost', '<span class="multi">' + fmtVzdalenost(d.dist !== undefined ? d.dist : null) + '</span>');
  if (d.path_km) radek('Uletěná dráha', '<span class="multi">' + nf(d.path_km, 1) + ' km</span>');
  if (d.min_dist !== null && d.min_dist !== undefined) {
    radek('Nejblíže u nás', '<span class="multi">' +
      (d.min_dist < 1 ? nf(d.min_dist * 1000) + ' m' : nf(d.min_dist, 1) + ' km') + '</span>');
  }
  radek('První spatření', fmtCas(d.first_seen));
  radek('Poslední spatření', fmtCas(d.last_seen) + ' <small>(' + predCasem(d.last_seen) + ')</small>');
  radek('Návštěv', nf(d.sessions));
  radek('Uložených pozic', nf(d.pos_count));
  h += '</table>';
  h += '<div class="maxes">' +
    '<div><small>max výška</small><b>' + fmtVyska(d.max_alt) + '</b></div>' +
    '<div><small>max rychlost</small><b>' + fmtRychlost(d.max_speed) + '</b></div>' +
    '<div><small>max dálka</small><b>' + nf(d.max_dist, 1) + ' km</b></div>' +
    '</div>';
  $('detail').innerHTML = h;
}

function nactiFoto(hex) {
  hex = (hex || '').toUpperCase();
  if (hex in fotoCache) return;   // uz mame / uz se stahuje
  fotoCache[hex] = null;
  fetch('https://api.planespotters.net/pub/photos/hex/' + hex)
    .then(function (r) { return r.json(); })
    .then(function (d) {
      var f = d.photos && d.photos[0];
      fotoCache[hex] = f ? {
        src: (f.thumbnail_large || f.thumbnail || {}).src || '',
        link: f.link || '#',
        credit: f.photographer || ''
      } : null;
      // prekreslit detail, at se foto vysune (u offline letadel se sam neobnovi)
      if (selected === hex && posledniDetail && fotoCache[hex]) {
        vykresliDetail(posledniDetail);
        var cs = (posledniDetail.flight || '').trim();
        if (cs && routeCache[cs] && routeCache[cs].ok) nactiTrasu(cs);
      }
    })
    .catch(function () { fotoCache[hex] = null; });
}

function nactiTrasu(cs) {
  var slib = routeCache[cs]
    ? Promise.resolve(routeCache[cs])
    : api('/api/route?callsign=' + encodeURIComponent(cs));
  slib.then(function (r) {
    routeCache[cs] = r;
    var el = $('detail-route');
    if (!el) return;
    if (r.ok) {
      el.classList.remove('hidden');
      el.innerHTML =
        '<b>' + esc(r.origin) + '</b> ' + esc(r.origin_city || r.origin_name) +
        '<span class="arr">→</span>' +
        '<b>' + esc(r.dest) + '</b> ' + esc(r.dest_city || r.dest_name) +
        (r.airline ? '<br><small>' + esc(r.airline) + '</small>' : '');
    }
  }).catch(function () {});
}

function nactiTrajektorii(hex) {
  trailLayer.clearLayers();
  if (!S.trails) return;
  // u zivych letadel vzdy cela trajektorie aktualniho letu,
  // ne jen kratky zvoleny rozsah (60 s / 30 m / 1 h / dnes)
  var kratke = { 'now': 1, '30m': 1, '1h': 1, 'today': 1 };
  var zivy = liveData[hex] && (Date.now() / 1000 - liveData[hex].last_seen) < 60;
  var rozsah = (zivy && kratke[currentRange]) ? '24h' : currentRange;
  api('/api/positions?icao=' + encodeURIComponent(hex) + '&range=' + rozsah)
    .then(function (d) {
      if (hex !== selected) return;
      trailLayer.clearLayers();
      var n = d.sessions.length;
      d.sessions.forEach(function (ses, i) {
        var body = ses.points
          .filter(function (p) { return p[1] !== null; })
          .map(function (p) { return [p[1], p[2]]; });
        if (body.length < 2) return;
        var posledni = i === n - 1;
        L.polyline(body, {
          color: posledni ? BARVY.normal : BARVY.trail,
          weight: posledni ? 3 : 2,
          opacity: posledni ? 0.9 : 0.55,
          dashArray: posledni ? null : '4 6'
        }).addTo(trailLayer);
      });
    }).catch(function () {});
}

/* ---------------- seznamy ---------------- */
function radekLetadla(a) {
  var zivy = (Date.now() / 1000 - a.last_seen) < 60;
  var div = document.createElement('div');
  div.className = 'acrow' + (a.military ? ' mil' : '') + (a.hex === selected ? ' selected' : '');
  div.dataset.hex = a.hex;
  div.innerHTML =
    '<span class="flag">' + vlajka(a.iso, true) + '</span>' +
    '<span class="who"><span class="cs">' + esc(jmenoLetadla(a)) + '</span>' +
    '<div class="sub">' + esc(a.type_name || a.type || a.manufacturer || a.country || '') + '</div></span>' +
    '<span class="nums"><b>' + (a.alt !== null && a.alt !== undefined ? fmtVyska(a.alt) : '–') + '</b>' +
    (a.speed !== null && a.speed !== undefined ? fmtRychlost(a.speed) : '') +
    '<div>' + predCasem(a.last_seen) + '</div></span>' +
    '<span class="live-dot' + (zivy ? '' : ' off') + '"></span>';
  div.addEventListener('click', function () { vyberLetadlo(a.hex); });
  return div;
}

function naplnSeznam(el, letadla) {
  el.innerHTML = '';
  if (!letadla.length) {
    el.innerHTML = '<div class="empty">Nic tu není</div>';
    return;
  }
  letadla.forEach(function (a) { el.appendChild(radekLetadla(a)); });
}

function oznacVSeznamech() {
  document.querySelectorAll('.acrow').forEach(function (r) {
    r.classList.toggle('selected', r.dataset.hex === selected);
  });
}

/* ---------------- historie + tecky na mape ---------------- */
function nactiHistorii() {
  api('/api/history?range=' + currentRange).then(function (d) {
    $('history-count').textContent = d.count;
    naplnSeznam($('history-list'), d.aircraft);
    // tecky na mape (mimo prave zivych)
    historyLayer.clearLayers();
    if (!S.historyMap) return;
    var ted = Date.now() / 1000;
    d.aircraft.forEach(function (a) {
      if (a.lat === null || a.lat === undefined) return;
      if (liveData[a.hex] && ted - a.last_seen < 90) return;   // uz ma ikonu
      var c = L.circleMarker([a.lat, a.lon], {
        radius: 3.2,
        color: a.military ? BARVY.mil : BARVY.trail,
        weight: 1, fillColor: a.military ? BARVY.mil : BARVY.normal, fillOpacity: 0.75
      });
      c.bindTooltip(esc(jmenoLetadla(a)) + ' · ' + predCasem(a.last_seen), { className: 'actt' });
      c.on('click', function () { vyberLetadlo(a.hex); });
      c.addTo(historyLayer);
    });
  }).catch(function () {});
}

function nactiNormalni() {
  api('/api/history?range=30m').then(function (d) {
    var norm = d.aircraft.filter(function (a) { return !a.military; });
    $('normal-count').textContent = norm.length;
    naplnSeznam($('normal-list'), norm);
  }).catch(function () {});
}

function nactiVojenske() {
  api('/api/military').then(function (d) {
    $('military-count').textContent = d.count;
    naplnSeznam($('military-list'), d.aircraft);
  }).catch(function () {});
}

/* ---------------- statistiky ---------------- */
function nactiStatistiky() {
  api('/api/stats').then(function (st) {
    $('total-count').textContent = nf(st.total);

    function rekord(id, r, format) {
      var el = $(id).querySelector('.rec-val');
      if (!r) { el.textContent = '–'; return; }
      el.innerHTML = esc(r.flight || r.reg || r.hex) +
        (r.type_name ? ' <small>' + esc(r.type_name) + '</small>' : '') +
        '<br>' + format(r.value);
      $(id).onclick = function () { vyberLetadlo(r.hex); };
    }
    rekord('rec-highest', st.highest, function (v) { return fmtVyska(v, true); });
    rekord('rec-fastest', st.fastest, function (v) { return fmtRychlost(v, true); });
    rekord('rec-farthest', st.farthest, function (v) { return fmtVzdalenost(v); });

    var mo = st.max_online || { count: 0, ts: null };
    $('rec-maxonline').querySelector('.rec-val').innerHTML =
      nf(mo.count) + ' <small>letadel' +
      (mo.ts ? ' · ' + new Date(mo.ts * 1000).toLocaleString('cs-CZ') : '') +
      '</small>';

    rekord('rec-longest', st.longest, function (v) {
      var s = nf(v, 0) + ' km';
      if (st.longest.seconds !== undefined) {
        s += ' <small>· ' + fmtDoba(st.longest.seconds) + ' · ' +
          nf(st.longest.positions) + ' pozic · ' +
          nf(st.longest.visits) + '× viděno</small>';
      }
      return s;
    });
    rekord('rec-closest', st.closest, function (v) {
      return (v < 1 ? nf(v * 1000) + ' m' : nf(v, 1) + ' km') +
        ' <small>· ' + nf(v / 1.852, 1) + ' NM od přijímače</small>';
    });

    var ol = $('stat-airlines');
    ol.innerHTML = '';
    st.airlines.forEach(function (a) {
      var li = document.createElement('li');
      li.innerHTML = '<span class="nm" title="' + esc(a.airline) + '">' +
        esc(a.airline) + '</span><span class="n">' + nf(a.count) + '</span>';
      ol.appendChild(li);
    });
    if (!st.airlines.length) ol.innerHTML = '<div class="empty">Zatím žádná data</div>';

    var mv = $('stat-manufacturers');
    mv.innerHTML = '';
    st.manufacturers.forEach(function (m) {
      var row = document.createElement('div');
      row.className = 'mrow';
      row.innerHTML = '<div class="mname"><span>' + esc(m.name) + '</span><span>' +
        nf(m.pct, 1) + ' %</span></div>' +
        '<div class="mbar" style="width:' + Math.max(2, m.pct) + '%"></div>';
      mv.appendChild(row);
    });
    if (!st.manufacturers.length) mv.innerHTML = '<div class="empty">Zatím žádná data</div>';
  }).catch(function () {});
}

/* ---------------- heatmapa ---------------- */
function nactiHeatmapu() {
  if (!S.heatmap) return;
  api('/api/heatmap?range=' + S.heatmapRange).then(function (d) {
    if (!S.heatmap) return;
    var max = 1;
    d.points.forEach(function (p) { if (p[2] > max) max = p[2]; });
    var body = d.points.map(function (p) { return [p[0], p[1], p[2] / max]; });
    if (heatLayer) map.removeLayer(heatLayer);
    heatLayer = L.heatLayer(body, {
      radius: 16, blur: 14, maxZoom: 11, max: 1,
      // barvy ohne: tmava cervena -> cervena -> oranzova -> zluta -> bila
      gradient: { 0.15: '#450a00', 0.35: '#9b1500', 0.55: '#e25822',
                  0.75: '#ff9a00', 0.9: '#ffd700', 1: '#fffbe0' }
    }).addTo(map);
  }).catch(function () {});
}
function vypniHeatmapu() {
  if (heatLayer) { map.removeLayer(heatLayer); heatLayer = null; }
}

/* ---------------- notifikace ---------------- */
var NOTIF_ZNAKY = { military: '⚠ ', proximity: '⊙ ', overhead: '⌖ ', returning: '↩ ' };
var RETURN_TTL_MS = 5 * 60 * 1000;   // notifikace navratu zmizi po 5 minutach

function odeberNotifikaci(div, list) {
  if (!div.parentNode) return;
  div.remove();
  var n = list.querySelectorAll('.notif').length;
  $('notif-count').textContent = n;
  if (!n) list.innerHTML = '<div class="empty">Zatím žádné notifikace</div>';
}

function pridejNotifikaci(ev, zvuk) {
  if (ev.kind === 'military' && !S.milNotif) return;
  if (ev.kind === 'returning' && !S.returnNotif) return;
  if (ev.kind === 'proximity' && !S.proxNotif) return;
  if (ev.kind === 'overhead' && !S.overheadNotif) return;
  // notifikace opakovanych navstev (navrat) zmizi 5 min po udalosti
  var zbyvaTTL = 0;
  if (ev.kind === 'returning') {
    zbyvaTTL = ev.ts * 1000 + RETURN_TTL_MS - Date.now();
    if (zbyvaTTL <= 0) return;   // uz je starsi nez 5 min -> vubec nepridavat
  }
  var list = $('notif-list');
  var prazdna = list.querySelector('.empty');
  if (prazdna) prazdna.remove();
  var div = document.createElement('div');
  div.className = 'notif ' + ev.kind;
  var d = new Date(ev.ts * 1000);
  var znak = NOTIF_ZNAKY[ev.kind] || '• ';
  div.innerHTML = '<span class="t">' + d.toLocaleTimeString('cs-CZ') + '</span>' +
    znak + esc(ev.text) +
    '<button class="nx" title="Smazat notifikaci">✕</button>';
  div.addEventListener('click', function () { vyberLetadlo(ev.icao); });
  div.querySelector('.nx').addEventListener('click', function (e) {
    e.stopPropagation();
    odeberNotifikaci(div, list);
  });
  list.insertBefore(div, list.firstChild);
  while (list.children.length > 50) list.removeChild(list.lastChild);
  $('notif-count').textContent = list.querySelectorAll('.notif').length;
  if (zbyvaTTL > 0) setTimeout(function () { odeberNotifikaci(div, list); }, zbyvaTTL);
  if (zvuk && ev.kind === 'military' && S.milSound) ping();
}

function nactiUdalosti() {
  var prvni = lastEventId < 0;
  api('/api/events?since=' + Math.max(0, lastEventId)).then(function (d) {
    var evs = d.events.slice().reverse();   // od nejstarsi
    evs.forEach(function (ev) {
      if (ev.id > lastEventId) lastEventId = ev.id;
      pridejNotifikaci(ev, !prvni);
    });
  }).catch(function () {});
}

/* ---------------- live smycka ---------------- */
var uptimeBase = null;   // {session, total, stamp} pro lokalni tikani

function fmtUptime(sek) {
  sek = Math.max(0, Math.floor(sek));
  var d = Math.floor(sek / 86400);
  var h = Math.floor((sek % 86400) / 3600);
  var m = Math.floor((sek % 3600) / 60);
  var s = sek % 60;
  var dd = function (x) { return (x < 10 ? '0' : '') + x; };
  return (d > 0 ? d + 'd ' : '') + dd(h) + ':' + dd(m) + ':' + dd(s);
}

function tikniUptime() {
  if (!uptimeBase) return;
  var delta = (Date.now() - uptimeBase.stamp) / 1000;
  $('uptime-session').textContent = fmtUptime(uptimeBase.session + delta);
  $('uptime-total').textContent = fmtUptime(uptimeBase.total + delta);
}

function nactiZive() {
  api('/api/live').then(function (d) {
    liveStamp = Date.now();
    if (d.session_uptime !== undefined) {
      uptimeBase = { session: d.session_uptime, total: d.total_uptime, stamp: Date.now() };
      tikniUptime();
    }
    $('offline-banner').classList.toggle('hidden', d.online);
    var nova = {};
    d.aircraft.forEach(function (a) { nova[a.hex] = a; });
    liveData = nova;
    $('total-count').textContent = nf(d.total_count);
    aktualizujMarkery();
    // zivy detail prubezne obnovovat
    if (selected && liveData[selected] && selectedLive) {
      var a = liveData[selected];
      var det = $('detail');
      if (det && det.querySelector('.dhead')) {
        // jen dynamicka pole prekreslit pres cely detail (levne)
        api('/api/detail?icao=' + selected).then(function (dd) {
          if (dd.ok && selected === dd.hex) {
            vykresliDetail(dd);
            var cs = (dd.flight || '').trim();
            if (cs && routeCache[cs] && routeCache[cs].ok) nactiTrasu(cs);
          }
        }).catch(function () {});
      }
    }
  }).catch(function () {
    $('offline-banner').classList.remove('hidden');
    $('offline-banner').textContent = 'backend nedostupný';
  });
}

/* ---------------- panely + nastaveni ---------------- */
function initPanely() {
  function prepni(idPanel, idBtn, sipky) {
    var p = $(idPanel), b = $(idBtn);
    b.addEventListener('click', function () {
      var sbaleny = p.classList.toggle('collapsed');
      b.classList.toggle('collapsed-pos', sbaleny);
      b.textContent = sbaleny ? sipky[1] : sipky[0];
    });
  }
  prepni('panel-left', 'toggle-left', ['◀', '▶']);
  prepni('panel-right', 'toggle-right', ['▶', '◀']);

  // tlacitka Domu + Nastaveni a zoom mapy se posouvaji spolu s pravou listou
  $('toggle-right').addEventListener('click', function () {
    var sbaleny = $('panel-right').classList.contains('collapsed');
    $('topbar').classList.toggle('folded', sbaleny);
    document.body.classList.toggle('right-folded', sbaleny);
  });

  $('detail-close').addEventListener('click', zrusVyber);

  $('btn-home').addEventListener('click', function () {
    map.setView([cfg.lat, cfg.lon], VYCHOZI_ZOOM);
  });

  $('range-tabs').addEventListener('click', function (e) {
    if (e.target.tagName !== 'BUTTON') return;
    currentRange = e.target.dataset.range;
    document.querySelectorAll('#range-tabs button').forEach(function (b) {
      b.classList.toggle('active', b === e.target);
    });
    nactiHistorii();
    if (selected) nactiTrajektorii(selected);
  });
}

function initNastaveni() {
  var vazby = [
    ['set-heatmap', 'heatmap'], ['set-history-map', 'historyMap'],
    ['set-trails', 'trails'], ['set-mil-sound', 'milSound'],
    ['set-mil-notif', 'milNotif'], ['set-return-notif', 'returnNotif'],
    ['set-prox-notif', 'proxNotif'], ['set-overhead-notif', 'overheadNotif'],
    ['set-dark-ui', 'darkUi'], ['set-dark-map', 'darkMap']
  ];
  vazby.forEach(function (v) {
    var el = $(v[0]);
    el.checked = S[v[1]];
    el.addEventListener('change', function () {
      S[v[1]] = el.checked;
      ulozNastaveni();
      aplikujNastaveni();
    });
  });
  var hr = $('set-heatmap-range');
  hr.value = S.heatmapRange;
  hr.addEventListener('change', function () {
    S.heatmapRange = hr.value;
    ulozNastaveni();
    if (S.heatmap) nactiHeatmapu();
  });

  $('btn-settings').addEventListener('click', function () {
    $('settings-overlay').classList.remove('hidden');
  });
  $('btn-settings-close').addEventListener('click', function () {
    $('settings-overlay').classList.add('hidden');
  });
  $('settings-overlay').addEventListener('click', function (e) {
    if (e.target === $('settings-overlay')) $('settings-overlay').classList.add('hidden');
  });
}

function aplikujNastaveni() {
  document.body.classList.toggle('dark-ui', S.darkUi);
  document.body.classList.toggle('light-ui', !S.darkUi);
  nactiBarvy();
  prepniMapu();
  // prebarvit prvky na mape podle noveho tematu
  if (prijimacMarker) {
    prijimacMarker.setStyle({ color: BARVY.trail, fillColor: BARVY.normal });
  }
  dosahKruhy.forEach(function (k) { k.setStyle({ color: BARVY.ring }); });
  Object.keys(markers).forEach(function (hex) {
    var a = liveData[hex];
    if (a) markers[hex].setIcon(ikona(a, hex === selected));
  });
  if (S.heatmap) nactiHeatmapu(); else vypniHeatmapu();
  if (S.historyMap) {
    if (!map.hasLayer(historyLayer)) historyLayer.addTo(map);
  } else {
    map.removeLayer(historyLayer);
  }
  if (!S.trails) trailLayer.clearLayers();
  else if (selected) nactiTrajektorii(selected);
  nactiHistorii();
}

/* ---------------- start ---------------- */
api('/api/config').then(function (c) {
  cfg = c;
}).catch(function () {}).then(function () {
  initMapa();
  initPanely();
  initNastaveni();
  aplikujNastaveni();

  nactiZive();
  nactiHistorii();
  nactiNormalni();
  nactiVojenske();
  nactiStatistiky();
  nactiUdalosti();

  setInterval(nactiZive, 1000);
  setInterval(tikniUptime, 1000);
  setInterval(nactiHistorii, 15000);
  setInterval(nactiNormalni, 15000);
  setInterval(nactiVojenske, 30000);
  setInterval(nactiStatistiky, 30000);
  setInterval(nactiUdalosti, 3000);
  setInterval(function () { if (S.heatmap) nactiHeatmapu(); }, 60000);
  setInterval(function () {
    if (selected && S.trails && liveData[selected]) nactiTrajektorii(selected);
  }, 10000);
});

})();
