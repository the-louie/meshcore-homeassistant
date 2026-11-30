// Renders the map card in headless Chrome (card.html, a fake hass) and checks what it draws:
// light and dark, 390 and 1280 px wide, plus the "not available" and "no nodes" texts and a
// click opening more-info. No network: the page is served from this repository on localhost, the
// basemap's style is answered here with a plain background, and every other request is refused.
//
//   node tests/frontend/render.mjs [screenshot dir]
// Needs puppeteer (global is fine) and Chrome at /usr/bin/google-chrome or $CHROME.
import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { execSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import assert from 'node:assert/strict';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const OUT = process.argv[2] || null;
const require = createRequire(import.meta.url);
let puppeteer;
try { puppeteer = require('puppeteer'); } catch { puppeteer = require(path.join(execSync('npm root -g').toString().trim(), 'puppeteer')); }

const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css', '.json': 'application/json' };
const server = createServer(async (req, res) => {
  if (req.url === '/favicon.ico') { res.writeHead(204).end(); return; }
  const file = path.join(ROOT, decodeURIComponent(new URL(req.url, 'http://x').pathname));
  if (!file.startsWith(ROOT)) { res.writeHead(403).end(); return; }
  try {
    const body = await readFile(file);
    res.writeHead(200, { 'Content-Type': TYPES[path.extname(file)] || 'application/octet-stream' }).end(body);
  } catch { res.writeHead(404).end(); }
});
await new Promise((ok) => server.listen(0, '127.0.0.1', ok));
const origin = `http://127.0.0.1:${server.address().port}`;

const style = (dark) => JSON.stringify({ version: 8, sources: {}, layers: [{ id: 'bg', type: 'background', paint: { 'background-color': dark ? '#22262b' : '#efe9e1' } }] });

const browser = await puppeteer.launch({
  executablePath: process.env.CHROME || '/usr/bin/google-chrome',
  args: ['--disable-dev-shm-usage', '--enable-unsafe-swiftshader', '--use-angle=swiftshader'],
});
const problems = [];
const styles = [];
async function open(query, width) {
  const page = await browser.newPage();
  await page.setViewport({ width, height: width < 600 ? 844 : 800 });
  await page.setRequestInterception(true);
  page.on('request', (r) => {
    const url = r.url();
    if (url.startsWith(origin)) return r.continue();
    const m = url.match(/^https:\/\/tiles\.openfreemap\.org\/styles\/(liberty|dark)$/);
    if (m) { styles.push(m[1]); return r.respond({ status: 200, contentType: 'application/json', headers: { 'Access-Control-Allow-Origin': '*' }, body: style(m[1] === 'dark') }); }
    problems.push(`refused ${url}`);
    return r.abort();
  });
  page.on('pageerror', (e) => problems.push(`pageerror ${e.message}`));
  page.on('console', (m) => { if (m.type() === 'error') problems.push(`console ${m.text()}`); });
  await page.goto(`${origin}/tests/frontend/card.html?${query}`, { waitUntil: 'domcontentloaded' });
  return page;
}
const inCard = (page, fn) => page.evaluate(fn);

try {
  for (const dark of [false, true]) {
    for (const width of [390, 1280]) {
      const page = await open(`dark=${dark ? 1 : 0}&title=My%20nodes`, width);
      await page.waitForFunction(() => window.__card.shadowRoot?.querySelectorAll('.marker').length === 4, { timeout: 60000 });
      await page.waitForFunction(() => window.__card.shadowRoot.querySelector('canvas'), { timeout: 60000 });
      await new Promise((ok) => setTimeout(ok, 800));   // the canvas paints its layers
      const seen = await inCard(page, () => {
        const root = window.__card.shadowRoot;
        const marks = [...root.querySelectorAll('.marker')];
        return {
          states: marks.map((m) => [m.dataset.state, m.querySelector('circle') ? 'circle' : 'path', m.getAttribute('aria-label')]),
          credit: root.querySelector('.credit').textContent,
          links: [...root.querySelectorAll('.credit a')].map((a) => a.href),
          title: root.querySelector('.head')?.textContent,
          overflow: document.documentElement.scrollWidth > window.innerWidth,
          height: root.querySelector('.map').getBoundingClientRect().height,
          calls: window.__calls.length,
        };
      });
      assert.deepEqual(seen.states.map(([s, k]) => [s, k]), [['ok', 'circle'], ['warn', 'path'], ['alert', 'path'], ['unknown', 'circle']]);
      assert.equal(seen.states[1][2], 'SE-JKP-Solar, attention');
      assert.match(seen.credit, /OpenFreeMap.*OpenMapTiles.*OpenStreetMap contributors.*Beacon/);
      assert.equal(seen.title, 'My nodes');
      assert.equal(seen.overflow, false, 'no horizontal scroll');
      assert.ok(seen.height >= 200, `map height ${seen.height}`);
      assert.equal(seen.calls, 1, 'one websocket call on load');
      if (OUT) await page.screenshot({ path: path.join(OUT, `card-${dark ? 'dark' : 'light'}-${width}.png`) });
      if (!dark && width === 1280) {
        await inCard(page, () => window.__card.shadowRoot.querySelector('.marker[data-state="warn"]').click());
        assert.deepEqual(await inCard(page, () => window.__moreInfo), ['sensor.solar_last_heard']);
      }
      await page.close();
    }
  }
  assert.deepEqual(styles, ['liberty', 'liberty', 'dark', 'dark']);

  // HA detaches and re-attaches a card when it leaves the editor: the map must come back, not a grey box.
  {
    const page = await open('dark=0', 1280);
    await page.waitForFunction(() => window.__card.shadowRoot?.querySelector('canvas'), { timeout: 60000 });
    await inCard(page, () => { const c = window.__card; const p = c.parentNode; c.remove(); p.append(c); });
    await page.waitForFunction(() => window.__card.shadowRoot.querySelector('canvas'), { timeout: 60000 });
    const back = await inCard(page, () => ({
      canvas: window.__card.shadowRoot.querySelectorAll('canvas').length,
      marks: window.__card.shadowRoot.querySelectorAll('.marker').length,
      calls: window.__calls.length,
    }));
    assert.deepEqual(back, { canvas: 1, marks: 4, calls: 1 }, 're-attached card draws its map again without a new call');
    await page.close();
  }

  for (const [query, words] of [['data=none', 'Positions are not available right now.'], ['data=empty', 'No nodes found yet.'],
    ['data=none&lang=sv', 'Positionerna går inte att hämta just nu.']]) {
    const page = await open(query, 390);
    await page.waitForFunction(() => window.__card.shadowRoot?.querySelector('.empty'), { timeout: 60000 });
    const text = await inCard(page, () => window.__card.shadowRoot.querySelector('.empty').textContent);
    assert.equal(text, words);
    const lib = await inCard(page, () => performance.getEntriesByType('resource').some((r) => r.name.includes('maplibre-gl.mjs')));
    assert.equal(lib, false, 'MapLibre is not loaded without a map to draw');
    if (OUT && query === 'data=none') await page.screenshot({ path: path.join(OUT, 'card-none-390.png') });
    await page.close();
  }
  assert.deepEqual(problems, []);
  console.log('map card: all checks passed');
} finally {
  await browser.close();
  server.close();
}
