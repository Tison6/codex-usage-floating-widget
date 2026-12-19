'use strict';
// node --test tests/test_ranking_lab.cjs
// Optional DOM coverage: set RANKING_LAB_DOM_MODULE to an existing jsdom package.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const lab = require('../assets/ranking-lab.js');
const copy = x => JSON.parse(JSON.stringify(x));
const near = (actual, expected) => assert.ok(Math.abs(actual - expected) < 1e-8, `${actual} != ${expected}`);
const mid = () => ({ cost: 0.17, price: 0.17, success: 90, cache: 80, tps: 45, latency: 16, report_ratio: 1, samples: null });
const row = (id = 'a', values = mid()) => ({ id, name: id, nominal: 0.05, available: true, excluded: false, windows: Object.fromEntries(lab.WINDOWS.map(w => [w, copy(values)])) });
const calc = (r, s = lab.defaults(), opts) => lab.compute([r], s, opts)[0];

test('presets use requested metric and overlapping-window weights', () => {
  for (const preset of Object.keys(lab.PRESETS)) {
    const s = lab.defaults(preset);
    assert.equal(lab.validate(s).valid, true);
    assert.deepEqual(lab.KEYS.map(k => s.metrics[k].weight), lab.PRESETS[preset].weights);
    assert.deepEqual(lab.WINDOWS.map(k => s.windows[k]), lab.PRESETS[preset].windows);
  }
  assert.deepEqual(lab.PRESETS.balanced.weights, [35, 35, 20, 10, 0, 0]);
  assert.deepEqual(lab.PRESETS.long.weights, [50, 40, 5, 5, 0, 0]);
  assert.deepEqual(lab.PRESETS.fast.windows, [55, 25, 15, 5]);
  assert.equal(lab.defaults().costBasis, 'cost');
});

test('fixed saturation, metric contributions, 0–100 range, no candidate-relative normalization', () => {
  const s = lab.defaults(), r = row();
  const result = calc(r);
  near(result.total, 50); near(result.coverage, 100);
  near(result.windows['1h'].scores.cost, 50);
  near(result.windows['1h'].contributions.cost, 17.5);
  const better = row('b', { ...mid(), success: 100, cost: 0, tps: 1000000, latency: 0 });
  near(calc(better).total, 100);
  assert.equal(lab.compute([r, better], s).find(x => x.id === 'a').total, result.total);
  const worse = row('c', { ...mid(), success: 0, cost: 1000, tps: 0, latency: 1000 });
  s.successFloor = 0;
  near(calc(worse, s).total, 0);
  assert.equal(lab.normalize(null, s.metrics.cost), null);
});

test('success gate is checked in EACH positive-weight window and is inclusive at boundary', () => {
  const r = row(), s = lab.defaults();
  r.windows['7d'].success = 79.999;
  assert.equal(calc(r, s).status, 'excluded');
  assert.match(calc(r, s).reasons.join(' '), /7d/);
  r.windows['7d'].success = 80;
  assert.equal(calc(r, s).status, 'eligible');
  r.windows['7d'].success = 0; s.windows['7d'] = 0;
  assert.equal(calc(r, s).status, 'eligible');
  r.windows['1h'].success = null; s.metrics.success.weight = 0;
  assert.equal(calc(r, s).status, 'pending');
  s.successFloor = 0;
  assert.equal(calc(r, s).status, 'eligible');
});

test('hard min and max boundaries are inclusive, including zero-weight optional metrics', () => {
  const s = lab.defaults(), r = row();
  s.metrics.cost.min = 0.17; s.metrics.cost.max = 0.17;
  assert.equal(calc(r, s).status, 'eligible');
  r.windows['6h'].cost = 0.1701;
  assert.equal(calc(r, s).status, 'excluded');
  s.metrics.cost.min = null; s.metrics.cost.max = null;
  s.metrics.cache.min = 85;
  assert.equal(calc(r, s).status, 'excluded');
  r.windows['1h'].cache = null;
  assert.match(calc(r, s).reasons.join(' '), /缓存率缺数据/);
});

test('missing key metric is pending without replacing it by zero; absent window renormalizes', () => {
  const r = row(); r.windows['6h'].cost = null;
  const missing = calc(r);
  assert.equal(missing.status, 'pending'); assert.equal(missing.total, null);
  assert.equal(missing.windows['6h'].score, null); near(missing.coverage, 70);
  delete r.windows['6h'];
  const absent = calc(r);
  assert.equal(absent.status, 'partial'); near(absent.coverage, 70); near(absent.total, 50);
  r.windows = {};
  assert.equal(calc(r).status, 'pending'); assert.equal(calc(r).coverage, 0);
});

