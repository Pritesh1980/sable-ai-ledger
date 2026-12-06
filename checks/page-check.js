// Browser checks for the built page: phone and desktop sizes, the spiral, and the home-screen app offline.
// Build the site first (./build-site.sh), then:
//   PLAYWRIGHT=/path/to/node_modules/playwright node checks/page-check.js [site dir]
// On a Mac it also loads the page in WebKit, the engine iPhone Safari uses (checks/webkit-check.swift).
const fs = require('fs'), os = require('os'), path = require('path'), { spawn } = require('child_process');
const pw = require(process.env.PLAYWRIGHT || 'playwright'); const serve = require('./serve.js');
const SITE = path.resolve(process.argv[2] || path.join(__dirname, '..', 'site'));
const ARGS = ['--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--ignore-gpu-blocklist'];
// The pinned three.js and the app's cache name, read from the built files so a version bump needs no edit here.
const THREE_URL = fs.readFileSync(path.join(SITE, 'index.html'), 'utf8').match(/THREE_URL = '([^']+)'/)[1];
const THREE = THREE_URL.split('/npm/')[1];
const CACHE = fs.readFileSync(path.join(SITE, 'sw.js'), 'utf8').match(/CACHE = '([^']+)'/)[1];
const run = (cmd, args) => new Promise((done) => {
  const c = spawn(cmd, args); let out = '', err = '';
  c.stdout.on('data', (d) => { out += d; }); c.stderr.on('data', (d) => { err += d; });
  c.on('close', (code) => done({ code, out, err })); c.on('error', (e) => done({ code: -1, out, err: String(e) }));
});
let fails = 0;
const ok = (name, pass, info) => { console.log((pass ? 'ok   ' : 'FAIL ') + name + (pass ? '' : '  -> ' + info)); if (!pass) fails++; };
// How much coloured light the spiral gives off: summed chroma, so the grey rings and labels, which never change, don't count.
const light = async (p) => {
  const buf = await p.locator('#stage').screenshot();
  return p.evaluate(async (b64) => {
    const img = new Image(); img.src = 'data:image/png;base64,' + b64; await img.decode();
    const c = document.createElement('canvas'); c.width = img.width; c.height = img.height;
    const x = c.getContext('2d'); x.drawImage(img, 0, 0);
    const d = x.getImageData(0, 0, c.width, c.height).data; let s = 0;
    // the warm near-black page has a chroma of about 3 everywhere, and its grain a little more: count only real colour
    for (let i = 0; i < d.length; i += 4) s += Math.max(0, Math.max(d[i], d[i + 1], d[i + 2]) - Math.min(d[i], d[i + 1], d[i + 2]) - 14);
    return s / (c.width * c.height);
  }, buf.toString('base64'));
};
const READY = () => document.querySelector('#stage').classList.contains('coil-ready');

