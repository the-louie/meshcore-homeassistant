// custom:meshcore-map-card (W-70): the owner's lou nodes on a map, like mccontrol-web's standard
// map (ui/standard/map.js). MapLibre on OpenFreeMap's "liberty" style, or "dark" when Home
// Assistant's theme is dark; the owner's nodes as markers whose shape is their state (● ok,
// ▲ needs attention, ✕ refused, ○ not known; never colour alone), the area's other repeaters as
// small dim dots, neighbour links as faint lines, framed on the owner's nodes at least 2 km
// across. A click on a node opens its more-info dialog.
//
// The data comes from the integration over the websocket command meshcore_homeassistant/map:
// Home Assistant fetches the positions from Beacon, the browser does not. MapLibre (maplibre-gl/,
// mccontrol-web's vendored copy byte for byte) is imported only when a map is drawn.

const BASE = new URL('./maplibre-gl/', import.meta.url);
const VERSION = new URL(import.meta.url).search;
const STYLES = { light: 'https://tiles.openfreemap.org/styles/liberty', dark: 'https://tiles.openfreemap.org/styles/dark' };
const CREDITS = [
  { text: 'OpenFreeMap', href: 'https://openfreemap.org/' },
  { text: '© OpenMapTiles', href: 'https://www.openmaptiles.org/' },
  { text: 'osm', href: 'https://www.openstreetmap.org/copyright' },
  { text: 'beacon', href: 'https://beacon.meshcoresverige.se/' },
];
const POLL_MS = 5 * 60000;   // the integration's own data turns over every 15 minutes
const OWN_MIN_KM = 2;

const TEXT = {
  en: {
    label: 'Map of your nodes',
    notAvailable: 'Positions are not available right now.',
    noPositions: 'Beacon has no position for your nodes yet.',
    noNodes: 'No nodes found yet.',
    failed: 'The map could not load: {reason}',
    osm: '© OpenStreetMap contributors',
    beacon: 'Positions: Beacon',
    state: { ok: 'ok', warn: 'attention', alert: 'refused', unknown: 'not known' },
  },
  sv: {
    label: 'Karta över dina noder',
    notAvailable: 'Positionerna går inte att hämta just nu.',
    noPositions: 'Beacon har ingen position för dina noder än.',
    noNodes: 'Inga noder hittade än.',
    failed: 'Kartan kunde inte laddas: {reason}',
    osm: '© OpenStreetMaps bidragsgivare',
    beacon: 'Positioner: Beacon',
    state: { ok: 'ok', warn: 'se över', alert: 'nekad', unknown: 'okänt' },
  },
};

let loading = null;
function loadMapLibre() {
  loading ||= import(new URL(`maplibre-gl.mjs${VERSION}`, BASE).href).then((ml) => {
    ml.setWorkerUrl(new URL(`maplibre-gl-worker.mjs${VERSION}`, BASE).href);
    return ml;
  });
  loading.catch(() => { loading = null; });
  return loading;
}

const SVG = 'http://www.w3.org/2000/svg';
function el(tag, attrs = {}, ...kids) {
  const node = tag.startsWith('svg:') ? document.createElementNS(SVG, tag.slice(4)) : document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== null && v !== undefined) node.setAttribute(k, v);
  node.append(...kids.filter((k) => k !== null && k !== undefined));
  return node;
}

const placed = (p) => Number.isFinite(p?.lat) && Number.isFinite(p?.lng);

// The points' bounds, at least `minKm` across, padded by a quarter (mccontrol's mapFrame).
export function frameOf(points, minKm = OWN_MIN_KM, pad = 0.25) {
  const pts = points.filter(placed);
  if (!pts.length) return null;
  let s = Math.min(...pts.map((p) => p.lat)); let n = Math.max(...pts.map((p) => p.lat));
  let w = Math.min(...pts.map((p) => p.lng)); let e = Math.max(...pts.map((p) => p.lng));
  const k = Math.cos((((s + n) / 2) * Math.PI) / 180);
  const minLat = minKm / 111; const minLng = minKm / (111 * k);
  if (n - s < minLat) { const c = (n + s) / 2; s = c - minLat / 2; n = c + minLat / 2; }
  if (e - w < minLng) { const c = (e + w) / 2; w = c - minLng / 2; e = c + minLng / 2; }
  const dl = (n - s) * pad; const dg = (e - w) * pad;
  return [[w - dg, s - dl], [e + dg, n + dl]];
}