test('missing optional zero-weight fields do not block, numeric zero remains real data', () => {
  const r = row(); r.nominal = null;
  lab.WINDOWS.forEach(w => { r.windows[w].cache = null; r.windows[w].samples = 0; r.windows[w].latency = 0; });
  const result = calc(r);
  assert.equal(result.status, 'eligible'); near(result.total, 55);
  assert.equal(result.windows['1h'].samples, 0);
  assert.equal(result.summary.nominal.raw, null);
});

test('cost correction uses base*(1+alpha*(ratio-1)), with independent cost/price targets', () => {
  near(lab.adjusted(0.2, 1.5, 0.5), 0.25); near(lab.adjusted(0.2, 0, 1), 0);
  assert.equal(lab.adjusted(0.2, null, 0), 0.2); assert.equal(lab.adjusted(0.2, null, 1), null);
  const r = row(), s = lab.defaults(); s.ratio = { target: 'cost', alpha: 0.5 };
  r.windows['1h'].report_ratio = 1.5;
  const corrected = calc(r, s);
  near(corrected.windows['1h'].baseCost, 0.17); near(corrected.windows['1h'].adjustedCost, 0.2125);
  r.windows['1h'].report_ratio = null;
  assert.equal(calc(r, s).status, 'pending');
  s.ratio.alpha = 0; assert.equal(calc(r, s).status, 'eligible');
  s.ratio = { target: 'price', alpha: 1 }; assert.equal(calc(r, s).status, 'eligible');
  s.costBasis = 'price'; assert.equal(calc(r, s).status, 'pending');
  r.windows['1h'].report_ratio = 2; s.metrics.cost.max = 0.3;
  assert.equal(calc(r, s).status, 'excluded');
});

test('trend penalty uses percentage points, cap, missing-pair pending, and zero-weight reference', () => {
  const r = row(), s = lab.defaults(); r.windows['1h'].success = 85;
  s.trend = { enabled: true, reference: '24h', strength: 2, cap: 8 };
  const result = calc(r, s); near(result.penalty, 8); near(result.total, result.weightedScore - 8);
  s.windows['24h'] = 0; near(calc(r, s).penalty, 8);
  delete r.windows['24h']; assert.equal(calc(r, s).status, 'pending');
  s.trend.enabled = false; assert.equal(calc(r, s).status, 'eligible');
});

test('stable ties preserve source order, incomplete coverage gets a distinct tier, exclusion remains excluded', () => {
  const first = row('z'), second = row('a'), partial = row('p', { ...mid(), success: 100, cost: 0, tps: 100, latency: 0 });
  delete partial.windows['7d'];
  const bad = row('x'); bad.excluded = true;
  const unavailable = row('u'); unavailable.available = false;
  const result = lab.compute([partial, first, second, bad, unavailable], lab.defaults());
  assert.deepEqual(result.map(r => r.id), ['z', 'a', 'p', 'x', 'u']);
  assert.deepEqual(result.map(r => r.rank), [1, 2, 3, null, null]);
  assert.equal(result[2].status, 'partial');
});

test('sample counts are not summed or used to multiply overlapping evidence', () => {
  const r = row(); lab.WINDOWS.forEach(w => { r.windows[w].samples = 100; });
  const result = calc(r); near(result.total, 50);
  assert.equal(Object.prototype.hasOwnProperty.call(result, 'samples'), false);
  assert.deepEqual(Object.values(result.windows).map(w => w.samples), [100, 100, 100, 100]);
  lab.WINDOWS.forEach(w => { r.windows[w].samples = null; });
  near(calc(r).total, result.total);
});

