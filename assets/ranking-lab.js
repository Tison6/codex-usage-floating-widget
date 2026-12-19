/* Offline ranking lab. No requests, credentials, or production configuration writes. */
(function (root, factory) {
  'use strict';
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) {
    root.RankingLab = api;
    if (root.document) {
      if (root.document.readyState === 'loading') root.document.addEventListener('DOMContentLoaded', () => api.mount(root));
      else api.mount(root);
    }
  }
})(typeof window !== 'undefined' ? window : null, function () {
  'use strict';
  const WINDOWS = ['1h', '6h', '24h', '7d'];
  const KEYS = ['success', 'cost', 'tps', 'latency', 'nominal', 'cache'];
  const FIELDS = ['cost', 'price', 'success', 'cache', 'tps', 'latency', 'report_ratio', 'samples'];
  const TITLES = { success: '成功率', cost: '成本', tps: 'TPS', latency: '首字响应', nominal: '标称倍率', cache: '缓存率' };
  const LABELS = { cost: '真实倍率（无币种）', price: '输入价格（上游币种/M）', success: '成功率（%）', cache: '缓存率（%）', tps: 'TPS（token / 秒）', latency: '官网用户首字均值（秒）', report_ratio: '上报量 / 本地参考量', samples: '同口径样本数（次）' };
  const RANGES = { cost: [0, 1000000], price: [0, 1000000], success: [0, 100], cache: [0, 100], tps: [0, 1000000], latency: [0, 604800], nominal: [0, 1000000], report_ratio: [0, 100], samples: [0, Number.MAX_SAFE_INTEGER] };
  const PRESETS = {
    balanced: { weights: [35, 35, 20, 10, 0, 0], windows: [35, 30, 25, 10] },
    long: { weights: [50, 40, 5, 5, 0, 0], windows: [15, 25, 35, 25] },
    fast: { weights: [25, 10, 35, 30, 0, 0], windows: [55, 25, 15, 5] },
    cheap: { weights: [20, 70, 5, 5, 0, 0], windows: [20, 25, 30, 25] }
  };
  const clone = x => JSON.parse(JSON.stringify(x));
  const isObject = x => x !== null && typeof x === 'object' && !Array.isArray(x);
  const finite = x => typeof x === 'number' && Number.isFinite(x);
  const inRange = (x, lo, hi) => finite(x) && x >= lo && x <= hi;
  const clamp = (x, lo, hi) => Math.max(lo, Math.min(hi, x));
  function scoreColors(score) {
    if (!finite(score)) return null;
    const value = clamp(score, 0, 100), part = value <= 50 ? 0 : 1, mix = (value - part * 50) / 50;
    const ramps = { light: [[180, 30, 50], [141, 95, 0], [0, 117, 65]], dark: [[255, 145, 160], [239, 195, 105], [105, 224, 173]] };
    const result = {};
    Object.keys(ramps).forEach(theme => {
      result[theme] = 'rgb(' + ramps[theme][part].map((n, channel) => Math.round(n + (ramps[theme][part + 1][channel] - n) * mix)).join(',') + ')';
    });
    return result;
  }
  const esc = x => String(x == null ? '' : x).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
  function numeric(x, key) {
    const range = RANGES[key];
    return range && inRange(x, range[0], range[1]) && (key !== 'samples' || Number.isSafeInteger(x)) ? x : null;
  }
  function defaults(preset) {
    const p = PRESETS[preset] || PRESETS.balanced;
    const bounds = { success: [80, 100], cost: [0.3, 0.04], tps: [10, 80], latency: [30, 2], nominal: [0.3, 0.05], cache: [0, 100] };
    const settings = { version: 1, preset: PRESETS[preset] ? preset : 'balanced', costBasis: 'cost', metrics: {}, windows: {}, successFloor: 80,
      ratio: { target: 'none', alpha: 0 }, trend: { enabled: false, reference: '24h', strength: 1, cap: 20 }, edits: [] };
    KEYS.forEach((key, i) => { settings.metrics[key] = { weight: p.weights[i], min: null, max: null, zero: bounds[key][0], full: bounds[key][1] }; });
    WINDOWS.forEach((key, i) => { settings.windows[key] = p.windows[i]; });
    return settings;
  }
  function applyPreset(settings, preset) {
    if (!PRESETS[preset]) return Object.assign(clone(settings), { preset: 'custom' });
    const next = clone(settings);
    next.preset = preset;
    KEYS.forEach((key, i) => { next.metrics[key].weight = PRESETS[preset].weights[i]; });
    WINDOWS.forEach((key, i) => { next.windows[key] = PRESETS[preset].windows[i]; });
    return next;
  }
  function validate(s) {
    const errors = [];
    function shape(obj, keys, path) {
      if (!isObject(obj)) { errors.push(path + ' 必须是对象'); return false; }
      if (Object.keys(obj).some(k => !keys.includes(k)) || keys.some(k => !Object.prototype.hasOwnProperty.call(obj, k))) {
        errors.push(path + ' 字段不符合版本 1 格式'); return false;
      }
      return true;
    }
    function value(x, range, path, nullable) {
      if (nullable && x === null) return;
      if (!inRange(x, range[0], range[1])) errors.push(path + ' 必须为范围 ' + range.join('–') + ' 内的有限数值');
    }
    if (!shape(s, ['version', 'preset', 'costBasis', 'metrics', 'windows', 'successFloor', 'ratio', 'trend', 'edits'], '设置')) return { valid: false, errors };
    if (s.version !== 1) errors.push('仅支持 version 1');
    if (!['balanced', 'long', 'fast', 'cheap', 'custom'].includes(s.preset)) errors.push('场景预设无效');
    if (!['cost', 'price'].includes(s.costBasis)) errors.push('成本基准无效');
    if (shape(s.metrics, KEYS, '指标')) {
      KEYS.forEach(key => {
        const m = s.metrics[key];
        if (!shape(m, ['weight', 'min', 'max', 'zero', 'full'], TITLES[key])) return;
        value(m.weight, [0, 100], TITLES[key] + '权重');
        ['min', 'max', 'zero', 'full'].forEach(k => value(m[k], RANGES[key], TITLES[key] + k, ['min', 'max'].includes(k)));
        if (m.min !== null && m.max !== null && m.min > m.max) errors.push(TITLES[key] + '硬下限不得大于硬上限');
        if (['success', 'tps', 'cache'].includes(key) ? m.full <= m.zero : m.full >= m.zero) errors.push(TITLES[key] + '满分与零分边界方向错误或相等');
      });
      if (KEYS.every(k => isObject(s.metrics[k])) && KEYS.reduce((n, k) => n + s.metrics[k].weight, 0) <= 0) errors.push('至少一个指标权重须大于 0');
    }
    if (shape(s.windows, WINDOWS, '时间窗')) {
      WINDOWS.forEach(k => value(s.windows[k], [0, 100], k + '权重'));
      if (WINDOWS.reduce((n, k) => n + s.windows[k], 0) <= 0) errors.push('至少一个时间窗权重须大于 0');
    }
    value(s.successFloor, [0, 100], '成功率门槛');
    if (shape(s.ratio, ['target', 'alpha'], '上报量修正')) {
      if (!['none', 'cost', 'price'].includes(s.ratio.target)) errors.push('修正目标无效');
      value(s.ratio.alpha, [0, 1], '修正强度 α');
    }
    if (shape(s.trend, ['enabled', 'reference', 'strength', 'cap'], '恶化扣分')) {
      if (typeof s.trend.enabled !== 'boolean') errors.push('恶化开关须为布尔值');
      if (!['6h', '24h', '7d'].includes(s.trend.reference)) errors.push('恶化参考窗无效');
      value(s.trend.strength, [0, 10], '恶化扣分强度');
      value(s.trend.cap, [0, 100], '恶化扣分上限');
    }
    if (!Array.isArray(s.edits) || s.edits.length > 20000) errors.push('原值编辑须为最多 20000 项的数组');
    else {
      const identities = new Set();
      s.edits.forEach((e, i) => {
        if (!shape(e, ['source', 'row', 'window', 'values'], '编辑 ' + i)) return;
        for (const k of ['source', 'row']) if (typeof e[k] !== 'string' || e[k].length > 512 || !e[k].length) errors.push('编辑标识无效');
        if (![...WINDOWS, 'snapshot'].includes(e.window)) errors.push('编辑时间窗无效');
        const identity = JSON.stringify([e.source, e.row, e.window]);
        if (identities.has(identity)) errors.push('原值编辑存在重复组 / 窗');
        identities.add(identity);
        if (!isObject(e.values) || !Object.keys(e.values).length || Object.keys(e.values).some(k => ![...FIELDS, 'nominal'].includes(k))) errors.push('编辑字段无效');
        else Object.keys(e.values).forEach(k => {
          value(e.values[k], RANGES[k], '编辑值 ' + k, true);
          if (k === 'samples' && e.values[k] !== null && !Number.isSafeInteger(e.values[k])) errors.push('样本数须为安全整数');
        });
      });
    }
    return { valid: errors.length === 0, errors };
  }
  function normalize(value, config) {
    if (!finite(value)) return null;
    return clamp((value - config.zero) / (config.full - config.zero), 0, 1) * 100;
  }
  function adjusted(base, ratio, alpha) {
    if (!finite(base)) return null;
    if (alpha === 0) return base;
    return finite(ratio) ? base * (1 + alpha * (ratio - 1)) : null;
  }
  function compute(rows, settings, options) {
    const check = validate(settings);
    if (!check.valid) throw new Error(check.errors.join('\n'));
    const s = settings;
    const opt = options || {};
    const windows = opt.static ? ['snapshot'] : WINDOWS.filter(k => s.windows[k] > 0);
    const weightFor = k => opt.static ? 1 : s.windows[k];
    const totalTime = windows.reduce((n, k) => n + weightFor(k), 0);
    const metricWeight = KEYS.reduce((n, k) => n + s.metrics[k].weight, 0);
    const editMap = new Map(s.edits.filter(e => e.source === opt.source).map(e => [JSON.stringify([e.row, e.window]), e.values]));
    const result = (Array.isArray(rows) ? rows : []).map((row, index) => {
      const id = String(row.id == null ? index : row.id);
      const reasons = [], warnings = [];
      const add = text => { if (!reasons.includes(text)) reasons.push(text); };
      let blocked = false, pending = false;
      if (row.excluded === true) { blocked = true; add('已在数据源中剔除'); }
      if (row.available === false) { blocked = true; add('数据源标记不可用'); }
      if (row.available !== true && row.available !== false) warnings.push('可用状态未知');
      const byWindow = {};
      let coveredWeight = 0;
      for (const win of windows) {
        const edit = editMap.get(JSON.stringify([id, win]));
        const original = isObject(row.windows) && isObject(row.windows[win]) ? row.windows[win] : null;
        if (!original && !edit) {
          byWindow[win] = { status: 'absent', score: null, reasons: ['整个时间窗缺失'], samples: null };
          warnings.push(win + ' 整窗缺失');
          continue;
        }
        const raw = Object.assign({}, original || {}, edit || {});
        const values = {};
        FIELDS.forEach(key => { values[key] = numeric(raw[key], key); });
        values.nominal = numeric(edit && Object.prototype.hasOwnProperty.call(edit, 'nominal') ? edit.nominal : row.nominal, 'nominal');
        const base = values[s.costBasis];
        const ratioEnabled = s.ratio.target === s.costBasis && s.ratio.alpha > 0;
        const cost = adjusted(base, values.report_ratio, ratioEnabled ? s.ratio.alpha : 0);
        const scoringValues = Object.assign({}, values, { cost });
        const missing = [], failures = [];
        if (s.successFloor > 0) {
          if (values.success === null) missing.push('成功率门槛缺数据');
          else if (values.success < s.successFloor) failures.push('成功率 ' + values.success + '% < 门槛 ' + s.successFloor + '%');
        }
        const scores = {}, contributions = {};
        KEYS.forEach(key => {
          const config = s.metrics[key], v = scoringValues[key];
          const required = config.weight > 0 || config.min !== null || config.max !== null;
          if (v === null && required) missing.push(key === 'cost' && ratioEnabled && base !== null && values.report_ratio === null ? '上报比缺失，无法修正成本' : TITLES[key] + '缺数据');
          if (v !== null) {
            if (config.min !== null && v < config.min) failures.push(TITLES[key] + '低于硬下限');
            if (config.max !== null && v > config.max) failures.push(TITLES[key] + '高于硬上限');
          }
          scores[key] = normalize(v, config);
          contributions[key] = scores[key] === null ? null : scores[key] * config.weight / metricWeight;
        });
        const score = missing.length ? null : KEYS.reduce((n, key) => n + (contributions[key] || 0), 0);
        if (score !== null) coveredWeight += weightFor(win);
        if (missing.length) { pending = true; missing.forEach(r => add(win + '：' + r)); }
        if (failures.length) { blocked = true; failures.forEach(r => add(win + '：' + r)); }
        byWindow[win] = { status: failures.length ? 'excluded' : missing.length ? 'pending' : 'ready', score,
          reasons: failures.concat(missing), values, scoringValues, scores, contributions, baseCost: base, adjustedCost: cost,
          ratioEnabled, samples: values.samples, edited: Boolean(edit) };
      }
      if (coveredWeight === 0) { pending = true; add('无完整可评分时间窗'); }
      const weightedScore = coveredWeight > 0 ? windows.reduce((n, w) => n + (byWindow[w].score === null ? 0 : byWindow[w].score * weightFor(w)), 0) / coveredWeight : null;
      let penalty = 0;
      if (s.trend.enabled && s.trend.strength > 0 && s.trend.cap > 0) {
        // Trend inputs remain available even when their scoring weights are zero.
        const getSuccess = w => {
          const e = editMap.get(JSON.stringify([id, w]));
          const original = isObject(row.windows) && isObject(row.windows[w]) ? row.windows[w] : {};
          return numeric(Object.assign({}, original, e || {}).success, 'success');
        };
        const recent = opt.static ? null : getSuccess('1h');
        const reference = opt.static ? null : getSuccess(s.trend.reference);
        if (recent === null || reference === null) { pending = true; add('恶化扣分缺少 1h / ' + s.trend.reference + ' 成功率'); }
        else penalty = Math.min(s.trend.cap, s.trend.strength * Math.max(0, reference - recent));
      }
      const summary = {};
      KEYS.forEach(key => {
        let denominator = 0, rawSum = 0, scoreSum = 0, contributionSum = 0;
        windows.forEach(win => {
          const w = byWindow[win];
          if (w.score === null || w.scoringValues[key] === null) return;
          const weight = weightFor(win);
          denominator += weight; rawSum += w.scoringValues[key] * weight;
          scoreSum += w.scores[key] * weight; contributionSum += w.contributions[key] * weight;
        });
        summary[key] = { raw: denominator ? rawSum / denominator : null, score: denominator ? scoreSum / denominator : null,
          contribution: denominator ? contributionSum / denominator : null };
      });
      const coverage = opt.static ? null : coveredWeight / totalTime * 100;
      const partial = !opt.static && coveredWeight < totalTime;
      const status = blocked ? 'excluded' : pending ? 'pending' : partial ? 'partial' : 'eligible';
      if (partial) warnings.push('四窗覆盖不足，仅作部分覆盖参考');
      const total = pending ? null : weightedScore === null ? null : clamp(weightedScore - penalty, 0, 100);
      return { id, name: String(row.name || id), index, status, reasons, warnings, windows: byWindow, summary,
        total, weightedScore, penalty, coverage, static: Boolean(opt.static), available: row.available, rank: null };
    });
    const tier = { eligible: 0, partial: 1, pending: 2, excluded: 3 };
    result.sort((a, b) => tier[a.status] - tier[b.status] || (b.total == null ? -Infinity : b.total) - (a.total == null ? -Infinity : a.total) || a.index - b.index);
    let rank = 0;
    result.forEach(row => { if (row.status === 'eligible' || row.status === 'partial') row.rank = ++rank; });
    return result;
  }
  function sources(data) {
    const result = [];
    if (!isObject(data) || data.version !== 1) return result;
    if (Array.isArray(data.models)) data.models.forEach(m => {
      if (!isObject(m)) return;
      result.push({ key: 'model:' + String(m.id || ''), label: String(m.label || m.id || '聚合'), fetched_at: m.fetched_at,
        stale: m.stale === true, source: String(m.source || 'local'), static: false, rows: Array.isArray(m.rows) ? m.rows : [] });
    });
    if (isObject(data.legacy) && Array.isArray(data.legacy.snapshots)) data.legacy.snapshots.forEach((snap, index) => {
      if (!isObject(snap)) return;
      result.push({ key: 'legacy:' + String(snap.id == null ? index : snap.id), label: '历史单窗 · ' + String(snap.label || snap.id || index + 1),
        source: '旧截图静态历史', static: true, stale: true, fetched_at: null,
        rows: (Array.isArray(snap.rows) ? snap.rows : []).map((r, i) => ({ id: String(r.id == null ? i : r.id), name: String(r.name || r.id || i),
          nominal: numeric(r.multiple, 'nominal'), available: null, excluded: false,
          windows: { snapshot: { cost: null, price: numeric(r.price, 'price'), success: numeric(r.success, 'success'), cache: numeric(r.cache, 'cache'),
            tps: numeric(r.tps, 'tps'), latency: finite(r.latency) ? numeric(r.latency / 1000, 'latency') : null, report_ratio: null, samples: null } } })) });
    });
    return result;
  }
  function mount(win) {
    const doc = win.document, $ = id => doc.getElementById(id);
    if (!$('ranking-data') || !$('ranking')) return;
    const storageKey = 'aihub-ranking-lab.settings.v1';
    let data;
    try { data = JSON.parse($('ranking-data').textContent); }
    catch (_) { $('status').textContent = '内嵌数据无法解析。请从悬浮窗重新导出研究页面。'; $('status').className = 'error'; return; }
    if (!isObject(data) || data.version !== 1) { $('status').textContent = '不支持的数据版本，需 version 1。'; return; }
    const allSources = sources(data);
    let settings = defaults(), sourceIndex = 0, display = 'raw', frozen = null, results = [], storageAvailable = true;
    const expanded = new Set();
    function notify(text, error) { $('status').textContent = text; $('status').className = error ? 'error' : 'muted'; }
    try {
      const saved = win.localStorage.getItem(storageKey);
      if (saved) {
        const parsed = JSON.parse(saved), check = validate(parsed);
        if (check.valid) settings = parsed;
        else notify('已忽略不符合格式的旧设置：' + check.errors.join('；'), true);
      }
    } catch (_) { storageAvailable = false; notify('浏览器不允许读取本地存储，参数仍可计算，请导出设置保存。'); }
    function persist() {
      try { win.localStorage.setItem(storageKey, JSON.stringify(settings)); }
      catch (_) { storageAvailable = false; }
    }
    const fmt = (n, digits) => finite(n) ? n.toLocaleString('zh-CN', { maximumFractionDigits: digits == null ? 2 : digits }) : '—';
    const color = score => !finite(score) ? 'muted' : 'metric-value';
    const colorStyle = score => {
      const colors = scoreColors(score);
      return colors ? ' style="--score-light:' + colors.light + ';--score-dark:' + colors.dark + '"' : '';
    };
    function date(epoch) { return finite(epoch) && epoch > 0 ? new Date(epoch * 1000).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) + ' 北京时间' : '时间未知'; }
    function age(epoch) {
      if (!finite(epoch) || epoch <= 0) return '未知';
      const seconds = Math.floor(Date.now() / 1000 - epoch);
      if (seconds < 0) return '时间戳超前 ' + fmt(-seconds, 0) + ' 秒（请核对时钟）';
      if (seconds < 60) return fmt(seconds, 0) + ' 秒';
      if (seconds < 3600) return fmt(seconds / 60, 1) + ' 分钟';
      if (seconds < 86400) return fmt(seconds / 3600, 1) + ' 小时';
      return fmt(seconds / 86400, 1) + ' 天';
    }
    function current() { return allSources[sourceIndex] || { key: '', rows: [], static: false, label: '无数据', source: 'local', stale: false }; }
    function title(key) { return key === 'cost' ? (settings.costBasis === 'price' ? '输入价格（上游币种/M）' : '真实倍率（无币种）') : ({ success: '成功率（%）', tps: 'TPS（token / 秒）', latency: '官网用户首字均值（秒）', nominal: '标称倍率（×）', cache: '缓存率（%）' })[key]; }
    function input(value, attrs) { return '<input type="number" value="' + (value === null ? '' : esc(value)) + '" ' + attrs + '>'; }
    function renderConfig() {
      $('preset').value = settings.preset; $('cost-basis').value = settings.costBasis;
      $('metric-config').querySelector('tbody').innerHTML = KEYS.map(key => '<tr><th scope="row">' + esc(title(key)) + '</th>' + ['weight', 'min', 'max', 'zero', 'full'].map(field => {
        const max = field === 'weight' ? 100 : RANGES[key][1];
        return '<td>' + input(settings.metrics[key][field], 'min="0" max="' + max + '" step="any" data-metric="' + key + '" data-field="' + field + '" aria-label="' + esc(title(key) + ' ' + ({ weight: '权重', min: '硬下限', max: '硬上限', zero: '零分边界', full: '满分边界' })[field]) + '"') + '</td>';
      }).join('') + '</tr>').join('');
      $('window-config').innerHTML = WINDOWS.map(key => '<label>' + key + input(settings.windows[key], 'min="0" max="100" step="any" data-window="' + key + '" aria-label="' + key + ' 时间权重"') + '</label>').join('');
      $('success-floor').value = settings.successFloor;
      $('ratio-target').value = settings.ratio.target; $('ratio-alpha').value = settings.ratio.alpha;
      $('trend-enabled').checked = settings.trend.enabled; $('trend-reference').value = settings.trend.reference;
      $('trend-strength').value = settings.trend.strength; $('trend-cap').value = settings.trend.cap;
    }
    function commit(candidate, renderControls) {
      const check = validate(candidate);
      if (!check.valid) { notify('未应用当前输入，保留上次有效结果：' + check.errors.join('；'), true); return false; }
      settings = candidate; persist();
      notify(storageAvailable ? '已在本地重算并保存实验设置。' : '已在本地重算；本地存储不可用，请导出设置保存。');
      if (renderControls) renderConfig();
      render(); return true;
    }
    function metricCell(row, key) {
      const m = row.summary[key];
      const value = display === 'raw' ? m.raw : display === 'score' ? m.score : m.contribution;
      return '<td class="' + color(m.score) + '"' + colorStyle(m.score) + ' title="' + esc(title(key) + '；标准分 ' + fmt(m.score) + '；仅汇总可评分窗') + '">' + fmt(value, display === 'raw' && ['cost', 'nominal'].includes(key) ? 4 : 2) + '</td>';
    }
    function detail(row) {
      const src = current();
      const windows = src.static ? ['snapshot'] : WINDOWS;
      const totalWeight = KEYS.reduce((sum, k) => sum + settings.metrics[k].weight, 0);
      let html = '<div class="group-detail"><div class="detail-top"><span>四窗加权分：<b>' + fmt(row.weightedScore) + '</b></span><span>恶化扣分：<b>' + fmt(row.penalty) + '</b></span><span>最终分：<b>' + fmt(row.total) + '</b></span><span>样本：逐窗单列，不相加</span></div>';
      html += '<p>' + esc(row.reasons.concat(row.warnings).join('；') || '全部已启用条件通过') + '</p>';
      html += '<div class="scroll"><table><caption class="screen-reader">每窗得分、成本修正与样本</caption><thead><tr><th>窗口</th><th>使用权重</th><th>窗口分</th><th>修正前成本</th><th>修正后成本</th><th>上报比</th><th>样本数</th><th>判定</th></tr></thead><tbody>';
      windows.forEach(w => {
        const r = row.windows[w];
        const raw = isObject(src.rows[row.index].windows) ? src.rows[row.index].windows[w] : null;
        html += '<tr><th scope="row">' + esc(w === 'snapshot' ? '历史单窗' : w) + '</th><td>' + (src.static ? '单窗 100%' : fmt(settings.windows[w])) + '</td><td class="' + color(r && r.score) + '"' + colorStyle(r && r.score) + '>' + fmt(r && r.score) + '</td><td>' + fmt(r && r.baseCost, 4) + '</td><td>' + fmt(r && r.adjustedCost, 4) + '</td><td>' + fmt(r && r.values ? r.values.report_ratio : raw && raw.report_ratio, 4) + '</td><td>' + (r && r.samples !== null ? fmt(r.samples, 0) : raw && numeric(raw.samples, 'samples') !== null ? fmt(raw.samples, 0) : '未知') + '</td><td>' + esc(r ? r.reasons.join('；') || '可评分' : '权重为 0，不参与') + '</td></tr>';
      });
      html += '</tbody></table></div><div class="scroll"><table><caption class="screen-reader">逐指标原值、标准分与贡献</caption><thead><tr><th>窗口 / 指标</th><th>原值 / 修正后值</th><th>标准分</th><th>窗内权重占比</th><th>窗内贡献（分）</th></tr></thead><tbody>';
      windows.forEach(w => {
        const r = row.windows[w];
        if (!r || !r.values) return;
        KEYS.forEach(k => { html += '<tr><th scope="row">' + esc((w === 'snapshot' ? '历史单窗' : w) + ' · ' + title(k)) + '</th><td class="' + color(r.scores[k]) + '"' + colorStyle(r.scores[k]) + '>' + fmt(r.scoringValues[k], k === 'cost' || k === 'nominal' ? 4 : 2) + '</td><td class="' + color(r.scores[k]) + '"' + colorStyle(r.scores[k]) + '>' + fmt(r.scores[k]) + '</td><td>' + fmt(settings.metrics[k].weight / totalWeight * 100) + '%</td><td class="' + color(r.scores[k]) + '"' + colorStyle(r.scores[k]) + '>' + fmt(r.contributions[k]) + '</td></tr>'; });
      });
      html += '</tbody></table></div><h3>原值实验编辑</h3><p class="footnote">空白表示未知，不是 0。仅保存在实验设置，不改变导出源数据；可为缺失时间窗补充人工数据。每项保留原始导出值供对照。标称倍率是分组属性，本页允许按窗实验覆盖。</p><div class="scroll"><table class="edit-grid"><thead><tr><th>窗口</th>' + [...FIELDS, 'nominal'].map(k => '<th>' + esc(k === 'nominal' ? '标称倍率' : LABELS[k]) + '</th>').join('') + '</tr></thead><tbody>';
      windows.forEach(w => {
        const original = isObject(src.rows[row.index].windows) && isObject(src.rows[row.index].windows[w]) ? src.rows[row.index].windows[w] : {};
        const edit = settings.edits.find(e => e.source === src.key && e.row === row.id && e.window === w);
        html += '<tr><th scope="row">' + esc(w === 'snapshot' ? '历史单窗' : w) + '</th>' + [...FIELDS, 'nominal'].map(k => {
          const origin = numeric(k === 'nominal' ? src.rows[row.index].nominal : original[k], k);
          const value = edit && Object.prototype.hasOwnProperty.call(edit.values, k) ? edit.values[k] : origin;
          return '<td>' + input(value, 'min="0" max="' + RANGES[k][1] + '" step="' + (k === 'samples' ? '1' : 'any') + '" data-row-index="' + row.index + '" data-edit-window="' + w + '" data-edit-key="' + k + '" aria-label="' + esc(row.name + ' ' + w + ' ' + (LABELS[k] || '标称倍率')) + '"') + '<br><small>原始：' + fmt(origin, 4) + '</small></td>';
        }).join('') + '</tr>';
      });
      html += '</tbody></table></div><button data-clear-row="' + row.index + '">撤销本组实验编辑</button></div>';
      return html;
    }
    function render() {
      const src = current();
      results = compute(src.rows, settings, { static: src.static, source: src.key });
      $('data-meta').textContent = '来源：' + src.source + ' · ' + src.label + ' · 实际获取：' + date(src.fetched_at) + ' · 数据年龄：' + age(src.fetched_at) + ' · 本页导出：' + date(data.exported_at) + (src.static ? ' · 单窗口历史；无四窗统计' : ' · 研究读取本地缓存（不代表云端最后请求失败）');
      const count = settings.edits.filter(e => e.source === src.key).length;
      $('experiment-meta').textContent = (count ? '当前来源有 ' + count + ' 个组 / 窗使用人工实验值。' : '') + (settings.ratio.target !== 'none' && settings.ratio.alpha > 0 && settings.ratio.target !== settings.costBasis ? '修正目标与当前成本基准不同，本次排序不应用上报量修正。' : '') + (src.static && settings.costBasis === 'cost' ? '历史截图未记录真实倍率，请使用价格基准或补充人工数据。' : '');
      const eligible = results.filter(r => r.status === 'eligible').length, partial = results.filter(r => r.status === 'partial').length;
      $('rank-summary').textContent = '完整入选 ' + eligible + ' · 部分覆盖 ' + partial + ' · 待补 ' + results.filter(r => r.status === 'pending').length + ' · 排除 ' + results.filter(r => r.status === 'excluded').length + '；完整覆盖优先，各类内按分排序';
      $('comparison-meta').textContent = frozen ? '冻结基线：' + frozen.label + ' · ' + date(frozen.at) + ' · ' + (frozen.source === src.key ? 'Δ 分 = 当前最终分 − 冻结最终分；行内保留基线状态。' : '当前数据源与基线不同，不比较名次或分数。') : '可冻结当前数据与设置，观察调整前后的分数及名次变化。';
      $('clear-freeze').disabled = !frozen;
      const displayWindows = src.static ? ['snapshot'] : WINDOWS;
      $('ranking').querySelector('thead').innerHTML = '<tr><th>名次</th><th class="name">分组</th><th>总分</th><th>基线 / Δ 分 / Δ 名次</th><th>覆盖 / 样本</th>' + displayWindows.map(w => '<th>' + (w === 'snapshot' ? '历史单窗' : w) + '</th>').join('') + KEYS.map(k => '<th>' + esc(title(k)) + (display === 'score' ? '<br>标准分' : display === 'contribution' ? '<br>贡献（分）' : '') + '</th>').join('') + '<th class="name">入选状态 / 原因</th></tr>';
      $('ranking').querySelector('tbody').innerHTML = results.map(row => {
        const baseline = frozen && frozen.source === src.key ? frozen.results.find(r => r.id === row.id) : null;
        const labels = { eligible: src.static ? '历史单窗入选' : '入选', partial: '部分覆盖参考', pending: '待补数据', excluded: '排除' };
        let comparison = '—';
        if (baseline) {
          const delta = row.total !== null && baseline.total !== null ? row.total - baseline.total : null;
          const rankDelta = row.rank !== null && baseline.rank !== null ? baseline.rank - row.rank : null;
          comparison = fmt(baseline.total) + ' / ' + (delta === null ? '—' : (delta > 0 ? '+' : '') + fmt(delta)) + ' / ' + (rankDelta === null ? '—' : (rankDelta > 0 ? '+' : '') + rankDelta) + '<br><small>' + esc(labels[baseline.status]) + '</small>';
        }
        const coverage = src.static ? '历史单窗' : fmt(row.coverage, 1) + '%';
        const samples = Object.entries(row.windows).map(([w, r]) => (w === 'snapshot' ? '历史' : w) + '：' + (r.samples === null ? '未知' : fmt(r.samples, 0))).join('；');
        return '<tr><td>' + (row.rank || '—') + '</td><td class="name"><button data-toggle-row="' + row.index + '" aria-expanded="' + expanded.has(row.index) + '" aria-controls="detail-' + row.index + '">' + esc(row.name) + '</button></td><td class="score ' + color(row.total) + '"' + colorStyle(row.total) + '>' + fmt(row.total) + '</td><td>' + comparison + '</td><td title="' + esc(samples) + '">' + esc(coverage) + '<br><small>' + (Object.values(row.windows).some(r => r.samples === null) ? '样本未知 / 见详情' : '样本逐窗见详情') + '</small></td>' + displayWindows.map(w => '<td class="' + color(row.windows[w] && row.windows[w].score) + '"' + colorStyle(row.windows[w] && row.windows[w].score) + '>' + fmt(row.windows[w] && row.windows[w].score) + '</td>').join('') + KEYS.map(k => metricCell(row, k)).join('') + '<td class="reason"><span class="' + (row.status === 'excluded' ? 'bad' : row.status === 'eligible' ? 'good' : 'warn') + '">' + labels[row.status] + '</span><br><small>' + esc(row.reasons.concat(row.warnings).join('；') || '全部条件通过') + '</small></td></tr>' + (expanded.has(row.index) ? '<tr id="detail-' + row.index + '"><td colspan="' + (12 + displayWindows.length) + '" class="detail-cell">' + detail(row) + '</td></tr>' : '');
      }).join('');
      $('empty').hidden = results.length > 0;
    }
    $('source').innerHTML = allSources.length ? allSources.map((s, i) => '<option value="' + i + '">' + esc(s.label + (s.static ? '' : ' · ' + s.source)) + '</option>').join('') : '<option>暂无数据</option>';
    $('source').addEventListener('change', () => {
      sourceIndex = Number($('source').value); expanded.clear();
      if (current().static) { const next = clone(settings); next.costBasis = 'price'; commit(next, true); }
      else render();
    });
    $('preset').addEventListener('change', () => commit(applyPreset(settings, $('preset').value), true));
    $('cost-basis').addEventListener('change', () => { const next = clone(settings); next.costBasis = $('cost-basis').value; next.preset = 'custom'; commit(next, true); });
    $('display').addEventListener('change', () => { display = $('display').value; render(); });
    $('reset').addEventListener('click', () => { const next = defaults(); if (current().static) next.costBasis = 'price'; commit(next, true); });
    function numberFrom(input, nullable) {
      if (input.value.trim() === '') return nullable ? null : NaN;
      return input.validity && input.validity.badInput ? NaN : Number(input.value);
    }
    $('metric-config').addEventListener('input', event => {
      const el = event.target; if (!el.dataset.metric) return;
      const next = clone(settings); next.metrics[el.dataset.metric][el.dataset.field] = numberFrom(el, ['min', 'max'].includes(el.dataset.field)); next.preset = 'custom';
      if (commit(next, false)) $('preset').value = 'custom';
    });
    $('window-config').addEventListener('input', event => {
      const el = event.target; if (!el.dataset.window) return;
      const next = clone(settings); next.windows[el.dataset.window] = numberFrom(el, false); next.preset = 'custom';
      if (commit(next, false)) $('preset').value = 'custom';
    });
    ['success-floor', 'ratio-target', 'ratio-alpha', 'trend-enabled', 'trend-reference', 'trend-strength', 'trend-cap'].forEach(id => {
      $(id).addEventListener(['ratio-target', 'trend-enabled', 'trend-reference'].includes(id) ? 'change' : 'input', () => {
        const next = clone(settings);
        next.successFloor = numberFrom($('success-floor'), false);
        next.ratio = { target: $('ratio-target').value, alpha: numberFrom($('ratio-alpha'), false) };
        next.trend = { enabled: $('trend-enabled').checked, reference: $('trend-reference').value, strength: numberFrom($('trend-strength'), false), cap: numberFrom($('trend-cap'), false) };
        next.preset = 'custom'; if (commit(next, false)) $('preset').value = 'custom';
      });
    });
    $('ranking').addEventListener('click', event => {
      const el = event.target.closest('button'); if (!el) return;
      if (el.dataset.toggleRow !== undefined) {
        const i = Number(el.dataset.toggleRow); if (expanded.has(i)) expanded.delete(i); else expanded.add(i); render();
      } else if (el.dataset.clearRow !== undefined) {
        const id = String(current().rows[Number(el.dataset.clearRow)].id);
        const next = clone(settings); next.edits = next.edits.filter(e => e.source !== current().key || e.row !== id); commit(next, false);
      }
    });
    $('ranking').addEventListener('change', event => {
      const el = event.target; if (!el.dataset.editKey) return;
      const next = clone(settings), src = current(), row = src.rows[Number(el.dataset.rowIndex)];
      const id = String(row.id == null ? el.dataset.rowIndex : row.id), w = el.dataset.editWindow, k = el.dataset.editKey;
      let edit = next.edits.find(e => e.source === src.key && e.row === id && e.window === w);
      if (!edit) { edit = { source: src.key, row: id, window: w, values: {} }; next.edits.push(edit); }
      edit.values[k] = numberFrom(el, true); next.preset = 'custom'; if (commit(next, false)) $('preset').value = 'custom';
    });
    $('clear-edits').addEventListener('click', () => { const next = clone(settings); next.edits = []; commit(next, false); });
    $('freeze').addEventListener('click', () => { frozen = { source: current().key, label: current().label, at: Date.now() / 1000, results: clone(results), settings: clone(settings), data: clone(current()) }; render(); notify('已冻结当前源数据、设置与结果。继续调整可查看差异。'); });
    $('clear-freeze').addEventListener('click', () => { frozen = null; render(); });
    $('reload').addEventListener('click', () => { persist(); win.location.reload(); });
    $('export-settings').addEventListener('click', () => {
      const blob = new win.Blob([JSON.stringify(settings, null, 2)], { type: 'application/json' });
      const url = win.URL.createObjectURL(blob), a = doc.createElement('a'); a.href = url; a.download = 'ranking-lab-settings.json'; doc.body.appendChild(a); a.click(); a.remove();
      win.setTimeout(() => win.URL.revokeObjectURL(url), 1000);
      notify('已导出当前有效实验设置。');
    });
    $('import-settings').addEventListener('change', async event => {
      const file = event.target.files && event.target.files[0]; if (!file) return;
      try {
        if (file.size > 4 * 1024 * 1024) throw new Error('设置文件不得超过 4 MB');
        const parsed = JSON.parse(await file.text());
        if (commit(parsed, true)) notify('已导入并保存实验设置，所有数值已通过校验。');
      } catch (error) { notify('导入失败，保留现有设置：' + error.message, true); }
      finally { event.target.value = ''; }
    });
    if (current().static) settings.costBasis = 'price';
    renderConfig(); render();
  }
  return { WINDOWS, KEYS, PRESETS, defaults, applyPreset, validate, normalize, adjusted, compute, sources, scoreColors, escapeHTML: esc, mount };
});