function shape(state) {
  const r = 6; const c = 9;
  if (state === 'warn') return el('svg:path', { d: `M${c},${c - r - 1}L${c + r + 1},${c + r}L${c - r - 1},${c + r}Z` });
  if (state === 'alert') return el('svg:path', { d: `M${c - r},${c - r}L${c + r},${c + r}M${c + r},${c - r}L${c - r},${c + r}` });
  return el('svg:circle', { cx: c, cy: c, r });
}

const CSS = `
:host { display: block; }
ha-card { overflow: hidden; display: flex; flex-direction: column; height: 100%; }
.head { margin: 0; padding: 12px 16px 8px; font-size: 1rem; font-weight: 500; color: var(--primary-text-color); }
.map { position: relative; flex: 1 1 auto; min-height: 200px; height: var(--mc-map-height, 300px); background: var(--secondary-background-color, #e5e5e5); }
.map.is-empty { height: auto; min-height: 0; background: none; }
.empty { margin: 0; padding: 16px; color: var(--secondary-text-color); font-size: .875rem; }
.credit { margin: 0; padding: 4px 16px 8px; font-size: .75rem; color: var(--secondary-text-color); display: flex; flex-wrap: wrap; gap: 0 8px; }
.credit a { color: inherit; }
.marker { width: 24px; height: 24px; padding: 3px; border: 0; background: none; cursor: pointer; }
.marker:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 1px; border-radius: 50%; }
.marker svg { display: block; overflow: visible; }
.marker :is(circle, path) { fill: var(--success-color, #43a047); stroke: var(--card-background-color, #fff); stroke-width: 2; }
.marker[data-state="warn"] path { fill: var(--warning-color, #ffa600); }
.marker[data-state="alert"] path { fill: none; stroke: var(--error-color, #db4437); stroke-width: 3.5; }
.marker[data-state="unknown"] circle { fill: var(--card-background-color, #fff); stroke: var(--secondary-text-color, #727272); }
`;

class MeshcoreMapCard extends HTMLElement {
  static getStubConfig() { return {}; }

  setConfig(config) {
    if (config.height !== undefined && !/^\d+(px|rem|vh)?$/.test(String(config.height))) throw new Error('height: a number of pixels, or px, rem or vh');
    this._config = { ...config };
    if (this._root) this._render();
  }

  getCardSize() { return 6; }
  getGridOptions() { return { columns: 12, rows: 6, min_rows: 4, min_columns: 6 }; }

  set hass(hass) {
    const first = !this._hass;
    const dark = Boolean(hass.themes?.darkMode);
    const lang = String(hass.locale?.language || hass.language || 'en').toLowerCase().startsWith('sv') ? 'sv' : 'en';
    const changed = this._dark !== dark || this._lang !== lang;
    this._hass = hass; this._dark = dark; this._lang = lang;
    if (first) this._load();
    else if (changed && this._data) this._render();
  }

  connectedCallback() {
    if (this._hass && !this._timer) this._timer = setInterval(() => this._load(), POLL_MS);
    if (this._hass && !this._data) this._load();
    // HA detaches and re-attaches a card when it leaves the editor or the dashboard is rebuilt:
    // the map was removed on detach, so draw it again with the data already held.
    else if (this._data && !this._map) this._render();
    this._resize ||= new ResizeObserver(() => this._map?.resize());
    this._resize.observe(this);
  }

  disconnectedCallback() {
    clearInterval(this._timer); this._timer = null;
    this._resize?.disconnect();
    this._map?.remove(); this._map = null;
  }

  get _t() { return TEXT[this._lang || 'en']; }

  _load() {
    this._pending ||= this._fetch().finally(() => { this._pending = null; });
    return this._pending;
  }

  async _fetch() {
    if (!this._timer && this.isConnected) this._timer = setInterval(() => this._load(), POLL_MS);
    let data;
    try {
      data = await this._hass.callWS({ type: 'meshcore_homeassistant/map' });
    } catch {
      data = { available: false, mine: [], others: [], links: [] };
    }
    const same = JSON.stringify(data) === JSON.stringify(this._data);
    this._data = data;
    if (!same || !this._root) this._render();
  }