test('strict settings validation rejects unknown fields, non-finite values, bad ranges and bad directions', () => {
  const bad = change => { const s = lab.defaults(); change(s); assert.equal(lab.validate(s).valid, false); };
  bad(s => { s.extra = true; }); bad(s => { s.version = 2; });
  bad(s => { s.metrics.cost.weight = Infinity; }); bad(s => { s.metrics.tps.zero = NaN; });
  bad(s => { s.metrics.cost.full = s.metrics.cost.zero; }); bad(s => { s.metrics.success.full = 60; });
  bad(s => { s.metrics.cost.weight = '35'; }); bad(s => { s.successFloor = 101; });
  bad(s => { s.ratio.alpha = -0.1; }); bad(s => { s.ratio.alpha = 1.01; });
  bad(s => { s.trend.enabled = 1; }); bad(s => { s.windows['1h'] = -1; });
  bad(s => { lab.KEYS.forEach(k => { s.metrics[k].weight = 0; }); });
  bad(s => { lab.WINDOWS.forEach(k => { s.windows[k] = 0; }); });
  bad(s => { s.edits = [{ source: 'model:', row: 'a', window: '1h', values: { samples: 0.5 } }]; });
  bad(s => { s.edits = [{ source: 'model:', row: 'a', window: '1h', values: { report_ratio: 101 } }]; });
  bad(s => { s.edits = [{ source: 'model:', row: 'a', window: '1h', values: JSON.parse('{"__proto__":{}}') }]; });
  bad(s => { s.edits = [null]; });
  bad(s => { s.edits = [0, 1].map(() => ({ source: 'model:', row: 'a', window: '1h', values: { cost: 1 } })); });
  assert.equal(lab.validate(null).valid, false);
  assert.throws(() => lab.compute([], {}));
});

test('per-source per-row per-window edits cannot leak to another model, and compute does not mutate input', () => {
  const r = row(), s = lab.defaults(), original = copy(r);
  s.edits = [{ source: 'model:m', row: 'a', window: '1h', values: { report_ratio: 2, cost: 0.04 } }];
  const originalSettings = copy(s);
  const result = calc(r, s, { source: 'model:m' });
  assert.equal(result.windows['1h'].adjustedCost, 0.04);
  assert.equal(result.windows['6h'].adjustedCost, 0.17);
  assert.equal(calc(r, s, { source: 'model:n' }).windows['1h'].adjustedCost, 0.17);
  assert.deepEqual(r, original); assert.deepEqual(s, originalSettings);
});

test('old snapshots stay single-window, convert milliseconds to seconds, do not fabricate true multiplier', () => {
  const snapshotFile = path.resolve(__dirname, '../../ranking-lab/snapshots.json');
  const legacy = JSON.parse(fs.readFileSync(snapshotFile, 'utf8'));
  const all = lab.sources({ version: 1, models: [], legacy }); assert.equal(all.length, 16);
  const src = all[0], r = src.rows[0];
  assert.deepEqual(Object.keys(r.windows), ['snapshot']);
  assert.equal(r.windows.snapshot.cost, null);
  assert.equal(r.nominal, legacy.snapshots[0].rows[0].multiple);
  near(r.windows.snapshot.latency, legacy.snapshots[0].rows[0].latency / 1000);
  const s = lab.defaults(); s.costBasis = 'price';
  const result = calc(r, s, { static: true, source: src.key });
  assert.equal(result.coverage, null); assert.deepEqual(Object.keys(result.windows), ['snapshot']);
  assert.equal(result.windows.snapshot.samples, null);
  assert.equal(calc(r, lab.defaults(), { static: true }).status, 'pending');
});