(async () => {
  const srv = await serve(SITE); const url = 'http://127.0.0.1:' + srv.address().port + '/';
  const b = await pw.chromium.launch({ args: ARGS });
  const sizes = [['desktop', { viewport: { width: 1280, height: 900 } }, 1280], ['iPhone 15', pw.devices['iPhone 15'], 393], ['small phone', pw.devices['iPhone SE'], 320]];
  for (const [name, opts, width] of sizes) {
    const ctx = await b.newContext(opts); const p = await ctx.newPage(); const errs = [];
    p.on('pageerror', (e) => errs.push(e.message)); p.on('console', (m) => { if (m.type() === 'error') errs.push(m.text()); });
    await p.addInitScript(() => {
      new MutationObserver((_, o) => { const n = document.querySelector('#wk-num'); if (n && n.getAttribute('aria-label')) { window.__figureAt = performance.now(); o.disconnect(); } })
        .observe(document, { subtree: true, childList: true, attributes: true });
    });
    await p.goto(url, { waitUntil: 'networkidle' });
    await p.waitForFunction(READY, null, { timeout: 15000 }).catch(() => {});
    const early = await light(p);
    await p.waitForTimeout(2800);
    const n = (s) => name + ': ' + s;
    const X = await p.evaluate((three) => {
      const st = document.querySelector('#stage'), num = document.querySelector('#wk-num').getBoundingClientRect();
      const lib = performance.getEntriesByType('resource').find((e) => e.name.includes(three));
      const labels = [...document.querySelectorAll('#coil-hours span')].map((s) => parseFloat(getComputedStyle(s).fontSize));
      return { ready: st.classList.contains('coil-ready'), band: st.offsetHeight, vw: innerWidth, over: document.documentElement.scrollWidth - innerWidth,
        numBottom: num.bottom, vh: innerHeight, scrollY, libAt: lib ? lib.startTime : null, figureAt: window.__figureAt,
        hint: !document.querySelector('#coil-hint').hidden, labels, role: document.querySelector('#coil').getAttribute('role'),
        aria: document.querySelector('#coil').getAttribute('aria-label') || '', screens: document.documentElement.scrollHeight / innerHeight };
    }, THREE);
    ok(n('no errors'), errs.length === 0, errs.join(' | '));
    ok(n('the spiral is drawn'), X.ready && X.band > 200, JSON.stringify([X.ready, X.band]));
    ok(n('page stays ' + width + 'px wide'), X.vw === width && X.over <= 0, X.vw + ' / ' + X.over);
    ok(n('figure on the first screen'), X.numBottom < X.vh, X.numBottom + ' of ' + X.vh);
    ok(n('starts at the top'), X.scrollY === 0, X.scrollY);
    ok(n('three.js loads after the figure is up'), X.libAt != null && X.figureAt != null && X.libAt > X.figureAt, X.libAt + ' vs ' + X.figureAt);
    ok(n('hint shown, labels at least 14px'), X.hint && X.labels.every((s) => s >= 14), JSON.stringify(X.labels));
    ok(n('described for screen readers'), X.role === 'img' && /[\d,]+ in all/.test(X.aria), X.aria);
    const full = await light(p);
    ok(n('it winds up rather than appearing at once'), early < full * 0.85, early.toFixed(1) + ' then ' + full.toFixed(1));
    console.log('     ' + name + ': ' + X.screens.toFixed(1) + ' screens');

    // turn it: by drag on desktop, by keyboard everywhere
    const box = await p.locator('#stage').boundingBox();
    if (name === 'desktop') {
      const before = await p.locator('#stage').screenshot();
      await p.mouse.move(box.x + box.width / 2, box.y + box.height / 2); await p.mouse.down();
      await p.mouse.move(box.x + box.width / 2 + 140, box.y + box.height / 2 + 30, { steps: 8 }); await p.mouse.up();
      await p.waitForTimeout(1200);
      ok(n('dragging turns it'), !(await p.locator('#stage').screenshot()).equals(before), 'same picture');
    }
    const b2 = await p.locator('#stage').screenshot();
    await p.focus('#coil'); await p.keyboard.press('ArrowRight'); await p.waitForTimeout(300);
    ok(n('arrow keys turn it'), !(await p.locator('#stage').screenshot()).equals(b2), 'same picture');
    // a quarter turn brings a label to each side; none may leave the screen
    for (let i = 0; i < 8; i++) await p.keyboard.press('ArrowRight');
    await p.waitForTimeout(300);
    const edges = await p.evaluate(() => [...document.querySelectorAll('#coil-hours span')].filter((s) => +s.style.opacity > 0.05).map((s) => { const r = s.getBoundingClientRect(); return [r.left, r.right]; }));
    ok(n('turned, hour labels stay on screen'), edges.every(([l, r]) => l >= 0 && r <= X.vw), JSON.stringify(edges));

    // tap a dot: scan the band until the tooltip opens
    let tip = null;
    for (let y = box.y + 30; y < box.y + box.height - 20 && !tip; y += 14) {
      for (let x = box.x + box.width * 0.2; x < box.x + box.width * 0.8 && !tip; x += 14) {
        if (name === 'desktop') await p.mouse.move(x, y); else await p.touchscreen.tap(x, y);
        if (await p.locator('#coil-tip').isVisible()) tip = await p.locator('#coil-tip').innerText();
      }
    }
    ok(n('tapping a dot reads the call'), tip && /\d{2}:\d{2}/.test(tip) && /Tokens read/.test(tip), String(tip));
    if (tip) {
      const t = await p.locator('#coil-tip').boundingBox();
      ok(n('the tooltip stays on screen'), t.x >= 0 && t.x + t.width <= X.vw + 1, JSON.stringify(t));
    }

    // a week bar lights its days: one from before the spiral's 30 days dims it all, this week brings it back
    await p.locator('#wk-bars [data-week]').first().click(); await p.waitForTimeout(700);
    ok(n('a week tap closes the tooltip'), !(await p.locator('#coil-tip').isVisible()), 'still open');
    const old = await light(p);
    await p.locator('#wk-bars [data-week]').last().click(); await p.waitForTimeout(700);
    const now = await light(p);
    ok(n('a week bar lights that week'), old < now * 0.7, old.toFixed(1) + ' vs ' + now.toFixed(1));
    await ctx.close();
  }

  // reduced motion: drawn at once, no wind-up
  {
    const ctx = await b.newContext({ viewport: { width: 1280, height: 900 }, reducedMotion: 'reduce' }); const p = await ctx.newPage();
    await p.goto(url, { waitUntil: 'networkidle' }); await p.waitForFunction(READY, null, { timeout: 15000 });
    await p.waitForTimeout(150); const a = await light(p); await p.waitForTimeout(2500); const z = await light(p);
    ok('reduced motion: drawn at once', Math.abs(a - z) < z * 0.05, a.toFixed(1) + ' vs ' + z.toFixed(1));
    await ctx.close();
  }
  // no WebGL: the band never opens, nothing breaks
  {
    const ctx = await b.newContext({ viewport: { width: 1280, height: 900 } }); const p = await ctx.newPage(); const errs = [];
    p.on('pageerror', (e) => errs.push(e.message));
    await p.addInitScript(() => { const g = HTMLCanvasElement.prototype.getContext; HTMLCanvasElement.prototype.getContext = function (k, ...r) { return /webgl/.test(k) ? null : g.call(this, k, ...r); }; });
    await p.goto(url, { waitUntil: 'networkidle' }); await p.waitForTimeout(800);
    const r = await p.evaluate((three) => [document.querySelector('#stage').offsetHeight, document.querySelector('#wk-num').getAttribute('aria-label'), performance.getEntriesByType('resource').some((e) => e.name.includes(three))], THREE);
    ok('no WebGL: no band, figure shown, library never fetched', r[0] === 0 && /^\$/.test(r[1]) && !r[2] && errs.length === 0, JSON.stringify(r) + errs.join('|'));
    await ctx.close();
  }
  // the library fails to load: the band closes again, nothing breaks
  {
    // (no service worker here: it would answer from its own cache, past the block)
    const ctx = await b.newContext({ viewport: { width: 1280, height: 900 }, serviceWorkers: 'block' }); const p = await ctx.newPage(); const errs = [];
    p.on('pageerror', (e) => errs.push(e.message));
    await p.route('**/three@*/**', (r) => r.abort());
    await p.goto(url, { waitUntil: 'networkidle' }); await p.waitForTimeout(1200);
    const r = await p.evaluate(() => [document.querySelector('#stage').offsetHeight, document.querySelector('#wk-num').getAttribute('aria-label')]);
    ok('library blocked: band closes, figure shown', r[0] === 0 && /^\$/.test(r[1]) && errs.length === 0, JSON.stringify(r) + errs.join('|'));
    await ctx.close();
  }
  // offline, from the home-screen app's cache
  {
    const ctx = await b.newContext({ viewport: { width: 1280, height: 900 }, serviceWorkers: 'allow' }); const p = await ctx.newPage();
    await p.goto(url, { waitUntil: 'networkidle' });
    await p.evaluate(async () => { await navigator.serviceWorker.ready; });
    await p.waitForFunction(async ([cache, lib]) => !!(await (await caches.open(cache)).match(lib)), [CACHE, THREE_URL], { timeout: 20000 }).catch(() => {});
    await ctx.setOffline(true);
    await p.reload({ waitUntil: 'load' });
    const ready = await p.waitForFunction(READY, null, { timeout: 15000 }).then(() => true).catch(() => false);
    ok('offline: the spiral still draws from the cache', ready, 'not ready');
    await ctx.close();
  }
  await b.close();
  // WebKit, the engine iPhone Safari uses: Macs only, through a small Swift program
  if (process.platform === 'darwin' && !process.env.SKIP_WEBKIT) {
    const png = path.join(os.tmpdir(), 'ledger-webkit.png');
    const r = await run('swift', [path.join(__dirname, 'webkit-check.swift'), url, png]);
    process.stdout.write(r.out);
    const failed = (r.out.match(/^FAIL /gm) || []).length;
    if (failed) fails += failed;
    else if (r.code !== 0) { fails++; console.log('FAIL webkit: did not run  -> ' + (r.err || 'exit ' + r.code).slice(0, 400)); }
    if (r.code === 0 || failed) console.log('     webkit: its picture of the page is ' + png);
  }
  srv.close();
  console.log(fails ? fails + ' FAILED' : 'ALL PASS');
})();