  _shell() {
    if (!this._root) {
      this._root = this.attachShadow({ mode: 'open' });
    }
    const card = el('ha-card');
    const height = this._config?.height;
    if (height !== undefined) card.style.setProperty('--mc-map-height', /^\d+$/.test(String(height)) ? `${height}px` : String(height));
    const title = this._config?.title ? el('h2', { class: 'head' }, String(this._config.title)) : null;
    const box = el('div', { class: 'map', role: 'region', 'aria-label': this._t.label });
    const credit = el('p', { class: 'credit' });
    card.append(...[title, box, credit].filter(Boolean));
    this._map?.remove(); this._map = null;
    this._root.replaceChildren(el('style', {}, CSS), el('link', { rel: 'stylesheet', href: new URL(`maplibre-gl.css${VERSION}`, BASE).href }), card);
    return { box, credit };
  }

  _render() {
    if (!this._hass || !this._data) return;
    const t = this._t;
    const { box, credit } = this._shell();
    const d = this._data;
    const mine = (d.mine || []).filter(placed);
    const others = (d.others || []).filter(placed);
    const bounds = frameOf(mine) || frameOf(others, 30, 0.15);
    if (!bounds) {
      const words = !d.available ? t.notAvailable : !(d.mine || []).length ? t.noNodes : t.noPositions;
      box.classList.add('is-empty');
      box.replaceChildren(el('p', { class: 'empty' }, words));
      credit.remove();
      return;
    }
    const map = this._data;
    loadMapLibre().then((ml) => {
      if (this._data !== map) return;
      credit.replaceChildren(...CREDITS.map((c) => el('a', { href: c.href, target: '_blank', rel: 'noopener noreferrer' },
        c.text === 'osm' ? t.osm : c.text === 'beacon' ? t.beacon : c.text)));
      const css = getComputedStyle(this);
      const muted = css.getPropertyValue('--secondary-text-color').trim() || '#727272';
      const m = new ml.Map({
        container: box, style: STYLES[this._dark ? 'dark' : 'light'], bounds,
        fitBoundsOptions: { padding: 32, maxZoom: 15 }, attributionControl: false,
        dragRotate: false, pitchWithRotate: false, touchPitch: false, cooperativeGestures: false,
      });
      this._map = m;
      m.touchZoomRotate.disableRotation();
      m.on('load', () => {
        const line = ([a, b]) => ({ type: 'Feature', properties: {}, geometry: { type: 'LineString', coordinates: [a, b] } });
        m.addSource('links', { type: 'geojson', data: { type: 'FeatureCollection', features: (d.links || []).map(line) } });
        m.addLayer({ id: 'links', type: 'line', source: 'links', paint: { 'line-color': muted, 'line-width': 1.5, 'line-opacity': 0.8 } });
        m.addSource('others', { type: 'geojson', data: { type: 'FeatureCollection',
          features: others.map((o) => ({ type: 'Feature', properties: { name: o.name || '' }, geometry: { type: 'Point', coordinates: [o.lng, o.lat] } })) } });
        m.addLayer({ id: 'others', type: 'circle', source: 'others', paint: { 'circle-radius': 3, 'circle-color': muted, 'circle-opacity': 0.7 } });
      });
      for (const n of mine) {
        const words = `${n.name}, ${t.state[n.state] || t.state.unknown}`;
        const state = t.state[n.state] ? n.state : 'unknown';
        const btn = el('button', { type: 'button', class: 'marker', 'data-state': state, 'data-key': n.key, title: words, 'aria-label': words },
          el('svg:svg', { viewBox: '0 0 18 18', width: 18, height: 18, 'aria-hidden': 'true', focusable: 'false' }, shape(state)));
        btn.addEventListener('click', (e) => {
          e.stopPropagation();
          if (n.entity_id) this.dispatchEvent(new CustomEvent('hass-more-info', { detail: { entityId: n.entity_id }, bubbles: true, composed: true }));
        });
        new ml.Marker({ element: btn }).setLngLat([n.lng, n.lat]).addTo(m);
      }
    }).catch((e) => {
      if (this._data === map) box.replaceChildren(el('p', { class: 'empty' }, t.failed.replace('{reason}', e?.message || String(e))));
    });
  }
}

if (!customElements.get('meshcore-map-card')) {
  customElements.define('meshcore-map-card', MeshcoreMapCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: 'meshcore-map-card',
    name: 'MeshCore map',
    description: 'Your lou nodes on a map, with the repeaters and links around them.',
    preview: false,
    documentationURL: 'https://github.com/the-louie/meshcore-homeassistant#the-map-card',
  });
}