test('template contract, offline scripts, and unconfirmed-currency wording', () => {
  const html = fs.readFileSync(path.resolve(__dirname, '../assets/ranking-lab.html'), 'utf8');
  const script = fs.readFileSync(path.resolve(__dirname, '../assets/ranking-lab.js'), 'utf8');
  assert.equal(html.split('__RANKING_DATA__').length, 2); assert.equal(html.split('__RANKING_SCRIPT__').length, 2);
  assert.match(html, /<script type="application\/json" id="ranking-data">__RANKING_DATA__<\/script>/);
  assert.match(html, /connect-src 'none'/); assert.doesNotMatch(html, /<script[^>]+src=/i);
  assert.doesNotMatch(script, /\b(?:fetch|XMLHttpRequest|WebSocket)\s*\(/);
  assert.match(html, /输入价格（上游币种\/M）/);
  assert.doesNotMatch(html + script, /人民币|元\s*\/\s*百万|¥/);
  assert.equal(lab.escapeHTML('<img src="x" onerror=\'x\'>&'), '&lt;img src=&quot;x&quot; onerror=&#39;x&#39;&gt;&amp;');
});

test('continuous score colors have distinct intermediate values, dark/light palettes and gray missing values', () => {
  assert.deepEqual(lab.scoreColors(0), { light: 'rgb(180,30,50)', dark: 'rgb(255,145,160)' });
  assert.equal(lab.scoreColors(50).light, 'rgb(141,95,0)');
  assert.equal(lab.scoreColors(100).light, 'rgb(0,117,65)');
  assert.notEqual(lab.scoreColors(20).light, lab.scoreColors(30).light);
  assert.notEqual(lab.scoreColors(70).dark, lab.scoreColors(80).dark);
  assert.deepEqual(lab.scoreColors(120), lab.scoreColors(100));
  assert.equal(lab.scoreColors(null), null);
});

let JSDOM;
try { ({ JSDOM } = require(process.env.RANKING_LAB_DOM_MODULE || 'jsdom')); } catch (_) { /* Optional dependency, no install needed for math tests. */ }
test('offline DOM: render, source switch, raw/score, edits, freeze, presets, persistence and HTML escaping', { skip: !JSDOM }, async () => {
  const script = fs.readFileSync(path.resolve(__dirname, '../assets/ranking-lab.js'), 'utf8');
  const template = fs.readFileSync(path.resolve(__dirname, '../assets/ranking-lab.html'), 'utf8');
  const attack = '<img src=x onerror="window.injected=true">';
  const sample = row('a'); sample.name = attack;
  const data = { version: 1, exported_at: 1796720000, models: [{ id: 'm', label: '</script><script>window.injected=true</script>', source: 'local', stale: true, fetched_at: 1796720000, rows: [sample] }], legacy: { snapshots: [{ id: 1, label: '截图 01', rows: [{ id: 'old', name: '旧组', multiple: 0.05, price: 0.1, success: 99, cache: 80, tps: 40, latency: 9000 }] }] } };
  const serialized = JSON.stringify(data).replace(/</g, '\\u003c'); // Python owns production embedding.
  const html = template.replace('__RANKING_DATA__', () => serialized).replace('__RANKING_SCRIPT__', () => script);
  const dom = new JSDOM(html, { runScripts: 'dangerously', url: 'https://offline-lab.invalid/', pretendToBeVisual: true });
  const w = dom.window, d = w.document;
  await new Promise(resolve => w.addEventListener('load', resolve, { once: true }));
  const change = (selector, value, type = 'change') => {
    const element = d.querySelector(selector); assert.ok(element, selector); element.value = value; element.dispatchEvent(new w.Event(type, { bubbles: true }));
  };
  assert.equal(w.injected, undefined); assert.equal(d.querySelectorAll('img').length, 0);
  assert.equal(d.querySelector('[data-toggle-row]').textContent, attack);
  assert.match(d.getElementById('data-meta').textContent, /数据年龄/);
  assert.doesNotMatch(d.getElementById('data-meta').textContent, /已标记过期/);
  assert.equal(d.querySelector('.score').textContent, '50');
  assert.ok(d.querySelector('.score').style.getPropertyValue('--score-light'));
  d.getElementById('freeze').click();
  change('[data-metric="cost"][data-field="weight"]', '70', 'input');
  assert.match(d.getElementById('comparison-meta').textContent, /冻结/);
  assert.equal(JSON.parse(w.localStorage.getItem('aihub-ranking-lab.settings.v1')).metrics.cost.weight, 70);
  change('#display', 'score'); assert.match(d.querySelector('#ranking thead').textContent, /标准分/);
  d.querySelector('[data-toggle-row]').click();
  assert.ok(d.querySelector('.edit-grid'));
  change('[data-edit-window="1h"][data-edit-key="cost"]', '0.04');
  assert.match(d.getElementById('experiment-meta').textContent, /人工实验值/);
  change('#preset', 'fast'); assert.equal(d.querySelector('[data-window="1h"]').value, '55');
  change('#source', '1');
  assert.match(d.getElementById('data-meta').textContent, /单窗口历史/);
  assert.equal(d.getElementById('cost-basis').value, 'price');
  assert.match(d.querySelector('#ranking thead').textContent, /历史单窗/);
  assert.doesNotMatch(d.querySelector('#ranking thead').textContent, /1h|6h|24h|7d/);
  assert.match(d.getElementById('comparison-meta').textContent, /数据源与基线不同/);
  assert.equal(w.injected, undefined);
  dom.window.close();
});
